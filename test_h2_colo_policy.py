import time
import unittest

from asip.h2_colo_policy import (
    analyze_log_quality,
    balanced_assignment,
    build_channel_meta,
    can_empty_source_for_daily_reset,
    channel_row_colo,
    merge_channel_probe_health,
    device_resource_pressure,
    filter_preloaded_target_pools,
    rebalance_cooldown,
    parse_model_verdict_lines,
    plan_log_rebalance,
    quota_day_start,
    reconcile_baseline_assignments,
    verified_target_nodes,
    validate_policy_state,
)


class H2ColoLogPolicyTests(unittest.TestCase):
    def _ts(self, delta):
        return time.time() + delta

    def _line(self, tag, delta, verdict):
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self._ts(delta)))
        return f"[{stamp}] ✓ {tag} 出口 2001:db8::1 模型层: {verdict}"

    def _row(self, tag, index, colo):
        return {
            "member_tag": tag, "index": index, "colo": colo,
            "unit": f"usque-h2-{index}.service",
        }

    def test_only_explicit_model_layer_ok_and_quota_are_quality_evidence(self):
        now = time.time()
        lines = [
            self._line("WARP-H2-IST-72", -40, "OK"),
            self._line("WARP-H2-IST-72", -20, "quota"),
            f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}] "
            "WARP-H2-IST-72 port_closed",
            f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}] "
            "WARP-H2-IST-72 模型层: unreachable",
            f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}] "
            "WARP-H2-IST-72 模型层: flagged",
            "WARP-H2-IST-72 模型层: quote",
        ]
        evidence = parse_model_verdict_lines(lines, now, recent_hours=1)
        self.assertEqual(evidence["WARP-H2-IST-72"]["recent_ok"], 1)
        self.assertEqual(evidence["WARP-H2-IST-72"]["recent_quota"], 1)
        self.assertEqual(evidence["WARP-H2-IST-72"]["day_ok"], 1)
        self.assertEqual(evidence["WARP-H2-IST-72"]["day_quota"], 1)

    def test_quota_day_starts_at_local_0800(self):
        now = time.time()
        lt = time.localtime(now)
        today_0800 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 8, 0, 0, 0, 0, -1))
        before = today_0800 - 1
        after = today_0800 + 1
        current = max(now, today_0800 + 2)
        lines = [
            f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(before))}] "
            "✗ WARP-H2-IST-72 出口 ::1 模型层: quota",
            f"[{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(after))}] "
            "✓ WARP-H2-IST-72 出口 ::1 模型层: OK",
        ]
        evidence = parse_model_verdict_lines(lines, current, recent_hours=24)
        self.assertEqual(quota_day_start(current), today_0800)
        self.assertEqual(evidence["WARP-H2-IST-72"]["day_ok"], 1)
        self.assertEqual(evidence["WARP-H2-IST-72"]["day_quota"], 0)

    def test_cf_and_h2_same_colo_are_separate_domains(self):
        h2_rows = [self._row("WARP-H2-LAX-1", 1, "LAX")]
        cf = [{"tag": "WARP-CF4-A", "service": "usque-warp-a.service"}]
        meta = build_channel_meta(h2_rows, cf, {"WARP-CF4-A": "LAX"})
        self.assertEqual(meta["WARP-H2-LAX-1"]["domain_key"], "H2:LAX")
        self.assertEqual(meta["WARP-CF4-A"]["domain_key"], "CF:LAX")
        self.assertNotEqual(
            meta["WARP-H2-LAX-1"]["domain_key"],
            meta["WARP-CF4-A"]["domain_key"],
        )

    def test_low_quality_uses_repeat_quota_and_absolute_ok_tunnel_count(self):
        now = time.time()
        rows = [
            self._row("WARP-H2-LAX-1", 1, "LAX"),
            self._row("WARP-H2-LAX-2", 2, "LAX"),
            self._row("WARP-H2-LAX-3", 3, "LAX"),
        ]
        cf = []
        meta = build_channel_meta(rows, cf, {})
        ev = {
            "WARP-H2-LAX-1": {"recent_ok": 0, "recent_quota": 4, "day_ok": 3, "day_quota": 20},
            "WARP-H2-LAX-2": {"recent_ok": 0, "recent_quota": 3, "day_ok": 2, "day_quota": 20},
            "WARP-H2-LAX-3": {"recent_ok": 1, "recent_quota": 0, "day_ok": 4, "day_quota": 2},
        }
        domains = analyze_log_quality(
            meta, ev, {r["unit"] for r in rows},
        )
        lax = domains["H2:LAX"]
        self.assertEqual(lax["recent_ok_tunnels"], 1)
        self.assertEqual(lax["low_quality_tunnels"], 2)
        self.assertTrue(lax["low_quality"])
        self.assertFalse(lax["lines"]["WARP-H2-LAX-3"]["low_quality"])

    def test_device_conflict_quota_is_excluded_from_colo_quality(self):
        rows = [
            self._row("WARP-H2-LAX-1", 1, "LAX"),
            self._row("WARP-H2-LAX-2", 2, "LAX"),
        ]
        meta = build_channel_meta(rows, [], {})
        evidence = {
            "WARP-H2-LAX-1": {"recent_ok": 0, "recent_quota": 20, "day_ok": 0, "day_quota": 40},
            "WARP-H2-LAX-2": {"recent_ok": 0, "recent_quota": 0, "day_ok": 0, "day_quota": 0},
        }
        domains = analyze_log_quality(
            meta, evidence, {r["unit"] for r in rows},
            conflicted_units={rows[0]["unit"]},
        )
        lax = domains["H2:LAX"]
        self.assertEqual(lax["active_tunnels"], 2)
        self.assertEqual(lax["config_excluded_tunnels"], 1)
        self.assertEqual(lax["quality_eligible_tunnels"], 1)
        self.assertEqual(lax["recent_quota_events"], 0)
        self.assertEqual(lax["low_quality_tunnels"], 0)
        self.assertFalse(lax["low_quality"])
        self.assertTrue(lax["lines"][rows[0]["member_tag"]]["quality_excluded"])

    def test_config_errors_alone_never_mark_a_channel_low(self):
        rows = [self._row("WARP-H2-LAX-1", 1, "LAX")]
        meta = build_channel_meta(rows, [], {})
        domains = analyze_log_quality(meta, {}, {rows[0]["unit"]})
        lax = domains["H2:LAX"]
        self.assertEqual(lax["recent_quota_events"], 0)
        self.assertFalse(lax["low_quality"])

    def test_planner_moves_one_channel_to_stable_underallocated_h2_colo(self):
        rows = [
            self._row("WARP-H2-LAX-1", 1, "LAX"),
            self._row("WARP-H2-LAX-2", 2, "LAX"),
            self._row("WARP-H2-LAX-3", 3, "LAX"),
            self._row("WARP-H2-IST-4", 4, "IST"),
        ]
        meta = build_channel_meta(rows, [], {})
        ev = {
            "WARP-H2-LAX-1": {"recent_ok": 0, "recent_quota": 6, "day_ok": 4, "day_quota": 40},
            "WARP-H2-LAX-2": {"recent_ok": 0, "recent_quota": 4, "day_ok": 3, "day_quota": 38},
            "WARP-H2-LAX-3": {"recent_ok": 0, "recent_quota": 0, "day_ok": 8, "day_quota": 5},
            "WARP-H2-IST-4": {"recent_ok": 3, "recent_quota": 0, "day_ok": 20, "day_quota": 2},
        }
        domains = analyze_log_quality(meta, ev, {r["unit"] for r in rows})
        plan = plan_log_rebalance(domains, time.time(), 0)
        self.assertIsNotNone(plan)
        self.assertEqual(plan["from_domain"], "H2:LAX")
        self.assertEqual(plan["to_domain"], "H2:IST")
        self.assertEqual(plan["tag"], "WARP-H2-LAX-1")
        self.assertEqual(domains["H2:LAX"]["active_tunnels"] - 1, 2)

    def test_mixed_quality_domain_cannot_be_its_own_rebalance_target(self):
        rows = [
            self._row("WARP-H2-LAX-1", 1, "LAX"),
            self._row("WARP-H2-LAX-2", 2, "LAX"),
            self._row("WARP-H2-LAX-3", 3, "LAX"),
            *[self._row(f"WARP-H2-IST-{i}", i, "IST") for i in range(4, 24)],
        ]
        meta = build_channel_meta(rows, [], {})
        evidence = {
            "WARP-H2-LAX-1": {"recent_ok": 2, "recent_quota": 0, "day_ok": 20, "day_quota": 2},
            "WARP-H2-LAX-2": {"recent_ok": 0, "recent_quota": 4, "day_ok": 0, "day_quota": 20},
            "WARP-H2-LAX-3": {"recent_ok": 0, "recent_quota": 4, "day_ok": 0, "day_quota": 20},
        }
        domains = analyze_log_quality(meta, evidence, {r["unit"] for r in rows})
        self.assertTrue(domains["H2:LAX"]["high_quality"])
        self.assertTrue(domains["H2:LAX"]["low_quality"])
        self.assertIsNone(plan_log_rebalance(domains, time.time(), 0))

    def test_source_with_one_tunnel_is_never_emptied(self):
        rows = [
            self._row("WARP-H2-LAX-1", 1, "LAX"),
            self._row("WARP-H2-IST-2", 2, "IST"),
            self._row("WARP-H2-IST-3", 3, "IST"),
        ]
        meta = build_channel_meta(rows, [], {})
        ev = {
            "WARP-H2-LAX-1": {"recent_ok": 0, "recent_quota": 7, "day_ok": 0, "day_quota": 20},
            "WARP-H2-IST-2": {"recent_ok": 3, "recent_quota": 0, "day_ok": 8, "day_quota": 0},
            "WARP-H2-IST-3": {"recent_ok": 2, "recent_quota": 0, "day_ok": 6, "day_quota": 0},
        }
        domains = analyze_log_quality(meta, ev, {r["unit"] for r in rows})
        self.assertIsNone(plan_log_rebalance(domains, time.time(), 0))


    def test_target_nodes_accept_one_recent_ok_as_low_confidence_seed(self):
        rows = [
            self._row("WARP-H2-IST-72", 72, "IST"),
            self._row("WARP-H2-IST-73", 73, "IST"),
        ]
        meta = build_channel_meta(rows, [], {})
        evidence = {
            "WARP-H2-IST-72": {"recent_ok": 3, "recent_quota": 0, "day_ok": 33, "day_quota": 7},
            "WARP-H2-IST-73": {"recent_ok": 1, "recent_quota": 1, "day_ok": 4, "day_quota": 1},
        }
        domains = analyze_log_quality(meta, evidence, {r["unit"] for r in rows})
        selected = {"WARP-H2-IST-72": "ist-stable", "WARP-H2-IST-73": "ist-seed"}
        node_colos = {"ist-stable": "IST", "ist-seed": "IST", "lax-good": "LAX"}
        self.assertEqual(
            verified_target_nodes(
                domains, "IST", selected, node_colos,
                selected_counts={"ist-stable": 10, "ist-seed": 0},
            ),
            ["ist-stable", "ist-seed"],
        )
        self.assertEqual(verified_target_nodes(domains, "LAX", selected, node_colos), [])

    def test_reconcile_baseline_ignores_removed_tags_when_allocating_new_channels(self):
        stale = {f"WARP-H2-LAX-{i}": "LAX" for i in range(20)}
        assigned = reconcile_baseline_assignments(
            ["WARP-H2-LAX-NEW"], ["LAX", "IST"], stale,
            {"WARP-H2-LAX-NEW": "LAX"},
        )
        self.assertEqual(assigned, {"WARP-H2-LAX-NEW": "LAX"})

    def test_reconcile_baseline_drops_retired_colos_and_removed_tags(self):
        assigned = reconcile_baseline_assignments(
            ["WARP-H2-IST-1", "WARP-H2-LAX-2"], ["LAX", "IST"],
            {"WARP-H2-IST-1": "SJC", "WARP-H2-REMOVED-9": "LAX"},
            {"WARP-H2-IST-1": "IST", "WARP-H2-LAX-2": "LAX"},
        )
        self.assertEqual(assigned, {"WARP-H2-IST-1": "IST", "WARP-H2-LAX-2": "LAX"})

    def test_balanced_assignment_is_even_and_deterministic(self):
        tags = [
            "WARP-H2-A-1", "WARP-H2-B-2", "WARP-H2-C-3",
            "WARP-H2-D-4", "WARP-H2-E-5",
        ]
        assigned = balanced_assignment(tags, ["LAX", "IST"])
        counts = {}
        for colo in assigned.values():
            counts[colo] = counts.get(colo, 0) + 1
        self.assertEqual(sorted(counts.values()), [2, 3])
        self.assertEqual(assigned, balanced_assignment(list(assigned), ["IST", "LAX"]))

    def test_balanced_assignment_keeps_one_anchor_in_each_existing_colo(self):
        current = {
            "WARP-H2-LAX-0": "LAX",
            "WARP-H2-SIN-1": "SIN",
            "WARP-H2-IST-2": "IST",
            "WARP-H2-IST-3": "IST",
            "WARP-H2-IST-4": "IST",
            "WARP-H2-IST-5": "IST",
            "WARP-H2-IST-6": "IST",
        }
        assigned = balanced_assignment(list(current), ["LAX", "SIN", "IST"], current)
        self.assertEqual(assigned["WARP-H2-LAX-0"], "LAX")
        self.assertEqual(assigned["WARP-H2-SIN-1"], "SIN")
        counts = {c: list(assigned.values()).count(c) for c in ("LAX", "SIN", "IST")}
        self.assertGreaterEqual(min(counts.values()), 1)
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)


