#!/usr/bin/env python3
"""Reconcile managed WARP-WG/H2 outbounds and the main opencode-out selector.

The subscription parser may omit local tunnel members while subscriptions are
unavailable. This script makes the main config match .warp/warp-outbound.json:
add new managed members and remove members that were explicitly retired.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
CFG = PROJECT / "singbox-config.json"
WARP = PROJECT / ".warp" / "warp-outbound.json"
PREFIX = ("WARP-WG-", "WARP-H2-")


def _managed(tag: str | None) -> bool:
    return isinstance(tag, str) and tag.startswith(PREFIX)


def _write_atomic(path: Path, data: dict) -> None:
    mode = path.stat().st_mode & 0o777
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        dfd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def _selector_order(current: list[str], wanted: list[str]) -> list[str]:
    wanted_set = set(wanted)
    result: list[str] = []
    inserted = False
    for tag in current:
        if _managed(tag):
            if not inserted:
                result.extend(wanted)
                inserted = True
            continue
        if tag == "proxy" and not inserted:
            result.extend(wanted)
            inserted = True
        result.append(tag)
    if not inserted:
        result.extend(wanted)
    # Preserve the existing non-managed order; remove duplicates without
    # changing first occurrence. WARP tags come from a unique member ledger.
    return list(dict.fromkeys(result))


def main() -> int:
    check_only = "--check" in sys.argv[1:]
    if not CFG.exists():
        print(f"✗ 主配置不存在: {CFG}", file=sys.stderr)
        return 2
    if not WARP.exists():
        print(f"✗ 出口清单不存在: {WARP}（先生成 .warp/warp-outbound.json）", file=sys.stderr)
        return 2
    try:
        cfg = json.loads(CFG.read_text(encoding="utf-8"))
        warp_rows = json.loads(WARP.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"✗ 配置 JSON 不可读: {exc}", file=sys.stderr)
        return 2
    if not isinstance(warp_rows, list):
        print("✗ .warp/warp-outbound.json 必须是数组", file=sys.stderr)
        return 2
    want = [w for w in warp_rows if isinstance(w, dict) and _managed(w.get("tag"))]
    want_by_tag = {w["tag"]: w for w in want}
    want_tags = list(want_by_tag)

    outbounds = cfg.setdefault("outbounds", [])
    if not isinstance(outbounds, list):
        print("✗ 主配置 outbounds 不是数组", file=sys.stderr)
        return 2
    current_by_tag = {o.get("tag"): o for o in outbounds if isinstance(o, dict) and o.get("tag")}
    added = [tag for tag in want_tags if tag not in current_by_tag]
    updated = [tag for tag in want_tags
               if tag in current_by_tag and current_by_tag[tag] != want_by_tag[tag]]
    removed = [tag for tag in current_by_tag if _managed(tag) and tag not in want_by_tag]

    sel = next((o for o in outbounds
                if isinstance(o, dict) and o.get("tag") == "opencode-out"), None)
    if sel is None and (want_tags or any(_managed(x) for x in [])):
        print("✗ 主配置里没有 opencode-out selector，拒绝同步", file=sys.stderr)
        return 2
    cur = list((sel or {}).get("outbounds") or [])
    new_cur = _selector_order(cur, want_tags) if sel is not None else cur
    selector_changed = new_cur != cur
    changed = bool(added or updated or removed or selector_changed)
    if not changed:
        print("UNCHANGED")
        return 0
    if check_only:
        print(f"CHANGED 新增 {len(added)} / 更新 {len(updated)} / 删除 {len(removed)} / selector {'更新' if selector_changed else '不变'}")
        return 1

    # Replace only managed members; preserve all unrelated outbounds verbatim.
    keep = [o for o in outbounds if not (isinstance(o, dict) and _managed(o.get("tag")))]
    desired = [want_by_tag[tag] for tag in want_tags]
    # Keep managed WARP definitions immediately before the selector so that
    # unrelated outbound order is stable and the selector always sees them.
    selector_index = next((i for i, o in enumerate(keep)
                           if isinstance(o, dict) and o.get("tag") == "opencode-out"), len(keep))
    keep[selector_index:selector_index] = desired
    cfg["outbounds"] = keep
    sel = next((o for o in keep if isinstance(o, dict) and o.get("tag") == "opencode-out"), None)
    if sel is not None:
        sel["outbounds"] = new_cur
    _write_atomic(CFG, cfg)
    print(f"CHANGED 新增 {len(added)} / 更新 {len(updated)} / 删除 {len(removed)} / selector {len(cur)}→{len(new_cur)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
