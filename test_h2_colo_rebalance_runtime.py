"""Runtime ordering guards for the H2 Colo scheduler."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import daemon


def test_daily_reset_runs_even_when_model_log_evidence_is_unavailable():
    tag = "WARP-H2-LAX-1"
    service = "usque-h2-1.service"
    rows = [{
        "member_tag": tag,
        "channel": tag,
        "colo": "LAX",
        "unit": service,
    }]
    state = {
        "baseline_assignments": {tag: "LAX"},
        "quota_day_start_ts": 50.0,
    }
    writes = []
    evidence_calls = []

    def read_json(path, default):
        if path.endswith("/channels.json"):
            return deepcopy(rows)
        if path == daemon._H2_COLO_REBALANCE_STATE:
            return deepcopy(state)
        return deepcopy(default)

    cfg = {
        "h2_colo_rebalance_enabled": True,
        "h2_colo_rebalance_recent_hours": 1.0,
        "h2_colo_rebalance_request_limit": 1000,
        "h2_colo_reset_batch_size": 6,
        "members": [{"tag": tag, "kind": "h2", "index": 1, "service": service}],
    }
    selectors = {tag: {"nodes": {"lax-node"}, "selected": "lax-node"}}

    with (
        patch.object(daemon, "_warp", return_value=cfg),
        patch.object(daemon.time, "time", return_value=200.0),
        patch.object(daemon, "_h2_quota_day_start", return_value=100.0),
        patch.object(daemon, "_h2_recent_429_pressure", return_value=None),
        patch.object(daemon, "_h2_policy_read_json", side_effect=read_json),
        patch.object(daemon.os.path, "exists", side_effect=lambda path: path == daemon._H2_COLO_REBALANCE_STATE),
        patch.object(daemon, "_h2_policy_write_json", side_effect=lambda path, value: writes.append(deepcopy(value))),
        patch.object(daemon.subprocess, "run", return_value=SimpleNamespace(
            returncode=0, stdout=f"{service} loaded active running\n", stderr=""
        )),
        patch.object(daemon, "_h2_policy_conflicted_units", return_value=set()),
        patch.object(daemon, "_h2_policy_node_map", return_value=({"LAX": ["lax-node"]}, {"lax-node": "LAX"})),
        patch.object(daemon, "_h2_policy_selector_snapshot", return_value=selectors),
        patch.object(daemon, "_h2_policy_model_evidence", side_effect=lambda *a, **k: evidence_calls.append((a, k)) or None),
        patch.object(daemon, "_build_h2_channel_meta", side_effect=AssertionError("daily reset must not need model evidence")),
        patch.object(daemon, "active_warp_tag", return_value=None),
        patch.object(daemon, "_slot_peers", return_value=set()),
    ):
        assert daemon._run_h2_colo_rebalance() is False

    assert not evidence_calls
    assert writes
    assert writes[-1]["quota_day_start_ts"] == 100.0
    assert writes[-1]["last_daily_reset_ts"] == 200.0
    assert writes[-1]["daily_reset_remaining"] == []


def test_apply_move_rejects_a_stale_plan_when_ledger_source_colo_changed(tmp_path):
    tag = "WARP-H2-LAX-1"
    (tmp_path / ".warp" / "h2").mkdir(parents=True)
    rows = [{"member_tag": tag, "colo": "IST", "unit": "usque-h2-1.service"}]
    with (
        patch.object(daemon, "_PROJECT", str(tmp_path)),
        patch.object(daemon, "_H2_COLO_REBALANCE_FILE_LOCK", str(tmp_path / ".warp" / "h2" / "channels.lock")),
        patch.object(daemon, "_h2_policy_read_json", return_value=rows),
        patch.object(daemon, "_h2_policy_write_json") as write_json,
        patch.object(daemon, "_h2_select") as select,
    ):
        assert daemon._h2_policy_apply_move(
            tag, "SJC", "LAX", "sjc-node", ["sjc-node"], "old-node", 100.0,
            expected_current_colo="LAX",
        ) is False
    write_json.assert_not_called()
    select.assert_not_called()