if __name__ == "__main__":
    unittest.main()


def test_events_before_rebalance_do_not_follow_tunnel_to_new_colo():
    now = time.time()
    stamp_old = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 600))
    stamp_new = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 30))
    tag = "WARP-H2-LAX-81"
    evidence = parse_model_verdict_lines([
        f"[{stamp_old}] ✓ {tag} 出口 ::1 模型层: OK",
        f"[{stamp_new}] ✗ {tag} 出口 ::1 模型层: quota",
    ], now, recent_hours=1)
    row = {
        "member_tag": tag, "index": 81, "colo": "IST",
        "unit": "usque-h2-81.service", "colo_rebalanced_at": now - 60,
    }
    meta = build_channel_meta([row], [], {})
    domains = analyze_log_quality(meta, evidence, {row["unit"]})
    ist = domains["H2:IST"]
    assert ist["recent_ok_events"] == 0
    assert ist["recent_quota_events"] == 1
    assert not ist["high_quality"]


def test_ordinary_h2_repair_does_not_cross_into_other_colo():
    import daemon

    class FakeClash:
        def selector_state(self, selector):
            return ["h2-ist-node", "h2-lax-a", "h2-lax-b"], "h2-lax-a"

    member = {"tag": "WARP-H2-LAX-81", "index": 81, "pool": ["lax-a", "lax-b"]}
    daemon._H2_TRIED.pop("policy-test-pool", None)
    original_pool_key = daemon._h2_pool_key
    original_clash = daemon._h2_clash
    try:
        daemon._h2_pool_key = lambda _member: "policy-test-pool"
        daemon._h2_clash = lambda: FakeClash()
        assert daemon._h2_next_node(member) == "lax-b"
    finally:
        daemon._H2_TRIED.pop("policy-test-pool", None)
        daemon._h2_pool_key = original_pool_key
        daemon._h2_clash = original_clash


