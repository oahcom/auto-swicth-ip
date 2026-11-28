"""WARP-over-proxy 线路的配置生成契约。

这些断言保护的是「能起来」而不是「能换 IP」：换 IP 依赖 Cloudflare 的会话
分配，只能在真机上实测（见 docs/warp-wg-over-proxy.md 的数据）。
"""
from __future__ import annotations

import importlib
import json
import multiprocessing
import os
import fcntl
import subprocess
import shutil
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

import config as cfg_mod
import warp_wg


PROFILE = """\
[Interface]
PrivateKey = YXNpcC10ZXN0LWZpeHR1cmUtcHJpdmF0ZS1rZXktMzI=
Address = 172.16.0.2/32, 2606:4700:110:8f68:3de8:2497:da83:b4df/128
DNS = 1.1.1.1
MTU = 1280

[Peer]
PublicKey = YXNpcC10ZXN0LWZpeHR1cmUtcGVlci1wdWJsaWMta2V5
AllowedIPs = 0.0.0.0/0, ::/0
Endpoint = engage.cloudflareclient.com:2408
"""


def _node(tag: str, host: str = "1.2.3.4") -> dict:
    return {
        "type": "vless", "tag": tag, "server": host, "server_port": 443,
        "uuid": "11111111-1111-1111-1111-111111111111",
        "tls": {"enabled": True, "server_name": "example.com"},
    }


def test_read_profile_parses_keys_and_addresses(tmp_path):
    p = tmp_path / "profile.conf"
    p.write_text(PROFILE)
    prof = warp_wg.read_profile(p)
    assert prof["private_key"].startswith("YXNpcC10")
    assert prof["peer_public_key"].startswith("YXNpcC10")
    # IPv6 地址必须原样保留，截断会让 endpoint 起不来
    assert "2606:4700:110:8f68:3de8:2497:da83:b4df/128" in prof["address"]


def test_read_profile_rejects_incomplete(tmp_path):
    p = tmp_path / "bad.conf"
    p.write_text("[Interface]\nAddress = 172.16.0.2/32\n")
    with pytest.raises(ValueError):
        warp_wg.read_profile(p)


@pytest.mark.parametrize("peer,expect", [
    ("162.159.192.1:2408", ("162.159.192.1", 2408)),
    ("[2606:4700:103::2]:2408", ("2606:4700:103::2", 2408)),
])
def test_split_peer(peer, expect):
    assert warp_wg._split_peer(peer) == expect


def test_build_line_config_routes_everything_through_detour():
    prof = {"private_key": "k", "address": ["172.16.0.2/32"],
            "peer_public_key": "pub"}
    node = _node("n1")
    c = warp_wg.build_line_config(prof, 1110, node, "162.159.192.1:2408")

    assert c["inbounds"][0]["listen_port"] == 1110
    ep = c["endpoints"][0]
    # 本机 UDP 被 ACL 拦，detour 缺失等于直连超时
    assert ep["detour"] == "n1"
    assert ep["type"] == "wireguard"
    assert ep["peers"][0]["allowed_ips"] == ["0.0.0.0/0", "::/0"]
    assert c["route"]["final"] == "warp"
    # 节点 server 是域名；DNS 若也 detour 到该节点会形成解析环路，
    # 所以 DNS server 一律不带 detour。
    names = {s["tag"]: s for s in c["dns"]["servers"]}
    assert names["dns-default"]["type"] == "local"
    assert all("detour" not in s for s in c["dns"]["servers"])
    # 机场域名必须走机场 DoH：系统 DNS 会把 cn.bing.com 解到真 Bing，
    # 证书是 Microsoft 的而机场前置要 *.okzdns.com（TEST_PLAN v1.57）。
    # 单线配置原先只有 local，于是「实测能跑的节点」写成线就是 NXDOMAIN。
    airport = names["dns-airport"]
    assert airport["type"] == "https" and airport["path"] == "/inst"
    assert airport["domain_resolver"] == "dns-default"  # 指回自己会 circular
    assert any(r.get("server") == "dns-airport" for r in c["dns"]["rules"])
    assert c["route"]["default_domain_resolver"] == {"server": "dns-default"}
    assert c["outbounds"][0]["tag"] == "n1"


def test_prepare_node_pins_airport_dns_for_airport_domains():
    """机场域名钉机场 DoH，其余钉本机解析器 —— 不能只有一个默认值。"""
    assert warp_wg.prepare_node(
        {"tag": "a", "server": "hk-aws-54.acczzz.com"})["domain_resolver"] == "dns-airport"
    assert warp_wg.prepare_node(
        {"tag": "b", "server": "cn.bing.com"})["domain_resolver"] == "dns-airport"
    assert warp_wg.prepare_node(
        {"tag": "c", "server": "pq.aws48.yydjc.top"})["domain_resolver"] == "dns-default"


def test_dns_strategy_selects_egress_family():
    """出口地址族由 DNS 偏好决定：v6 每次都换新，v4 由 colo 决定。

    用 ipv4_only / ipv6_only 会让只有单族记录的目标直接不可达（opencode.ai
    同时有 A 和 AAAA），所以只能是 prefer_*。
    """
    prof = {"private_key": "k", "address": ["172.16.0.2/32"],
            "peer_public_key": "pub"}
    node = _node("n1")
    v6 = warp_wg.build_line_config(prof, 1110, node, "162.159.192.1:2408", family="v6")
    v4 = warp_wg.build_line_config(prof, 1110, node, "162.159.192.1:2408", family="v4")
    assert v6["dns"]["strategy"] == "prefer_ipv6"
    assert v4["dns"]["strategy"] == "prefer_ipv4"


def test_generated_config_passes_singbox_check(tmp_path):
    sb = cfg_mod.CFG["singbox"]["binary"]
    if not os.access(sb, os.X_OK):
        pytest.skip("sing-box 不可执行")
    prof = warp_wg.read_profile(_write(tmp_path / "p.conf", PROFILE))
    cfg = warp_wg.build_line_config(prof, 1110, _node("n1"), "162.159.192.1:2408")
    f = tmp_path / "line.json"
    f.write_text(json.dumps(cfg))
    r = subprocess.run([sb, "check", "-c", str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def _write(path: Path, text: str) -> Path:
    path.write_text(text)
    return path


def test_assign_nodes_spreads_across_hosts():
    nodes = [
        _node("a", "pq.aws48.yydjc.top"), _node("b", "pq.aws49.yydjc.top"),
        _node("c", "unamecf.xn--ghqu5fm27b67w.com"),
    ]
    picked = warp_wg.assign_nodes(nodes, 2)
    assert len(picked) == 2
    # 同主机不同端口不算多样性：首选必须来自不同分组
    assert warp_wg.node_group(picked[0]) != warp_wg.node_group(picked[1])


def test_assign_nodes_rejects_short_pool():
    with pytest.raises(SystemExit):
        warp_wg.assign_nodes([_node("a", "a.example.com")], 2)


def test_rotate_switches_node_then_restarts(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"lines": {
        "WARP-WG-1": {"unit": "warp-wg-1.service", "port": 1110,
                      "family": "v4",
                      "node": "pq.aws48.yydjc.top:443-vl",
                      "rotation": ["pq.aws48.yydjc.top:443-vl",
                                   "unamecf.xn--x.com:443-vl"]}}}))
    pool = [_node("pq.aws48.yydjc.top:443-vl", "pq.aws48.yydjc.top"),
            _node("unamecf.xn--x.com:443-vl", "unamecf.xn--x.com")]
    calls = []
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: pool)
    monkeypatch.setattr(warp_wg, "write_line",
                        lambda i, n, **kw: calls.append(("write", n["tag"])))
    monkeypatch.setattr(warp_wg, "_run", lambda argv: calls.append(("run", argv[-1])) or "")

    warp_wg.rotate(1)

    assert calls[0][0] == "write" and calls[0][1] != "pq.aws48.yydjc.top:443-vl"
    # 先写配置再重启：顺序反了会在旧配置上白重启一次
    assert calls[1] == ("run", "warp-wg-1.service")
    saved = json.loads(state.read_text())["lines"]["WARP-WG-1"]["node"]
    assert saved == calls[0][1]


