#!/usr/bin/env python3
"""Local production channel manager for `asip channel`.

CF means the CF-over-H2 transport; WG is the native WireGuard transport.
Targets are stored in .warp/channel-overrides.json, separate from probe facts.
"""
from __future__ import annotations

import argparse
import fcntl
import getpass
import grp
import json
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

import config
import warp_blocks as wb

OVERRIDE_PATH = wb.channel_overrides_path()
FIELDS = {"cf": "h2_channels", "wg": "wg_channels"}
CARRIERS = ("cf", "wg", "both")
COLO_RE = __import__("re").compile(r"^[A-Z0-9]{2,8}$")


def _colo(value: str) -> str:
    value = str(value or "").strip().upper()
    if not COLO_RE.fullmatch(value):
        raise ValueError(f"非法 colo: {value!r}（仅允许 2~8 位字母/数字代码）")
    return value


def _load_raw(path: Path = OVERRIDE_PATH) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "colos": {}}
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"渠道覆盖文件不可读或 JSON 损坏: {path}: {exc}") from exc
    enabled_carriers = data.get("enabled_carriers") if isinstance(data, dict) else None
    if (not isinstance(data, dict) or data.get("version") != 1
            or not isinstance(data.get("colos"), dict)
            or ("enabled_carriers" in data and
                (not isinstance(enabled_carriers, list)
                 or any(x not in {"h2", "wg"} for x in enabled_carriers)
                 or len(set(enabled_carriers)) != len(enabled_carriers)))):
        raise RuntimeError(f"渠道覆盖文件结构不受支持: {path}")
    if "enabled" in data and not isinstance(data["enabled"], bool):
        raise RuntimeError(f"渠道覆盖文件 enabled 无效: {data['enabled']!r}")
    for colo, row in data["colos"].items():
        if not isinstance(colo, str) or not COLO_RE.fullmatch(colo):
            raise RuntimeError(f"渠道覆盖文件 colo 无效: {colo!r}")
        if not isinstance(row, dict) or any(k not in {"wg_channels", "h2_channels"} for k in row):
            raise RuntimeError(f"渠道覆盖文件条目无效: {colo!r}")
        for n in row.values():
            if isinstance(n, bool) or not isinstance(n, int) or not 0 <= n <= 512:
                raise RuntimeError(f"渠道覆盖文件 count 无效: {colo!r}={n!r}")
    return data


