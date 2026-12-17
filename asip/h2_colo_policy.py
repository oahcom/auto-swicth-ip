"""Evidence policy for temporary WARP Colo allocation.

Model-layer OK/quota yield is derived only from explicit production log verdicts.
Persistent native-probe latency/unreachability is an independent local health
signal and is never mixed into the model-layer OK-rate denominator. CF and H2
are independent allocation domains (CF:LAX != H2:LAX).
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


def channel_row_colo(row: dict | None) -> str:
    # Fall back to the canonical H2 tag for legacy ledger rows.
    colo = ""
    try:
        row = row if isinstance(row, dict) else {}
        colo = str(row.get("colo") or "").strip().upper()
        tag = str(row.get("member_tag") or row.get("channel") or "")
        match = _H2_TAG.fullmatch(tag)
        return colo or match.group("colo")
    except (AttributeError, TypeError):
        return colo


def validate_policy_state(state: Any, *, exists: bool) -> dict[str, Any]:
    # Do not replace a corrupt persisted policy state with a new baseline.
    if not exists:
        return {}
    if not isinstance(state, dict):
        raise ValueError("existing H2 Colo policy state is not a JSON object")
    if "baseline_assignments" in state and not isinstance(state["baseline_assignments"], dict):
        raise ValueError("existing H2 Colo baseline_assignments is not an object")
    if "history" in state and not isinstance(state["history"], list):
        raise ValueError("existing H2 Colo history is not an array")
    if "probe_health" in state and not isinstance(state["probe_health"], dict):
        raise ValueError("existing H2 Colo probe_health is not an object")
    for key in (
        "baseline_created_ts", "quota_day_start_ts", "last_daily_reset_ts",
        "last_move_ts", "last_status_log_ts",
    ):
        value = state.get(key)
        if value is None:
            continue
        try:
            valid_timestamp = math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            valid_timestamp = False
        if not valid_timestamp:
            raise ValueError(f"existing H2 Colo state field {key} is not a finite timestamp")
    return state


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
    per_tunnel_min_recent_events: int = 6,
    per_tunnel_low_ok_rate: float = 0.10,
    probe_degraded_tags: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Aggregate evidence by separate CF/H2 Colo domains.

    Model-layer quota evidence identifies low-yield lines; persistent native
    probe failures/high latency are an independent local degradation signal.
    Stable OK history contributes destination confidence but is never a hard
    admission requirement; one recent explicit OK is a valid low-confidence seed.
    """
    domains: dict[str, dict[str, Any]] = {}
    conflicted_units = set(conflicted_units or ())
    probe_degraded_tags = set(probe_degraded_tags or ())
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
            "low_quality_tunnels": 0, "probe_degraded_tunnels": 0,
            "recent_ok_events": 0, "recent_quota_events": 0, "day_ok_events": 0,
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
                and day_ok >= 10
                and day_ok >= max(1, day_quota * 2)
            ),
            "probe_degraded": tag in probe_degraded_tags,
            "recent_model_events": recent_ok + recent_quota,
            "recent_ok_rate": (
                recent_ok / (recent_ok + recent_quota)
                if recent_ok + recent_quota else None
            ),
            "low_quality": (
                (recent_ok == 0 and recent_quota >= per_tunnel_repeat_quota)
                or (
                    recent_ok + recent_quota >= per_tunnel_min_recent_events
                    and recent_ok / max(1, recent_ok + recent_quota) <= per_tunnel_low_ok_rate
                )
                or tag in probe_degraded_tags
            ),
        }
        group["recent_ok_tunnels"] += int(recent_ok > 0)
        group["probe_degraded_tunnels"] += int(tag in probe_degraded_tags)
        group["stable_ok_tunnels"] += int(line["stable_ok"])
        group["day_ok_tunnels"] += int(day_ok > 0)
        group["low_quality_tunnels"] += int(line["low_quality"])
        group["recent_ok_events"] += recent_ok
        group["recent_quota_events"] += recent_quota
        group["day_ok_events"] += day_ok
        group["day_quota_events"] += day_quota
        group["lines"][tag] = line

    for group in domains.values():
        per_channel_low_rate = any(
            line.get("recent_model_events", 0) >= per_tunnel_min_recent_events
            and line.get("recent_ok_rate") is not None
            and line["recent_ok_rate"] <= per_tunnel_low_ok_rate
            for line in group["lines"].values()
        )
        group["low_quality"] = bool(
            group["probe_degraded_tunnels"] > 0
            or per_channel_low_rate
            or (
                group["recent_ok_tunnels"] <= recent_low_ok_tunnel_limit
                and group["low_quality_tunnels"] >= low_min_quota_tunnels
                and group["recent_quota_events"] >= low_min_quota_events
            )
        )
        group["high_quality"] = bool(
            group["stable_ok_tunnels"] >= 1
            and group["recent_ok_tunnels"] >= 1
        )
        total_recent = group["recent_ok_events"] + group["recent_quota_events"]
        group["recent_model_events"] = total_recent
        group["recent_ok_rate"] = (
            group["recent_ok_events"] / total_recent if total_recent else None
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
    selected_counts: dict[str, int] | None = None,
) -> list[str]:
    """Rank target-Colo nodes by recent model yield and confidence.

    One real OK admits a low-confidence seed. Stable history improves ranking
    but never becomes a hard eligibility gate. Usage count breaks quality ties.
    """
    colo = str(target_colo or "").upper()
    group = domains.get(f"H2:{colo}") or {}
    scores: dict[str, dict[str, int]] = {}
    for tag, line in (group.get("lines") or {}).items():
        ok = int(line.get("recent_ok") or 0)
        quota = int(line.get("recent_quota") or 0)
        if ok <= 0:
            continue
        node = selected_nodes.get(tag)
        if not node or str(node_colos.get(node) or "").upper() != colo:
            continue
        score = scores.setdefault(node, {"ok": 0, "quota": 0, "stable": 0, "events": 0})
        score["ok"] += ok
        score["quota"] += quota
        score["stable"] += int(bool(line.get("stable_ok")))
        score["events"] += ok + quota
    usage = selected_counts or {}
    return sorted(
        scores,
        key=lambda node: (
            -(scores[node]["ok"] / (scores[node]["events"] + 1)),
            -scores[node]["stable"],
            -scores[node]["events"],
            int(usage.get(node, 0)),
            node,
        ),
    )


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
    global_ok_rate: float | None = None,
    global_min_events: int = 10,
    global_low_ok_rate: float = 0.20,
    baseline_assignments: dict[str, str] | None = None,
) -> dict | None:
    """Plan one conservative H2 move from a weaker to a stronger Colo.

    Local trigger: a quota-dominated source Colo.
    Global trigger: low aggregate model-layer OK rate, even when no single
    Colo meets the local poor-quality threshold. Destination ranking is
    relative; one recent explicit OK seeds a low-confidence candidate.
    A source always retains at least one tunnel.
    """
    if now - float(last_move_ts or 0.0) < cooldown_sec:
        return None
    h2 = {k: v for k, v in domains.items() if v.get("domain") == "H2"}
    active = [v for v in h2.values() if int(v.get("active_tunnels") or 0) > 0]
    if len(active) < 2:
        return None

    total_ok = sum(int(v.get("recent_ok_events") or 0) for v in active)
    total_quota = sum(int(v.get("recent_quota_events") or 0) for v in active)
    total_events = total_ok + total_quota
    if global_ok_rate is None:
        global_ok_rate = total_ok / total_events if total_events else None
    global_trigger = bool(
        global_ok_rate is not None
        and total_events >= global_min_events
        and global_ok_rate <= global_low_ok_rate
    )

    def rate(group: dict[str, Any]) -> float:
        value = group.get("recent_ok_rate")
        if value is not None:
            return float(value)
        ok = int(group.get("recent_ok_events") or 0)
        quota = int(group.get("recent_quota_events") or 0)
        return ok / (ok + quota) if ok + quota else -1.0

    # A recent real OK is enough to seed a destination. Stable history is
    # confidence metadata, not an admission requirement.
    targets = [v for v in active if int(v.get("recent_ok_events") or 0) > 0]
    if not targets:
        return None

    local_sources = [
        v for v in active
        if bool(v.get("low_quality")) and int(v.get("active_tunnels") or 0) > 1
    ]
    if local_sources:
        source = min(
            local_sources,
            key=lambda v: (rate(v), -int(v.get("low_quality_tunnels") or 0), v["domain_key"]),
        )
        trigger = "local_channel_degradation"
    elif global_trigger:
        # Independent global trigger: local low_quality need not have fired.
        sources = [
            v for v in active
            if int(v.get("active_tunnels") or 0) > 1
            and int(v.get("recent_quota_events") or 0) > 0
            and rate(v) >= 0
        ]
        if not sources:
            return None
        source = min(
            sources,
            key=lambda v: (rate(v), -int(v.get("recent_quota_events") or 0), v["domain_key"]),
        )
        trigger = "global_ok_rate_pressure"
    else:
        return None

    destinations = [v for v in targets if v["domain_key"] != source["domain_key"]]
    if not destinations:
        return None
    target = max(
        destinations,
        key=lambda v: (
            rate(v),
            int(v.get("stable_ok_tunnels") or 0),
            int(v.get("recent_ok_events") or 0),
            -int(v.get("active_tunnels") or 0),
            v["domain_key"],
        ),
    )
    # Pick the weakest individual line, not the source Colo average: a bad
    # line must remain actionable even when sibling lines keep the Colo average up.
    candidates = [
        line for line in (source.get("lines") or {}).values()
        if not line.get("quality_excluded")
        and (
            bool(line.get("probe_degraded"))
            or (
                int(line.get("recent_quota") or 0) > 0
                and (
                    int(line.get("recent_ok") or 0) == 0
                    or (
                        int(line.get("recent_ok") or 0) + int(line.get("recent_quota") or 0) >= 3
                        and int(line.get("recent_ok") or 0)
                            / max(1, int(line.get("recent_ok") or 0) + int(line.get("recent_quota") or 0))
                            <= rate(source)
                    )
                )
            )
        )
    ]
    if baseline_assignments is not None:
        source_home_tags = {
            str(tag) for tag, colo in baseline_assignments.items()
            if str(colo or "").upper() == str(source["colo"]).upper()
            and str(tag) in (source.get("lines") or {})
        }
        if len(source_home_tags) <= 1:
            candidates = [line for line in candidates if line["tag"] not in source_home_tags]
    if not candidates:
        return None
    line = min(
        candidates,
        key=lambda v: (
            int(v.get("recent_ok") or 0)
            / max(1, int(v.get("recent_ok") or 0) + int(v.get("recent_quota") or 0)),
            -int(v.get("recent_quota") or 0),
            v.get("tag", ""),
        ),
    )
    line_events = int(line.get("recent_ok") or 0) + int(line.get("recent_quota") or 0)
    line_ok_rate = (
        int(line.get("recent_ok") or 0) / line_events if line_events else None
    )
    # Probe degradation is an independent signal; otherwise require the target
    # to outperform the selected source line on model-layer OK yield.
    if not line.get("probe_degraded") and (
        line_ok_rate is None or rate(target) <= line_ok_rate
    ):
        return None
    source_events = int(source.get("recent_ok_events") or 0) + int(
        source.get("recent_quota_events") or 0
    )
    source_ok_rate = rate(source) if source_events else None
    return {
        "action": "move",
        "tag": line["tag"],
        "from": source["colo"],
        "to": target["colo"],
        "from_domain": source["domain_key"],
        "to_domain": target["domain_key"],
        "reason": trigger,
        "trigger": trigger,
        "global_ok_rate": global_ok_rate,
        "source_ok_rate": source_ok_rate,
        "source_channel_ok_rate": line_ok_rate,
        "target_ok_rate": rate(target),
        "source_ok_tunnels": source.get("recent_ok_tunnels", 0),
        "source_quota_tunnels": source.get("low_quality_tunnels", 0),
        "target_stable_ok_tunnels": target.get("stable_ok_tunnels", 0),
        "target_recent_ok_events": target.get("recent_ok_events", 0),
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


def merge_channel_probe_health(
    previous: dict[str, Any] | None,
    probe_data: dict[str, Any] | None,
    now: float,
    *,
    max_age_sec: int = 7200,
    high_latency_ms: float = 1500.0,
    required_bad_samples: int = 3,
    minimum_bad_span_sec: int = 600,
) -> tuple[dict[str, Any], set[str], bool]:
    """Accumulate fresh native-probe samples with hysteresis.

    A single timeout or slow sample is not enough to degrade a channel. Three
    consecutive bad probe snapshots spanning the minimum interval are required.
    If a probe snapshot includes warp-endpoint checks and all endpoints fail,
    report a device/network-wide fault so callers can pause policy decisions.
    """
    state = dict(previous) if isinstance(previous, dict) else {}
    required_bad_samples = max(2, int(required_bad_samples))
    if not isinstance(probe_data, dict):
        return state, set(), False
    try:
        probe_ts = float(probe_data.get("ts") or 0)
    except (TypeError, ValueError):
        return state, set(), False
    if probe_ts <= 0 or now - probe_ts > max_age_sec or probe_ts > now + 60:
        return state, set(), False

    endpoints = probe_data.get("warp_endpoints")
    if isinstance(endpoints, list) and endpoints:
        endpoint_ok = False
        for endpoint in endpoints:
            try:
                if isinstance(endpoint, dict) and float(endpoint.get("tcp_ms")) < high_latency_ms:
                    endpoint_ok = True
                    break
            except (TypeError, ValueError):
                continue
        if not endpoint_ok:
            return state, set(), True

    channel_rows = [
        row for row in (probe_data.get("channels") or [])
        if isinstance(row, dict) and row.get("channel")
    ]
    successful_channels = 0
    for row in channel_rows:
        result = row.get("result")
        try:
            if isinstance(result, dict) and float(result.get("tls_ms")) < high_latency_ms:
                successful_channels += 1
        except (TypeError, ValueError):
            continue
    # If the entire probe batch fails, the probe host/network is suspect. Do
    # not attribute a fleet-wide failure to individual Colo channels.
    if channel_rows and successful_channels == 0:
        return state, set(), True

    raw_observations = state.get("observations")
    observations = dict(raw_observations) if isinstance(raw_observations, dict) else {}
    changed = False
    for row in channel_rows:
        if not isinstance(row, dict):
            continue
        tag = str(row.get("channel") or "")
        if not tag:
            continue
        raw_old = observations.get(tag)
        old = [item for item in raw_old if isinstance(item, dict)] if isinstance(raw_old, list) else []
        try:
            last_ts = float(old[-1].get("ts") or 0) if old else 0.0
        except (TypeError, ValueError):
            last_ts = 0.0
        if probe_ts <= last_ts:
            continue
        result = row.get("result")
        bad = not isinstance(result, dict)
        if not bad:
            try:
                bad = float(result.get("tls_ms")) >= high_latency_ms
            except (TypeError, ValueError):
                bad = True
        old.append({"ts": probe_ts, "bad": bool(bad)})
        observations[tag] = old[-max(5, required_bad_samples):]
        changed = True

    if changed:
        state["observations"] = observations
        state["last_probe_ts"] = probe_ts

    degraded = set()
    for tag, rows in observations.items():
        recent = rows[-required_bad_samples:]
        if len(recent) != required_bad_samples:
            continue
        if all(bool(item.get("bad")) for item in recent):
            span = float(recent[-1].get("ts") or 0) - float(recent[0].get("ts") or 0)
            if span >= minimum_bad_span_sec:
                degraded.add(tag)
    return state, degraded, False


def rebalance_cooldown(
    base_cooldown_sec: int,
    global_ok_rate: float | None,
    low_ok_rate: float,
    *,
    minimum_factor: float = 0.25,
    minimum_cooldown_sec: int = 60,
) -> int:
    """Shorten cooldown proportionally as global model-layer OK rate collapses."""
    base = max(minimum_cooldown_sec, int(base_cooldown_sec))
    if global_ok_rate is None or global_ok_rate > low_ok_rate:
        return base
    threshold = max(float(low_ok_rate), 0.01)
    factor = max(float(minimum_factor), min(1.0, float(global_ok_rate) / threshold))
    return max(minimum_cooldown_sec, int(base * factor))


def device_resource_pressure(
    load1: float | None,
    cpu_count: int | None,
    mem_available_kb: int | None,
    disk_free_bytes: int | None,
    *,
    minimum_memory_kb: int = 256 * 1024,
    minimum_disk_bytes: int = 256 * 1024 * 1024,
) -> bool:
    """Fail closed on clear host-wide resource exhaustion, not ordinary load."""
    cpus = max(1, int(cpu_count or 1))
    if load1 is not None and float(load1) > max(8.0, cpus * 4.0):
        return True
    if mem_available_kb is not None and int(mem_available_kb) < minimum_memory_kb:
        return True
    if disk_free_bytes is not None and int(disk_free_bytes) < minimum_disk_bytes:
        return True
    return False