def test_count_env_drives_members_and_names(monkeypatch):
    """WARP_WG_COUNT 是唯一开关：>0 时 tag/端口/单元名三处必须一致。"""
    monkeypatch.setenv("WARP_WG_COUNT", "3")
    cfg = importlib.reload(cfg_mod)
    try:
        wg = cfg.CFG["warp"]["wg"]
        assert wg["enabled"] is True and wg["count"] == 3
        added = [m for m in cfg.CFG["warp"]["members"] if m.get("kind") == "wg"]
        assert [m["tag"] for m in added] == ["WARP-WG-1", "WARP-WG-2", "WARP-WG-3"]
        assert [m["port"] for m in added] == [1110, 1111, 1112]
        assert added[0]["service"] == "warp-wg-1.service"
    finally:
        monkeypatch.delenv("WARP_WG_COUNT", raising=False)
        importlib.reload(cfg_mod)


def test_families_env_drives_channels_and_home_nodes(monkeypatch):
    """WARP_WG_FAMILIES × WARP_WG_NODES 定义拓扑：每节点 per 条渠道。"""
    monkeypatch.delenv("WARP_WG_COUNT", raising=False)
    monkeypatch.setenv("WARP_WG_FAMILIES", "v4,v6,v6,v6")
    monkeypatch.setenv("WARP_WG_NODES", "2")
    cfg = importlib.reload(cfg_mod)
    try:
        wg = cfg.CFG["warp"]["wg"]
        assert wg["count"] == 8 and wg["per_node"] == 4 and wg["home_nodes"] == 2
        added = [m for m in cfg.CFG["warp"]["members"] if m.get("kind") == "wg"]
        assert [m["family"] for m in added] == ["v4", "v6", "v6", "v6"] * 2
        assert [m["home_group"] for m in added] == [0] * 4 + [1] * 4
        assert [m["port"] for m in added][-1] == 1117
    finally:
        monkeypatch.delenv("WARP_WG_FAMILIES", raising=False)
        monkeypatch.delenv("WARP_WG_NODES", raising=False)
        importlib.reload(cfg_mod)


def test_region_key_prefers_measured_colo(monkeypatch):
    """同 colo 的主机名不同也要并成一组：aws48/aws49 都是 NRT。"""
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {
        "a": {"colo": "NRT"}, "b": {"colo": "NRT"}, "c": {"colo": "SIN"},
    })
    assert warp_wg.region_key(_node("a")) == warp_wg.region_key(_node("b"))
    assert warp_wg.region_key(_node("a")) != warp_wg.region_key(_node("c"))
    # 没有实测数据时退回主机名分组，不能让键变成空串把池子并成一组
    assert warp_wg.region_key(_node("d", "pq.us01.yydjc.top")) == "pq.us01"


def test_count_zero_keeps_members_untouched(monkeypatch):
    monkeypatch.delenv("WARP_WG_COUNT", raising=False)
    cfg = importlib.reload(cfg_mod)
    try:
        assert cfg.CFG["warp"]["wg"]["enabled"] is False
        assert not [m for m in cfg.CFG["warp"]["members"] if m.get("kind") == "wg"]
    finally:
        importlib.reload(cfg_mod)


def test_path_helpers_return_paths():
    """config.PROJECT_DIR 是 str，路径拼接必须显式转 Path（曾因此 apply 崩溃）。"""
    assert isinstance(warp_wg.line_dir(1), Path)
    assert isinstance(warp_wg.state_path(), Path)
    assert warp_wg.line_dir(3).name == "line3"


@pytest.mark.parametrize("failure", ["write_line", "publish", "state"])
def test_apply_rolls_back_all_published_files_on_failure(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 2})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    pool = [_node("a", "a.example.com"), _node("b", "b.example.com")]
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: pool)
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)

    original_write_json = warp_wg.write_json
    main_outbounds = tmp_path / ".warp" / "warp-outbound.json"
    state_file = warp_wg.state_path()
    for i in (1, 2):
        d = warp_wg.line_dir(i)
        d.mkdir(parents=True, exist_ok=True)
        (d / "profile.conf").write_text(PROFILE)
        original_write_json(str(d / "singbox.json"), {"old_line": i},
                            mode=0o600, indent=2)
    original_write_json(str(main_outbounds), {"generation": "old"},
                        mode=0o600, indent=2)
    original_write_json(str(state_file), {"generation": "old"},
                        mode=0o600, indent=2)

    original_write_line = warp_wg.write_line

    def write_line_then_maybe_fail(i, node, **kwargs):
        result = original_write_line(i, node, **kwargs)
        if failure == "write_line" and i == 2:
            raise RuntimeError("injected write_line failure")
        return result

    def refresh_then_maybe_fail():
        original_write_json(str(main_outbounds), {"generation": "new"},
                            mode=0o600, indent=2)
        if failure == "publish":
            raise RuntimeError("injected publish failure")

    def write_json_then_maybe_fail(path, *args, **kwargs):
        result = original_write_json(path, *args, **kwargs)
        if failure == "state" and Path(path) == state_file:
            raise RuntimeError("injected state post-replace failure")
        return result

    monkeypatch.setattr(warp_wg, "write_line", write_line_then_maybe_fail)
    monkeypatch.setattr(warp_wg, "refresh_main_outbounds", refresh_then_maybe_fail)
    monkeypatch.setattr(warp_wg, "write_json", write_json_then_maybe_fail)

    with pytest.raises(RuntimeError, match="injected"):
        warp_wg.apply(count=2)

    for i in (1, 2):
        saved = json.loads((warp_wg.line_dir(i) / "singbox.json").read_text())
        assert saved == {"old_line": i}
    assert json.loads(main_outbounds.read_text()) == {"generation": "old"}
    assert json.loads(state_file.read_text()) == {"generation": "old"}
    assert not list(tmp_path.rglob(".*.rollback-*"))