def test_policy_state_writer_emits_parseable_json_with_real_newline(tmp_path):
    import json
    import daemon

    path = tmp_path / "colo-rebalance-state.json"
    expected = {"baseline_assignments": {"WARP-H2-IST-1": "IST"}, "last_move_ts": 123.0}
    daemon._h2_policy_write_json(str(path), expected)

    raw = path.read_bytes()
    assert raw.endswith(b"\n")
    assert not raw.endswith(b"\\n")
    assert json.loads(raw) == expected


def test_channel_row_colo_uses_tag_fallback_consistently_for_legacy_rows():
    assert channel_row_colo({"member_tag": "WARP-H2-IST-12"}) == "IST"
    assert channel_row_colo({"channel": "WARP-H2-LAX-7", "colo": ""}) == "LAX"
    assert channel_row_colo({"member_tag": "WARP-H2-IST-12", "colo": "lax"}) == "LAX"
    assert channel_row_colo({"member_tag": "not-an-h2-tag"}) == ""


def test_policy_state_loader_distinguishes_missing_from_corrupt_state():
    assert validate_policy_state(None, exists=False) == {}
    assert validate_policy_state({"baseline_assignments": {"tag": "LAX"}}, exists=True) == {
        "baseline_assignments": {"tag": "LAX"}
    }
    for invalid in (None, [], {"quota_day_start_ts": "not-a-timestamp"},
                    {"last_move_ts": float("nan")}, {"last_status_log_ts": "inf"}):
        try:
            validate_policy_state(invalid, exists=True)
        except ValueError:
            continue
        raise AssertionError("corrupt existing state must fail closed")


