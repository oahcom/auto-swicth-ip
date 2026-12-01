#!/usr/bin/env python3
"""Manage desired WARP channels per colo without editing config.py.

Examples:
  asip channel list
  asip channel add NRT --carrier cf
  asip channel rm SJC --carrier wg --count 2
  asip channel set BOM --carrier both --count 1

`cf` is the H2/MASQUE-over-TCP path. `wg` is WireGuard-over-UDP. Counts are
per stability category (regular/irregular); the two carriers are independent.
CF/H2 changes are applied immediately by rendering the H2 ledger, reconciling
systemd units, and publishing the exact socks members to the main selector.
`--no-apply` only edits the desired topology. WG quota edits are currently
recorded separately and are not auto-reconciled by this command yet.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))


def _load_env() -> None:
    """Mirror the daemon's .env visibility for a standalone CLI process."""
    try:
        lines = (PROJECT / ".env").read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env()

import config  # noqa: E402
import warp_blocks as wb  # noqa: E402
from asip.atomic_io import update_json  # noqa: E402


OVERRIDES = wb.channel_overrides_path()
LOCK = str(OVERRIDES) + ".lock"
DEFAULT = wb.channels_per_block(config.CFG)


def _run(argv: list[str], *, env: dict | None = None) -> str:
    result = subprocess.run(argv, cwd=PROJECT, env=env, text=True,
                            capture_output=True, timeout=3600)
    output = ((result.stdout or "") + (result.stderr or "")).strip()
    if output:
        print(output)
    if result.returncode:
        raise SystemExit(f"✗ 执行失败（rc={result.returncode}）: {' '.join(argv)}")
    return output


def _apply_h2() -> None:
    """Render, prune removed H2 units, install, then publish exact members."""
    print("== 应用 CF/H2 渠道拓扑 ==")
    _run(["/bin/bash", str(PROJECT / "deploy" / "h2-install.sh")],
         env={**os.environ, "H2_PRUNE": "1"})
    _run([sys.executable, str(PROJECT / "deploy" / "sync_h2_outbounds.py")])
    changed = _run([sys.executable, str(PROJECT / "deploy" / "patch-wg-outbounds.py")])
    if changed.startswith("CHANGED"):
        print("== 重载主 sing-box，使 opencode-out 立即采用新成员 ==")
        _run(["sudo", "-n", "systemctl", "restart", "sing-box.service"])
    active = subprocess.run(["systemctl", "is-active", "--quiet", "asip-h2-singbox.service"])
    if active.returncode:
        raise SystemExit("✗ H2 sing-box 单元未 active，渠道应用未通过验收")
    ledger = json.loads((PROJECT / ".warp" / "h2" / "channels.json").read_text())
    expected = {str(row["unit"]) for row in ledger}
    installed = subprocess.run(["systemctl", "list-unit-files", "--type=service",
                               "--no-legend", "--no-pager"],
                              capture_output=True, text=True, timeout=30)
    actual = {line.split()[0] for line in installed.stdout.splitlines()
              if line.split() and re.fullmatch(r"usque-h2-\d+\.service", line.split()[0])}
    stale = sorted(actual - expected)
    if stale:
        raise SystemExit(f"✗ 仍有 {len(stale)} 个 H2 单元未从 systemd 移除: {stale[:8]}")
    print(f"✓ CF/H2 实际对账完成：ledger={len(expected)}，无多余 usque 单元")


def _colo(value: str) -> str:
    value = value.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{2,16}", value):
        raise argparse.ArgumentTypeError("colo 只能包含字母、数字、下划线或连字符")
    return value


def _carriers(value: str) -> tuple[str, ...]:
    value = value.lower()
    if value in ("cf", "h2", "masque"):
        return ("h2",)
    if value in ("wg", "wireguard"):
        return ("wg",)
    if value == "both":
        return ("wg", "h2")
    raise argparse.ArgumentTypeError("carrier 必须是 wg、cf 或 both")


def _base_table() -> dict[str, dict]:
    rows = list((config.CFG.get("warp") or {}).get("blocks", {}).get("table") or [])
    rows += wb.discovered_blocks(config.CFG, wb.load_map())
    return {str(row["colo"]): dict(row) for row in rows
            if isinstance(row, dict) and row.get("colo")}


def _current(colo: str, carrier: str, overrides: dict) -> int:
    row = _base_table().get(colo) or {"colo": colo}
    # Explicit overrides take precedence over config.py and discovered-block defaults.
    ov = (overrides.get("colos") or {}).get(colo) or {}
    merged = dict(row)
    merged.update(ov)
    return wb.block_carrier_channels(merged, DEFAULT, carrier)


