#!/usr/bin/env python3
"""P0 台账判断根因修复与 /64 零误封收敛回归测试。

覆盖 6 项核心场景：
  1) P0-3：标脏清空 probe_ok_ts，冷却过期后不再回档 1；超 TTL 陈旧 probe_ok_ts 不再给档 1；
  2) P0-1 层 1+2：同 /64 仅 1 个 /128 撞 429 时不休眠、不拉黑同段其他隧道、仅清旧 OK 缓存；
  3) P0-1 层 2：同 /64 观测窗内 2 个不同 /128 撞 429 时触发短休眠；
  4) P0-1 层 3：剔除软休眠 /64 后健康候选 < 6 时触发安全水位自动降级（冷优先、热垫后）；
  5) P0-2：_pick_healthy_slot 遇 stale_ok_pick 时优先返回非 stale 槽位，全 stale 时垫底返回；
  6) P1-2：transport 300s 标脏叠加在 rate429 60s 上时 expires_at >= block_release_ts（0 INV-1 违背）。
"""
import pytest

import config
import daemon
from asip import ledger_policy


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("WARP_IP_USED_FILE_PATH", str(tmp_path / "warp_ip_used.json"))
    monkeypatch.setenv("WARP_IP_HISTORY_FILE_PATH", str(tmp_path / "hist.jsonl"))
    monkeypatch.setattr(daemon, "_WARP_IP_USED", {})
    monkeypatch.setattr(daemon, "_WARP_LINE_STATE", {})
    monkeypatch.setattr(daemon, "_WARP_PROBE_SEEN", {})
    monkeypatch.setattr(daemon, "_PROBE_BLOCKED_AT", {})
    monkeypatch.setattr(daemon, "_WARP_REFRESHING", set())
    monkeypatch.setattr(daemon, "_PREFIX_429_HITS", {})
    monkeypatch.setattr(daemon, "_PREFIX_SOFT_REST", {})
    monkeypatch.setattr(daemon, "_LEDGER_ALLOW_EMPTY_WRITE", False)
    monkeypatch.setattr(daemon, "_LEDGER_SHADOW", dict(daemon._LEDGER_SHADOW_DEFAULTS))
    monkeypatch.setattr(daemon, "_LEDGER_SHADOW_FILE", str(tmp_path / "ledger_shadow.json"))
    monkeypatch.setattr(daemon, "_save_warp_line_state", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "_save_warp_ip_used", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "_append_warp_ip_history", lambda *a, **k: None)


# ---- 1) P0-3: 标脏清空 probe_ok_ts & 超 TTL 不回档 1 ----

def test_p0_3_block_clears_probe_ok_ts_and_no_tier1_revival(monkeypatch):
    now = 1_800_000_000.0
    ip = "2a09:bac5:1001:1001::1"
    monkeypatch.setitem(daemon.CFG, "warp",
                        {**daemon.CFG["warp"], "rate429_guard_sec": 60,
                         "probe_ok_ttl_sec": 1800})

    # 探针验过 OK → 档 1
    daemon._ledger_mark_probe_ok(ip, now)
    assert daemon._WARP_IP_USED[ip]["probe_ok_ts"] == pytest.approx(now)
    assert daemon._warp_ip_rank(ip, now + 5, 86400)[0] == 1

    # 生产流量撞 429 标脏 → probe_ok_ts 必须立即清空
    daemon._mark_warp_ip_used(ip, now + 10, blocked=True, kind="rate429")
    assert daemon._WARP_IP_USED[ip]["probe_ok_ts"] is None

    # 60s 冷却过期后不再被旧 probe_ok_ts 复活回档 1（无 last_ok_ts → 档 3）
    after_cool = now + 100
    assert daemon._warp_ip_is_blocked(ip, after_cool) is False
    assert daemon._warp_ip_rank(ip, after_cool, 86400)[0] == 3


