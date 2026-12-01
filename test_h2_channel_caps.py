"""H2 renderer must respect per-colo CF channel caps, including zero."""
import json

import deploy.render_h2_lines as h2


def _saved_rows():
    return [
        {"channel": "WARP-H2-XYZ-REG-0", "colo": "XYZ", "node": "r1",
         "device": "d1", "index": 0},
        {"channel": "WARP-H2-XYZ-REG-1", "colo": "XYZ", "node": "r2",
         "device": "d2", "index": 1},
        {"channel": "WARP-H2-XYZ-IRR-0", "colo": "XYZ", "node": "i1",
         "device": "d3", "index": 2},
    ]


def _patch_fallback(monkeypatch, tmp_path, cap):
    root = tmp_path / ".warp" / "h2"
    root.mkdir(parents=True)
    (root / "channels.json").write_text(json.dumps(_saved_rows()))
    monkeypatch.setattr(h2, "PROJECT", tmp_path)
    monkeypatch.setattr(h2.warp_blocks, "load_map", lambda: {})
    monkeypatch.setattr(h2.warp_blocks, "channels", lambda *_a, **_k: [])
    monkeypatch.setattr(h2.warp_blocks, "_table", lambda _cfg: [
        {"colo": "XYZ", "h2_channels": cap}
    ])
    monkeypatch.setattr(h2, "CFG", {"warp": {"blocks": {
        "channels_per_block": 2, "table": []
    }}})


def test_h2_ledger_fallback_does_not_resurrect_zero_cap(monkeypatch, tmp_path):
    _patch_fallback(monkeypatch, tmp_path, 0)
    assert h2.h2_channels() == []


def test_h2_ledger_fallback_trims_per_category(monkeypatch, tmp_path):
    _patch_fallback(monkeypatch, tmp_path, 1)
    rows = h2.h2_channels()
    assert [(x["category"], x["node"]) for x in rows] == [
        ("regular", "r1"), ("irregular", "i1")]