def _write_raw(data: dict, path: Path = OVERRIDE_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".channel-overrides.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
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


def _write_if_unchanged(expected: dict, updated: dict) -> None:
    """Serialize read-modify-write updates and reject stale snapshots.

    Callers may do expensive preview work before reaching this point. If a
    concurrent command changed the override file meanwhile, fail closed rather
    than silently overwriting that command's channel targets.
    """
    lock_path = OVERRIDE_PATH.with_suffix(OVERRIDE_PATH.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        os.chmod(lock_path, 0o600)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            current = _load_raw(OVERRIDE_PATH)
            if current != expected:
                raise RuntimeError("渠道目标已被并发修改；本次未覆盖，请重新读取后重试")
            _write_raw(updated, OVERRIDE_PATH)
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _h2_rows() -> list[dict]:
    path = PROJECT / ".warp" / "h2" / "channels.json"
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def _wg_state() -> dict:
    import warp_wg
    return warp_wg._read_state()


def _live_counts() -> dict[str, Counter]:
    node_map = wb.load_map()
    h2 = Counter()
    for row in _h2_rows():
        if isinstance(row, dict) and row.get("colo"):
            h2[str(row["colo"]).upper()] += 1

    # STUN(3478) 成败不能代表 WARP(2408) UDP 转发能力；此处只显示本机
    # block-map 中可供 WG 分配的代理节点池规模（包括 carrier=h2）。是否真正可用由 WARP
    # 握手与出口模型探测验收，不能拿 STUN 缓存冒充生产可用性。
    wg_available = Counter()
    for meta in node_map.values():
        if not isinstance(meta, dict):
            continue
        colo = str(meta.get("colo") or "").upper()
        if colo:
            wg_available[colo] += 1
    wg_target = Counter()
    for ch in wb.channels(config.CFG, node_map, force=True):
        if ch.get("type") == "v6" and ch.get("colo"):
            wg_target[str(ch["colo"]).upper()] += 1

    wg_state = Counter()
    for line in (_wg_state().get("lines") or {}).values():
        if not isinstance(line, dict):
            continue
        node = str(line.get("node") or line.get("home") or "")
        colo = str((node_map.get(node) or {}).get("colo") or line.get("colo") or "").upper()
        if colo:
            wg_state[colo] += 1
    # WG 候选渠道目标与已安装线路数是两个独立指标。
    # 未启用 allocator 时也必须从静态块配置展开候选基线，不能用已安装线路数
    # 冒充候选目标；否则首次 rm/add 会把候选池配额错误压成当前线路数。
    return {"cf": h2, "wg": wg_target, "wg_available": wg_available, "wg_state": wg_state}


def _all_colos(data: dict, live: dict[str, Counter]) -> list[str]:
    values = set()
    for row in wb.channel_table(config.CFG, wb.load_map()):
        if row.get("colo"):
            values.add(str(row["colo"]).upper())
    values.update(data.get("colos", {}).keys())
    values.update(live["cf"].keys())
    values.update(live["wg"].keys())
    values.update(live["wg_state"].keys())
    return sorted(values)


def _target(data: dict, live: dict[str, Counter], colo: str, carrier: str) -> int:
    field = FIELDS[carrier]
    row = (data.get("colos") or {}).get(colo) or {}
    if field in row:
        return int(row[field])
    return int(live[carrier].get(colo, 0))


def _show_list() -> int:
    data = _load_raw()
    live = _live_counts()
    colos = _all_colos(data, live)
    print("承载说明: CF = CF-over-H2；WG = native WireGuard；同名 colo 分开计数。")
    print(f"块分配器: H2={'enabled' if wb.enabled(config.CFG, 'h2') else 'disabled'}; "
          f"WG={'enabled' if wb.enabled(config.CFG, 'wg') else 'disabled'}")
    print(f"{'COLO':8} {'CF目标':>7} {'CF现有':>7} {'WG候选':>7} {'WG目标':>7} {'WG现有':>7} {'标记':>10}")
    for colo in colos:
        cf_t = _target(data, live, colo, "cf")
        wg_t = _target(data, live, colo, "wg")
        cf_l = live["cf"].get(colo, 0)
        wg_available = live["wg_available"].get(colo, 0)
        wg_l = live["wg_state"].get(colo, 0)
        marks = []
        if cf_t != cf_l:
            marks.append("CF待应用")
        if wb.enabled(config.CFG, "wg") and wg_t != wg_l:
            marks.append("WG待应用")
        if wg_t > wg_available:
            marks.append("WG候选不足")
        print(f"{colo:8} {cf_t:7d} {cf_l:7d} {wg_available:7d} {wg_t:7d} {wg_l:7d} {','.join(marks) or '一致':>10}")
    print(f"覆盖文件: {OVERRIDE_PATH}")
    return 0


def _effective_map(data: dict, live: dict[str, Counter], carrier: str) -> dict[str, int]:
    colos = _all_colos(data, live)
    return {c: _target(data, live, c, carrier) for c in colos}


def _validate_staged(data: dict, carriers: list[str], targets: dict[str, dict[str, int]],
                     changed_colos: set[str], previous_targets: dict[str, int]) -> None:
    node_map = wb.load_map()
    for carrier in carriers:
        for colo in sorted(changed_colos):
            target = targets[carrier].get(colo, 0)
            previous = previous_targets.get(carrier, 0)
            if target <= previous:
                continue  # 缩减/清理不需要候选池容量证明
            if carrier == "cf":
                import deploy.render_h2_lines as render
                rows = [ch for ch in render.h2_channels() if str(ch.get("colo", "")).upper() == colo]
                known = set()
                try:
                    main_cfg = json.loads((PROJECT / "singbox-config.json").read_text(encoding="utf-8"))
                    known.update(o.get("tag") for o in main_cfg.get("outbounds", []) if isinstance(o, dict))
                except (OSError, ValueError):
                    pass
                try:
                    known.update(o.get("tag") for o in json.loads((PROJECT / "dormant-outbounds.json").read_text(encoding="utf-8")) if isinstance(o, dict))
                except (OSError, ValueError, TypeError):
                    pass
                available = sum(1 for ch in rows if any(n in known for n in (ch.get("nodes") or [ch.get("node")]) if n))
            else:
                # STUN(3478) 不是 WARP(2408) 的可靠能力判据；按实测 colo
                # 节点池核对配额，最终可部署数量由真实 WG planner 再验收。
                available = sum(1 for ch in wb.channels(config.CFG, node_map, force=True)
                                if ch.get("type") == "v6"
                                and str(ch.get("colo", "")).upper() == colo)
            if available < target:
                raise ValueError(f"{colo} {carrier.upper()} 目标 {target}，本机可用候选仅 {available}；先更新该 colo 的实测节点/订阅")
    if "wg" in carriers:
        wg_cfg = config.CFG["warp"]["wg"]
        if not wg_cfg.get("families"):
            raise ValueError("WARP_WG_FAMILIES 未配置，无法管理 WG 渠道")
        # 让真实 planner 验证去重后的线路数，不允许静默少铺。
        import warp_wg
        expected = int(wg_cfg.get("count") or 0)
        try:
            planned = warp_wg.apply(dry_run=True, publish=False)
        except SystemExit as exc:
            raise ValueError(str(exc)) from exc
        actual = len(planned.get("lines") or {})
        if actual != expected:
            raise ValueError(f"WG 候选池只能规划 {actual} 条，当前配置要求 {expected} 条；拒绝静默缩线")


def _with_staged_file(data: dict, fn):
    old_env = os.environ.get("ASIP_CHANNEL_OVERRIDES_FILE")
    old_path_func = wb.channel_overrides_path
    fd, tmp_name = tempfile.mkstemp(prefix="asip-channel-overrides-preview-", suffix=".json",
                                    dir="/tmp")
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        _write_raw(data, tmp)
        os.environ["ASIP_CHANNEL_OVERRIDES_FILE"] = str(tmp)
        wb.channel_overrides_path = lambda: tmp
        return fn()
    finally:
        wb.channel_overrides_path = old_path_func
        if old_env is None:
            os.environ.pop("ASIP_CHANNEL_OVERRIDES_FILE", None)
        else:
            os.environ["ASIP_CHANNEL_OVERRIDES_FILE"] = old_env
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _sudo_prefix() -> list[str]:
    return [] if os.geteuid() == 0 else ["sudo", "-n"]


def _run(args: list[str], *, env: dict | None = None, timeout: int = 1800,
         check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(args, cwd=PROJECT, env=env, text=True,
                           capture_output=True, timeout=timeout)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"命令失败 ({proc.returncode}): {' '.join(args)}\n{detail[-2400:]}")
    return proc


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return _run([*_sudo_prefix(), "systemctl", *args], timeout=60, check=check)


def _sync_main_selector() -> None:
    _run([sys.executable, "deploy/members.py", "--write-warp-outbound"], timeout=60)
    proc = _run([sys.executable, "deploy/patch-wg-outbounds.py"], timeout=60)
    if "CHANGED" not in proc.stdout:
        return
    state = _run(["systemctl", "is-active", "asip-main-singbox.service"], check=False, timeout=10)
    if state.stdout.strip() == "active":
        _systemctl("restart", "asip-main-singbox.service")
        print("✓ 主 sing-box selector 已同步并重启")
    else:
        print("⚠ 主 sing-box 当前非 active；selector 已写入配置，服务恢复时会加载")


def _apply_cf() -> None:
    import deploy.render_h2_lines as render
    old_rows = _h2_rows()
    old_tags = {str(r.get("member_tag") or r.get("channel") or "") for r in old_rows}

    # Preflight exact new tags before members.py writes the shared sing-box
    # outbound file. Only the config allowlist is an approval source; a manual
    # count change stages a target but does not approve newly discovered nodes.
    _, pending_additions = render._member_order(render.h2_channels())
    approved = config.CFG.get("warp", {}).get("h2_auto_add_approved_channels", [])
    permitted, pending = render._h2_addition_approval(pending_additions, approved)
    if not permitted:
        raise ValueError(
            "H2 新增渠道尚未逐条审批；未写入主配置、台账或设备。待审批 tag: "
            + ", ".join(pending)
        )

    # Refresh the member list only after the approval gate has passed.
    _run([sys.executable, "deploy/members.py", "--write-warp-outbound"], timeout=60)
    order, added = render._member_order(render.h2_channels())
    permitted, pending = render._h2_addition_approval(added, approved)
    if not permitted:
        raise ValueError(
            "刷新成员后出现未审批 H2 tag；拒绝继续渲染: " + ", ".join(pending)
        )
    new_tags = {tag for tag, _ in order}
    removed_rows = [r for r in old_rows
                    if str(r.get("member_tag") or r.get("channel") or "") not in new_tags]
    env = os.environ.copy()
    env["ASIP_H2_ALLOW_SHRINK"] = "1"
    _run([sys.executable, "deploy/render_h2_lines.py"], env=env, timeout=1800)
    new_rows = _h2_rows()
    if len(new_rows) != len(new_tags):
        raise RuntimeError(f"H2 渲染结果 {len(new_rows)} 条，与目标成员 {len(new_tags)} 条不一致；保留当前配置待人工核对")
    for row in removed_rows:
        unit = str(row.get("unit") or "")
        if unit.endswith(".service"):
            _systemctl("disable", "--now", unit, check=False)
    env = os.environ.copy()
    env["H2_PRUNE"] = "1"
    env["ASIP_RUN_USER"] = getpass.getuser()
    try:
        env["ASIP_RUN_GROUP"] = grp.getgrgid(pwd.getpwnam(getpass.getuser()).pw_gid).gr_name
    except Exception:
        pass
    _run(["bash", "deploy/h2-install.sh", "--no-render"], env=env, timeout=1800)
    # A manual target change establishes the next daily reset baseline from the
    # new assignment, rather than letting tomorrow restore an obsolete layout.
    state_path = PROJECT / ".warp" / "h2" / "colo-rebalance-state.json"
    if state_path.exists():
        state_path.unlink()
    print(f"✓ CF/H2 已应用：{len(old_rows)} -> {len(new_rows)} 条")

<<<<<<< Updated upstream
    
=======

>>>>>>> Stashed changes
def _apply_wg(old_state: dict) -> None:
    old_lines = old_state.get("lines") or {}
    old_active = set()
    old_hashes = {}
    for tag, row in old_lines.items():
        try:
            i = int(tag.rsplit("-", 1)[1])
        except Exception:
            continue
        unit = f"warp-wg-{i}.service"
        active = _systemctl("is-active", unit, check=False).stdout.strip() == "active"
        if active:
            old_active.add(i)
        cfg = PROJECT / ".warp" / "wglines" / f"line{i}" / "singbox.json"
        if cfg.exists():
            old_hashes[i] = __import__("hashlib").sha256(cfg.read_bytes()).hexdigest()

    env = os.environ.copy()
    env["ASIP_RUN_USER"] = getpass.getuser()
    try:
        env["ASIP_RUN_GROUP"] = grp.getgrgid(pwd.getpwnam(getpass.getuser()).pw_gid).gr_name
    except Exception:
        pass
    cmd = [*_sudo_prefix(), "env",
           f"ASIP_RUN_USER={env['ASIP_RUN_USER']}",
           f"ASIP_RUN_GROUP={env.get('ASIP_RUN_GROUP', '')}",
           "bash", str(PROJECT / "deploy" / "wg-lines-install.sh"), "--config-only"]
    _run(cmd, env=env, timeout=1800)
    new_state = _wg_state()
    new_lines = new_state.get("lines") or {}
    new_idxs = {int(tag.rsplit("-", 1)[1]) for tag in new_lines}
    old_idxs = {int(tag.rsplit("-", 1)[1]) for tag in old_lines}
    removed = old_idxs - new_idxs
    added = new_idxs - old_idxs
    changed = set()
    for tag in new_lines:
        i = int(tag.rsplit("-", 1)[1])
        cfg = PROJECT / ".warp" / "wglines" / f"line{i}" / "singbox.json"
        digest = __import__("hashlib").sha256(cfg.read_bytes()).hexdigest() if cfg.exists() else ""
        if digest and old_hashes.get(i) != digest:
            changed.add(i)
    for i in sorted(removed):
        _systemctl("disable", "--now", f"warp-wg-{i}.service", check=False)
        unit = Path("/etc/systemd/system") / f"warp-wg-{i}.service"
        _run([*_sudo_prefix(), "rm", "-f", str(unit)], check=False)
    _systemctl("daemon-reload", check=False)
    for i in sorted(changed & old_active):
        _systemctl("restart", f"warp-wg-{i}.service")
    # Explicit add/set-increase authorizes starting only the newly added lines;
    # previously disabled unrelated lines remain disabled.
    for i in sorted(added):
        _systemctl("enable", "--now", f"warp-wg-{i}.service")
    print(f"✓ WG 配置已应用：{len(old_lines)} -> {len(new_lines)} 条；新增 {len(added)}，删除 {len(removed)}")


def _preview(data: dict, carriers: list[str], changed_colos: set[str],
             previous_targets: dict[str, int]) -> None:
    def run_preview():
        live = _live_counts()
        targets = {c: _effective_map(data, live, c) for c in ("cf", "wg")}
        _validate_staged(data, carriers, targets, changed_colos, previous_targets)
        if "cf" in carriers:
            import deploy.render_h2_lines as render
            order, added = render._member_order(render.h2_channels())
            old = {str(r.get("member_tag") or r.get("channel") or "") for r in _h2_rows()}
            removed = old - {t for t, _ in order}
            print(f"CF/H2 计划：{len(old)} -> {len(order)}；新增 {sorted(added)}；删除 {sorted(removed)}")
            # Static preview verifies device capacity and line preservation without network probes.
            render._alive_many = lambda nodes: {}
            rc = render.render(print_only=True)
            if rc != 0:
                raise RuntimeError("CF/H2 只读预览未通过")
        if "wg" in carriers:
            import warp_wg
            state = warp_wg.apply(dry_run=True, publish=False)
            print(f"WG 计划：{len(state.get('lines') or {})} 条线路")
    _with_staged_file(data, run_preview)


def _mutate(action: str, colo_arg: str, carrier_arg: str,
            count: int | None = None, dry_run: bool = False) -> int:
    colo = _colo(colo_arg)
    carrier_arg = carrier_arg.lower()
    if carrier_arg not in CARRIERS:
        raise ValueError("carrier 仅支持 cf / wg / both")
    if action == "set" and count is None:
        raise ValueError("set 必须提供 --count")
    delta = count if count is not None else 1
    if isinstance(delta, bool) or delta < 0 or delta > 512:
        raise ValueError("count 必须在 0..512 之间")
    if action in {"add", "rm"} and delta < 1:
        raise ValueError("add/rm 的 --count 必须至少为 1")
    carriers = ["cf", "wg"] if carrier_arg == "both" else [carrier_arg]
    raw = _load_raw(OVERRIDE_PATH)
    live = _live_counts()
    updated = json.loads(json.dumps(raw))
    # First manual operation establishes an explicit per-colo baseline from the
    # current production ledger/state. Only the requested colo then changes.
    for c in carriers:
        field = FIELDS[c]
        for existing_colo in _all_colos(raw, live):
            updated.setdefault("colos", {}).setdefault(existing_colo, {}).setdefault(
                field, int(live[c].get(existing_colo, 0)))
    row = updated.setdefault("colos", {}).setdefault(colo, {})
    changes = {}
    for c in carriers:
        field = FIELDS[c]
        current = _target(raw, live, colo, c)
        if action == "add":
            new_value = current + max(1, delta)
        elif action == "rm":
            amount = max(1, delta)
            if amount > current:
                raise ValueError(f"{colo} {c.upper()} 当前目标 {current}，不能减少 {amount}")
            new_value = current - amount
        else:
            new_value = delta
        if new_value > 512:
            raise ValueError("变更后 count 超过 512 安全上限")
        row[field] = new_value
        changes[c] = (current, new_value)
    # Enable only the carrier(s) explicitly managed by this command.
    existing_enabled = raw.get("enabled_carriers")
    if existing_enabled is None:
        enabled_set = {"h2", "wg"} if raw.get("enabled") is True else set()
    else:
        enabled_set = set(existing_enabled)
    enabled_set.update("h2" if c == "cf" else "wg" for c in carriers)
    updated.pop("enabled", None)
    updated["enabled_carriers"] = sorted(enabled_set)
    if "cf" in carriers:
        cf_total = sum(_effective_map(updated, live, "cf").values())
        if cf_total < 1:
            raise ValueError("至少保留一条 CF/H2 渠道；不能把全部 H2 渠道清零")
    if carrier_arg in {"wg", "both"}:
        wg_targets = _effective_map(updated, live, "wg")
    if dry_run:
        _preview(updated, carriers, {colo},
                 {c: _target(raw, live, colo, c) for c in carriers})
        for c, (before, after) in changes.items():
            print(f"[dry-run] {colo} {c.upper()}: {before} -> {after}")
        return 0

    if os.geteuid() != 0:
        _run(["sudo", "-n", "true"], timeout=15)
    _write_if_unchanged(raw, updated)
    for c, (before, after) in changes.items():
        print(f"✓ {colo} {c.upper()} 渠道目标: {before} -> {after}")
    try:
        if "cf" in carriers:
            _apply_cf()
        if "wg" in carriers:
            _apply_wg(_wg_state())
        if "cf" in carriers or "wg" in carriers:
            _sync_main_selector()
    except Exception as exc:
        print(f"✗ 目标配置已保存，但应用未完全收敛: {exc}", file=sys.stderr)
        print("请先运行 asip channel list 查看目标与现有状态，再检查对应服务日志。", file=sys.stderr)
        return 3
    return 0


def mutate(action: str, colo: str, carrier: str, count: int = 1) -> int:
    """兼容 Python 调用接口：只原子更新目标，不执行系统部署。"""
    key = _colo(colo)
    carrier = str(carrier).lower()
    carrier = "cf" if carrier in {"cf", "h2"} else carrier
    if carrier not in {"cf", "wg"}:
        raise ValueError("carrier 仅支持 cf/h2/wg")
    if action not in {"add", "rm", "set"}:
        raise ValueError("action 仅支持 add/rm/set")
    if isinstance(count, bool) or not isinstance(count, int) or count < 0 or count > 512:
        raise ValueError("count 必须在 0..512 之间")
    data = _load_raw(OVERRIDE_PATH)
    expected = json.loads(json.dumps(data))
    field = FIELDS[carrier]
    existing = (data.get("colos") or {}).get(key) or {}
    if field in existing:
        current = int(existing[field])
    else:
        row = next((r for r in wb.channel_table(config.CFG, wb.load_map())
                    if str(r.get("colo", "")).upper() == key), {})
        current = wb.block_channels(row, wb.channels_per_block(config.CFG),
                                    "h2" if carrier == "cf" else "wg")
    if action == "add":
        if count < 1: raise ValueError("add count 必须至少为 1")
        value = current + count
    elif action == "rm":
        if count < 1: raise ValueError("rm count 必须至少为 1")
        if count > current: raise ValueError(f"{key} {carrier.upper()} 当前目标 {current}，不能减少 {count}")
        value = current - count
    else:
        value = count
    if value > 512: raise ValueError("变更后 count 超过 512 安全上限")
    data.setdefault("colos", {}).setdefault(key, {})[field] = value
    _write_if_unchanged(expected, data)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="asip channel", description="本机 CF/H2 与 WG Colo 渠道管理")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="列出 CF/H2、WG 的目标与现有渠道")
    for name, help_text in (("add", "增加渠道"), ("rm", "减少渠道")):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("colo")
        p.add_argument("--carrier", choices=CARRIERS, default="cf")
        p.add_argument("--count", type=int, default=1)
        p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("set", help="设置渠道目标")
    p.add_argument("colo")
    p.add_argument("--carrier", choices=CARRIERS, default="cf")
    p.add_argument("--count", type=int, required=True)
    p.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "list":
            return _show_list()
        return _mutate(args.command, args.colo, args.carrier, args.count, args.dry_run)
    except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"✗ {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