def test_p0_3_stale_probe_ok_ts_drops_out_of_tier1(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setitem(daemon.CFG, "warp",
                        {**daemon.CFG["warp"], "probe_ok_ttl_sec": 1800})
    ip_only_probe = "2a09:bac5:1002:1002::1"
    ip_with_prod = "2a09:bac5:1002:1002::2"
    daemon._WARP_IP_USED[ip_only_probe] = {
        "ts": now - 2000, "blocked": False,
        "probe_ok_ts": now - 2000, "last_ok_ts": None,
    }
    daemon._WARP_IP_USED[ip_with_prod] = {
        "ts": now - 2000, "blocked": False,
        "probe_ok_ts": now - 2000, "last_ok_ts": now - 1900,
    }
    assert daemon._warp_ip_rank(ip_only_probe, now, 86400)[0] == 3
    assert daemon._warp_ip_rank(ip_with_prod, now, 86400)[0] == 2


# ---- 2) P0-1 层 1+2: 单 /128 撞 429 不休眠、仅清同段旧 last_ok_ts 缓存 ----

def test_p0_1_single_128_429_does_not_sleep_prefix_only_clears_sibling_cache():
    now = 1_800_000_000.0
    ip_a = "2a09:bac5:2001:abcd::1"
    ip_b = "2a09:bac5:2001:abcd::2"  # 同 /64
    ip_c = "2a09:bac5:2002:ef01::1"  # 不同 /64

    daemon._WARP_LINE_STATE["T-A"] = {
        "ip": ip_a, "last_ok_ts": now - 10, "last_ok_ip": ip_a, "last_verdict": "OK",
    }
    daemon._WARP_LINE_STATE["T-B"] = {
        "ip": ip_b, "last_ok_ts": now - 10, "last_ok_ip": ip_b, "last_verdict": "OK",
    }
    daemon._WARP_LINE_STATE["T-C"] = {
        "ip": ip_c, "last_ok_ts": now - 10, "last_ok_ip": ip_c, "last_verdict": "OK",
    }
    daemon._WARP_PROBE_SEEN[("T-B", ip_b)] = ("OK", now - 10)
    daemon._WARP_PROBE_SEEN[("T-C", ip_c)] = ("OK", now - 10)

    # 仅 1 个 /128 撞 429
    daemon._mark_warp_ip_used(ip_a, now, blocked=True, kind="rate429")

    # 不触发 /64 软休眠
    assert daemon._warp_prefix_is_soft_resting(ip_a, now) is False
    assert daemon._warp_prefix_is_soft_resting(ip_b, now) is False

    # 自身标脏失效
    assert daemon._WARP_LINE_STATE["T-A"]["last_ok_ts"] == 0.0
    assert daemon._WARP_LINE_STATE["T-A"]["last_verdict"] == "blocked"

    # 同 /64 其他隧道绝不拉黑，仅清 last_ok_ts 与 OK 探针缓存触发重探
    assert daemon._WARP_LINE_STATE["T-B"]["last_ok_ts"] == 0.0
    assert daemon._WARP_LINE_STATE["T-B"]["last_ok_ip"] is None
    assert daemon._WARP_LINE_STATE["T-B"]["last_verdict"] == "OK"
    assert daemon._warp_ip_is_blocked(ip_b, now) is False
    assert ("T-B", ip_b) not in daemon._WARP_PROBE_SEEN
    assert ip_b not in daemon._PROBE_BLOCKED_AT

    # 异 /64 完全不受影响
    assert daemon._WARP_LINE_STATE["T-C"]["last_ok_ts"] == pytest.approx(now - 10)
    assert ("T-C", ip_c) in daemon._WARP_PROBE_SEEN


# ---- 3) P0-1 层 2: 同 /64 窗口内 2 个不同 /128 撞 429 触发短休眠 ----

def test_p0_1_two_distinct_128_in_window_triggers_soft_rest(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setitem(daemon.CFG, "warp", {
        **daemon.CFG["warp"],
        "prefix_429_window_sec": 600,
        "prefix_429_min_ips": 2,
        "prefix_soft_rest_sec": 300,
    })
    ip1 = "2a09:bac5:3001:aaaa::1"
    ip2 = "2a09:bac5:3001:aaaa::2"
    ip3 = "2a09:bac5:3001:aaaa::3"

    # 同一 /128 重复撞 429 两次不得触发 /64 软休眠
    daemon._mark_warp_ip_used(ip1, now, blocked=True, kind="rate429")
    daemon._mark_warp_ip_used(ip1, now + 20, blocked=True, kind="rate429")
    assert daemon._warp_prefix_is_soft_resting(ip3, now + 20) is False

    # 第 2 个不同 /128 在 600s 窗口内撞 429 → 触发 300s 软休眠
    daemon._mark_warp_ip_used(ip2, now + 100, blocked=True, kind="rate429")
    assert daemon._warp_prefix_is_soft_resting(ip3, now + 100) is True
    assert daemon._warp_prefix_is_soft_resting(ip3, now + 399) is True
    # 300s 到期自动解除
    assert daemon._warp_prefix_is_soft_resting(ip3, now + 401) is False


# ---- 4) P0-1 层 3: 候选 < 6 触发安全水位自动降级（冷优先、热垫后） ----

def test_p0_1_safety_water_level_filters_when_ge_6_and_degrades_when_lt_6(monkeypatch):
    now = 1_800_000_000.0
    hot_p = "2a09:bac5:4001:bbbb"
    # 让 hot_p 进入软休眠
    daemon._mark_warp_ip_used(f"{hot_p}::1", now - 10, blocked=True, kind="rate429")
    daemon._mark_warp_ip_used(f"{hot_p}::2", now - 5, blocked=True, kind="rate429")
    assert daemon._warp_prefix_is_soft_resting(f"{hot_p}::9", now) is True

    def _setup_members(n_cold: int, n_hot: int):
        members = []
        daemon._WARP_LINE_STATE.clear()
        for i in range(n_cold):
            tag = f"COLD-{i}"
            ip = f"2a09:bac5:5000:{i:04x}::1"
            members.append({"tag": tag, "port": 2000 + i})
            daemon._WARP_LINE_STATE[tag] = {
                "ip": ip, "last_ok_ts": now - 5, "last_ok_ip": ip, "warming": False,
            }
        for j in range(n_hot):
            tag = f"HOT-{j}"
            ip = f"{hot_p}::{10 + j}"
            members.append({"tag": tag, "port": 2100 + j})
            daemon._WARP_LINE_STATE[tag] = {
                "ip": ip, "last_ok_ts": now - 5, "last_ok_ip": ip, "warming": False,
            }
        monkeypatch.setitem(daemon.CFG, "warp", {
            **daemon.CFG["warp"],
            "members": members,
            "line_fresh_sec": 300,
            "prefix_soft_rest_min_candidates": 6,
        })

    # 场景 A：冷段候选 >= 6（6 冷 + 2 热）→ 剔除软休眠 /64，只返回 6 条冷段
    _setup_members(n_cold=6, n_hot=2)
    cands_a = daemon._warp_line_fresh_candidates(None, now)
    tags_a = [m["tag"] for m, _ in cands_a]
    assert len(tags_a) == 6
    assert all(t.startswith("COLD-") for t in tags_a)

    # 场景 B：冷段候选 < 6（3 冷 + 2 热）→ 触发安全水位降级：冷优先、热垫后，绝不丢弃
    _setup_members(n_cold=3, n_hot=2)
    cands_b = daemon._warp_line_fresh_candidates(None, now)
    tags_b = [m["tag"] for m, _ in cands_b]
    assert len(tags_b) == 5
    assert all(t.startswith("COLD-") for t in tags_b[:3])
    assert all(t.startswith("HOT-") for t in tags_b[3:])


# ---- 5) P0-2: _pick_healthy_slot 降权 stale_ok_pick & line_fresh_sec 收紧 ----

def test_p0_2_pick_healthy_slot_demotes_stale_ok_pick(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr(daemon.time, "time", lambda: now)
    assert config.CFG["warp"]["line_fresh_sec"] == 300

    slot_stale = {"name": "slot-2", "selector": "opencode-out-2", "port": 7892}
    slot_fresh = {"name": "slot-3", "selector": "opencode-out-3", "port": 7893}
    ip_stale = "2a09:bac5:6001:1::1"
    ip_fresh = "2a09:bac5:6002:2::1"

    monkeypatch.setattr(daemon, "consumer_slots", lambda: [slot_stale, slot_fresh])
    monkeypatch.setattr(daemon, "_slot_serving_name", lambda: "slot-1")
    monkeypatch.setattr(daemon, "_slot_health", lambda name: {"status": "ok"})
    monkeypatch.setattr(
        daemon, "_slot_current",
        lambda s, **kw: ("WARP-STALE", ip_stale) if s["name"] == "slot-2"
        else ("WARP-FRESH", ip_fresh),
    )
    monkeypatch.setattr(daemon, "_egress_cooling_left", lambda ip, t: 0.0)
    monkeypatch.setattr(daemon, "_slot_ip_is_quarantined", lambda ip, t: False)
    monkeypatch.setattr(daemon, "_channel_latency_ms", lambda tag, t: 100.0)
    monkeypatch.setattr(daemon, "_slot_probe_sec", lambda name: 0.5)
    # 让 slot_stale 的 rank 故意比 slot_fresh 更优，验证 stale 降权仍让非 stale 胜出
    monkeypatch.setattr(
        daemon, "_warp_ip_rank",
        lambda ip, t, g: (0, 0, 0.0) if ip == ip_stale else (2, 0, 10.0),
    )
    monkeypatch.setitem(daemon._SLOT_REDIRECT_RR, "index", 0)

    # slot_stale: ok_ts=now-200 < used_ts=now-50 (stale)
    # slot_fresh: ok_ts=now-20 > used_ts=now-100 (fresh)
    daemon._WARP_PROBE_SEEN[("WARP-STALE", ip_stale)] = ("OK", now - 200)
    daemon._WARP_PROBE_SEEN[("WARP-FRESH", ip_fresh)] = ("OK", now - 20)
    daemon._WARP_IP_USED[ip_stale] = {"ts": now - 50, "blocked": False}
    daemon._WARP_IP_USED[ip_fresh] = {"ts": now - 100, "blocked": False}

    before_cnt = daemon._api_stats.get("stale_ok_pick", 0)
    s, tag, ip = daemon._pick_healthy_slot("slot-1")
    assert s["name"] == "slot-3" and tag == "WARP-FRESH" and ip == ip_fresh
    assert daemon._api_stats.get("stale_ok_pick", 0) == before_cnt

    # 全部候选都 stale 时才垫底返回，并记录 stale_ok_pick 且唤醒后台复探
    daemon._WARP_IP_USED[ip_fresh] = {"ts": now - 5, "blocked": False}
    daemon._WARP_LINE_STATE["WARP-STALE"] = {
        "ip": ip_stale, "last_ok_ip": ip_stale,
        "last_ok_ts": now - 10, "last_probe_ts": now - 10,
    }
    s2, tag2, ip2 = daemon._pick_healthy_slot("slot-1")
    assert s2["name"] == "slot-2" and tag2 == "WARP-STALE" and ip2 == ip_stale
    assert daemon._api_stats.get("stale_ok_pick", 0) == before_cnt + 1
    assert daemon._WARP_LINE_STATE["WARP-STALE"]["last_ok_ts"] == 0.0
    assert daemon._WARP_LINE_STATE["WARP-STALE"]["last_probe_ts"] == 0.0
    needs_probe, _ = daemon._warp_line_needs_probe("WARP-STALE", now)
    assert needs_probe is True
    assert ("WARP-STALE", ip_stale) not in daemon._WARP_PROBE_SEEN


# ---- 7) 第 1 轮审查 P1-1: probe_ok_ttl_sec=line_fresh_sec=300，301s 不得命中缓存洗白 ----

def test_r1_p1_1_probe_ok_ttl_aligned_and_301s_does_not_whitewash(monkeypatch):
    assert config.CFG["warp"]["line_fresh_sec"] == 300
    assert config.CFG["warp"]["probe_ok_ttl_sec"] == 300
    assert config.CFG["warp"]["transport_line_ok_window_sec"] == 300

    now = 1_800_000_000.0
    ip = "2a09:bac5:8001:dddd::1"
    tag = "WARP-TTL-CHECK"
    daemon._WARP_PROBE_SEEN[(tag, ip)] = ("OK", now - 301.0)

    # 301s 后 _probe_cache_lookup 过期，不得命中
    assert daemon._probe_cache_lookup(tag, ip, now=now) is None

    # 即使人为调大 probe_ok_ttl_sec=1800 而 line_fresh_sec=300，
    # _warp_model_usable 在 301s 后也绝不得用旧 OK 缓存跳过实测并洗白 last_ok_ts
    monkeypatch.setitem(daemon.CFG, "warp", {
        **daemon.CFG["warp"],
        "probe_ok_ttl_sec": 1800,
        "line_fresh_sec": 300,
        "refresh_model_check": True,
    })
    daemon._WARP_PROBE_SEEN[(tag, ip)] = ("OK", now - 301.0)
    monkeypatch.setattr(daemon.time, "time", lambda: now)
    monkeypatch.setattr(daemon, "_warp_probe_blind", lambda *a, **k: False)
    probed = []
    import probe_warp
    monkeypatch.setattr(
        probe_warp, "probe",
        lambda port, timeout, ip=None: (
            probed.append((port, ip)), ("quota", 0.2, "mock-quota", None)
        )[1],
    )
    ok = daemon._warp_model_usable({"tag": tag, "port": 2300}, ip)
    assert ok is False
    assert probed == [(2300, ip)], "301s 旧 OK 不得跳过实测洗白"


# ---- 8) 第 1 轮审查 P2-1: _PREFIX_429_HITS 跨前缀过期清理与容量上限 ----

def test_r1_p2_1_prefix_429_hits_prunes_expired_and_caps_capacity(monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setitem(daemon.CFG, "warp", {
        **daemon.CFG["warp"],
        "prefix_429_window_sec": 600,
        "prefix_429_max_prefixes": 3,
    })

    # 先写入 2 个已过期的旧 /64
    daemon._record_prefix_429("2a09:bac5:9001:1::1", now - 1000)
    daemon._record_prefix_429("2a09:bac5:9001:2::1", now - 900)
    assert len(daemon._PREFIX_429_HITS) == 2

    # 写入新 /64 时应自动清掉所有已过期的其他 /64
    daemon._record_prefix_429("2a09:bac5:9001:3::1", now)
    assert list(daemon._PREFIX_429_HITS.keys()) == ["2a09:bac5:9001:3::/64"]

    # 连续写入超过 max_prefixes=3 的活跃 /64，应按最旧淘汰并保持上限 <= 3
    daemon._record_prefix_429("2a09:bac5:9001:4::1", now + 1)
    daemon._record_prefix_429("2a09:bac5:9001:5::1", now + 2)
    daemon._record_prefix_429("2a09:bac5:9001:6::1", now + 3)
    assert len(daemon._PREFIX_429_HITS) == 3
    assert "2a09:bac5:9001:3::/64" not in daemon._PREFIX_429_HITS
    assert "2a09:bac5:9001:6::/64" in daemon._PREFIX_429_HITS


# ---- 6) P1-2: transport 300s 叠加标脏不违背 INV-1 ----

def test_p1_2_transport_stacked_on_rate429_preserves_inv1(monkeypatch):
    now = 1_800_000_000.0
    ip = "2a09:bac5:7001:cccc::1"
    monkeypatch.setitem(daemon.CFG, "warp", {
        **daemon.CFG["warp"],
        "rate429_guard_sec": 60,
        "transport_ban_sec": 300,
        "ledger_retention_sec": 86400,
    })
    ttl = ledger_policy.make_ttl(daemon._warp())
    retention = float(daemon._warp()["ledger_retention_sec"])

    # 先 rate429（60s 惩罚）
    daemon._mark_warp_ip_used(ip, now, blocked=True, kind="rate429")
    # 同轮内（0.03s 后）叠加 transport（300s 惩罚）
    daemon._mark_warp_ip_used(ip, now + 0.03, blocked=True, kind="transport")

    entry = daemon._WARP_IP_USED[ip]
    release = ledger_policy.block_release_ts(entry, ttl)
    assert release == pytest.approx(now + 0.03 + 300.0)
    assert entry["expires_at"] >= release + retention - 1e-6
    assert entry["expires_at"] >= release

    sample = ledger_policy.shadow_bucket(entry, retention, ttl)
    assert sample["bucket"] == "blocked"
    assert sample["violation"] is False
    assert sample["deviation"] >= 0.0
    assert daemon._LEDGER_SHADOW["violations"] == 0