def test_apply_writes_line_configs_and_state(tmp_path, monkeypatch):
    """端到端：注册 → 选节点 → 写每线配置 → 刷新主出站 → 写状态。"""
    sb = cfg_mod.CFG["singbox"]["binary"]
    if not os.access(sb, os.X_OK):
        pytest.skip("sing-box 不可执行")

    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    pool = [_node("a", "pq.aws48.yydjc.top"), _node("b", "unamecf.xn--x.com")]
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: pool)
    monkeypatch.setattr(warp_wg, "refresh_main_outbounds", lambda: None)

    def fake_register(i, force=False, on_registration_started=None):
        d = warp_wg.line_dir(i)
        d.mkdir(parents=True, exist_ok=True)
        if on_registration_started:
            on_registration_started(i)
        (d / "profile.conf").write_text(PROFILE)

    monkeypatch.setattr(warp_wg, "register_line", fake_register)

    st = warp_wg.apply(count=2)

    for i in (1, 2):
        d = warp_wg.line_dir(i)
        cfg = json.loads((d / "singbox.json").read_text())
        assert cfg["inbounds"][0]["listen_port"] == 1110 + i - 1
        assert cfg["endpoints"][0]["detour"] == cfg["outbounds"][0]["tag"]
        r = subprocess.run([sb, "check", "-c", str(d / "singbox.json")],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stderr
    saved = json.loads(warp_wg.state_path().read_text())["lines"]
    assert [saved[f"WARP-WG-{i}"]["port"] for i in (1, 2)] == [1110, 1111]
    assert st["lines"]["WARP-WG-1"]["node"] in ("a", "b")
    assert st["lines"]["WARP-WG-1"]["family"] == "v6"
    assert len(st["lines"]["WARP-WG-1"]["rotation"]) == 2


def test_apply_rejects_short_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a", "a.example.com")])

    def fake_register(i, force=False, on_registration_started=None):
        d = warp_wg.line_dir(i)
        d.mkdir(parents=True, exist_ok=True)
        if on_registration_started:
            on_registration_started(i)
        (d / "profile.conf").write_text(PROFILE)

    monkeypatch.setattr(warp_wg, "register_line", fake_register)
    with pytest.raises(SystemExit):
        warp_wg.apply(count=2)


def test_apply_rejects_short_block_plan_before_publishing(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    pool = [_node("a"), _node("b")]
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: pool)
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: True)
    monkeypatch.setattr(warp_wg.blocks, "load_map", lambda: {
        "a": {"carrier": "warp-proxy"}, "b": {"carrier": "warp-proxy"},
    })
    monkeypatch.setattr(warp_wg.blocks, "channels", lambda *a, **k: [
        {"node": "a", "family": "v6"}, {"node": "b", "family": "v6"},
    ])
    monkeypatch.setattr(warp_wg.blocks, "plan_lines", lambda *a, **k: [
        {"node": "a", "family": "v6", "rotation": ["a"]},
    ])
    writes = []
    monkeypatch.setattr(warp_wg, "write_line", lambda *a, **k: writes.append(a))
    monkeypatch.setattr(warp_wg, "refresh_main_outbounds", lambda: pytest.fail("must not publish"))

    registered = []

    def fake_register(i, force=False, on_registration_started=None):
        registered.append(i)
        d = warp_wg.line_dir(i)
        d.mkdir(parents=True, exist_ok=True)
        if on_registration_started:
            on_registration_started(i)
        (d / "profile.conf").write_text(PROFILE)

    monkeypatch.setattr(warp_wg, "register_line", fake_register)
    with pytest.raises(SystemExit, match="拒绝部分 apply"):
        warp_wg.apply(count=2)

    assert registered == []
    assert writes == []
    assert not warp_wg.state_path().exists()
    assert not (tmp_path / ".warp" / "wglines").exists()


def test_rebind_serializes_concurrent_state_updates(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"lines": {
        "WARP-WG-1": {"unit": "warp-wg-1.service", "port": 1110,
                      "family": "v6", "node": "a", "rotation": ["a", "c"]},
        "WARP-WG-2": {"unit": "warp-wg-2.service", "port": 1111,
                      "family": "v6", "node": "b", "rotation": ["b", "d"]},
    }}))
    pool = [_node("a"), _node("b"), _node("c"), _node("d")]
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: pool)
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg, "write_line", lambda *a, **k: time.sleep(0.03))

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(warp_wg.rebind, (1, 2)))

    saved = json.loads(state.read_text())["lines"]
    assert results == ["c", "d"] or results == ["d", "c"]
    assert saved["WARP-WG-1"]["node"] == "c"
    assert saved["WARP-WG-2"]["node"] == "d"


def test_rebind_serializes_cross_process_state_updates(tmp_path, monkeypatch):
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("requires POSIX fork semantics")
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"lines": {
        "WARP-WG-1": {"unit": "warp-wg-1.service", "port": 1110,
                      "family": "v6", "node": "a", "rotation": ["a", "c"]},
        "WARP-WG-2": {"unit": "warp-wg-2.service", "port": 1111,
                      "family": "v6", "node": "b", "rotation": ["b", "d"]},
    }}))
    pool = [_node("a"), _node("b"), _node("c"), _node("d")]
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: pool)
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg, "write_line", lambda *a, **k: time.sleep(0.05))

    ctx = multiprocessing.get_context("fork")
    results = ctx.Queue()

    def run_rebind(i):
        try:
            results.put(warp_wg.rebind(i))
        except BaseException as exc:
            results.put(("error", repr(exc)))
            raise

    workers = [ctx.Process(target=run_rebind, args=(i,)) for i in (1, 2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(10)
        assert not worker.is_alive(), "rebind child timed out (possible lock deadlock)"
        assert worker.exitcode == 0

    returned = [results.get(timeout=2) for _ in workers]
    saved = json.loads(state.read_text())["lines"]
    assert sorted(returned) == ["c", "d"]
    assert saved["WARP-WG-1"]["node"] == "c"
    assert saved["WARP-WG-2"]["node"] == "d"


def test_apply_calls_are_serialized_without_locking_dry_run(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    active = 0
    max_active = 0

    def fake_apply(*args):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        time.sleep(0.03)
        active -= 1
        return {"ok": True}

    monkeypatch.setattr(warp_wg, "_apply_unlocked", fake_apply)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: warp_wg.apply(count=1), (1, 2)))
    assert results == [{"ok": True}, {"ok": True}]
    assert max_active == 1
    assert (tmp_path / ".warp" / "warp_wg_apply.lock").exists()

    shutil.rmtree(tmp_path / ".warp")
    assert warp_wg.apply(count=1, dry_run=True) == {"ok": True}
    assert not (tmp_path / ".warp").exists()


def test_apply_dry_run_does_not_create_state_lock_or_files(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a"), _node("b")])
    monkeypatch.setattr(warp_wg, "register_line", lambda *a, **k: pytest.fail("dry-run registered"))
    monkeypatch.setattr(warp_wg, "write_line", lambda *a, **k: pytest.fail("dry-run wrote config"))
    monkeypatch.setattr(warp_wg, "refresh_main_outbounds", lambda: pytest.fail("dry-run published"))

    result = warp_wg.apply(count=2, dry_run=True)

    assert len(result["lines"]) == 2
    assert not (tmp_path / ".warp").exists()


def test_apply_reports_registered_devices_after_publication_failure(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 1})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    pool = [_node("a", "a.example.com")]
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: pool)
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)

    def fake_register(i, force=False, on_registration_started=None):
        d = warp_wg.line_dir(i)
        d.mkdir(parents=True, exist_ok=True)
        if on_registration_started:
            on_registration_started(i)
        (d / "profile.conf").write_text(PROFILE)

    monkeypatch.setattr(warp_wg, "register_line", fake_register)
    def fail_write_line(*args, **kwargs):
        raise RuntimeError("injected publish failure")

    monkeypatch.setattr(warp_wg, "write_line", fail_write_line)
    monkeypatch.setattr(
        warp_wg, "refresh_main_outbounds",
        lambda: pytest.fail("publication should fail before main outbound refresh"),
    )

    with pytest.raises(RuntimeError, match="injected publish failure"):
        warp_wg.apply(count=1)

    captured = capsys.readouterr()
    assert "WARP-WG-1" in captured.err
    assert "本地目录已保留" in captured.err
    assert (warp_wg.line_dir(1) / "profile.conf").is_file()
    assert not (warp_wg.line_dir(1) / "singbox.json").exists()


