"""Log-evidence policy for temporary WARP Colo allocation.

Quality is derived exclusively from explicit production log verdicts:
    "模型层: OK" and "模型层: quota"
Transport, port, DNS, tunnel startup, and configuration errors are not quality
signals. CF and H2 are independent allocation domains (CF:LAX != H2:LAX).
"""
from __future__ import annotations

import math
import re
import time
from collections import defaultdict
from typing import Any, Iterable

_MODEL_LINE = re.compile(
    r"\[(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]"
    r".*?\b(?P<tag>WARP-H2-[A-Z]+-\d+|WARP-CF(?:[46])?(?:-[A-Z])?)\b"
    r".*?模型层\s*[:：]\s*(?P<verdict>OK|quoto|quota)\b",
    re.IGNORECASE,
)
_H2_TAG = re.compile(r"^WARP-H2-(?P<colo>[A-Z]+)-\d+$")
_CF_TAG = re.compile(r"^WARP-CF(?:[46])?(?:-[A-Z])?$")


def quota_day_start(now: float) -> float:
    """Local quota day starts at 08:00 and ends at the next 08:00."""
    lt = time.localtime(now)
    start = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 8, 0, 0, 0, 0, -1))
    return start if now >= start else start - 86400


def parse_model_verdict_lines(
    lines: Iterable[str],
    now: float,
    recent_hours: float = 1.0,
) -> dict[str, dict[str, Any]]:
    """Parse only explicit OK/quota model-layer log rows.

    Input may be the last asip 20000 lines or a full quota-day journal query.
    Repeated lines from overlapping sources are deduplicated by (tag, second,
    verdict). All timestamps use the host's local timezone, matching ASIP logs
    and the 08:00 quota-day convention.
    """
    recent_start = now - max(0.0, float(recent_hours)) * 3600.0
    day_start = quota_day_start(now)
    events: dict[str, set[tuple[int, str]]] = defaultdict(set)

    for line in lines:
        match = _MODEL_LINE.search(str(line))
        if not match:
            continue
        try:
            ts = time.mktime(time.strptime(match.group("ts"), "%Y-%m-%d %H:%M:%S"))
        except (OverflowError, ValueError):
            continue
        if ts < day_start or ts > now + 60:
            continue
        tag = match.group("tag")
        verdict = match.group("verdict").lower()
        verdict = "OK" if verdict == "ok" else "quota"
        events[tag].add((int(ts), verdict))

    result: dict[str, dict[str, Any]] = {}
    for tag, rows in events.items():
        ordered = sorted(rows)
        recent = [(ts, v) for ts, v in ordered if ts >= recent_start]
        result[tag] = {
            "tag": tag,
            "recent_ok": sum(v == "OK" for _, v in recent),
            "recent_quota": sum(v == "quota" for _, v in recent),
            "day_ok": sum(v == "OK" for _, v in ordered),
            "day_quota": sum(v == "quota" for _, v in ordered),
            "last_verdict": ordered[-1][1] if ordered else "",
            "last_verdict_ts": ordered[-1][0] if ordered else 0.0,
            "last_ok_ts": max((ts for ts, v in ordered if v == "OK"), default=0.0),
            "last_quota_ts": max((ts for ts, v in ordered if v == "quota"), default=0.0),
            "events": [(ts, verdict) for ts, verdict in ordered],
            "recent_start": recent_start,
            "day_start": day_start,
        }
    return result


def build_channel_meta(
    h2_rows: list[dict],
    cf_members: list[dict],
    measured_colos: dict[str, str | None],
) -> dict[str, dict[str, Any]]:
    """Build metadata without mixing CF and H2 Colo namespaces."""
    out: dict[str, dict[str, Any]] = {}
    for row in h2_rows:
        tag = str(row.get("member_tag") or row.get("channel") or "")
        match = _H2_TAG.fullmatch(tag)
        colo = str(row.get("colo") or (match.group("colo") if match else "")).upper()
        if not tag or not colo:
            continue
        try:
            index = int(row.get("index"))
        except (TypeError, ValueError):
            index = -1
        unit = str(row.get("unit") or (f"usque-h2-{index}.service" if index >= 0 else ""))
        out[tag] = {
            "tag": tag, "domain": "H2", "colo": colo,
            "domain_key": f"H2:{colo}", "unit": unit,
            "index": index, "row": row,
            "colo_rebalanced_at": float(row.get("colo_rebalanced_at") or 0.0),
        }

    for member in cf_members:
        tag = str(member.get("tag") or "")
        if not _CF_TAG.fullmatch(tag):
            continue
        colo = str(measured_colos.get(tag) or "").upper()
        if not colo:
            continue
        out[tag] = {
            "tag": tag, "domain": "CF", "colo": colo,
            "domain_key": f"CF:{colo}",
            "unit": str(member.get("service") or ""),
            "index": None, "row": member,
        }
    return out