def test_global_low_ok_rate_triggers_even_without_local_colo_threshold():
    rows = [
        {"member_tag": "WARP-H2-LAX-1", "index": 1, "colo": "LAX", "unit": "usque-h2-1.service"},
        {"member_tag": "WARP-H2-LAX-2", "index": 2, "colo": "LAX", "unit": "usque-h2-2.service"},
        {"member_tag": "WARP-H2-IST-3", "index": 3, "colo": "IST", "unit": "usque-h2-3.service"},
        {"member_tag": "WARP-H2-IST-4", "index": 4, "colo": "IST", "unit": "usque-h2-4.service"},
    ]
    meta = build_channel_meta(rows, [], {})
    evidence = {
        "WARP-H2-LAX-1": {"recent_ok": 11, "recent_quota": 89, "day_ok": 11, "day_quota": 89},
        "WARP-H2-IST-3": {"recent_ok": 3, "recent_quota": 17, "day_ok": 3, "day_quota": 17},
    }
    domains = analyze_log_quality(meta, evidence, {r["unit"] for r in rows})
    assert not domains["H2:LAX"]["low_quality"]
    assert domains["H2:LAX"]["recent_ok_rate"] > 0.10
    assert domains["H2:IST"]["recent_ok_rate"] > 0.10
    assert domains["H2:IST"]["recent_ok_rate"] < 0.20
    plan = plan_log_rebalance(
        domains, time.time(), 0, global_min_events=10, global_low_ok_rate=0.20,
    )
    assert plan is not None
    assert plan["trigger"] == "global_ok_rate_pressure"
    assert plan["from_domain"] == "H2:LAX"
    assert plan["to_domain"] == "H2:IST"
    assert plan["tag"] == "WARP-H2-LAX-1"
    assert plan["global_ok_rate"] < 0.20