def test_apply_preserves_account_after_registration_command_failure(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 1})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a", "a.example.com")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)

    def failed_register(i, force=False, on_registration_started=None):
        d = warp_wg.line_dir(i)
        d.mkdir(parents=True, exist_ok=True)
        (d / "account.toml").write_text("possibly-registered")
        raise RuntimeError("injected wgcf generate failure")

    monkeypatch.setattr(warp_wg, "register_line", failed_register)

    with pytest.raises(SystemExit, match="注册/profile 生成失败"):
        warp_wg.apply(count=1)

    captured = capsys.readouterr()
    assert "WARP-WG-1" in captured.err
    assert "可能已注册" in captured.err
    account = warp_wg.line_dir(1) / "account.toml"
    assert account.read_text() == "possibly-registered"
    assert account.stat().st_mode & 0o777 == 0o600


def test_apply_preserves_account_when_registration_is_interrupted(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 1})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a", "a.example.com")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)

    def interrupted_register(i, force=False, on_registration_started=None):
        d = warp_wg.line_dir(i)
        d.mkdir(parents=True, exist_ok=True)
        (d / "account.toml").write_text("possibly-registered")
        raise KeyboardInterrupt()

    monkeypatch.setattr(warp_wg, "register_line", interrupted_register)

    with pytest.raises(KeyboardInterrupt):
        warp_wg.apply(count=1)

    captured = capsys.readouterr()
    assert "WARP-WG-1" in captured.err
    assert "可能已注册" in captured.err
    account = warp_wg.line_dir(1) / "account.toml"
    assert account.read_text() == "possibly-registered"
    assert account.stat().st_mode & 0o777 == 0o600


def test_apply_reports_registration_attempt_when_wgcf_fails_without_account_file(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 1, "wgcf_bin": "/bin/true"})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a", "a.example.com")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)

    def fail_register_command(argv):
        assert argv[1] == "register"
        raise RuntimeError("injected wgcf register command failure")

    monkeypatch.setattr(warp_wg, "_run", fail_register_command)

    with pytest.raises(SystemExit, match="注册结果可能已在 Cloudflare 侧生效"):
        warp_wg.apply(count=1)

    captured = capsys.readouterr()
    assert "WARP-WG-1" in captured.err
    assert "可能已注册" in captured.err
    assert warp_wg.line_dir(1).is_dir()
    assert not (warp_wg.line_dir(1) / "account.toml").exists()


def test_register_line_protects_credentials_before_generate(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    warp_root = tmp_path / ".warp"
    line_root = warp_root / "wglines"
    line_root.mkdir(parents=True)
    warp_root.chmod(0o777)
    line_root.chmod(0o777)
    wg = dict(warp_wg._wg())
    wg["wgcf_bin"] = "/bin/true"
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    events = []

    def fake_register(wgcf, account, tag):
        assert account.parent.stat().st_mode & 0o777 == 0o700
        account.write_text("secret")
        account.chmod(0o644)  # Simulate wgcf's default creation mode.
        events.append("register")

    def fake_run(argv):
        account = warp_wg.line_dir(1) / "account.toml"
        assert account.stat().st_mode & 0o777 == 0o600
        assert warp_wg.line_dir(1).stat().st_mode & 0o777 == 0o700
        events.append("generate")
        (warp_wg.line_dir(1) / "profile.conf").write_text(PROFILE)
        return ""

    monkeypatch.setattr(warp_wg, "_register_with_backoff", fake_register)
    monkeypatch.setattr(warp_wg, "_run", fake_run)

    warp_wg.register_line(1, on_registration_started=lambda i: events.append("callback"))

    assert events == ["callback", "register", "generate"]
    assert (tmp_path / ".warp").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / ".warp" / "wglines").stat().st_mode & 0o777 == 0o700
    assert warp_wg.line_dir(1).stat().st_mode & 0o777 == 0o700
    assert (warp_wg.line_dir(1) / "account.toml").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("filename,label", [
    ("account.toml", "WARP account"),
    ("profile.conf", "WARP profile"),
])
def test_register_line_rejects_symlink_metadata(tmp_path, monkeypatch, filename, label):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    wg = dict(warp_wg._wg())
    wg["wgcf_bin"] = "/bin/true"
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    line_dir = warp_wg.line_dir(1)
    line_dir.mkdir(parents=True)
    external = tmp_path / "external-secret"
    external.write_text("external")
    external.chmod(0o644)
    (line_dir / filename).symlink_to(external)

    with pytest.raises(RuntimeError, match=label):
        warp_wg.register_line(1)

    assert external.read_text() == "external"
    assert external.stat().st_mode & 0o777 == 0o644


def test_apply_rejects_symlink_profile_instead_of_skipping_registration(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 1})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a", "a.example.com")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)

    line_dir = warp_wg.line_dir(1)
    line_dir.mkdir(parents=True)
    external = tmp_path / "external-profile"
    external.write_text("not a WG profile")
    external.chmod(0o644)
    (line_dir / "profile.conf").symlink_to(external)
    monkeypatch.setattr(
        warp_wg, "register_line",
        lambda *a, **k: pytest.fail("must reject symlink before registration"),
    )

    with pytest.raises(RuntimeError, match="WARP profile"):
        warp_wg.apply(count=1)

    assert external.read_text() == "not a WG profile"
    assert external.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("symlink_component", ["wglines", "line1"])
