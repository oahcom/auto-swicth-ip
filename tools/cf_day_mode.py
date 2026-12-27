#!/usr/bin/env python3
"""CF / H2 白天夜间切换 —— 只启停进程，不改台账、不重启 sing-box。

白天（on）：停 30 条 CF 直连，出口交给 H2/机场池；补位 H2 保持运行。
夜间（off）：启 30 条 CF 直连，出口切回 WARP-CF4；停 30 条补位 H2。

为什么只启停：H2 与 30 条补位线是常驻成员（入站/selector 一直在），
启停 usque 进程不会影响其他线路，也不需要重启 asip-h2-singbox。
删除/重建台账才会触发全量重启 —— 那条路已经验证过会打断在途流量。

用法：
  python3 tools/cf_day_mode.py on      # 白天模式
  python3 tools/cf_day_mode.py off     # 夜间模式
  python3 tools/cf_day_mode.py status  # 查看当前状态

凭据与端点全部走环境变量，源码里不留任何 token：
  CLASH_API        默认 http://127.0.0.1:9090
  CLASH_API_TOKEN  Clash 外部控制密钥；为空则不带 Authorization 头
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
LOG = PROJECT / ".warp" / "cf_day_mode.log"
CONFIG = PROJECT / "singbox-config.json"
CF_SELECTOR = "opencode-out"
DAY_DEFAULT = "proxy"          # 白天：出口交给机场 H2 池
NIGHT_DEFAULT = "WARP-CF4"     # 夜间：出口交回 CF 直连
SPARE_INDEX_MIN = 101          # index > 101 的 H2 行是补位线

CLASH_API = os.environ.get("CLASH_API", "http://127.0.0.1:9090").rstrip("/")
CLASH_API_TOKEN = os.environ.get("CLASH_API_TOKEN", "")


def log(msg: str) -> None:
    line = f"[{subprocess.run(['date', '+%F %T'], capture_output=True, text=True).stdout.strip()}] {msg}"
    print(line)
    try:
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def sctl(*args: str) -> None:
    """启停单元；非零退出必须抛，不许静默当成功。"""
    r = subprocess.run(["sudo", "systemctl", *args], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(
            f"systemctl {' '.join(args)} 失败（rc={r.returncode}）：{(r.stderr or '').strip()}")


def cf_units() -> list[str]:
    r = subprocess.run(
        ["systemctl", "list-unit-files", "usque-warp*.service", "--no-legend", "--plain"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"列 CF 单元失败（rc={r.returncode}）：{(r.stderr or '').strip()}")
    return [l.split()[0] for l in r.stdout.splitlines() if l.strip()]


def spare_units() -> list[str]:
    """补位 H2 的单元名（index > SPARE_INDEX_MIN）；坏行跳过，不拖垮整个切换。"""
    p = PROJECT / ".warp" / "h2" / "channels.json"
    if not p.exists():
        return []
    out = []
    for r in json.loads(p.read_text()):
        try:
            if int(r["index"]) > SPARE_INDEX_MIN:
                out.append(r["unit"])
        except (KeyError, TypeError, ValueError):
            continue
    return sorted(out)


def active_units(pattern: str) -> set[str]:
    r = subprocess.run(
        ["systemctl", "list-units", pattern, "--state=active", "--no-legend", "--plain"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"列运行单元失败（rc={r.returncode}）：{(r.stderr or '').strip()}")
    return {l.split()[0] for l in r.stdout.splitlines() if l.strip()}


def _atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".singbox-config.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, stat.S_IMODE(mode))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _put_selector(name: str) -> None:
    headers = {"Content-Type": "application/json"}
    if CLASH_API_TOKEN:
        headers["Authorization"] = f"Bearer {CLASH_API_TOKEN}"
    req = urllib.request.Request(
        f"{CLASH_API}/proxies/{CF_SELECTOR}",
        data=json.dumps({"name": name}).encode(),
        method="PUT", headers=headers,
    )
    urllib.request.urlopen(req, timeout=5).read()


def set_default(name: str) -> None:
    """把 opencode-out 的默认值写进配置（落盘 + 运行态），失败必须双面回滚并显式报错。"""
    try:
        orig_mode = stat.S_IMODE(CONFIG.stat().st_mode)
        orig_text = CONFIG.read_text(encoding="utf-8")
        c = json.loads(orig_text)
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"读不到 singbox 配置 {CONFIG}：{exc}") from exc

    matches = [
        o for o in (c.get("outbounds") or [])
        if isinstance(o, dict) and o.get("tag") == CF_SELECTOR
    ]
    if len(matches) != 1:
        raise RuntimeError(
            f"singbox 配置 {CONFIG} 中 selector {CF_SELECTOR} 匹配数为 {len(matches)}（必须恰好为 1）"
        )
    target_outbound = matches[0]
    orig_default = target_outbound.get("default")
    changed = orig_default != name
    if changed:
        target_outbound["default"] = name
        try:
            _atomic_write_text(CONFIG, json.dumps(c, ensure_ascii=False, indent=1), mode=orig_mode)
        except OSError as exc:
            raise RuntimeError(f"写入 singbox 配置 {CONFIG} 失败：{exc}") from exc

    try:
        _put_selector(name)
    except OSError as exc:
        if changed:
            runtime_rollback_ok = False
            runtime_rb_err = None
            if isinstance(orig_default, str) and orig_default:
                try:
                    _put_selector(orig_default)
                    runtime_rollback_ok = True
                except OSError as rb_api_exc:
                    runtime_rb_err = rb_api_exc
            disk_rollback_ok = False
            disk_rb_err = None
            try:
                _atomic_write_text(CONFIG, orig_text, mode=orig_mode)
                disk_rollback_ok = True
            except OSError as rb_disk_exc:
                disk_rb_err = rb_disk_exc
            detail = (
                f"runtime_rollback_ok={runtime_rollback_ok}"
                + (f" ({runtime_rb_err})" if runtime_rb_err else "")
                + f", disk_rollback_ok={disk_rollback_ok}"
                + (f" ({disk_rb_err})" if disk_rb_err else "")
            )
            raise RuntimeError(
                f"selector {CF_SELECTOR} -> {name} 设置失败：{exc}（回滚结果：{detail}）"
            ) from exc
        raise RuntimeError(f"selector {CF_SELECTOR} -> {name} 设置失败：{exc}") from exc


def cmd_on() -> None:
    """白天：停 CF、留 H2。"""
    cf = cf_units()
    if cf:
        sctl("disable", "--now", *cf)
        log(f"已停 {len(cf)} 条 CF 直连")
    sp = spare_units()
    not_running = [u for u in sp if u not in active_units("usque-h2-*")]
    if not_running:
        sctl("enable", "--now", *not_running)
        log(f"已启 {len(not_running)} 条补位 H2")
    set_default(DAY_DEFAULT)
    log(f"出口 -> {DAY_DEFAULT}（白天模式）")


def cmd_off() -> None:
    """夜间：启 CF、停补位 H2。"""
    cf = cf_units()
    not_running = [u for u in cf if u not in active_units("usque-warp*")]
    if not_running:
        sctl("enable", "--now", *not_running)
        log(f"已启 {len(not_running)} 条 CF 直连")
    sp = spare_units()
    running = [u for u in sp if u in active_units("usque-h2-*")]
    if running:
        sctl("disable", "--now", *running)
        log(f"已停 {len(running)} 条补位 H2")
    set_default(NIGHT_DEFAULT)
    log(f"出口 -> {NIGHT_DEFAULT}（夜间模式）")


def cmd_status() -> None:
    cf = cf_units()
    sp = spare_units()
    cf_act = active_units("usque-warp*")
    h2_act = active_units("usque-h2-*")
    sp_act = [u for u in sp if u in h2_act]
    try:
        c = json.loads(CONFIG.read_text())
        dflt = next((o.get("default") for o in c["outbounds"] if o.get("tag") == CF_SELECTOR), "?")
    except (OSError, ValueError, KeyError):
        dflt = "?"
    print(f"CF 直连:   {len(cf_act)}/{len(cf)} 在线")
    print(f"补位 H2:  {len(sp_act)}/{len(sp)} 在线")
    print(f"H2 总数:  {len(h2_act)} 在线")
    print(f"出口默认: {dflt}")


def _is_enabled(argv: list[str]) -> bool:
    if "--force" in argv:
        return True
    return os.environ.get("ASIP_CF_DAY_MODE_ENABLED", "").strip().lower() in ("1", "true", "yes", "on")


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--force"]
    cmd = args[0] if args else "status"
    try:
        if cmd in ("on", "off") and not _is_enabled(sys.argv[1:]):
            log(f"跳过 cf_day_mode {cmd}：未启用 ASIP_CF_DAY_MODE_ENABLED=1（或传 --force）")
            return 0
        if cmd == "on":
            cmd_on()
        elif cmd == "off":
            cmd_off()
        elif cmd == "status":
            cmd_status()
        else:
            print("用法: cf_day_mode.py on|off|status [--force]")
            return 1
    except RuntimeError as exc:
        print(f"失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