def test_global_trigger_does_not_move_when_best_candidate_is_not_better():
    rows = [
        {"member_tag": "WARP-H2-LAX-1", "index": 1, "colo": "LAX", "unit": "usque-h2-1.service"},
        {"member_tag": "WARP-H2-LAX-2", "index": 2, "colo": "LAX", "unit": "usque-h2-2.service"},
        {"member_tag": "WARP-H2-IST-3", "index": 3, "colo": "IST", "unit": "usque-h2-3.service"},
        {"member_tag": "WARP-H2-IST-4", "index": 4, "colo": "IST", "unit": "usque-h2-4.service"},
    ]
    meta = build_channel_meta(rows, [], {})
    evidence = {
        "WARP-H2-LAX-1": {"recent_ok": 1, "recent_quota": 9, "day_ok": 1, "day_quota": 9},
        "WARP-H2-IST-3": {"recent_ok": 1, "recent_quota": 9, "day_ok": 1, "day_quota": 9},
    }
    domains = analyze_log_quality(meta, evidence, {r["unit"] for r in rows})
    assert plan_log_rebalance(
        domains, time.time(), 0, global_min_events=10, global_low_ok_rate=0.20,
    ) is None


def test_native_probe_requires_three_spaced_failures_before_channel_degradation():
    state = {}
    for ts in (100, 400, 700):
        state, degraded, device_bad = merge_channel_probe_health(
            state,
            {"ts": ts, "channels": [
                {"channel": "WARP-H2-LAX-1", "result": None},
                {"channel": "WARP-H2-IST-1", "result": {"tls_ms": 120}},
            ]},
            now=800,
        )
        assert not device_bad
    assert degraded == {"WARP-H2-LAX-1"}