def test_apply_rejects_symlinked_line_directory_components(
    tmp_path, monkeypatch, symlink_component
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 1})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a", "a.example.com")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)

    outside = tmp_path / "outside" / "line1"
    outside.mkdir(parents=True)
    (outside / "profile.conf").write_text(PROFILE)
    (outside / "account.toml").write_text("external account")
    warp_root = tmp_path / ".warp"
    warp_root.mkdir()
    if symlink_component == "wglines":
        (warp_root / "wglines").symlink_to(outside.parent, target_is_directory=True)
    else:
        line_parent = warp_root / "wglines"
        line_parent.mkdir()
        (line_parent / "line1").symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(
        warp_wg, "register_line",
        lambda *a, **k: pytest.fail("must reject directory symlink before registration"),
    )
    with pytest.raises(RuntimeError, match="symlink/非目录"):
        warp_wg.apply(count=1)

    assert (outside / "profile.conf").read_text() == PROFILE
    assert (outside / "account.toml").read_text() == "external account"
    assert (outside / "profile.conf").stat().st_mode & 0o777 == 0o644
    assert (outside / "account.toml").stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("racer", ["directory", "symlink"])
def test_line_directory_open_revalidates_file_exists_race(
    tmp_path, monkeypatch, racer
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    real_mkdir = warp_wg.os.mkdir

    def racing_mkdir(name, mode=0o777, *, dir_fd=None):
        if name == "wglines":
            if racer == "directory":
                real_mkdir(name, mode=mode, dir_fd=dir_fd)
            else:
                os.symlink(outside, name, dir_fd=dir_fd)
            raise FileExistsError(name)
        return real_mkdir(name, mode=mode, dir_fd=dir_fd)

    monkeypatch.setattr(warp_wg.os, "mkdir", racing_mkdir)
    path = warp_wg.line_dir(1)
    if racer == "directory":
        assert warp_wg._line_directory_exists(path, create=True)
        assert path.is_dir() and not path.is_symlink()
    else:
        with pytest.raises(RuntimeError, match="symlink/非目录"):
            warp_wg._line_directory_exists(path, create=True)
        assert (tmp_path / ".warp" / "wglines").is_symlink()


def _prepare_existing_wg_line_with_open_directories(tmp_path):
    warp_root = tmp_path / ".warp"
    lines_root = warp_root / "wglines"
    line = lines_root / "line1"
    line.mkdir(parents=True)
    (line / "profile.conf").write_text(PROFILE)
    (line / "account.toml").write_text("account")
    for directory in (warp_root, lines_root, line):
        directory.chmod(0o777)
    return warp_root, lines_root, line


def test_apply_secures_existing_wg_directory_chain(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 1})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a", "a.example.com")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)
    monkeypatch.setattr(warp_wg, "write_line", lambda *a, **k: None)
    monkeypatch.setattr(warp_wg, "refresh_main_outbounds", lambda: None)

    warp_root, lines_root, line = _prepare_existing_wg_line_with_open_directories(tmp_path)
    warp_wg.apply(count=1)

    assert warp_root.stat().st_mode & 0o777 == 0o700
    assert lines_root.stat().st_mode & 0o777 == 0o700
    assert line.stat().st_mode & 0o777 == 0o700
    assert (line / "account.toml").stat().st_mode & 0o777 == 0o600
    assert (line / "profile.conf").stat().st_mode & 0o777 == 0o600


def test_dry_run_does_not_tighten_existing_wg_directories(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 1})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a", "a.example.com")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)

    warp_root, lines_root, line = _prepare_existing_wg_line_with_open_directories(tmp_path)
    warp_wg.apply(count=1, dry_run=True)

    for directory in (warp_root, lines_root, line):
        assert directory.stat().st_mode & 0o777 == 0o777
    assert (line / "account.toml").stat().st_mode & 0o777 == 0o644
    assert (line / "profile.conf").stat().st_mode & 0o777 == 0o644
    assert not (warp_root / "warp_wg_apply.lock").exists()


@pytest.mark.parametrize(
    "lock_context,lock_name",
    [
        (warp_wg._apply_lock, "warp_wg_apply.lock"),
        (warp_wg._state_lock, "warp_wg_state.json.lock"),
    ],
)
def test_wg_lock_rejects_symlinked_warp_directory(
    tmp_path, monkeypatch, lock_context, lock_name
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / ".warp").symlink_to(outside, target_is_directory=True)

    with pytest.raises(RuntimeError, match="symlink/非目录"):
        with lock_context():
            pass

    assert not (outside / lock_name).exists()