def analyze_log_quality(
    channel_meta: dict[str, dict[str, Any]],
    evidence: dict[str, dict[str, Any]],
    active_units: set[str],
    *,
    conflicted_units: set[str] | None = None,
    recent_low_ok_tunnel_limit: int = 1,
    low_min_quota_tunnels: int = 2,
    low_min_quota_events: int = 6,
    per_tunnel_repeat_quota: int = 2,
    stable_min_ok_events: int = 10,
) -> dict[str, dict[str, Any]]:
    """Aggregate evidence by separate CF/H2 Colo domains.

    Low quality is a current-window condition: few distinct tunnels produced an
    OK while several others repeatedly produced explicit quota. No percentages
    are used. A tunnel with any recent OK is never chosen as a low-quality line.

    High quality is intentionally stricter: the tunnel must have a recent OK,
    no recent quota, and a strong quota-day history (at least ten OK verdicts
    and at least twice as many OK as quota). This gives previously proven stable
    tunnels more restart opportunities without promoting a one-off OK.
    """
    domains: dict[str, dict[str, Any]] = {}
    conflicted_units = set(conflicted_units or ())
    for tag, meta in channel_meta.items():
        unit = meta.get("unit") or ""
        if not unit or unit not in active_units:
            continue
        key = meta["domain_key"]
        group = domains.setdefault(key, {
            "domain_key": key, "domain": meta["domain"], "colo": meta["colo"],
            "active_tunnels": 0, "quality_eligible_tunnels": 0,
            "config_excluded_tunnels": 0, "recent_ok_tunnels": 0,
            "stable_ok_tunnels": 0, "day_ok_tunnels": 0,
            "low_quality_tunnels": 0, "recent_ok_events": 0,
            "recent_quota_events": 0, "day_ok_events": 0,
            "day_quota_events": 0, "lines": {},
        })
        group["active_tunnels"] += 1
        if unit in conflicted_units:
            # A shared CF device identity is a configuration fault, not evidence
            # about the Colo's model-layer quality. Keep the tunnel in capacity
            # counts, but exclude every verdict from quality decisions.
            group["config_excluded_tunnels"] += 1
            group["lines"][tag] = {
                **meta, "quality_excluded": True,
                "recent_ok": 0, "recent_quota": 0,
                "day_ok": 0, "day_quota": 0,
                "has_recent_ok": False, "stable_ok": False,
                "low_quality": False,
            }
            continue
        group["quality_eligible_tunnels"] += 1
        ev = evidence.get(tag) or {
            "recent_ok": 0, "recent_quota": 0,
            "day_ok": 0, "day_quota": 0,
            "last_verdict": "", "last_verdict_ts": 0.0,
            "last_ok_ts": 0.0, "last_quota_ts": 0.0,
        }
        events = ev.get("events") or []
        reassigned_at = float(meta.get("colo_rebalanced_at") or 0.0)
        if events:
            assigned_events = [(float(ts), str(v)) for ts, v in events
                               if float(ts) >= reassigned_at]
            recent_start = float(ev.get("recent_start") or 0.0)
            day_start = float(ev.get("day_start") or 0.0)
            recent_events = [(ts, v) for ts, v in assigned_events if ts >= recent_start]
            day_events = [(ts, v) for ts, v in assigned_events if ts >= day_start]
            recent_ok = sum(v == "OK" for _, v in recent_events)
            recent_quota = sum(v == "quota" for _, v in recent_events)
            day_ok = sum(v == "OK" for _, v in day_events)
            day_quota = sum(v == "quota" for _, v in day_events)
        else:
            recent_ok = int(ev.get("recent_ok") or 0)
            recent_quota = int(ev.get("recent_quota") or 0)
            day_ok = int(ev.get("day_ok") or 0)
            day_quota = int(ev.get("day_quota") or 0)
        line = {
            **meta, **ev,
            "recent_ok": recent_ok,
            "recent_quota": recent_quota,
            "day_ok": day_ok,
            "day_quota": day_quota,
            "has_recent_ok": recent_ok > 0,
            "stable_ok": (
                recent_ok >= 1
                and recent_quota == 0
                and day_ok >= stable_min_ok_events
                and day_ok >= max(1, day_quota * 2)
            ),
            "low_quality": recent_ok == 0 and recent_quota >= per_tunnel_repeat_quota,
        }
        group["recent_ok_tunnels"] += int(recent_ok > 0)
        group["stable_ok_tunnels"] += int(line["stable_ok"])
        group["day_ok_tunnels"] += int(day_ok > 0)
        group["low_quality_tunnels"] += int(line["low_quality"])
        group["recent_ok_events"] += recent_ok
        group["recent_quota_events"] += recent_quota
        group["day_ok_events"] += day_ok
        group["day_quota_events"] += day_quota
        group["lines"][tag] = line

    for group in domains.values():
        group["low_quality"] = bool(
            group["recent_ok_tunnels"] <= recent_low_ok_tunnel_limit
            and group["low_quality_tunnels"] >= low_min_quota_tunnels
            and group["recent_quota_events"] >= low_min_quota_events
        )
        group["high_quality"] = bool(
            group["stable_ok_tunnels"] >= 1
            and group["recent_ok_tunnels"] >= 1
        )
        group["recent_quality_gap"] = (
            group["low_quality_tunnels"] - group["recent_ok_tunnels"]
        )
    return domains


