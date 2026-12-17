"""daemon._reregister_noaddr_devices 根因门禁、6h 冷却持久化与 .bak 还原单测。"""
import json
import subprocess
from types import SimpleNamespace

import pytest

import daemon


@pytest.fixture
def isolated_line_state(monkeypatch, tmp_path):
    state_file = tmp_path / ".warp_line_state.json"
    old_state = dict(daemon._WARP_LINE_STATE)
    old_last_save = daemon._WARP_LINE_LAST_SAVE
    monkeypatch.setenv("WARP_LINE_STATE_FILE_PATH", str(state_file))
    monkeypatch.setattr(daemon, "_warp_registration_paused", lambda: False)
    with daemon._WARP_LINE_CV:
        daemon._WARP_LINE_STATE.clear()
    daemon._WARP_LINE_LAST_SAVE = 0.0
    try:
        yield state_file
    finally:
        with daemon._WARP_LINE_CV:
            daemon._WARP_LINE_STATE.clear()
            daemon._WARP_LINE_STATE.update(old_state)
        daemon._WARP_LINE_LAST_SAVE = old_last_save


def test_reregister_cooldown_persists_across_save_and_load(isolated_line_state, monkeypatch, tmp_path):
    """6h 冷却写入 _WARP_LINE_STATE 且在 _LINE_DEFAULTS 声明，不被 _save_warp_line_state() 覆写。"""
    assert "last_reregister_ts" in daemon._LINE_DEFAULTS
    dev_dir = tmp_path / "usque-h2-14"
    dev_dir.mkdir()
    cfg = dev_dir / "config.json"
    cfg.write_text('{"old": true}', encoding="utf-8")

    now = 1_700_000_000.0
    monkeypatch.setattr(daemon.time, "time", lambda: now)
    with daemon._WARP_LINE_CV:
        st = daemon._warp_line_state_locked("WARP-H2-SLC-14")
        st["ban_noaddr_since"] = now - 3600.0
        st["last_reregister_ts"] = 0.0

    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout="ERROR HTTP/1.1 401 Unauthorized\n", stderr="")
        if cmd[0] == "systemctl" and cmd[1] == "show":
            return SimpleNamespace(returncode=0, stdout=f"WorkingDirectory={dev_dir}\n", stderr="")
        if "./usque" in cmd:
            cfg.write_text('{"new": true}', encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    daemon._reregister_noaddr_devices()

    assert daemon._warp_line_state("WARP-H2-SLC-14")["last_reregister_ts"] == now
    assert daemon._warp_line_state("WARP-H2-SLC-14")["ban_noaddr_since"] == 0.0

    # 普通 _save_warp_line_state(force=True) 后磁盘仍保留 last_reregister_ts
    daemon._save_warp_line_state(force=True)
    disk = json.loads(isolated_line_state.read_text(encoding="utf-8"))
    assert disk["lines"]["WARP-H2-SLC-14"]["last_reregister_ts"] == now

    # 重载后 last_reregister_ts 仍保留，且 6h 内不会再次触发重注册
    with daemon._WARP_LINE_CV:
        daemon._WARP_LINE_STATE.clear()
    daemon._load_warp_line_state()
    assert daemon._warp_line_state("WARP-H2-SLC-14")["last_reregister_ts"] == now

    with daemon._WARP_LINE_CV:
        daemon._warp_line_state_locked("WARP-H2-SLC-14")["ban_noaddr_since"] = now - 3600.0
    calls.clear()
    monkeypatch.setattr(daemon.time, "time", lambda: now + 3600.0)
    daemon._reregister_noaddr_devices()
    assert calls == []


@pytest.mark.parametrize(
    "exc",
    [
        subprocess.TimeoutExpired(cmd="./usque", timeout=60),
        OSError("exec format error"),
    ],
)
def test_reregister_restores_backup_on_timeout_or_oserror(
    isolated_line_state, monkeypatch, tmp_path, exc
):
    """./usque register 超时或 OSError 时必须还原 .bak 回 config.json。"""
    dev_dir = tmp_path / "usque-h2-15"
    dev_dir.mkdir()
    cfg = dev_dir / "config.json"
    orig_body = '{"private_key": "keep-me"}'
    cfg.write_text(orig_body, encoding="utf-8")

    now = 1_700_010_000.0
    monkeypatch.setattr(daemon.time, "time", lambda: now)
    with daemon._WARP_LINE_CV:
        st = daemon._warp_line_state_locked("WARP-H2-LAX-15")
        st["ban_noaddr_since"] = now - 3600.0

    def fake_run(cmd, **kwargs):
        if cmd[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout="request failed: status=403\n", stderr="")
        if cmd[0] == "systemctl" and cmd[1] == "show":
            return SimpleNamespace(returncode=0, stdout=f"WorkingDirectory={dev_dir}\n", stderr="")
        if "./usque" in cmd:
            raise exc
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    daemon._reregister_noaddr_devices()

    assert cfg.exists(), "异常分支必须还原 config.json"
    assert cfg.read_text(encoding="utf-8") == orig_body
    assert not (dev_dir / f"config.json.bak-{int(now)}").exists()


@pytest.mark.parametrize(
    "benign_log",
    [
        "Dec 17 12:04:01 host usque[14012]: tunnel connected on port :40100\n",
        "Dec 17 12:04:03 host usque[24031]: handshake elapsed 403ms port 40301\n",
        "Dec 17 12:00:00 host usque[999]: HTTP 401 Unauthorized + connection reset by peer\n",
    ],
)
def test_reregister_skips_non_credential_401_403_and_logs_skip(
    isolated_line_state, monkeypatch, tmp_path, benign_log
):
    """时间戳/PID/端口中的 401/403 或含传输错误的日志不得误触发重注册，并记录 skipped_non_cred。"""
    now = 1_700_020_000.0
    monkeypatch.setattr(daemon.time, "time", lambda: now)
    with daemon._WARP_LINE_CV:
        st = daemon._warp_line_state_locked("WARP-H2-HKG-16")
        st["ban_noaddr_since"] = now - 3600.0

    logs = []
    monkeypatch.setattr(daemon, "log", lambda msg: logs.append(msg))

    ran_cmds = []

    def fake_run(cmd, **kwargs):
        ran_cmds.append(cmd)
        if cmd[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout=benign_log, stderr="")
        pytest.fail(f"不应该继续执行命令: {cmd}")

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    daemon._reregister_noaddr_devices()

    assert len(ran_cmds) == 1 and ran_cmds[0][0] == "journalctl"
    assert any("skipped_non_cred=1" in m for m in logs)
    assert daemon._warp_line_state("WARP-H2-HKG-16")["last_reregister_ts"] == 0.0


@pytest.mark.parametrize(
    "cred_log",
    [
        "API returned HTTP/2 401\n",
        "register check failed: status code 403\n",
        "error: invalid token from warp api\n",
        "socks closed during negotiation\n",
    ],
)
def test_reregister_triggers_on_real_credential_error(
    isolated_line_state, monkeypatch, tmp_path, cred_log
):
    """真实凭据/认证错误日志应触发重注册。"""
    dev_dir = tmp_path / "usque-h2-17"
    dev_dir.mkdir()
    cfg = dev_dir / "config.json"
    cfg.write_text('{"old": 1}', encoding="utf-8")

    now = 1_700_030_000.0
    monkeypatch.setattr(daemon.time, "time", lambda: now)
    with daemon._WARP_LINE_CV:
        st = daemon._warp_line_state_locked("WARP-H2-SJC-17")
        st["ban_noaddr_since"] = now - 3600.0

    registered = []

    def fake_run(cmd, **kwargs):
        if cmd[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout=cred_log, stderr="")
        if cmd[0] == "systemctl" and cmd[1] == "show":
            return SimpleNamespace(returncode=0, stdout=f"WorkingDirectory={dev_dir}\n", stderr="")
        if "./usque" in cmd:
            registered.append(cmd)
            cfg.write_text('{"new": 2}', encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    daemon._reregister_noaddr_devices()

    assert len(registered) == 1
    assert json.loads(cfg.read_text(encoding="utf-8")) == {"new": 2}
