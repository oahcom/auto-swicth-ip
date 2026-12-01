#!/usr/bin/env python3
"""Synchronize the H2 socks members in warp-outbound.json from the rendered ledger."""
from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
LEDGER = PROJECT / ".warp" / "h2" / "channels.json"
OUT = PROJECT / ".warp" / "warp-outbound.json"
sys.path.insert(0, str(PROJECT))
from asip.atomic_io import write_json  # noqa: E402
from config import CFG  # noqa: E402


def main() -> int:
    try:
        ledger = json.loads(LEDGER.read_text())
        current = json.loads(OUT.read_text())
    except (OSError, ValueError) as exc:
        print(f"✗ H2 成员同步失败，文件不可读: {exc}", file=sys.stderr)
        return 2
    if not isinstance(ledger, list) or not isinstance(current, list):
        print("✗ H2 成员同步失败，文件格式错误", file=sys.stderr)
        return 2
    host = str(CFG["warp"]["socks_host"])
    wanted = []
    for row in ledger:
        try:
            idx = int(row["index"])
            member = str(row.get("member_tag") or f"WARP-H2-{row['colo']}-{idx}")
            port = int(row.get("socks_port") or 1180 + idx)
        except (KeyError, TypeError, ValueError):
            print(f"✗ 非法 H2 ledger 行: {row!r}", file=sys.stderr)
            return 2
        wanted.append({"type": "socks", "tag": member, "server": host,
                       "server_port": port, "version": "5"})
    preserved = [row for row in current
                 if not str(row.get("tag") or "").startswith("WARP-H2-")]
    result = preserved + wanted
    if result == current:
        print("UNCHANGED")
        return 0
    write_json(str(OUT), result, mode=0o600, indent=2)
    print(f"CHANGED H2 成员 {sum(str(x.get('tag', '')).startswith('WARP-H2-') for x in current)}"
          f" -> {len(wanted)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