def verified_target_nodes(
    domains: dict[str, dict[str, Any]],
    target_colo: str,
    selected_nodes: dict[str, str | None],
    node_colos: dict[str, str],
) -> list[str]:
    """Return only nodes actually selected by stable OK tunnels in target H2 Colo.

    Candidate nodes from the block map are not quality evidence. A node is
    eligible for dynamic allocation only after a currently selected tunnel on
    that exact node has met the stable model-layer OK rule.
    """
    colo = str(target_colo or "").upper()
    group = domains.get(f"H2:{colo}") or {}
    verified = set()
    for tag, line in (group.get("lines") or {}).items():
        if not line.get("stable_ok"):
            continue
        node = selected_nodes.get(tag)
        if node and str(node_colos.get(node) or "").upper() == colo:
            verified.add(node)
    return sorted(verified)


def filter_preloaded_target_pools(
    target_pools: dict[str, list[str]],
    selector_node_sets: Iterable[Iterable[str]],
) -> dict[str, list[str]]:
    """Keep only Colo nodes preloaded in every H2 selector.

    A block-map node is not automatically a runtime candidate: the shared
    sing-box config may omit it because it is unavailable or not part of the
    installed H2 channel set. Daily baselines and dynamic moves must use the
    common selector intersection, otherwise reset can target a Colo that no
    selector can actually reach.
    """
    selector_sets = [
        {str(node) for node in nodes if node}
        for nodes in selector_node_sets
    ]
    if not selector_sets:
        return {}
    common_nodes = set.intersection(*selector_sets)
    result: dict[str, list[str]] = {}
    for colo, nodes in target_pools.items():
        available = sorted({str(node) for node in nodes if node} & common_nodes)
        if available:
            result[str(colo).upper()] = available
    return result


def can_empty_source_for_daily_reset(
    source_colo: str,
    moving_tag: str,
    baseline_assignments: dict[str, str] | None,
) -> bool:
    """Allow reset to empty a temporary-only Colo, never a baseline home Colo."""
    if not isinstance(baseline_assignments, dict):
        return False
    source = str(source_colo or "").upper()
    return not any(
        str(tag) != str(moving_tag) and str(colo or "").upper() == source
        for tag, colo in baseline_assignments.items()
    )


def reconcile_baseline_assignments(
    tags: list[str],
    colos: list[str],
    baseline: dict[str, str] | None = None,
    current_assignment: dict[str, str] | None = None,
) -> dict[str, str]:
    """Keep only live baseline entries, then allocate new/invalid tags evenly.

    Removed channel tags must not continue consuming a Colo's baseline capacity.
    Otherwise a stale historical assignment can push a newly-added channel into
    a different Colo from its current registration, even when that Colo is empty.
    """
    ordered_tags = sorted(set(str(tag) for tag in tags if tag))
    ordered_colos = sorted({str(colo).upper() for colo in colos if colo})
    if not ordered_colos:
        return {}
    valid_colos = set(ordered_colos)
    baseline = baseline or {}
    current_assignment = current_assignment or {}
    result = {
        tag: str(baseline[tag]).upper()
        for tag in ordered_tags
        if tag in baseline and str(baseline[tag] or "").upper() in valid_colos
    }
    counts = {
        colo: sum(1 for assigned in result.values() if assigned == colo)
        for colo in ordered_colos
    }
    for tag in sorted(set(ordered_tags) - set(result)):
        current = str(current_assignment.get(tag) or "").upper()
        # Give a newly introduced Colo its first anchor before balancing extras.
        if current in counts and counts[current] == 0:
            target = current
        else:
            target = min(ordered_colos, key=lambda colo: (counts[colo], colo))
        result[tag] = target
        counts[target] += 1
    return result