@pytest.mark.parametrize(
    "lock_context,lock_name",
    [
        (warp_wg._apply_lock, "warp_wg_apply.lock"),
        (warp_wg._state_lock, "warp_wg_state.json.lock"),
    ],
)
def test_wg_lock_rejects_symlinked_lock_file_without_chmod_target(
    tmp_path, monkeypatch, lock_context, lock_name
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    warp_root = tmp_path / ".warp"
    warp_root.mkdir(mode=0o700)
    external = tmp_path / "external-lock-target"
    external.write_text("do not chmod")
    external.chmod(0o644)
    (warp_root / lock_name).symlink_to(external)

    with pytest.raises(RuntimeError, match="不安全的锁文件"):
        with lock_context():
            pass

    assert external.read_text() == "do not chmod"
    assert external.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize(
    "lock_context,lock_name",
    [
        (warp_wg._apply_lock, "warp_wg_apply.lock"),
        (warp_wg._state_lock, "warp_wg_state.json.lock"),
    ],
)
def test_wg_lock_rejects_hardlinked_lock_file(
    tmp_path, monkeypatch, lock_context, lock_name
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    warp_root = tmp_path / ".warp"
    warp_root.mkdir(mode=0o700)
    external = tmp_path / "external-lock-target"
    external.write_text("do not chmod")
    (warp_root / lock_name).hardlink_to(external)

    with pytest.raises(RuntimeError, match="多硬链接"):
        with lock_context():
            pass

    assert external.read_text() == "do not chmod"
    assert external.stat().st_mode & 0o777 == 0o644


def test_file_lock_closes_directory_fd_if_lock_fd_close_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    real_open = os.open
    real_close = os.close
    real_open_project_directory = warp_wg._open_project_directory
    opened = {}
    closed = []

    def track_directory_open(*args, **kwargs):
        fd = real_open_project_directory(*args, **kwargs)
        opened["dir_fd"] = fd
        return fd

    def track_open(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        if str(path).endswith("/warp_wg_apply.lock"):
            opened["lock_fd"] = fd
        return fd

    def fail_lock_close(fd):
        if fd == opened.get("lock_fd"):
            raise OSError("injected lock fd close failure")
        result = real_close(fd)
        if fd == opened.get("dir_fd"):
            closed.append(fd)
        return result

    monkeypatch.setattr(warp_wg, "_open_project_directory", track_directory_open)
    monkeypatch.setattr(warp_wg.os, "open", track_open)
    monkeypatch.setattr(warp_wg.os, "close", fail_lock_close)

    try:
        with pytest.raises(OSError, match="injected lock fd close failure"):
            with warp_wg._apply_lock():
                pass
        assert opened["dir_fd"] in closed
    finally:
        # The injected close deliberately leaves the lock fd open.
        if "lock_fd" in opened:
            real_close(opened["lock_fd"])


def test_register_line_serializes_same_line_across_processes(tmp_path, monkeypatch):
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("requires POSIX fork semantics")
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    wg = dict(warp_wg._wg())
    wg["wgcf_bin"] = "/bin/true"
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)

    ctx = multiprocessing.get_context("fork")
    register_calls = ctx.Value("i", 0)
    lock_attempts = ctx.Value("i", 0)
    start = ctx.Event()
    second_lock_attempted = ctx.Event()
    register_entered = ctx.Event()
    release_register = ctx.Event()
    results = ctx.Queue()
    original_file_lock = warp_wg._file_lock

    @contextmanager
    def observed_file_lock(name):
        if name == "warp_wg_register_line_1.lock":
            with lock_attempts.get_lock():
                lock_attempts.value += 1
                if lock_attempts.value == 2:
                    second_lock_attempted.set()
        with original_file_lock(name):
            yield

    monkeypatch.setattr(warp_wg, "_file_lock", observed_file_lock)

    def fake_register(wgcf, account, tag):
        with register_calls.get_lock():
            register_calls.value += 1
        register_entered.set()
        if not release_register.wait(5):
            raise RuntimeError("test registration release timed out")
        account.write_text("account")

    def fake_run(argv):
        Path(argv[-1]).write_text(PROFILE)
        return ""

    monkeypatch.setattr(warp_wg, "_register_with_backoff", fake_register)
    monkeypatch.setattr(warp_wg, "_run", fake_run)

    def worker():
        try:
            start.wait(5)
            warp_wg.register_line(1)
            results.put("ok")
        except BaseException as exc:
            results.put(("error", repr(exc)))
            raise

    workers = [ctx.Process(target=worker) for _ in range(2)]
    try:
        for worker_process in workers:
            worker_process.start()
        start.set()
        assert register_entered.wait(5), "first registration did not enter"
        assert second_lock_attempted.wait(5), "second process never attempted the line lock"
        lock_path = tmp_path / ".warp" / "warp_wg_register_line_1.lock"
        probe_fd = os.open(lock_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe_fd)
    finally:
        release_register.set()
        for worker_process in workers:
            worker_process.join(10)
            if worker_process.is_alive():
                worker_process.terminate()
                worker_process.join(2)
            assert worker_process.exitcode == 0

    assert [results.get(timeout=2) for _ in workers] == ["ok", "ok"]
    assert lock_attempts.value == 2
    assert register_calls.value == 1
    assert (warp_wg.line_dir(1) / "account.toml").stat().st_mode & 0o777 == 0o600
    assert (warp_wg.line_dir(1) / "profile.conf").stat().st_mode & 0o777 == 0o600


def test_apply_refuses_stale_state_after_concurrent_rebind(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / ".warp" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"lines": {"WARP-WG-1": {"node": "before"}},
                                 "updated": 1}))
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 1})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)
    monkeypatch.setattr(
        warp_wg, "write_line",
        lambda *a, **k: pytest.fail("stale apply must not publish line config"),
    )
    monkeypatch.setattr(
        warp_wg, "refresh_main_outbounds",
        lambda: pytest.fail("stale apply must not publish main outbounds"),
    )

    def concurrent_register(i, force=False, on_registration_started=None):
        if on_registration_started:
            on_registration_started(i)
        d = warp_wg.line_dir(i)
        d.mkdir(parents=True, exist_ok=True)
        (d / "account.toml").write_text("account")
        (d / "profile.conf").write_text(PROFILE)
        with warp_wg._state_lock():
            warp_wg.write_json(
                str(state),
                {"lines": {"WARP-WG-1": {"node": "rebound"}}, "updated": 2},
                mode=0o600,
            )

    monkeypatch.setattr(warp_wg, "register_line", concurrent_register)

    with pytest.raises(RuntimeError, match="state changed during apply"):
        warp_wg.apply(count=1)

    assert json.loads(state.read_text())["lines"]["WARP-WG-1"]["node"] == "rebound"
    assert "WARP-WG-1" in capsys.readouterr().err