def test_native_probe_stale_data_is_not_channel_failure():
    state, degraded, device_bad = merge_channel_probe_health(
        {},
        {"ts": 100, "channels": [{"channel": "WARP-H2-LAX-1", "result": None}]},
        now=10000,
    )
    assert degraded == set()
    assert not device_bad


def test_native_probe_all_warp_endpoint_failures_pause_policy():
    state, degraded, device_bad = merge_channel_probe_health(
        {},
        {
            "ts": 1000,
            "warp_endpoints": [
                {"endpoint": "162.159.198.3", "tcp_ms": None},
                {"endpoint": "162.159.198.4", "tcp_ms": None},
            ],
            "channels": [{"channel": "WARP-H2-LAX-1", "result": None}],
        },
        now=1100,
    )
    assert device_bad
    assert degraded == set()


def test_persistent_probe_degradation_is_local_source_trigger():
    rows = [
        {"member_tag": "WARP-H2-LAX-1", "index": 1, "colo": "LAX", "unit": "usque-h2-1.service"},
        {"member_tag": "WARP-H2-LAX-2", "index": 2, "colo": "LAX", "unit": "usque-h2-2.service"},
        {"member_tag": "WARP-H2-IST-3", "index": 3, "colo": "IST", "unit": "usque-h2-3.service"},
        {"member_tag": "WARP-H2-IST-4", "index": 4, "colo": "IST", "unit": "usque-h2-4.service"},
    ]
    meta = build_channel_meta(rows, [], {})
    evidence = {
        "WARP-H2-LAX-2": {"recent_ok": 10, "recent_quota": 0, "day_ok": 10, "day_quota": 0},
        "WARP-H2-IST-3": {"recent_ok": 1, "recent_quota": 2, "day_ok": 1, "day_quota": 2},
    }
    domains = analyze_log_quality(
        meta, evidence, {r["unit"] for r in rows},
        probe_degraded_tags={"WARP-H2-LAX-1"},
    )
    assert domains["H2:LAX"]["low_quality"]
    plan = plan_log_rebalance(domains, time.time(), 0)
    assert plan is not None
    assert plan["trigger"] == "local_channel_degradation"
    assert plan["tag"] == "WARP-H2-LAX-1"
    assert plan["to"] == "IST"
    assert plan["source_channel_ok_rate"] is None


def test_global_ok_rate_scales_rebalance_cooldown_with_pressure():
    assert rebalance_cooldown(1800, 0.30, 0.20) == 1800
    assert rebalance_cooldown(1800, 0.10, 0.20) == 900
    assert rebalance_cooldown(1800, 0.00, 0.20) == 450
    assert rebalance_cooldown(1800, None, 0.20) == 1800


def test_entire_native_channel_probe_batch_failure_is_device_level_not_colo_level():
    _, degraded, device_bad = merge_channel_probe_health(
        {},
        {
            "ts": 1000,
            "channels": [
                {"channel": "WARP-H2-LAX-1", "result": None},
                {"channel": "WARP-H2-IST-2", "result": None},
            ],
        },
        now=1100,
    )
    assert device_bad
    assert degraded == set()


def test_host_resource_guard_only_blocks_clear_resource_exhaustion():
    assert not device_resource_pressure(2.0, 8, 1024 * 1024, 10 * 1024**3)
    assert device_resource_pressure(40.0, 8, 1024 * 1024, 10 * 1024**3)
    assert device_resource_pressure(1.0, 8, 128 * 1024, 10 * 1024**3)
    assert device_resource_pressure(1.0, 8, 1024 * 1024, 128 * 1024**2)


