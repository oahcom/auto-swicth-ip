import importlib.util
import json
from pathlib import Path

import config
import warp_blocks as wb

spec = importlib.util.spec_from_file_location(
    "channel_admin", Path(__file__).parent / "tools" / "channel_admin.py")
channel_admin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(channel_admin)


def test_channel_table_applies_per_carrier_overrides(tmp_path, monkeypatch):
    path = tmp_path / "channel-overrides.json"
    path.write_text(json.dumps({"version": 1, "colos": {
        "NRT": {"wg_channels": 1, "h2_channels": 3},
        "XYZ": {"wg_channels": 2},
    }}))
    monkeypatch.setattr(wb, "channel_overrides_path", lambda: path)
    cfg = {"warp": {"blocks": {"enabled": True, "channels_per_block": 2,
                                  "table": [{"colo": "NRT", "channels": 4}]}}}
    rows = {r["colo"]: r for r in wb.channel_table(cfg, {})}
    assert wb.block_channels(rows["NRT"], 2, "wg") == 1
    assert wb.block_channels(rows["NRT"], 2, "h2") == 3
    assert wb.block_channels(rows["XYZ"], 2, "wg") == 2
    assert wb.block_channels(rows["XYZ"], 2, "h2") == 2


def test_channels_expand_wg_and_h2_with_independent_caps(tmp_path, monkeypatch):
    path = tmp_path / "channel-overrides.json"
    path.write_text(json.dumps({"version": 1, "colos": {
        "NRT": {"wg_channels": 1, "h2_channels": 2},
    }}))
    monkeypatch.setattr(wb, "channel_overrides_path", lambda: path)
    cfg = {"warp": {"blocks": {"enabled": True, "channels_per_block": 3,
                                  "table": [{"colo": "NRT"}]}}}
    nodes = {
        "wg1": {"colo": "NRT", "category": "regular", "carrier": "wg", "v6_n": 1, "v6_ok": 1},
        "wg2": {"colo": "NRT", "category": "regular", "carrier": "wg", "v6_n": 1, "v6_ok": 1},
        "h21": {"colo": "NRT", "category": "regular", "carrier": "h2", "v6_n": 1, "v6_ok": 1},
        "h22": {"colo": "NRT", "category": "regular", "carrier": "h2", "v6_n": 1, "v6_ok": 1},
        "h23": {"colo": "NRT", "category": "regular", "carrier": "h2", "v6_n": 1, "v6_ok": 1},
    }
    rows = [c for c in wb.channels(cfg, nodes) if c["colo"] == "NRT"]
    assert len([c for c in rows if c.get("carrier") != "h2"]) == 1
    assert len([c for c in rows if c.get("carrier") == "h2"]) == 2


def test_channel_admin_add_rm_set_are_atomic_and_independent(tmp_path, monkeypatch):
    path = tmp_path / "channel-overrides.json"
    monkeypatch.setattr(channel_admin, "OVERRIDE_PATH", path)
    monkeypatch.setattr(wb, "channel_overrides_path", lambda: path)
    monkeypatch.setattr(channel_admin, "config", config)
    monkeypatch.setattr(config, "CFG", {"warp": {"blocks": {
        "enabled": False, "channels_per_block": 2, "table": [{"colo": "NRT", "channels": 2}],
    }}})
    assert channel_admin.mutate("add", "NRT", "wg", 2) == 0
    assert channel_admin.mutate("set", "NRT", "h2", 5) == 0
    assert channel_admin.mutate("rm", "NRT", "wg", 1) == 0
    data = json.loads(path.read_text())
    assert data["colos"]["NRT"] == {"wg_channels": 3, "h2_channels": 5}
    try:
        channel_admin.mutate("rm", "NRT", "wg", 4)
    except ValueError as exc:
        assert "不能减少" in str(exc)
    else:
        raise AssertionError("rm below zero must fail")
    assert json.loads(path.read_text()) == data