def test_apply_reports_registered_devices_when_later_path_preflight_fails(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6", "v6"], "home_nodes": 1})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)

    line_parent = warp_wg.line_dir(1).parent
    line_parent.mkdir(parents=True)
    outside = tmp_path / "outside-line"
    outside.mkdir()
    warp_wg.line_dir(2).symlink_to(outside, target_is_directory=True)

    def register_first_line(i, force=False, on_registration_started=None):
        if on_registration_started:
            on_registration_started(i)
        d = warp_wg.line_dir(i)
        d.mkdir(parents=True, exist_ok=True)
        (d / "account.toml").write_text("account")
        (d / "profile.conf").write_text(PROFILE)

    monkeypatch.setattr(warp_wg, "register_line", register_first_line)

    with pytest.raises(RuntimeError, match="symlink/非目录"):
        warp_wg.apply(count=2)

    captured = capsys.readouterr()
    assert "WARP-WG-1" in captured.err
    assert "可能已注册" in captured.err
    assert (warp_wg.line_dir(1) / "account.toml").exists()


def test_apply_lock_serializes_cross_process_holders(tmp_path, monkeypatch):
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("requires POSIX fork semantics")
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    ctx = multiprocessing.get_context("fork")
    held = ctx.Event()
    release = ctx.Event()
    results = ctx.Queue()

    def hold_apply_lock():
        with warp_wg._apply_lock():
            held.set()
            if not release.wait(5):
                raise RuntimeError("apply lock release timed out")
            results.put("released")

    worker = ctx.Process(target=hold_apply_lock)
    worker.start()
    try:
        assert held.wait(5), "child did not acquire apply lock"
        lock_path = tmp_path / ".warp" / "warp_wg_apply.lock"
        probe_fd = os.open(lock_path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(probe_fd)
    finally:
        release.set()
        worker.join(10)
        if worker.is_alive():
            worker.terminate()
            worker.join(2)
    assert worker.exitcode == 0
    assert results.get(timeout=2) == "released"


@pytest.mark.parametrize("filename,label", [
    ("account.toml", "WARP account"),
    ("profile.conf", "WARP profile"),
])
def test_register_line_rejects_hardlinked_credentials(tmp_path, monkeypatch, filename, label):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    wg = dict(warp_wg._wg())
    wg["wgcf_bin"] = "/bin/true"
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    d = warp_wg.line_dir(1)
    d.mkdir(parents=True)
    external = tmp_path / "external-credential"
    external.write_text("secret")
    external.chmod(0o644)
    os.link(external, d / filename)

    with pytest.raises(RuntimeError, match="多硬链接"):
        warp_wg.register_line(1)

    assert external.read_text() == "secret"
    assert external.stat().st_mode & 0o777 == 0o644


@pytest.mark.parametrize("filename,label", [
    ("account.toml", "WARP account"),
    ("profile.conf", "WARP profile"),
])
def test_register_line_rejects_fifo_credential_without_blocking(
    tmp_path, monkeypatch, filename, label
):
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("requires POSIX fork semantics")
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    wg = dict(warp_wg._wg())
    wg["wgcf_bin"] = "/bin/true"
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    d = warp_wg.line_dir(1)
    d.mkdir(parents=True)
    os.mkfifo(d / filename)

    ctx = multiprocessing.get_context("fork")
    results = ctx.Queue()

    def worker():
        try:
            warp_wg.register_line(1)
        except RuntimeError as exc:
            results.put(("rejected", str(exc)))
            return
        results.put(("accepted", ""))

    process = ctx.Process(target=worker)
    process.start()
    process.join(3)
    if process.is_alive():
        process.terminate()
        process.join(2)
        pytest.fail("register_line blocked while opening a FIFO credential")
    assert process.exitcode == 0
    result, message = results.get(timeout=2)
    assert result == "rejected"
    assert label in message
    assert (d / filename).is_fifo()


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_read_state_rejects_unsafe_state_file_without_blocking(
    tmp_path, monkeypatch, kind
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / ".warp" / "state.json"
    state.parent.mkdir()
    external = tmp_path / "external-state.json"
    external.write_text(json.dumps({"lines": {"WARP-WG-1": {"node": "external"}}}))
    external_mode = external.stat().st_mode & 0o777
    if kind == "symlink":
        state.symlink_to(external)
    elif kind == "hardlink":
        os.link(external, state)
    else:
        os.mkfifo(state)
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)

    if kind == "fifo":
        if "fork" not in multiprocessing.get_all_start_methods():
            pytest.skip("requires POSIX fork semantics")
        ctx = multiprocessing.get_context("fork")
        results = ctx.Queue()

        def worker():
            try:
                warp_wg._read_state()
            except RuntimeError as exc:
                results.put(("rejected", str(exc)))
                return
            results.put(("accepted", ""))

        process = ctx.Process(target=worker)
        process.start()
        process.join(3)
        if process.is_alive():
            process.terminate()
            process.join(2)
            pytest.fail("_read_state blocked while opening a FIFO state file")
        assert process.exitcode == 0
        result, message = results.get(timeout=2)
        assert result == "rejected"
        assert "WG state" in message
        assert state.is_fifo()
    else:
        with pytest.raises(RuntimeError, match="WG state"):
            warp_wg._read_state()
        assert json.loads(external.read_text())["lines"]["WARP-WG-1"]["node"] == "external"
        assert external.stat().st_mode & 0o777 == external_mode


def test_read_state_rejects_symlinked_warp_parent(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    state = outside / "state.json"
    state.write_text(json.dumps({"lines": {"WARP-WG-1": {"node": "external"}}}))
    (tmp_path / ".warp").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(warp_wg, "state_path", lambda: tmp_path / ".warp" / "state.json")

    with pytest.raises(RuntimeError, match="symlink/非目录"):
        warp_wg._read_state()

    assert json.loads(state.read_text())["lines"]["WARP-WG-1"]["node"] == "external"


def test_apply_refuses_cross_process_state_change_during_registration(
    tmp_path, monkeypatch
):
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("requires POSIX fork semantics")
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / ".warp" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"lines": {"WARP-WG-1": {"node": "before"}},
                                 "updated": 1}))
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)
    wg = dict(warp_wg._wg())
    wg.update({"families": ["v6"], "home_nodes": 1})
    monkeypatch.setattr(warp_wg, "_wg", lambda: wg)
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("a")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(warp_wg, "load_colo_map", lambda: {})
    monkeypatch.setattr(warp_wg.blocks, "enabled", lambda cfg: False)
    monkeypatch.setattr(
        warp_wg, "write_line",
        lambda *a, **k: pytest.fail("stale apply must not publish line config"),
    )
    monkeypatch.setattr(
        warp_wg, "refresh_main_outbounds",
        lambda: pytest.fail("stale apply must not publish main outbounds"),
    )

    ctx = multiprocessing.get_context("fork")
    registration_started = ctx.Event()
    release_registration = ctx.Event()
    results = ctx.Queue()

    def fake_register(i, force=False, on_registration_started=None):
        if on_registration_started:
            on_registration_started(i)
        d = warp_wg.line_dir(i)
        d.mkdir(parents=True, exist_ok=True)
        (d / "account.toml").write_text("account")
        (d / "profile.conf").write_text(PROFILE)
        registration_started.set()
        if not release_registration.wait(5):
            raise RuntimeError("test registration release timed out")

    monkeypatch.setattr(warp_wg, "register_line", fake_register)

    def apply_worker():
        try:
            warp_wg.apply(count=1)
            results.put(("accepted", ""))
        except RuntimeError as exc:
            results.put(("rejected", str(exc)))
        except BaseException as exc:
            results.put(("error", repr(exc)))
            raise

    def rebind_worker():
        try:
            if not registration_started.wait(5):
                raise RuntimeError("apply did not reach registration")
            with warp_wg._state_lock():
                warp_wg.write_json(
                    str(state),
                    {"lines": {"WARP-WG-1": {"node": "rebound"}}, "updated": 2},
                    mode=0o600,
                )
            results.put(("rebind-written", ""))
        except BaseException as exc:
            results.put(("rebind-error", repr(exc)))
            raise
        finally:
            release_registration.set()

    apply_process = ctx.Process(target=apply_worker)
    rebind_process = ctx.Process(target=rebind_worker)
    apply_process.start()
    rebind_process.start()
    apply_process.join(10)
    rebind_process.join(10)
    for process in (apply_process, rebind_process):
        if process.is_alive():
            process.terminate()
            process.join(2)
    assert apply_process.exitcode == 0
    assert rebind_process.exitcode == 0
    outcomes = [results.get(timeout=2) for _ in range(2)]
    assert ("rebind-written", "") in outcomes
    rejected = [message for result, message in outcomes if result == "rejected"]
    assert len(rejected) == 1
    assert "state changed during apply" in rejected[0]
    assert json.loads(state.read_text())["lines"]["WARP-WG-1"]["node"] == "rebound"


def test_daemon_wg_rehome_holds_state_lock_for_config_and_state(
    tmp_path, monkeypatch
):
    import daemon

    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / ".warp" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({
        "lines": {"WARP-WG-1": {"node": "before", "rotation": ["before", "target"]}},
        "updated": 1,
    }))
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)
    monkeypatch.setattr(daemon, "_warp_member", lambda tag: {
        "tag": tag, "kind": "wg", "index": 1, "family": "v6",
    })
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("target")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)

    original_state_lock = warp_wg._state_lock
    original_write_json = warp_wg.write_json
    lock_depth = {"value": 0}
    config_write_seen = {"value": False}
    state_write_seen = {"value": False}

    @contextmanager
    def observed_state_lock():
        with original_state_lock():
            lock_depth["value"] += 1
            try:
                yield
            finally:
                lock_depth["value"] -= 1

    def fake_write_line(index, node, family=None):
        assert lock_depth["value"] == 1
        config_write_seen["value"] = True

    def checked_write_json(path, *args, **kwargs):
        if Path(path) == state:
            assert lock_depth["value"] == 1
            state_write_seen["value"] = True
        return original_write_json(path, *args, **kwargs)

    monkeypatch.setattr(warp_wg, "_state_lock", observed_state_lock)
    monkeypatch.setattr(warp_wg, "write_line", fake_write_line)
    monkeypatch.setattr(warp_wg, "write_json", checked_write_json)

    assert daemon._rehome_one("WARP-WG-1", "target") == "ok"
    assert config_write_seen["value"]
    assert state_write_seen["value"]
    assert lock_depth["value"] == 0
    assert json.loads(state.read_text())["lines"]["WARP-WG-1"]["node"] == "target"