def _read_overrides() -> dict:
    if not OVERRIDES.exists():
        return {"version": 1, "colos": {}}
    try:
        data = json.loads(OVERRIDES.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"✗ 覆盖文件无法解析，拒绝覆盖: {OVERRIDES}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("colos", {}), dict):
        raise SystemExit(f"✗ 覆盖文件格式错误，拒绝覆盖: {OVERRIDES}")
    return data


def _save_change(action: str, colo: str, carriers: tuple[str, ...],
                 count: int, dry_run: bool, apply: bool) -> int:
    if count < 0 or (action != "set" and count < 1):
        raise SystemExit("--count 必须是正整数（set 可设为 0）")
    print(f"colo={colo}（默认每类 {DEFAULT} 条）")
    changes: list[tuple[str, int, int]] = []

    def merge(old):
        if old is None:
            old = {"version": 1, "colos": {}}
        if not isinstance(old, dict) or not isinstance(old.get("colos", {}), dict):
            raise ValueError(f"覆盖文件格式错误: {OVERRIDES}")
        updated = json.loads(json.dumps(old))
        rows = updated.setdefault("colos", {})
        row = dict(rows.get(colo) or {})
        for carrier in carriers:
            key = "h2_channels" if carrier == "h2" else "wg_channels"
            current = _current(colo, carrier, old)
            target = (current + count if action == "add" else
                      max(0, current - count) if action == "rm" else count)
            row[key] = target
            changes.append((carrier, current, target))
        rows[colo] = row
        updated["version"] = 1
        return updated

    if dry_run:
        merge(_read_overrides())
        for carrier, current, target in changes:
            label = "CF/H2" if carrier == "h2" else "WG/UDP"
            print(f"  {label}: {current} -> {target}")
        print("[dry-run] 未写入", OVERRIDES)
        return 0
    try:
        update_json(str(OVERRIDES), merge,
                    default={"version": 1, "colos": {}},
                    mode=0o600, lock_path=LOCK)
    except ValueError as exc:
        raise SystemExit(f"✗ {exc}") from exc
    for carrier, current, target in changes:
        label = "CF/H2" if carrier == "h2" else "WG/UDP"
        print(f"  {label}: {current} -> {target}")
    print(f"✓ 已更新 {OVERRIDES}")
    node_map = wb.load_map()
    found = [tag for tag, meta in node_map.items()
             if isinstance(meta, dict) and meta.get("colo") == colo]
    h2_nodes = [tag for tag in found if (node_map[tag] or {}).get("carrier") == "h2"]
    wg_nodes = [tag for tag in found if (node_map[tag] or {}).get("carrier") != "h2"]
    print(f"  实测节点: {len(found)}（WG={len(wg_nodes)}, CF/H2={len(h2_nodes)}）")
    if not found:
        print("  ⚠ 当前 block-map 没有该 colo 的节点；配置已登记，节点实测入图后才会展开渠道")
    if not wb.enabled(config.CFG):
        print("  ⚠ ASIP_WARP_BLOCKS 当前未启用；该配置不会进入分配模型，需在 .env 设置 ASIP_WARP_BLOCKS=1 并重启服务")
    if apply and "h2" in carriers:
        _apply_h2()
    if apply and "wg" in carriers:
        print("⚠ WG 配额已保存；WG 的按 colo 实际线路同步尚未接入本命令")
    return 0


def _list() -> int:
    node_map = wb.load_map()
    rows = wb._table(config.CFG) + wb.discovered_blocks(config.CFG, node_map)
    table = {str(row["colo"]): row for row in rows
             if isinstance(row, dict) and row.get("colo")}
    print(f"渠道模型: {'enabled' if wb.enabled(config.CFG) else 'disabled'}; "
          f"默认每类 {DEFAULT}; 覆盖文件: {OVERRIDES}")
    print(f"{'COLO':8} {'WG/ch':>6} {'CF/ch':>6} {'WG nodes':>9} {'CF nodes':>9}")
    for colo in sorted(table):
        row = table[colo]
        wg_n = sum(1 for m in node_map.values() if isinstance(m, dict)
                   and m.get("colo") == colo and m.get("carrier") != "h2")
        h2_n = sum(1 for m in node_map.values() if isinstance(m, dict)
                   and m.get("colo") == colo and m.get("carrier") == "h2")
        print(f"{colo:8} {wb.block_carrier_channels(row, DEFAULT, 'wg'):5d} "
              f"{wb.block_carrier_channels(row, DEFAULT, 'h2'):6d} {wg_n:9d} {h2_n:9d}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="按 colo 增删 WARP 渠道（支持 CF/H2）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", aliases=["ls"], help="列出各 colo 的 WG/CF 渠道数与节点数")
    for name, help_text in (("add", "增加渠道"), ("rm", "减少渠道"),
                            ("set", "设置渠道数")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("colo", type=_colo)
        p.add_argument("--carrier", type=_carriers, default=("h2",),
                       help="cf（默认）、wg 或 both")
        p.add_argument("--count", type=int, default=1,
                       help="增/减数量；set 时为目标数量（默认 1）")
        p.add_argument("--dry-run", action="store_true", help="只预览，不写文件")
        p.add_argument("--no-apply", action="store_true",
                       help="只更新期望配额，不立即同步运行线路")
    args = ap.parse_args()
    if args.cmd in ("list", "ls"):
        return _list()
    return _save_change(args.cmd, args.colo, args.carrier,
                        args.count, args.dry_run, not args.no_apply)


if __name__ == "__main__":
    raise SystemExit(main())
