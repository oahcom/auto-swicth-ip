"""Safety and scheduling tests for automatic native H2 channel probes."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import daemon


def _probe_result(ts):
    return {
        "ts": ts,
        "warp_endpoints": [{"endpoint": "162.159.198.3", "n": 1, "tcp_ms": 20.0}],
        "channels": [{"channel": "WARP-H2-LAX-1", "result": {"tls_ms": 30.0}}],
    }


def test_native_probe_runs_with_bounded_workers_and_validates_fresh_atomic_output(tmp_path):
    (tmp_path / ".warp").mkdir()
    now = 1_800_000_000.0
    cfg = {
        "h2_colo_rebalance_enabled": True,
        "h2_colo_probe_channel_workers": 99,
        "h2_colo_probe_warp_workers": 3,
        "h2_colo_probe_timeout_sec": 9999,
    }

    def run_probe(command, **kwargs):
        output = tmp_path / ".warp" / "channel_latency.json"
        output.write_text(json.dumps(_probe_result(now)), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    with (
        patch.object(daemon, "_PROJECT", str(tmp_path)),
        patch.object(daemon, "_warp", return_value=cfg),
        patch.object(daemon.time, "time", return_value=now),
        patch.object(daemon.subprocess, "run", side_effect=run_probe) as run,
        patch.object(daemon, "log"),
    ):
        assert daemon._run_native_channel_probe() is True

    command = run.call_args.args[0]
    assert command[2:] == [
        "health", "-n", "1", "--channel-workers", "8", "--warp-workers", "3",
    ]
    assert run.call_args.kwargs["timeout"] == 600
    assert run.call_args.kwargs["capture_output"] is True


def test_probe_modes_preserve_independent_default_worker_counts(tmp_path):
    import importlib.util
    import sys

    script = Path(daemon._PROJECT) / "tools" / "native_channel_probe.py"
    spec = importlib.util.spec_from_file_location("native_channel_probe_worker_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = tmp_path / "channel_latency.json"
    with (
        patch.object(module, "OUT", str(output)),
        patch.object(module, "probe_warp_endpoints", return_value=[]) as endpoints,
        patch.object(module, "probe_channels", return_value=[]) as channels,
        patch.object(module, "probe_nodes", return_value=[]) as nodes,
        patch.object(module, "fmt_table"),
        patch("builtins.print"),
    ):
        with patch.object(sys, "argv", [str(script), "health"]):
            module.main()
        endpoints.assert_called_once_with(3, workers=4)
        channels.assert_called_once_with(1, workers=8)
        with patch.object(sys, "argv", [str(script), "nodes"]):
            module.main()
        nodes.assert_called_once_with(2, workers=12)


def test_native_probe_does_not_run_when_rebalance_is_disabled(tmp_path):
    with (
        patch.object(daemon, "_PROJECT", str(tmp_path)),
        patch.object(daemon, "_warp", return_value={"h2_colo_rebalance_enabled": False}),
        patch.object(daemon.subprocess, "run") as run,
    ):
        assert daemon._run_native_channel_probe() is False
    run.assert_not_called()


def test_native_probe_rejects_stale_or_incomplete_output(tmp_path):
    (tmp_path / ".warp").mkdir()
    (tmp_path / ".warp" / "channel_latency.json").write_text(
        json.dumps({"ts": 1.0, "channels": []}), encoding="utf-8"
    )
    cfg = {"h2_colo_rebalance_enabled": True}
    with (
        patch.object(daemon, "_PROJECT", str(tmp_path)),
        patch.object(daemon, "_warp", return_value=cfg),
        patch.object(daemon.time, "time", return_value=1000.0),
        patch.object(daemon.subprocess, "run", return_value=SimpleNamespace(
            returncode=0, stdout="", stderr=""
        )),
        patch.object(daemon, "log"),
    ):
        assert daemon._run_native_channel_probe() is False


def test_health_probe_mode_collects_only_endpoints_and_channels(tmp_path):
    import importlib.util
    import sys

    script = Path(daemon._PROJECT) / "tools" / "native_channel_probe.py"
    spec = importlib.util.spec_from_file_location("native_channel_probe_test", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    output = tmp_path / "channel_latency.json"
    with (
        patch.object(module, "OUT", str(output)),
        patch.object(sys, "argv", [str(script), "health", "-n", "1", "--workers", "3"]),
        patch.object(module, "probe_warp_endpoints", return_value=[{"endpoint": "e", "n": 1, "tcp_ms": 1.0}]) as endpoints,
        patch.object(module, "probe_channels", return_value=[{"channel": "c", "result": {"tls_ms": 2.0, "ttfb_ms": 3.0}}]) as channels,
        patch.object(module, "probe_nodes", side_effect=AssertionError("health mode must not fan out to all nodes")),
        patch.object(module, "fmt_table"),
        patch("builtins.print"),
    ):
        module.main()
    data = json.loads(output.read_text(encoding="utf-8"))
    assert set(data) == {"ts", "warp_endpoints", "channels"}
    endpoints.assert_called_once_with(1, workers=3)
    channels.assert_called_once_with(1, workers=3)


def test_native_probe_skips_when_cross_process_lock_is_held(tmp_path):
    import fcntl

    warp_dir = tmp_path / ".warp"
    warp_dir.mkdir()
    lock_path = warp_dir / "native-channel-probe.lock"
    with lock_path.open("a", encoding="ascii") as held_lock:
        fcntl.flock(held_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with (
            patch.object(daemon, "_PROJECT", str(tmp_path)),
            patch.object(daemon, "_warp", return_value={"h2_colo_rebalance_enabled": True}),
            patch.object(daemon.subprocess, "run") as run,
            patch.object(daemon, "log"),
        ):
            assert daemon._run_native_channel_probe() is False
        run.assert_not_called()


def test_native_probe_rejects_empty_channel_or_global_endpoint_sets(tmp_path):
    warp_dir = tmp_path / ".warp"
    warp_dir.mkdir()
    cfg = {"h2_colo_rebalance_enabled": True}
    (warp_dir / "channel_latency.json").write_text(
        json.dumps({"ts": 1000.0, "channels": [], "warp_endpoints": []}), encoding="utf-8"
    )
    with (
        patch.object(daemon, "_PROJECT", str(tmp_path)),
        patch.object(daemon, "_warp", return_value=cfg),
        patch.object(daemon.time, "time", return_value=1000.0),
        patch.object(daemon.subprocess, "run", return_value=SimpleNamespace(
            returncode=0, stdout="", stderr=""
        )),
        patch.object(daemon, "log"),
    ):
        assert daemon._run_native_channel_probe() is False


def test_native_probe_preserves_previous_output_and_rejects_nonproducing_child(tmp_path):
    warp_dir = tmp_path / ".warp"
    warp_dir.mkdir()
    output = warp_dir / "channel_latency.json"
    output.write_text(json.dumps(_probe_result(1000.0)), encoding="utf-8")
    cfg = {"h2_colo_rebalance_enabled": True}

    def run_without_output(command, **kwargs):
        assert output.exists(), "previous batch output must stay readable during probe run"
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    with (
        patch.object(daemon, "_PROJECT", str(tmp_path)),
        patch.object(daemon, "_warp", return_value=cfg),
        patch.object(daemon.time, "time", return_value=1000.0),
        patch.object(daemon.subprocess, "run", side_effect=run_without_output),
        patch.object(daemon, "log"),
    ):
        assert daemon._run_native_channel_probe() is False
    assert output.exists()


def test_native_probe_rejects_nonfinite_and_future_timestamps(tmp_path):
    warp_dir = tmp_path / ".warp"
    warp_dir.mkdir()
    cfg = {"h2_colo_rebalance_enabled": True}
    for timestamp in (float("nan"), float("inf"), 1061.0):
        output = warp_dir / "channel_latency.json"

        def run_probe(command, **kwargs):
            output.write_text(json.dumps(_probe_result(timestamp)), encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="ok", stderr="")

        with (
            patch.object(daemon, "_PROJECT", str(tmp_path)),
            patch.object(daemon, "_warp", return_value=cfg),
            patch.object(daemon.time, "time", return_value=1000.0),
            patch.object(daemon.subprocess, "run", side_effect=run_probe),
            patch.object(daemon, "log"),
        ):
            assert daemon._run_native_channel_probe() is False