@pytest.mark.parametrize("directory_mode", ["0775", "0777"])
def test_read_state_rejects_group_or_other_writable_warp_directory(
    tmp_path, monkeypatch, directory_mode
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state_dir = tmp_path / ".warp"
    state_dir.mkdir()
    state_dir.chmod(int(directory_mode, 8))
    state = state_dir / "state.json"
    state.write_text(json.dumps({"lines": {"WARP-WG-1": {"node": "safe"}}}))
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)

    with pytest.raises(RuntimeError, match="group/other 可写"):
        warp_wg._read_state()

    assert state_dir.stat().st_mode & 0o777 == int(directory_mode, 8)


@pytest.mark.parametrize("state_mode", [0o600, 0o444])
def test_apply_state_snapshot_does_not_create_hardlink(
    tmp_path, monkeypatch, state_mode
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / ".warp" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"lines": {"WARP-WG-1": {"node": "before"}}}))
    state.chmod(state_mode)
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)
    original_inode = state.stat().st_ino

    snapshots = warp_wg._snapshot_files([state])
    try:
        assert state.stat().st_nlink == 1
        assert state.stat().st_ino == original_inode
        assert warp_wg._read_state()["lines"]["WARP-WG-1"]["node"] == "before"
        backup = snapshots[state]
        assert backup is not None
        assert backup.stat().st_ino != original_inode
        assert backup.stat().st_mode & 0o777 == state_mode
        assert json.loads(backup.read_text())["lines"]["WARP-WG-1"]["node"] == "before"
        warp_wg._restore_file_snapshots(snapshots)
        assert state.stat().st_mode & 0o777 == state_mode
        assert state.stat().st_nlink == 1
        assert warp_wg._read_state()["lines"]["WARP-WG-1"]["node"] == "before"
    finally:
        warp_wg._discard_file_snapshots(snapshots)


def test_state_snapshot_copy_failure_removes_partial_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / ".warp" / "state.json"
    state.parent.mkdir()
    original = json.dumps({"lines": {"WARP-WG-1": {"node": "before"}}})
    state.write_text(original)
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)

    def partial_copy(src, dst, follow_symlinks=True):
        Path(dst).write_text("partial snapshot")
        raise OSError("injected copy2 failure")

    monkeypatch.setattr(warp_wg.shutil, "copy2", partial_copy)
    with pytest.raises(OSError, match="injected copy2 failure"):
        warp_wg._snapshot_files([state])

    assert state.read_text() == original
    assert state.stat().st_nlink == 1
    assert not list(state.parent.glob(".state.json.rollback-*"))
    assert warp_wg._read_state()["lines"]["WARP-WG-1"]["node"] == "before"


def test_state_snapshot_restore_failure_preserves_recovery_copy(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / ".warp" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({"lines": {"WARP-WG-1": {"node": "before"}}}))
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)
    snapshots = warp_wg._snapshot_files([state])
    backup = snapshots[state]
    assert backup is not None
    original_replace = warp_wg.os.replace

    def fail_state_replace(src, dst):
        if Path(dst) == state:
            raise OSError("injected state restore failure")
        return original_replace(src, dst)

    monkeypatch.setattr(warp_wg.os, "replace", fail_state_replace)
    try:
        with pytest.raises(RuntimeError, match="apply 回滚需要核验"):
            warp_wg._restore_file_snapshots(snapshots)
        assert backup.is_file()
        assert json.loads(backup.read_text())["lines"]["WARP-WG-1"]["node"] == "before"
    finally:
        monkeypatch.setattr(warp_wg.os, "replace", original_replace)
        warp_wg._discard_file_snapshots(snapshots)


@pytest.mark.parametrize("state_kind", ["missing_file", "missing_tag", "invalid_record", "malformed_json"])
def test_daemon_wg_rehome_refuses_to_write_config_without_state_record(
    tmp_path, monkeypatch, state_kind
):
    import daemon

    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / ".warp" / "state.json"
    state.parent.mkdir()
    if state_kind == "missing_tag":
        state.write_text(json.dumps({"lines": {"OTHER": {"node": "before"}}}))
    elif state_kind == "invalid_record":
        state.write_text(json.dumps({"lines": {"WARP-WG-1": "invalid"}}))
    elif state_kind == "malformed_json":
        state.write_text("{not-json")
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)
    monkeypatch.setattr(daemon, "_warp_member", lambda tag: {
        "tag": tag, "kind": "wg", "index": 1, "family": "v6",
    })
    monkeypatch.setattr(warp_wg, "load_nodes", lambda: [_node("target")])
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    monkeypatch.setattr(
        warp_wg, "write_line",
        lambda *a, **k: pytest.fail("missing state must fail before line config write"),
    )

    assert daemon._rehome_one("WARP-WG-1", "target") == "err"
    if state_kind == "missing_file":
        assert not state.exists()
    elif state_kind == "missing_tag":
        assert "WARP-WG-1" not in json.loads(state.read_text())["lines"]
    elif state_kind == "invalid_record":
        assert json.loads(state.read_text())["lines"]["WARP-WG-1"] == "invalid"


def test_daemon_wg_rehome_initializes_state_for_new_backfill_line(
    tmp_path, monkeypatch
):
    import daemon

    monkeypatch.setattr(warp_wg, "PROJECT", tmp_path)
    state = tmp_path / ".warp" / "state.json"
    state.parent.mkdir()
    state.write_text(json.dumps({
        "lines": {"WARP-WG-BASE": {"node": "existing", "rotation": ["existing"]}},
        "updated": 1,
    }))
    monkeypatch.setattr(warp_wg, "state_path", lambda: state)
    monkeypatch.setattr(daemon, "_warp_member", lambda tag: {
        "tag": tag, "kind": "wg", "index": 2, "family": "v6",
        "backfill_for": "WARP-WG-BASE",
    })
    monkeypatch.setattr(
        warp_wg, "load_nodes",
        lambda: [_node("target"), _node("spare")],
    )
    monkeypatch.setattr(warp_wg, "udp_capable", lambda nodes, probe=False: nodes)
    writes = []
    monkeypatch.setattr(
        warp_wg, "write_line",
        lambda index, node, family=None: writes.append((index, node["tag"], family)),
    )

    assert daemon._rehome_one("WARP-WG-BACKFILL-2", "target") == "ok"

    st = json.loads(state.read_text())
    line = st["lines"]["WARP-WG-BACKFILL-2"]
    assert line["unit"] == warp_wg.unit_name(2)
    assert line["port"] == warp_wg._wg()["base_port"] + 1
    assert line["node"] == "target"
    assert line["home"] == "target"
    assert line["family"] == "v6"
    assert line["rotation"] == ["target", "spare"]
    assert line["rebind_ts"] > 0
    assert st["updated"] > 1
    assert writes == [(2, "target", "v6")]