def test_single_channel_low_ok_ratio_triggers_local_reallocation_even_with_healthy_siblings():
    rows = [
        {"member_tag": "WARP-H2-LAX-1", "index": 1, "colo": "LAX", "unit": "usque-h2-1.service"},
        {"member_tag": "WARP-H2-LAX-2", "index": 2, "colo": "LAX", "unit": "usque-h2-2.service"},
        {"member_tag": "WARP-H2-IST-3", "index": 3, "colo": "IST", "unit": "usque-h2-3.service"},
        {"member_tag": "WARP-H2-IST-4", "index": 4, "colo": "IST", "unit": "usque-h2-4.service"},
    ]
    meta = build_channel_meta(rows, [], {})
    evidence = {
        "WARP-H2-LAX-1": {"recent_ok": 1, "recent_quota": 9, "day_ok": 1, "day_quota": 9},
        "WARP-H2-LAX-2": {"recent_ok": 20, "recent_quota": 0, "day_ok": 20, "day_quota": 0},
        "WARP-H2-IST-3": {"recent_ok": 4, "recent_quota": 1, "day_ok": 4, "day_quota": 1},
    }
    domains = analyze_log_quality(meta, evidence, {r["unit"] for r in rows})
    assert domains["H2:LAX"]["recent_ok_rate"] > 0.5
    assert domains["H2:LAX"]["low_quality"]
    plan = plan_log_rebalance(domains, time.time(), 0)
    assert plan is not None
    assert plan["trigger"] == "local_channel_degradation"
    assert plan["tag"] == "WARP-H2-LAX-1"
    assert plan["to"] == "IST"


def test_target_pools_only_include_nodes_preloaded_in_every_selector():
    pools = {
        "LAX": ["lax-a", "lax-b"],
        "IST": ["ist-a", "ist-b"],
        "GIG": ["gig-a"],
    }
    selector_sets = [
        {"lax-a", "lax-b", "ist-a"},
        {"lax-a", "ist-a", "ist-b"},
    ]
    assert filter_preloaded_target_pools(pools, selector_sets) == {
        "LAX": ["lax-a"],
        "IST": ["ist-a"],
    }
    assert filter_preloaded_target_pools(pools, []) == {}


def test_daily_reset_can_empty_only_a_temporary_colo():
    assert can_empty_source_for_daily_reset("GIG", "moved-tag", {"moved-tag": "LAX"})
    assert not can_empty_source_for_daily_reset(
        "IST", "moved-tag", {"moved-tag": "LAX", "home-tag": "IST"}
    )
    assert not can_empty_source_for_daily_reset("IST", "moved-tag", None)


def test_planner_preserves_the_last_baseline_home_tunnel():
    domains = {
        "H2:LAX": {
            "domain": "H2", "domain_key": "H2:LAX", "colo": "LAX", "active_tunnels": 3,
            "high_quality": False, "low_quality": True,
            "stable_ok_tunnels": 0, "recent_ok_tunnels": 0,
            "low_quality_tunnels": 3, "recent_quota_events": 11,
            "recent_ok_events": 0,
            "lines": {
                "WARP-H2-LAX-1": {
                    "tag": "WARP-H2-LAX-1", "low_quality": True,
                    "recent_ok": 0, "recent_quota": 6, "day_ok": 0,
                },
                "WARP-H2-LAX-2": {
                    "tag": "WARP-H2-LAX-2", "low_quality": True,
                    "recent_ok": 0, "recent_quota": 5, "day_ok": 0,
                },
                "WARP-H2-LAX-3": {
                    "tag": "WARP-H2-LAX-3", "low_quality": True,
                    "recent_ok": 0, "recent_quota": 2, "day_ok": 0,
                },
            },
        },
        "H2:IST": {
            "domain": "H2", "domain_key": "H2:IST", "colo": "IST", "active_tunnels": 1,
            "high_quality": True, "low_quality": False,
            "stable_ok_tunnels": 1, "recent_ok_tunnels": 1,
            "low_quality_tunnels": 0, "recent_quota_events": 0,
            "recent_ok_events": 10, "lines": {},
        },
    }
    plan = plan_log_rebalance(
        domains, time.time(), 0,
        baseline_assignments={
            "WARP-H2-LAX-1": "LAX",
            "WARP-H2-LAX-2": "IST",
            "WARP-H2-LAX-3": "IST",
        },
    )
    assert plan is not None
    assert plan["tag"] == "WARP-H2-LAX-2"
