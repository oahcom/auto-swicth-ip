"""H2 render verifier must distinguish live conflicts from inactive ledger history."""
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

PROJECT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT / "deploy"))

spec = importlib.util.spec_from_file_location(
    "verify_h2_render_tested", PROJECT / "deploy" / "verify_h2_render.py")
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)
import render_h2_lines as render


def _ledger(tmp_path):
    d = tmp_path / ".warp" / "usque-h2new129"
    d.mkdir(parents=True)
    (d / "config.json").write_text("{}")
    return [{"unit": "usque-h2-151.service", "device": "usque-h2new129"}]


def _run_state(monkeypatch, state):
    monkeypatch.setattr(verify.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout=state))


def test_inactive_h2_ledger_may_retain_device_owned_by_active_cf(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path)
    monkeypatch.setattr(verify, "PROJECT", tmp_path)
    monkeypatch.setattr(render, "device_owner",
                        lambda: {"usque-h2new129": "usque-warp-a.service"})
    monkeypatch.setattr(render, "device_holders",
                        lambda: {"usque-h2new129": ["usque-warp-a.service"]})
    _run_state(monkeypatch, "inactive")
    verify.errors.clear()
    verify.check_devices(ledger)
    assert verify.errors == []


def test_active_h2_ledger_still_rejects_device_owned_by_active_cf(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path)
    monkeypatch.setattr(verify, "PROJECT", tmp_path)
    monkeypatch.setattr(render, "device_owner",
                        lambda: {"usque-h2new129": "usque-warp-a.service"})
    monkeypatch.setattr(render, "device_holders",
                        lambda: {"usque-h2new129": ["usque-warp-a.service"]})
    _run_state(monkeypatch, "active")
    verify.errors.clear()
    verify.check_devices(ledger)
    assert any("已被 usque-warp-a.service 占用" in e for e in verify.errors)


def test_active_duplicate_device_holders_are_still_rejected(tmp_path, monkeypatch):
    ledger = _ledger(tmp_path)
    monkeypatch.setattr(verify, "PROJECT", tmp_path)
    monkeypatch.setattr(render, "device_owner",
                        lambda: {"usque-h2new129": "usque-h2-151.service"})
    monkeypatch.setattr(render, "device_holders",
                        lambda: {"usque-h2new129": ["usque-h2-151.service", "usque-warp-a.service"]})
    _run_state(monkeypatch, "active")
    verify.errors.clear()
    verify.check_devices(ledger)
    assert any("同时持有" in e for e in verify.errors)