def test_channel_admin_rejects_stale_read_modify_write(tmp_path, monkeypatch):
    import pytest

    path = tmp_path / "channel-overrides.json"
    monkeypatch.setattr(channel_admin, "OVERRIDE_PATH", path)
    expected = {"version": 1, "colos": {"NRT": {"h2_channels": 2}}}
    concurrent = {"version": 1, "colos": {"NRT": {"h2_channels": 2, "wg_channels": 3}}}
    attempted = {"version": 1, "colos": {"NRT": {"h2_channels": 4}}}
    channel_admin._write_raw(concurrent, path)

    with pytest.raises(RuntimeError, match="并发修改"):
        channel_admin._write_if_unchanged(expected, attempted)

    assert json.loads(path.read_text()) == concurrent


def test_channel_allocator_enablement_is_per_carrier(tmp_path, monkeypatch):
    path = tmp_path / "channel-overrides.json"
    path.write_text(json.dumps({
        "version": 1,
        "enabled_carriers": ["h2"],
        "colos": {"HKG": {"h2_channels": 25}},
    }))
    monkeypatch.setattr(wb, "channel_overrides_path", lambda: path)
    cfg = {"warp": {"blocks": {"enabled": False}}}
    assert wb.enabled(cfg, "h2") is True
    assert wb.enabled(cfg, "cf") is True
    assert wb.enabled(cfg, "wg") is False
    assert wb.enabled(cfg) is True


def test_h2_channel_mutation_does_not_enable_wg_allocator(tmp_path, monkeypatch):
    path = tmp_path / "channel-overrides.json"
    monkeypatch.setattr(channel_admin, "OVERRIDE_PATH", path)
    monkeypatch.setattr(wb, "channel_overrides_path", lambda: path)
    cfg = {"warp": {"blocks": {
        "enabled": False,
        "channels_per_block": 2,
        "table": [{"colo": "HKG", "channels": 2}],
    }}}
    monkeypatch.setattr(config, "CFG", cfg)
    live = {
        "cf": __import__("collections").Counter({"HKG": 24}),
        "wg": __import__("collections").Counter({"HKG": 2}),
        "wg_available": __import__("collections").Counter({"LAX": 1}),
        "wg_state": __import__("collections").Counter({"HKG": 2}),
    }
    monkeypatch.setattr(channel_admin, "_live_counts", lambda: live)
    monkeypatch.setattr(channel_admin, "_all_colos", lambda data, current: ["HKG"])
    monkeypatch.setattr(channel_admin, "_run", lambda *a, **k: "")
    monkeypatch.setattr(channel_admin, "_apply_cf", lambda: None)
    monkeypatch.setattr(channel_admin, "_sync_main_selector", lambda: None)

    assert channel_admin._mutate("add", "HKG", "cf", 1, dry_run=False) == 0
    data = json.loads(path.read_text())
    assert data["enabled_carriers"] == ["h2"]
    assert "enabled" not in data
    assert wb.enabled(cfg, "h2") is True
    assert wb.enabled(cfg, "wg") is False


def test_apply_cf_rejects_unapproved_additions_before_shared_config_write(monkeypatch):
    import pytest
    import deploy.render_h2_lines as render

    monkeypatch.setattr(channel_admin, "_h2_rows", lambda: [])
    monkeypatch.setattr(render, "h2_channels", lambda: [
        {"tag": "WARP-H2-GIG-169", "colo": "GIG", "node": "gig-node"},
    ])
    monkeypatch.setattr(render, "_member_order", lambda _chs: (
        [("WARP-H2-GIG-169", "GIG")], ["WARP-H2-GIG-169"]))
    monkeypatch.setattr(config, "CFG", {"warp": {"h2_auto_add_approved_channels": []}})
    calls = []
    monkeypatch.setattr(channel_admin, "_run", lambda *a, **k: calls.append((a, k)))

    with pytest.raises(ValueError, match="尚未逐条审批"):
        channel_admin._apply_cf()

    assert calls == [], "approval must precede members.py and every config write"


def test_renderer_environment_variable_cannot_approve_new_tags(monkeypatch):
    import deploy.render_h2_lines as render

    tag = "WARP-H2-GIG-169"
    monkeypatch.setenv("ASIP_H2_APPROVED_CHANNELS", tag)
    assert render._h2_addition_approval([tag], []) == (False, [tag])
    assert render._h2_addition_approval([tag], [tag]) == (True, [])
