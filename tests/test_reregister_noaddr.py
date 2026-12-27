"""daemon._reregister_noaddr_devices 根因门禁、6h 冷却持久化与 .bak 还原单测。"""
import json
import subprocess
import threading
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
    assert list(dev_dir.glob("config.json.bak-*")) == []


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


@pytest.mark.parametrize(
    "restart_result",
    [
        SimpleNamespace(returncode=1, stdout="", stderr="unit failed"),
        subprocess.TimeoutExpired(cmd="systemctl", timeout=30),
    ],
)
def test_reregister_keeps_noaddr_state_when_systemctl_restart_fails(
    isolated_line_state, monkeypatch, tmp_path, restart_result
):
    """systemctl restart 返回非零或超时时，不得清除 ban_noaddr_since 与 stop_probe。"""
    dev_dir = tmp_path / "usque-h2-18"
    dev_dir.mkdir()
    cfg = dev_dir / "config.json"
    cfg.write_text('{"old": 1}', encoding="utf-8")

    now = 1_700_040_000.0
    monkeypatch.setattr(daemon.time, "time", lambda: now)
    with daemon._WARP_LINE_CV:
        st = daemon._warp_line_state_locked("WARP-H2-LAX-18")
        st["ban_noaddr_since"] = now - 3600.0
        st["stop_probe"] = True

    def fake_run(cmd, **kwargs):
        if cmd[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout="HTTP/2 401 Unauthorized\n", stderr="")
        if cmd[0] == "systemctl" and cmd[1] == "show":
            return SimpleNamespace(returncode=0, stdout=f"WorkingDirectory={dev_dir}\n", stderr="")
        if "./usque" in cmd:
            cfg.write_text('{"new": 2}', encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        if "restart" in cmd:
            if isinstance(restart_result, Exception):
                raise restart_result
            return restart_result
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    daemon._reregister_noaddr_devices()

    st_after = daemon._warp_line_state("WARP-H2-LAX-18")
    assert st_after["ban_noaddr_since"] == now - 3600.0
    assert st_after["stop_probe"] is True
    assert len(list(dev_dir.glob("config.json.bak-*"))) == 1


@pytest.mark.parametrize("bad_content", [None, "{broken-json", "{}"])
def test_reregister_restores_backup_when_new_config_missing_or_invalid_json(
    isolated_line_state, monkeypatch, tmp_path, bad_content
):
    """usque register 返回 0 但 config.json 缺失/损坏/空 dict 时必须还原备份。"""
    dev_dir = tmp_path / "usque-h2-19"
    dev_dir.mkdir()
    cfg = dev_dir / "config.json"
    orig_body = '{"private_key": "valid-old"}'
    cfg.write_text(orig_body, encoding="utf-8")

    now = 1_700_050_000.0
    monkeypatch.setattr(daemon.time, "time", lambda: now)
    with daemon._WARP_LINE_CV:
        st = daemon._warp_line_state_locked("WARP-H2-SLC-19")
        st["ban_noaddr_since"] = now - 3600.0

    def fake_run(cmd, **kwargs):
        if cmd[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout="status code 403\n", stderr="")
        if cmd[0] == "systemctl" and cmd[1] == "show":
            return SimpleNamespace(returncode=0, stdout=f"WorkingDirectory={dev_dir}\n", stderr="")
        if "./usque" in cmd:
            if bad_content is not None:
                cfg.write_text(bad_content, encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        pytest.fail(f"新配置无效时不应继续执行: {cmd}")

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)
    daemon._reregister_noaddr_devices()

    assert cfg.read_text(encoding="utf-8") == orig_body
    assert list(dev_dir.glob("config.json.bak-*")) == []


def test_reregister_concurrent_calls_do_not_duplicate_registration(
    isolated_line_state, monkeypatch, tmp_path
):
    """两个线程并发调用 _reregister_noaddr_devices，不会重复注册同一设备。"""
    dev_dir = tmp_path / "usque-h2-20"
    dev_dir.mkdir()
    cfg = dev_dir / "config.json"
    cfg.write_text('{"old": 1}', encoding="utf-8")

    now = 1_700_060_000.0
    monkeypatch.setattr(daemon.time, "time", lambda: now)
    with daemon._WARP_LINE_CV:
        daemon._warp_line_state_locked("WARP-H2-HKG-20")["ban_noaddr_since"] = now - 3600.0

    entered_register = threading.Event()
    release_register = threading.Event()
    reg_calls = []

    def fake_run(cmd, **kwargs):
        if cmd[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout="HTTP 401 Unauthorized\n", stderr="")
        if cmd[0] == "systemctl" and cmd[1] == "show":
            return SimpleNamespace(returncode=0, stdout=f"WorkingDirectory={dev_dir}\n", stderr="")
        if "./usque" in cmd:
            reg_calls.append(cmd)
            entered_register.set()
            assert release_register.wait(timeout=5)
            cfg.write_text('{"new": 1}', encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)

    t1 = threading.Thread(target=daemon._reregister_noaddr_devices)
    t1.start()
    assert entered_register.wait(timeout=5)
    # 第二个并发调用应立即被 _REREGISTER_LOCK 跳过
    daemon._reregister_noaddr_devices()
    release_register.set()
    t1.join(timeout=5)

    assert len(reg_calls) == 1


def test_reregister_same_second_backups_use_unique_paths(
    isolated_line_state, monkeypatch, tmp_path
):
    """固定同一秒时间连续触发两次重注册，备份路径唯一不覆盖前一次备份。"""
    dev_dir = tmp_path / "usque-h2-21"
    dev_dir.mkdir()
    cfg = dev_dir / "config.json"
    cfg.write_text('{"gen": 1}', encoding="utf-8")

    now = 1_700_070_000.0
    monkeypatch.setattr(daemon.time, "time", lambda: now)

    gen = [1]

    def fake_run(cmd, **kwargs):
        if cmd[0] == "journalctl":
            return SimpleNamespace(returncode=0, stdout="HTTP 403 Forbidden\n", stderr="")
        if cmd[0] == "systemctl" and cmd[1] == "show":
            return SimpleNamespace(returncode=0, stdout=f"WorkingDirectory={dev_dir}\n", stderr="")
        if "./usque" in cmd:
            gen[0] += 1
            cfg.write_text(json.dumps({"gen": gen[0]}), encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(daemon.subprocess, "run", fake_run)

    for _ in range(2):
        with daemon._WARP_LINE_CV:
            st = daemon._warp_line_state_locked("WARP-H2-SJC-21")
            st["ban_noaddr_since"] = now - 3600.0
            st["last_reregister_ts"] = 0.0
        daemon._reregister_noaddr_devices()

    backups = sorted(dev_dir.glob(f"config.json.bak-{int(now)}-*"))
    assert len(backups) == 2
    bodies = {json.loads(b.read_text(encoding="utf-8"))["gen"] for b in backups}
    assert bodies == {1, 2}