def plan_log_rebalance(
    domains: dict[str, dict[str, Any]],
    now: float,
    last_move_ts: float,
    *,
    cooldown_sec: int = 1800,
    underprovisioned_factor: float = 0.5,
    baseline_assignments: dict[str, str] | None = None,
) -> dict | None:
    """Plan one H2-only move, keeping at least one tunnel in every source Colo.

    CF groups are calculated separately and never inflate H2 tunnel counts.
    """
    if now - float(last_move_ts or 0.0) < cooldown_sec:
        return None
    h2 = {k: v for k, v in domains.items() if v.get("domain") == "H2"}
    if not h2:
        return None
    counts = [v["active_tunnels"] for v in h2.values() if v["active_tunnels"] > 0]
    if not counts:
        return None
    average = sum(counts) / len(counts)
    under_limit = max(1, math.floor(average * underprovisioned_factor))

    targets = [
        v for v in h2.values()
        # A mixed domain can satisfy both predicates (one stable OK tunnel
        # alongside multiple quota-only tunnels). It may be a source, but must
        # never be selected as its own destination.
        if v.get("high_quality")
        and not v.get("low_quality")
        and v["active_tunnels"] <= under_limit
    ]
    sources = [
        v for v in h2.values()
        if v.get("low_quality") and v["active_tunnels"] > 1
    ]
    if not targets or not sources:
        return None

    source = max(
        sources,
        key=lambda v: (
            v["low_quality_tunnels"],
            v["recent_quota_events"],
            -v["recent_ok_tunnels"],
            v["active_tunnels"],
        ),
    )
    target = max(
        targets,
        key=lambda v: (
            v["stable_ok_tunnels"],
            v["recent_ok_events"],
            -v["active_tunnels"],
        ),
    )
    candidates = [
        line for line in source["lines"].values()
        if line["low_quality"]
        and line["recent_ok"] == 0
        and line["recent_quota"] >= 2
    ]
    if baseline_assignments is not None:
        source_home_tags = {
            str(tag) for tag, colo in baseline_assignments.items()
            if str(colo or "").upper() == str(source["colo"]).upper()
            and str(tag) in source["lines"]
        }
        if len(source_home_tags) <= 1:
            candidates = [line for line in candidates if line["tag"] not in source_home_tags]
    if not candidates:
        return None
    line = max(candidates, key=lambda v: (v["recent_quota"], -v["day_ok"], v["tag"]))
    return {
        "action": "move",
        "tag": line["tag"],
        "from": source["colo"],
        "to": target["colo"],
        "from_domain": source["domain_key"],
        "to_domain": target["domain_key"],
        "reason": "recent_model_quota_without_recent_ok",
        "source_ok_tunnels": source["recent_ok_tunnels"],
        "source_quota_tunnels": source["low_quality_tunnels"],
        "target_stable_ok_tunnels": target["stable_ok_tunnels"],
    }


def balanced_assignment(
    tags: list[str],
    colos: list[str],
    current_assignment: dict[str, str] | None = None,
) -> dict[str, str]:
    """Deterministic even allocation that preserves one anchor per existing Colo.

    When a current assignment is supplied, keep one existing tunnel in every
    Colo before balancing the remaining channels. This prevents a daily reset
    from ever emptying a small or singleton Colo while still evening the totals.
    """
    ordered_tags = sorted(set(tags))
    ordered_colos = sorted({str(c).upper() for c in colos if c})
    if not ordered_colos:
        return {}

    result: dict[str, str] = {}
    remaining = set(ordered_tags)
    counts = {colo: 0 for colo in ordered_colos}
    current_assignment = current_assignment or {}
    for colo in ordered_colos:
        anchor = next((
            tag for tag in ordered_tags
            if tag in remaining and str(current_assignment.get(tag) or "").upper() == colo
        ), None)
        if anchor is not None:
            result[anchor] = colo
            remaining.remove(anchor)
            counts[colo] += 1

    for tag in sorted(remaining):
        target = min(ordered_colos, key=lambda colo: (counts[colo], colo))
        result[tag] = target
        counts[target] += 1
    return result
