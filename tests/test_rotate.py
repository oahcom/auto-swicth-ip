from pathlib import Path
import sys, time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest

import daemon as d

# 这里只覆盖 _rotate_once / _restart_warp_inplace 自己的语义。换线本体
# （_reconnect_warp_by_table、_restart_warp_line）一律替身。
#
# 本文件原先是「导入期直接跑断言」的脚本，pytest 收集到 0 条 —— `pytest tests/`
# 全绿，daemon.py 改坏了也没人知道。用例必须包成 test_* 才会被判分。


@pytest.fixture(autouse=True)
def _isolate_history(monkeypatch):
    """历史表、出口地址与换线本体，用例之间必须还原/封死。

    历史与 `_ACTIVE_WARP_IP` 是进程级全局，不还原则后面的用例读到前面用例写的
    值，结论由执行顺序决定（本项目踩过同类坑：落池时刻文件未隔离，连跑两次
    结论相反）。

    `_reconnect_warp_by_table` 必须在本文件里一律封死，而不是只在需要它的用例里
    替换：漏替换的用例平时绿只是因为线状态表恰好是空的，走到 no_warm_standby
    就返回。同一次 pytest 运行里只要前面的文件（test_daemon_unit 等）往
    `_WARP_LINE_STATE` 塞过候选，链路就会一路走到 `_switch_warp` → 真发 PUT
    改生产 selector。实测把候选播种进去后 `_rotate_once` 确实发出了
    `PUT /proxies/opencode-out`。
    """
    saved_hist = list(d._WARP_SWITCH_HISTORY)
    saved_active_ip = d._ACTIVE_WARP_IP
    saved_rotate_ts = d._last_rotate_ts
    # 只在 teardown 还原是不够的：别的文件（test_warp_refresh 等）会把它改成
    # "ip-new" 之类的值，本文件后续用例读到的就是那个残留，`_rotate_once` 拿它
    # 当当前出口地址去标脏，结论随执行顺序翻转（实测单跑绿、全量红两条）。
    d._ACTIVE_WARP_IP = None
    # 线表与 selector 快照同属进程级全局：`_rotate_once` 读 `active_warp_tag()`（走
    # 快照）再读线表地址判 was_blocked，两者只要有前文残留，本文件就会看到一条
    # 「有名字、有地址、还在惩罚期」的假当前线 —— was_blocked 为真时代码按设计
    # 跳过 gap 限速直捣 no_warm_standby，`too_frequent` 用例随之翻转。实测全量跑
    # 在 test_daemon_unit / test_warp_refresh 之后必红，单跑恒绿。
    monkeypatch.setattr(d, "_WARP_LINE_STATE", {})
    monkeypatch.setattr(d, "_CLASH_SNAP", {})
    # 槽位表同样是进程级状态：test_slot_failover 会把 6 个槽都标 ok，若这里
    # 不隔离，_fast_switch 会走真实的 slot 秒切，主路径用例记录的出口/地址
    # 全变成槽位里的值（且会尝试连本机 Clash API）。
    monkeypatch.setattr(d, "_SLOT_HEALTH", {})
    monkeypatch.setattr(d, "_MAIN_SLOT_NAME", {"name": None})
    monkeypatch.setattr(d, "_reconnect_warp_by_table",
                        lambda reason, interrupt=True, out=None: False)
    yield
    d._WARP_SWITCH_HISTORY[:] = saved_hist
    d._ACTIVE_WARP_IP = saved_active_ip
    d._last_rotate_ts = saved_rotate_ts


@pytest.fixture
def marked(monkeypatch):
    """`_mark_warp_ip_used` 的记录器：每次调用记 (ip, blocked, kind)。"""
    rec = []
    monkeypatch.setattr(d, "_mark_warp_ip_used",
                        lambda ip, now, blocked=False, kind=None, **kw:
                        rec.append((ip, blocked, kind)))
    return rec


def _fake_switch(reason, interrupt=True, out=None):
    out['tag'] = 'WARP-CF-9'
    out['ip'] = '2a09::new'
    out['switched_at'] = 12345.0
    return True


def _set_line(monkeypatch, tag, ip_of):
    monkeypatch.setattr(d, "active_warp_tag", lambda: tag)
    monkeypatch.setattr(d, "_warp_line_ip", ip_of)


def _hist(*rows):
    d._WARP_SWITCH_HISTORY[:] = list(rows)


# ---- reason 白名单 ----

@pytest.mark.parametrize("raw,want", [
    ('429 quota', 'rate429'), ('rate429', 'rate429'), ('abuse403', 'abuse403'),
    ('403 forbidden', 'abuse403'), ('proactive', 'proactive'),
    ('whatever', 'rate429'), ('', 'rate429'), (None, 'rate429'),
])
def test_normalize_reason(raw, want):
    assert d._normalize_rotate_reason(raw) == want


# ---- 合并 / 限速 / 无备线 ----

def test_coalesced_within_window(monkeypatch):
    monkeypatch.setattr(d, "_last_rotate_ts", time.time())
    r = d._rotate_once('rate429')
    assert r['reason'] == 'coalesced' and r['ok'] is True, r
    assert r['switched'] is False and r['switched_at'] > 0, r


def test_too_frequent_rejected(monkeypatch):
    # 间隔按 `_rotate_gap()` 取，不写死：gap = rate429_guard_sec/线数，9 条线时
    # 6.7s，线数涨到 40 条就压到 1.5s 地板，写死的 2.0 会越过闸门变成假失败。
    gap = d._rotate_gap()
    assert gap > 0.8, gap          # 合并窗 0.8s 必须窄于闸门，否则本用例测的是合并
    monkeypatch.setattr(d, "_last_rotate_ts", time.time() - max(1.0, gap / 2))
    r = d._rotate_once('rate429')
    assert r['reason'] == 'too_frequent' and r['ok'] is False, r


def test_quick_switch_failed_signals_restart(monkeypatch):
    """秒切失败 = 无可用闸口：不切线，回包让 9router 自重启，旧闸照常后台修。"""
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    calls = []
    monkeypatch.setattr(d, "_fast_switch",
                        lambda reason: calls.append("quick") or None)
    monkeypatch.setattr(d, "_reconnect_warp_by_table",
                        lambda reason, interrupt=True, out=None:
                        calls.append("sync") or False)
    monkeypatch.setattr(d, "_kick_background_repair",
                        lambda tag, ip, reason: calls.append("repair"))
    r = d._rotate_once('rate429')
    assert r['ok'] is True and r['switched'] is False, r
    assert r['reason'] == 'no_healthy_slot', r
    assert r['restart_required'] is True and r['line_unknown'] is True, r
    assert r['switch_to_url'] is None and r.get('active_tag') is None, r
    # 第 10/11 步已从错误切换主链路删除；旧闸统一由 finally 后台修。
    assert calls == ["quick", "repair"], calls


# ---- 换下来的出口拉黑；主动轮换不拉黑 ----

@pytest.mark.parametrize("reason", ['rate429', 'abuse403'])
def test_quick_switch_failed_still_marks_old_egress(monkeypatch, marked, reason):
    """切失败不切线，但被报错的旧线证据照样要记脏。"""
    _set_line(monkeypatch, 'WARP-CF-1', lambda tag: '2a09::old')
    sync_calls = []
    monkeypatch.setattr(d, "_reconnect_warp_by_table",
                        lambda *a, **kw: sync_calls.append(1) or False)
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    r = d._rotate_once(reason)
    assert r['ok'] and r['switched'] is False, r
    assert r['reason'] == 'no_healthy_slot' and r['restart_required'] is True, r
    assert sync_calls == [], "错误切换主链路不得再走同步换线"
    assert marked == [('2a09::old', True, reason)], marked


def test_proactive_does_not_mark(monkeypatch, marked):
    _set_line(monkeypatch, 'WARP-CF-1', lambda tag: '2a09::old')
    monkeypatch.setattr(d, "_reconnect_warp_by_table", _fake_switch)
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    r = d._rotate_once('proactive')
    assert r['ok'] and marked == [], marked


# ---- 迟到的 429 按发出时刻回溯，不许记到当前线上 ----
# 生产场景：请求在 WARP-CF-1 上发出，429 迟到几十秒，回来时出口已换成
# WARP-CF-9。旧实现把 WARP-CF-9 记成坏 IP。历史三元组 =
# (生效时刻, 线名, 当时的出口地址)。

def test_late_429_marks_line_at_send_time(monkeypatch, marked):
    _hist((100.0, 'WARP-CF-1', '2a09::old'), (200.0, 'WARP-CF-9', '2a09::new'))
    _set_line(monkeypatch, 'WARP-CF-9', lambda tag: '2a09::new')
    monkeypatch.setattr(d, "_reconnect_warp_by_table", _fake_switch)
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    d._rotate_once('rate429', request_started_at=150.0)   # 发出时是 CF-1
    assert marked == [('2a09::old', True, 'rate429')], marked


def test_sent_on_current_line_still_marks_it(monkeypatch, marked):
    _hist((100.0, 'WARP-CF-1', '2a09::old'), (200.0, 'WARP-CF-9', '2a09::new'))
    _set_line(monkeypatch, 'WARP-CF-9', lambda tag: '2a09::new')
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    d._rotate_once('rate429', request_started_at=250.0)
    assert marked == [('2a09::new', True, 'rate429')], marked


@pytest.mark.parametrize("started", [50.0, None])
def test_unknown_send_time_falls_back_to_current(monkeypatch, marked, started):
    """早于首条历史 / 调用方没传 → 不知道，退回当前线（旧行为不能变）。"""
    _hist((100.0, 'WARP-CF-1', '2a09::old'), (200.0, 'WARP-CF-9', '2a09::new'))
    _set_line(monkeypatch, 'WARP-CF-9', lambda tag: '2a09::new')
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    d._rotate_once('rate429', request_started_at=started)
    assert marked == [('2a09::new', True, 'rate429')], marked


def test_uses_address_at_send_time_not_current(monkeypatch, marked):
    """那条线在 429 在途期间被换了会话地址：必须用历史里那个地址。

    用此刻的地址等于把 24h 惩罚期记到一个刚换出来的干净地址上。
    """
    _hist((100.0, 'WARP-CF-1', '2a09::while-sent'),
          (200.0, 'WARP-CF-9', '2a09::new'))
    _set_line(monkeypatch, 'WARP-CF-9',
              lambda tag: {'WARP-CF-1': '2a09::refreshed-after',
                           'WARP-CF-9': '2a09::new'}.get(tag))
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    d._rotate_once('rate429', request_started_at=150.0)
    assert marked == [('2a09::while-sent', True, 'rate429')], marked


def test_same_line_inplace_reconnect_uses_send_time_address(monkeypatch, marked):
    """同一条线原地重连换了地址：selector 不动、tag 不变，只有地址变了。

    只比 tag 会把这条当「还是当前线」而取新地址 —— 那是迟到的 429 唯一
    没被修到的分支。
    """
    _hist((100.0, 'WARP-CF-1', '2a09::while-sent'))
    _set_line(monkeypatch, 'WARP-CF-1', lambda tag: '2a09::refreshed-after')
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    d._rotate_once('rate429', request_started_at=150.0)
    assert marked == [('2a09::while-sent', True, 'rate429')], \
        f'原地重连后必须记发出时的地址，实际 {marked}'


def test_unknown_address_on_other_line_marks_nothing(monkeypatch, marked):
    """回溯到另一条线但历史里没地址：不许退回标脏当前线。"""
    _hist((100.0, 'WARP-CF-1', None), (200.0, 'WARP-CF-9', '2a09::new'))
    _set_line(monkeypatch, 'WARP-CF-9', lambda tag: '2a09::new')
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    d._rotate_once('rate429', request_started_at=150.0)
    assert marked == [], marked


def test_sent_while_on_pool_marks_nothing(monkeypatch, marked):
    """发出时停在轮换池：那条 429 属于池节点，不归任何隧道。"""
    _hist((100.0, 'WARP-CF-1', '2a09::old'), (200.0, None, None),
          (300.0, 'WARP-CF-9', '2a09::new'))
    _set_line(monkeypatch, 'WARP-CF-9', lambda tag: '2a09::new')
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    d._rotate_once('rate429', request_started_at=250.0)
    assert marked == [], marked


def test_empty_history_falls_back_to_current(monkeypatch, marked):
    _hist()
    _set_line(monkeypatch, 'WARP-CF-9', lambda tag: '2a09::new')
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    d._rotate_once('rate429', request_started_at=250.0)
    assert marked == [('2a09::new', True, 'rate429')], marked


# ---- 历史写入点：落池与原地重连换址都必须落一条 ----

def test_switch_warp_records_address_from_caller(monkeypatch):
    """`_switch_warp` 记的必须是调用方传进来的新地址，不是线表里的旧地址。

    两个调用方都是「先切 selector、后写线地址表」（daemon.py:5620 与 5330
    都在 `_switch_warp` 之后），所以在 `_switch_warp` 内部读表拿到的必然是
    切换前的陈旧值。迟到的 429 回溯时用的正是这个地址 —— 记错就等于把惩罚期
    记到一个此刻可能已属于别人的地址上。
    """
    _hist()
    monkeypatch.setattr(d, "singbox_api",
                        lambda path, method="GET", body=None, **kw: (200, {}))
    monkeypatch.setattr(d, "_publish_clash_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(d, "_track_offline_refresh", lambda *a, **k: None)
    monkeypatch.setattr(d, "_warp_member", lambda t: {"tag": t})
    monkeypatch.setattr(d, "_current_mode", lambda: ("warp", "WARP-CF"))
    # 线表里是这条线**上一次**的地址
    monkeypatch.setattr(d, "_warp_line_ip", lambda t: "2a09::STALE-OLD")

    assert d._switch_warp("WARP-CF-B", ip="2a09::FRESH-NEW") is True
    assert d._WARP_SWITCH_HISTORY[-1][1:] == ("WARP-CF-B", "2a09::FRESH-NEW"), \
        d._WARP_SWITCH_HISTORY


def test_switch_warp_without_known_address_records_none(monkeypatch):
    """调用方不知道地址时记 None —— 回溯退化成不定罪，比记错地址安全。"""
    _hist()
    monkeypatch.setattr(d, "singbox_api",
                        lambda path, method="GET", body=None, **kw: (200, {}))
    monkeypatch.setattr(d, "_publish_clash_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(d, "_track_offline_refresh", lambda *a, **k: None)
    monkeypatch.setattr(d, "_warp_member", lambda t: {"tag": t})
    monkeypatch.setattr(d, "_current_mode", lambda: ("warp", "WARP-CF"))
    monkeypatch.setattr(d, "_warp_line_ip", lambda t: "2a09::STALE-OLD")

    d._switch_warp("WARP-CF-B")
    assert d._WARP_SWITCH_HISTORY[-1][1:] == ("WARP-CF-B", None), \
        d._WARP_SWITCH_HISTORY


def test_warp_line_at_never_returns_wrong_line_under_truncation(monkeypatch):
    """并发截断下必须要么给对的线、要么说「不知道」，不能给错的线。

    旧写法先 `[h[0] for h in hist]` 算索引、再 `hist[i]` 取值。两次之间若写线程
    执行了 `del hist[:-MAX]`，列表整体前移，同一索引就指向另一条记录 ——
    实测 20 万次读出现 21 次**错误的线**（真值 L100，返回 L101），尾部还 IndexError。

    这里真的开一个写线程不停 append+截断，读线程反复查同一个固定时刻。
    正确实现下答案要么是 L100、要么是 None（快照被换掉了来不及算）；
    出现任何别的线名就是错。
    """
    import threading

    max_n = d._WARP_SWITCH_HISTORY_MAX
    _hist(*[(float(i), f"L{i}", None) for i in range(max_n)])
    target = 100.0

    stop = threading.Event()
    wrong = []

    def writer():
        t = 1000.0
        while not stop.is_set():
            t += 0.001
            d._record_warp_switch_history(f"W{t}", t)
            # 必须让出 GIL：append 与 del 之间若不让出，读线程根本插不进
            # 那两个动作之间，缺陷在测试里就复现不出来（实测不让出时
            # 变异版 20 万次读 0 次错，让出后 3 次即命中）。
            time.sleep(0)

    def reader():
        for _ in range(20000):
            got = d._warp_line_at(target)
            if got is not None and got != ("L100", None):
                wrong.append(got)
                if len(wrong) >= 3:
                    stop.set()
                    return

    w = threading.Thread(target=writer, daemon=True)
    w.start()
    try:
        reader()
    finally:
        stop.set()
        w.join(timeout=5)

    assert wrong == [], f"给出了错误的线：{wrong}"


def test_history_records_pool_switch_as_none():
    _hist()
    d._record_warp_switch_history(None, 123.0)
    assert d._WARP_SWITCH_HISTORY[-1] == (123.0, None, None), d._WARP_SWITCH_HISTORY


def test_history_records_address_snapshot():
    _hist()
    d._record_warp_switch_history('WARP-CF-1', 123.0, '2a09::x')
    assert d._WARP_SWITCH_HISTORY[-1] == (123.0, 'WARP-CF-1', '2a09::x')


def test_history_is_capped():
    _hist()
    for i in range(d._WARP_SWITCH_HISTORY_MAX + 50):
        d._record_warp_switch_history('WARP-CF-1', float(i))
    assert len(d._WARP_SWITCH_HISTORY) == d._WARP_SWITCH_HISTORY_MAX
    assert d._WARP_SWITCH_HISTORY[-1][0] == float(d._WARP_SWITCH_HISTORY_MAX + 49)


def test_restart_inplace_records_new_address(monkeypatch):
    """原地重连换了会话地址后，历史必须跟着换址。

    否则迟到的 429 回溯到这条线时拿到换址前的旧地址，把已经不再承载流量的
    地址记成新坏账。
    """
    _hist((100.0, 'WARP-CF-1', '2a09::old'))
    monkeypatch.setattr(d, "_ACTIVE_WARP_IP", '2a09::old')
    monkeypatch.setattr(d, "_invalidate_warp_line_ip", lambda tag: None)
    monkeypatch.setattr(d, "_restart_warp_line", lambda m, rebind=False: True)
    monkeypatch.setattr(d, "_wait_port_ready", lambda port, t: True)
    monkeypatch.setattr(d, "_probe_refresh_egress", lambda port: '2a09::fresh')
    monkeypatch.setattr(d, "_ip_disqualified", lambda ip, now, guard: False)
    monkeypatch.setattr(d, "_warp_model_usable", lambda m, ip: True)
    monkeypatch.setattr(d, "_begin_segment", lambda ts: None)
    ok = d._restart_warp_inplace(
        {'tag': 'WARP-CF-1', 'port': 1, 'family': 'v6'}, '2a09::old')
    assert ok is True
    assert d._WARP_SWITCH_HISTORY[-1][1:] == ('WARP-CF-1', '2a09::fresh'), \
        d._WARP_SWITCH_HISTORY


# ---- HTTP 层：request_started_at 这个 key 必须真的被读出来 ----
# `_rotate_once` 自己有 20 多条用例，但 handler 是它唯一的线上入口。key 拼错
# 只会静默变成 None，一路退回「标脏当前线」—— 用例全绿、缺陷照旧。所以这里
# 走真实 UDS，把请求体发进去，看回溯用的是哪个时刻。

def _post_rotate(monkeypatch, payload, token="tok"):
    """把请求真的发进 _RotateHandler（UDS），返回 (status, json)。"""
    import http.client, json, os, socket, socketserver, tempfile, threading

    monkeypatch.setattr(d, "_API_TOKEN", token)

    class _Srv(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    tmpdir = tempfile.mkdtemp(prefix="asip-test-")
    sock = os.path.join(tmpdir, "rotate.sock")
    srv = None
    t = None
    conn = None
    try:
        srv = _Srv(sock, d._RotateHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        conn = http.client.HTTPConnection("localhost", timeout=10)
        conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.sock.connect(sock)
        conn.request("POST", "/rotate", body=json.dumps(payload),
                     headers={"X-Asip-Token": token,
                              "Content-Type": "application/json"})
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read())
    finally:
        if conn is not None:
            conn.close()
        if srv is not None:
            if t is not None and t.is_alive():
                srv.shutdown()
                t.join(timeout=2)
            srv.server_close()
        try:
            os.unlink(sock)
        except OSError:
            pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


def test_late_429_does_not_lift_rate_limit_on_current_line(monkeypatch):
    """回溯改的是「记到谁头上」，不能顺带解除限速。

    `was_blocked` 的原意是「当前出口已经脏了，再等 gap 也只是继续失败」，所以
    它必须只看**当前出口**。回溯把 `old_ip` 指向另一条线之后，若仍拿它判
    `was_blocked`，就是自证：同一函数下面刚把它标脏，于是恒为真，gap 对每一批
    迟到请求全部失效 —— 实测 4 次调用 4 次换线（对照 2 次），一次风暴换来连续
    换线、地址被成批烧光。

    换线后当前线会变，替身必须跟着变，否则「自我标脏」会让对照组也失灵。
    """
    state = {"cur": "WARP-CF-1", "n": 0,
             "ips": {"WARP-CF-1": "2a09::cur", "WARP-CF-2": "2a09::old"}}

    def _quick(reason):
        state["n"] += 1
        tag, ip = f"WARP-NEW{state['n']}", f"2a09::new{state['n']}"
        state["cur"] = tag
        state["ips"][tag] = ip
        return {"tag": tag, "egress": ip}

    monkeypatch.setattr(d, "active_warp_tag", lambda: state["cur"])
    monkeypatch.setattr(d, "_warp_line_ip", lambda tag: state["ips"].get(tag))
    monkeypatch.setattr(d, "_fast_switch", _quick)
    monkeypatch.setattr(d, "_append_warp_ip_history", lambda *a, **k: None)
    monkeypatch.setattr(d, "_warp_line_invalidate", lambda *a, **k: None)
    monkeypatch.setattr(d, "_probe_cache_forget", lambda *a, **k: None)
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    now = time.time()
    _hist((now - 50, "WARP-CF-2", "2a09::old"),
          (now - 10, "WARP-CF-1", "2a09::cur"))

    # 第一次：回溯到 CF-2，标脏它，换线成功。
    d._rotate_once('rate429', request_started_at=now - 50)
    assert state["cur"] == "WARP-NEW1"
    # 拨过 800ms 的合并窗，但仍在 gap 内：这一步要测的就是 gap。
    d._last_rotate_ts = time.time() - 1.0
    # 第二次仍回溯到同一条已脏的 CF-2：当前出口干净，必须被 gap 拦住。
    r = d._rotate_once('rate429', request_started_at=now - 50)
    assert r['reason'] == 'too_frequent' and not r.get('switched'), r
    assert state["cur"] == "WARP-NEW1", "不该因为历史地址脏就绕过限速"


def test_coalesced_still_marks_the_line_that_was_blocked(monkeypatch, marked):
    """合并窗只该省掉「换线」，不该把证据一起丢掉。

    迟到的 429 是成批涌进来的：第一条换线成功，其余全部命中 800ms 合并窗。
    若合并分支在记账之前就返回，那条真正发出请求的线一条都标不到，下一批
    候选又会把它原样选回来 —— 换线白做。
    """
    now = time.time()
    _hist((now - 50, 'WARP-CF-1', '2a09::old'),
          (now - 10, 'WARP-CF-9', '2a09::new'))
    _set_line(monkeypatch, 'WARP-CF-9', lambda tag: '2a09::new')
    monkeypatch.setattr(d, "_last_rotate_ts", now - 0.1)   # 落在 800ms 内
    r = d._rotate_once('rate429', request_started_at=now - 50)
    assert r['reason'] == 'coalesced', r
    assert marked == [('2a09::old', True, 'rate429')], \
        f'合并窗内也必须记到发出时那条线上，实际 {marked}'


def test_pool_egress_still_backtracks(monkeypatch, marked):
    """停在轮换池（current_tag 是 None）时，回溯不能整个跳过。

    前置若写成 `current_tag and ...`，池上回来的 429 会绕过全部判定，把一条
    根本没承载过它的线记成坏地址 —— 池切换到隧道后的第一波错误正是这种形态。
    """
    now = time.time()
    monkeypatch.setattr(d, "active_warp_tag", lambda: None)
    _hist((now - 50, 'WARP-CF-1', '2a09::old'),
          (now - 10, None, None))
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    d._rotate_once('rate429', request_started_at=now - 50)
    assert marked == [('2a09::old', True, 'rate429')], marked


def test_sent_on_pool_is_not_blamed_on_a_tunnel(monkeypatch, marked):
    """发出时就在轮换池：那条 429 不归任何隧道，谁都不许标。"""
    now = time.time()
    monkeypatch.setattr(d, "active_warp_tag", lambda: None)
    _hist((now - 50, 'WARP-CF-1', '2a09::old'),
          (now - 10, None, None))
    monkeypatch.setattr(d, "_last_rotate_ts", 0)
    d._rotate_once('rate429', request_started_at=now - 5)
    assert marked == [], marked


def test_line_at_tolerates_out_of_order_history(monkeypatch):
    """历史里时刻倒退时，二分必须仍给出正确的那条线。

    写入点记的是「这条路什么时候**知道**地址变了」，不是「什么时候生效」：
    `_restart_warp_inplace` 在 1.4~8.7s 的模型实测**之前**取 now，实测期间
    主循环可能又换了一次线，于是列表出现 [(t+3, C), (t, B)]。

    二分不要求单调是错的 —— 对非单调序列它不是「差一格」，而是返回另一条线：
    实测 ts=t+4 真实出口是 C，未修时返回 B（WARP-CF-B），把 429 记到一条
    当时根本没在服务的线上。
    """
    _hist((103.0, 'WARP-CF-C', 'ipC'), (100.0, 'WARP-CF-B', 'ipB'))
    assert d._warp_line_at(104.0) == ('WARP-CF-C', 'ipC'), \
        f"非单调历史下给出了错误的线：{d._warp_line_at(104.0)}"
    # 更早的时刻仍要看到 B：排序不能改变区间归属。
    assert d._warp_line_at(101.0) == ('WARP-CF-B', 'ipB')


def test_line_at_keeps_latest_on_equal_timestamps():
    """同一时刻两条记录：稳定排序保留追加先后，后者胜。"""
    _hist((100.0, 'L-A', 'ipA'), (100.0, 'L-B', 'ipB'))
    assert d._warp_line_at(100.0) == ('L-B', 'ipB')


def test_inline_address_drift_is_recorded_for_active_line(monkeypatch):
    """线内换址也要落历史 —— 地址漂移不只有换线一种。

    实测 36 条线里 17 条 `ip_ts` 晚于 `sel`。只记换线的话，这期间发出的 429
    回溯拿到的是这条线上一次的地址，把早已不承载流量的地址记成新坏账。
    """
    t0 = time.time() - 100
    _hist((t0, 'WARP-CF-9', 'A-before-drift'))
    monkeypatch.setattr(d, "active_warp_tag", lambda: 'WARP-CF-9')
    d._WARP_LINE_STATE['WARP-CF-9'] = {'ip': 'A-before-drift', 'ip_ts': t0}

    d._set_warp_line_ip('WARP-CF-9', 'B-after-drift')

    assert d._warp_line_at(t0 + 30) == ('WARP-CF-9', 'A-before-drift'), \
        "漂移之前的时刻仍应指旧地址"
    assert d._warp_line_at(time.time()) == ('WARP-CF-9', 'B-after-drift'), \
        "漂移之后应指新地址"


def test_inline_drift_of_standby_line_is_not_recorded(monkeypatch):
    """非当前出口的线换址不写历史。

    全池都记的话，20 条线每分钟一轮探测就能把 128 条历史灌满，真正的换线
    记录被挤掉 —— 而迟到 429 只可能来自正在承载流量的那条。
    """
    _hist((time.time(), 'WARP-CF-9', 'A'))
    monkeypatch.setattr(d, "active_warp_tag", lambda: 'WARP-CF-9')
    d._WARP_LINE_STATE['WARP-CF-1'] = {'ip': 'X'}

    d._set_warp_line_ip('WARP-CF-1', 'Y')

    assert len(d._WARP_SWITCH_HISTORY) == 1, d._WARP_SWITCH_HISTORY


def test_reclaim_foreign_pool_records_pool_interval(monkeypatch):
    """外部翻转 selector 到池上时，历史必须补一条「那一刻在池上」。

    落池已禁用时正常路径走 `_restart_warp_inplace`，不写落池记录；而测试
    进程、手工 curl 能直连 Clash API 静默翻转（实测发生过 4 次）。不补的话，
    落池期间发出的 429 回溯停在池之前最后一条隧道上，由它替池背锅。
    """
    _hist((time.time() - 100, 'WARP-CF-1', 'old-ip'))
    monkeypatch.setattr(d, "_current_mode", lambda: ("proxy", None))
    monkeypatch.setattr(d, "_switch_warp", lambda tag, **kw: True)
    monkeypatch.setattr(d, "_LAST_POOL_RECLAIM_TS", 0.0)
    monkeypatch.setitem(d.CFG["warp"], "proxy_fallback_enabled", False)

    assert d._reclaim_foreign_pool(time.time()) is True
    assert d._WARP_SWITCH_HISTORY[-1][1] is None, d._WARP_SWITCH_HISTORY


def test_reclaim_does_not_pass_current_egress_as_target_address(monkeypatch):
    """回收时不能把「切换前那个地址」当成目标线的新地址写进历史。

    `_ACTIVE_WARP_IP` 是被换下那条 WARP 线的地址，而 target 是另一条线。
    传它等于在 target 名下记一个不属于它的地址。
    """
    _hist()
    seen = {}

    def _fake_switch(tag, **kw):
        seen["tag"] = tag
        seen["ip"] = kw.get("ip", "MISSING")
        return True

    monkeypatch.setattr(d, "_current_mode", lambda: ("proxy", None))
    monkeypatch.setattr(d, "_switch_warp", _fake_switch)
    monkeypatch.setattr(d, "_LAST_POOL_RECLAIM_TS", 0.0)
    monkeypatch.setattr(d, "_ACTIVE_WARP_IP", 'ip-of-the-line-we-came-from')
    monkeypatch.setitem(d.CFG["warp"], "proxy_fallback_enabled", False)

    d._reclaim_foreign_pool(time.time())
    assert seen["ip"] != 'ip-of-the-line-we-came-from', seen


def test_http_layer_forwards_request_started_at(monkeypatch, marked):
    _hist((100.0, 'WARP-CF-1', '2a09::old'), (200.0, 'WARP-CF-9', '2a09::new'))
    _set_line(monkeypatch, 'WARP-CF-9', lambda tag: '2a09::new')
    monkeypatch.setattr(d, "_reconnect_warp_by_table", _fake_switch)
    monkeypatch.setattr(d, "_last_rotate_ts", 0)

    status, payload = _post_rotate(
        monkeypatch, {"reason": "rate429", "request_started_at": 150.0})

    assert status == 200 and payload["ok"], payload
    assert payload["switched"] is False, payload
    assert payload["reason"] == "no_healthy_slot", payload
    assert payload["restart_required"] is True, payload
    # 发出时是 CF-1（150s），不是当前线 CF-9 —— key 没被读出来就会记成
    # CF-9 的地址。
    assert marked == [('2a09::old', True, 'rate429')], marked


def test_http_layer_garbage_timestamp_does_not_500(monkeypatch, marked):
    """时间戳给了垃圾值：整条换线请求不能因此被丢弃。"""
    _hist((100.0, 'WARP-CF-9', '2a09::new'))
    _set_line(monkeypatch, 'WARP-CF-9', lambda tag: '2a09::new')
    monkeypatch.setattr(d, "_reconnect_warp_by_table", _fake_switch)
    monkeypatch.setattr(d, "_last_rotate_ts", 0)

    status, payload = _post_rotate(
        monkeypatch, {"reason": "rate429", "request_started_at": "nonsense"})

    assert status == 200, payload
    assert marked == [('2a09::new', True, 'rate429')], marked


# ---- 时间戳解析 ----

def test_as_ts_rejects_oversized_integer():
    """`float(10**400)` 抛 OverflowError，不是 ValueError。

    不接住会穿出 /rotate 的解析段，整条换线请求变成 500 —— 客户端当成
    「没换线」，于是不重试。
    """
    assert d._as_ts(10 ** 400) is None
    assert d._as_ts(float('nan')) is None
    assert d._as_ts('abc') is None
    assert d._as_ts(123.5) == 123.5


def test_background_repair_starts_after_quick_switch(monkeypatch):
    """秒切成功：后台修整必须在回包定型之后才启动，不与秒切并发。"""
    order = []
    monkeypatch.setattr(d, "_fast_switch",
                        lambda reason: (order.append("quick") or
                                        {"tag": "WARP-NEW", "egress": "2a09::new"}))
    monkeypatch.setattr(d, "_kick_background_repair",
                        lambda tag, ip, reason: order.append("repair"))
    monkeypatch.setattr(d, "_reconnect_warp_by_table",
                        lambda reason, interrupt=True, out=None:
                        order.append("sync") or False)
    d._last_rotate_ts = 0
    d._rotate_once("rate429")
    assert order == ["quick", "repair"], order


def test_quick_switch_failure_still_starts_background_repair(monkeypatch):
    """切失败也在 finally 后台修旧闸：重启信号不代替修整。"""
    order = []
    monkeypatch.setattr(d, "_fast_switch",
                        lambda reason: order.append("quick") or None)
    monkeypatch.setattr(d, "_kick_background_repair",
                        lambda tag, ip, reason: order.append("repair"))
    monkeypatch.setattr(d, "_probe_line_before_rotate",
                        lambda tag, ip, fresh=False: order.append("probe") or None)
    monkeypatch.setattr(d, "_reconnect_warp_by_table",
                        lambda reason, interrupt=True, out=None:
                        order.append("sync") or False)
    d._last_rotate_ts = 0
    r = d._rotate_once("rate429")
    assert r["reason"] == "no_healthy_slot" and r["restart_required"] is True, r
    assert order == ["quick", "repair"], order


def test_background_repair_still_runs_on_early_return(monkeypatch):
    """合并窗提前 return 也不能漏掉旧闸修整 —— finally 的意义就在这里。"""
    order = []
    monkeypatch.setattr(d, "_kick_background_repair",
                        lambda tag, ip, reason: order.append("repair"))
    d._last_rotate_ts = time.time()
    d._rotate_once("rate429")
    assert order == ["repair"], order


def test_background_repair_gets_the_attributed_offending_line(monkeypatch):
    """迟到 429 归因到旧线时，后台修的必须是旧线，不能是当前无辜线。"""
    seen = []
    monkeypatch.setattr(d, "active_warp_tag", lambda: "WARP-NEW")
    monkeypatch.setattr(d, "_warp_line_ip", lambda tag: "2a09::new")
    monkeypatch.setattr(d, "_warp_line_at",
                        lambda ts: ("WARP-OLD", "2a09::old"))
    monkeypatch.setattr(d, "_mark_warp_ip_used",
                        lambda ip, now, blocked=False, kind=None, **kw: None)
    monkeypatch.setattr(d, "_kick_background_repair",
                        lambda tag, ip, reason: seen.append((tag, ip, reason)))
    # 验 finally 里的归因入参：切成功与切失败现在都走 finally。
    monkeypatch.setattr(d, "_fast_switch",
                        lambda reason: {"tag": "WARP-NEW", "egress": "2a09::new"})
    monkeypatch.setattr(d, "_probe_line_before_rotate",
                        lambda tag, ip, fresh=False: None)
    d._last_rotate_ts = 0
    d._rotate_once("rate429", time.time() - 30, None, None)
    assert seen == [("WARP-OLD", "2a09::old", "rate429")], seen


def test_api_lock_deadline_times_out_when_lock_held():
    """_API_LOCK 被长时间占用时，_api_lock_deadline 必须在 deadline 内抛 _ApiLockTimeout。"""
    acquired = d._API_LOCK.acquire(timeout=1.0)
    assert acquired
    try:
        try:
            with d._api_lock_deadline(time.monotonic() + 0.05):
                assert False, "should have timed out"
        except d._ApiLockTimeout:
            pass
    finally:
        d._API_LOCK.release()


def test_slot_current_preserves_default_and_honors_explicit_timeout(monkeypatch):
    """无 timeout 时保持 slot_singbox_api 默认超时；传 timeout 时精确透传。"""
    got = []
    def fake_api(slot, path, method="GET", body=None, timeout=3, silent=False):
        got.append(timeout)
        return 200, {"now": "WARP-CF4"}
    monkeypatch.setattr(d, "slot_singbox_api", fake_api)
    monkeypatch.setattr(d, "_warp_member", lambda tag: {"tag": tag})
    monkeypatch.setattr(d, "_warp_line_ip", lambda tag: "2a09::1")
    tag, ip = d._slot_current({"name": "slot-1", "selector": "opencode-out"})
    assert (tag, ip) == ("WARP-CF4", "2a09::1")
    tag2, ip2 = d._slot_current({"name": "slot-1", "selector": "opencode-out"}, timeout=0.6)
    assert (tag2, ip2) == ("WARP-CF4", "2a09::1")
    assert got == [3, 0.6], got


def test_switch_warp_preserves_default_without_deadline_and_caps_with_deadline(monkeypatch):
    """无 lock_deadline 时保留 singbox_api 默认超时；有 lock_deadline 时受剩余预算上限约束。"""
    got = []
    def fake_api(path, method="GET", body=None, timeout=3, silent=False):
        got.append((method, timeout))
        return 200, {"now": "WARP-CF-1"}
    monkeypatch.setattr(d, "singbox_api", fake_api)
    monkeypatch.setattr(d, "_publish_clash_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(d, "_track_offline_refresh", lambda *a, **k: None)
    monkeypatch.setattr(d, "_warp_member", lambda t: {"tag": t})
    assert d._switch_warp("WARP-CF-2", ip="2a09::2") is True
    assert got == [("GET", 3), ("PUT", 3)], got
    got.clear()
    assert d._switch_warp("WARP-CF-3", ip="2a09::3", lock_deadline=time.monotonic() + 0.5) is True
    assert len(got) == 2 and all(0.05 < t <= 0.5 for _, t in got), got


def test_remaining_api_timeout_caps_and_raises_on_exhausted_budget():
    """共享总预算：剩余时间 > cap 时截断到 cap；<= 0.05s 时直接抛 _ApiLockTimeout。"""
    assert d._remaining_api_timeout(None, cap=1.0) == 1.0
    t_far = time.monotonic() + 5.0
    assert d._remaining_api_timeout(t_far, cap=1.0) == 1.0
    t_near = time.monotonic() + 0.4
    rem = d._remaining_api_timeout(t_near, cap=1.0)
    assert 0.1 < rem <= 0.4
    with pytest.raises(d._ApiLockTimeout):
        d._remaining_api_timeout(time.monotonic() + 0.02, cap=1.0)


def test_rotate_http_overloaded_returns_200_line_unknown_and_counts(monkeypatch):
    """_ApiLockTimeout 必须返回 HTTP 200 + line_unknown=True（兼容 9router 解析），并计入 api_lock_overloaded。"""
    before = d._api_stats.get("api_lock_overloaded", 0)
    monkeypatch.setattr(d, "_rotate_once", lambda *a, **kw: (_ for _ in ()).throw(d._ApiLockTimeout()))
    status, body = _post_rotate(monkeypatch, {"reason": "rate429"})
    assert status == 200, (status, body)
    assert body["ok"] is False and body["switched"] is False, body
    assert body["reason"] == "overloaded" and body["line_unknown"] is True, body
    assert body["retry_after_ms"] == 500, body
    assert d._api_stats.get("api_lock_overloaded", 0) == before + 1


def test_cleanup_atexit_stops_loop_before_closing_server(monkeypatch):
    """_cleanup_atexit 必须先置位 _ROTATE_STOP_EVENT 并等待服务线程退出，再 server_close，无启动竞态。"""
    called = []
    class _FakeSrv:
        def server_close(self):
            called.append("close")
    class _FakePool:
        def __init__(self, name):
            self.name = name
        def shutdown(self, wait=True):
            called.append((self.name, wait))
    class _FakeThread:
        def is_alive(self):
            return True
        def join(self, timeout=None):
            assert d._ROTATE_STOP_EVENT.is_set()
            called.append(("join", timeout))
    d._ROTATE_STOP_EVENT.clear()
    monkeypatch.setattr(d, "_ROTATE_SERVER", _FakeSrv())
    monkeypatch.setattr(d, "_ROTATE_THREAD", _FakeThread())
    monkeypatch.setattr(d, "_persist_api_stats", lambda *a, **k: None)
    monkeypatch.setattr(d, "_persist_ledger_shadow", lambda *a, **k: None)
    monkeypatch.setattr(d, "_health_pool", _FakePool("health"))
    monkeypatch.setattr(d, "_io_pool", _FakePool("io"))
    d._cleanup_atexit()
    assert d._ROTATE_STOP_EVENT.is_set()
    assert called[:2] == [("join", 1.5), "close"], called
    assert ("health", False) in called and ("io", False) in called, called
    d._ROTATE_STOP_EVENT.clear()


def test_bounded_pool_rejects_after_shutdown_without_leaking_semaphore():
    """shutdown 后的 submit 必须返回 None 且不泄漏信号量名额。"""
    pool = d._BoundedPool(max_workers=1, name_prefix="test-closed", queue=2)
    try:
        assert pool.stats()["available"] == 2
        pool.shutdown(wait=True)
        assert pool.submit(lambda: 1) is None
        assert pool.submit(lambda: 2) is None
        assert pool.submit(lambda: 3) is None
        assert pool.stats()["available"] == 2
    finally:
        pool.shutdown(wait=False)


def test_rotate_slot_overloaded_returns_200_line_unknown_and_counts(monkeypatch):
    """slot 路径 _ApiLockTimeout 必须与主路径一致：返回 HTTP 200 overloaded + 计数。"""
    before = d._api_stats.get("api_lock_overloaded", 0)
    monkeypatch.setattr(d, "_slot_by_proxy_url", lambda url: {"name": "slot-1", "port": 7890})
    monkeypatch.setattr(d, "_rotate_slot_once", lambda *a, **kw: (_ for _ in ()).throw(d._ApiLockTimeout()))
    status, body = _post_rotate(monkeypatch, {"reason": "rate429", "egress_proxy_url": "http://127.0.0.1:7890"})
    assert status == 200, (status, body)
    assert body["ok"] is False and body["switched"] is False, body
    assert body["reason"] == "overloaded" and body["line_unknown"] is True, body
    assert body["retry_after_ms"] == 500, body
    assert d._api_stats.get("api_lock_overloaded", 0) == before + 1


def test_pick_healthy_slot_propagates_lock_deadline(monkeypatch):
    """_pick_healthy_slot 必须把 lock_deadline 透传给 _slot_current 与 _proxy_gate_current。"""
    timeouts = []
    slots = [
        {"name": "slot-1", "port": 7890, "selector": "s1"},
        {"name": "slot-7", "port": 7896, "kind": "proxy", "selector": "proxy", "pool_selector": "proxy"},
    ]
    monkeypatch.setattr(d, "consumer_slots", lambda: slots)
    monkeypatch.setattr(d, "_slot_health", lambda name: {"status": "ok"})
    monkeypatch.setattr(d, "_slot_serving_name", lambda: None)
    def fake_api(slot, path, method="GET", body=None, timeout=3, silent=False):
        timeouts.append((slot["name"], timeout))
        if slot["name"] == "slot-7":
            return 200, {"now": "node-a"}
        return 200, {"now": None}
    monkeypatch.setattr(d, "slot_singbox_api", fake_api)
    gate, gtag, gip = d._pick_healthy_slot(None, lock_deadline=time.monotonic() + 0.4)
    assert gate["name"] == "slot-7" and gtag == "node-a" and gip is None
    assert len(timeouts) == 3
    assert all(0.05 < t <= 0.4 for _, t in timeouts), timeouts


def test_proxy_gate_rotate_node_respects_lock_deadline(monkeypatch):
    """_proxy_gate_rotate_node 必须在 lock_deadline 内约束所有 slot_singbox_api 超时。"""
    timeouts = []
    slot = {"name": "slot-7", "port": 7896, "kind": "proxy", "pool_selector": "proxy"}
    def fake_api(s, path, method="GET", body=None, timeout=3, silent=False):
        timeouts.append((method, timeout))
        if method == "GET":
            return 200, {"all": ["node-a", "node-b"], "now": "node-b"}
        return 200, {}
    monkeypatch.setattr(d, "slot_singbox_api", fake_api)
    monkeypatch.setattr(d, "_is_pool_node", lambda x: x.startswith("node-"))
    monkeypatch.setattr(d, "pick_next_node", lambda *a, **k: "node-b")
    monkeypatch.setattr(d, "_cool_down_node", lambda *a, **k: None)
    monkeypatch.setattr(d, "update_node_info_async", lambda *a, **k: None)
    monkeypatch.setattr(d.time, "sleep", lambda *a, **k: None)
    nxt = d._proxy_gate_rotate_node(slot, "node-a", "rate429", lock_deadline=time.monotonic() + 0.45)
    assert nxt == "node-b"
    assert len(timeouts) == 3
    assert all(0.05 < t <= 0.45 for _, t in timeouts), timeouts


def test_api_stats_concurrent_inc_and_snapshot(monkeypatch):
    """[A-P1-3] _api_stats 并发自增与快照读不得丢计数或抛 RuntimeError。"""
    import threading
    saved = dict(d._api_stats)
    monkeypatch.setitem(d._api_stats, "api_lock_overloaded", 0)
    errors = []

    def worker():
        try:
            for _ in range(200):
                d._api_stats_inc("api_lock_overloaded")
                _ = d._api_stats_snapshot()
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert not errors, errors
        assert d._api_stats_snapshot()["api_lock_overloaded"] == 1600
    finally:
        with d._API_STATS_LOCK:
            d._api_stats.clear()
            d._api_stats.update(saved)


def test_send_overloaded_notes_client_gone_on_disconnect(monkeypatch):
    """[A-P2-2] _send_overloaded 在对端断连（_send 返回 False）时必须记入 client_gone。"""
    gone = []
    monkeypatch.setattr(d, "_note_client_gone", lambda res: gone.append(res))
    monkeypatch.setattr(d, "_rotate_trace_fields", lambda req, out: {})
    monkeypatch.setitem(d._api_stats, "api_lock_overloaded", 0)

    h = d._RotateHandler.__new__(d._RotateHandler)
    monkeypatch.setattr(h, "_send", lambda code, payload: False)
    h._send_overloaded({"reason": "rate429"}, time.time())
    assert len(gone) == 1
    assert gone[0]["reason"] == "overloaded"
    assert d._api_stats_snapshot()["api_lock_overloaded"] >= 1


def test_fast_switch_to_proxy_gate_respects_lock_deadline(monkeypatch):
    """[A-P1-2] _fast_switch_to_proxy_gate 必须把 lock_deadline 透传给池探与切线。"""
    seen = {}
    monkeypatch.setattr(d, "opencode_out_on_warp",
                        lambda lock_deadline=None: seen.setdefault("on_warp", lock_deadline) is not None or True)
    monkeypatch.setattr(d, "_proxy_pool_healthy_cached",
                        lambda lock_deadline=None: seen.setdefault("pool", lock_deadline) is not None and True)
    monkeypatch.setattr(d, "_switch_warp",
                        lambda tag, ip=None, lock_deadline=None: seen.setdefault("sw", lock_deadline) is not None and True)
    monkeypatch.setattr(d, "_pool_selector_name", lambda: "proxy")
    monkeypatch.setattr(d, "_mark_warp_ip_used", lambda *a, **k: None)
    monkeypatch.setattr(d, "_write_json_atomic", lambda *a, **k: None)
    monkeypatch.setattr(d, "_begin_segment", lambda *a, **k: None)
    monkeypatch.setattr(d, "_exit_ledger_note", lambda *a, **k: None)

    dl = time.monotonic() + 0.8
    out = d._fast_switch_to_proxy_gate("rate429", "WARP-CF-1", lock_deadline=dl)
    assert out == {"tag": "proxy", "egress": None}
    assert seen == {"on_warp": dl, "pool": dl, "sw": dl}


def test_cleanup_atexit_skips_db_close_when_pool_drain_times_out(monkeypatch):
    """[A-P2-1] 线程池未在预算内排空时，_cleanup_atexit 不得强行关闭仍在使用的 _db_conn。"""
    closed = []

    class _FakeConn:
        def close(self):
            closed.append("closed")

    class _SlowPool:
        def shutdown(self, wait=True):
            pass
        def drain(self, timeout=1.0):
            return False

    monkeypatch.setattr(d, "_ROTATE_SERVER", None)
    monkeypatch.setattr(d, "_ROTATE_THREAD", None)
    monkeypatch.setattr(d, "_persist_api_stats", lambda *a, **k: None)
    monkeypatch.setattr(d, "_persist_ledger_shadow", lambda *a, **k: None)
    monkeypatch.setattr(d, "_health_pool", _SlowPool())
    monkeypatch.setattr(d, "_io_pool", _SlowPool())
    monkeypatch.setattr(d, "_db_conn", _FakeConn())
    d._cleanup_atexit()
    assert closed == []


def test_check_and_handle_fallback_lifecycle_and_debug_state(monkeypatch):
    """[B-02/B-04/B-06] 空列表不误置位；全死首轮告警；恢复记日志；/debug/state 暴露状态。"""
    logs = []
    monkeypatch.setattr(d, "log", lambda msg: logs.append(msg))
    monkeypatch.setattr(d, "_ALL_DEAD_FALLBACK", False)
    monkeypatch.setattr(d, "_DEAD_NODES", {"n1", "n2"})
    monkeypatch.setattr(d, "active_warp_tag", lambda *a, **k: None)
    monkeypatch.setattr(d, "_warp_line_fresh_candidates", lambda *a, **k: [])
    monkeypatch.setattr(d, "_slot_snapshot", lambda: [])

    # 空列表不得误置 _ALL_DEAD_FALLBACK
    assert d.check_and_handle_fallback([], "") is False
    assert d._ALL_DEAD_FALLBACK is False
    assert logs == []

    # 全死首轮告警并置位
    assert d.check_and_handle_fallback(["n1", "n2"], "") is True
    assert d._ALL_DEAD_FALLBACK is True
    assert d._api_debug_state()["all_dead_fallback"] is True
    assert any("全部节点不可用" in m for m in logs)

    # 恢复一个节点：清标志并打印恢复日志
    d._DEAD_NODES.discard("n1")
    assert d.check_and_handle_fallback(["n1", "n2"], "") is False
    assert d._ALL_DEAD_FALLBACK is False
    assert d._api_debug_state()["all_dead_fallback"] is False
    assert any("恢复可用" in m for m in logs)


def test_send_overloaded_picks_mem_only_standby_and_skips_trace(monkeypatch):
    """overloaded 必须纯内存挑非当前端口的 ok 备槽，且绝不调用 _rotate_trace_fields 或 Clash API。"""
    slots = [
        {"name": "slot-1", "port": 7890, "api_port": 9090},
        {"name": "slot-2", "port": 7892, "api_port": 9092},
        {"name": "slot-3", "port": 7893, "api_port": 9093},
    ]
    monkeypatch.setattr(d, "consumer_slots", lambda: slots)
    monkeypatch.setattr(d, "_proxy_gate_slot", lambda: None)
    monkeypatch.setattr(d, "_SLOT_REDIRECT_RR", {"index": 0})
    monkeypatch.setattr(d, "_SLOT_HEALTH", {
        "slot-1": {"status": "ok"},
        "slot-2": {"status": "bad"},
        "slot-3": {"status": "ok"},
    })
    monkeypatch.setattr(
        d, "_rotate_trace_fields",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not call _rotate_trace_fields")))
    monkeypatch.setattr(
        d, "_slot_current",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not touch Clash API")))

    sent = []
    h = d._RotateHandler.__new__(d._RotateHandler)
    monkeypatch.setattr(h, "_send", lambda code, payload: sent.append((code, payload)) or True)

    # 当前端口为 slot-1 (7890)，应跳过 slot-1 与 bad 的 slot-2，选出 slot-3
    h._send_overloaded({"egress_proxy_url": "http://127.0.0.1:7890"}, time.time())
    assert len(sent) == 1
    code, body = sent[0]
    assert code == 200
    assert body["reason"] == "overloaded"
    assert body["switched"] is False
    assert body["switch_to"] == "slot-3"
    assert body["switch_to_url"] == "http://127.0.0.1:7893"
    assert "offending_tag" not in body

    # 无其它 ok 备槽时返回 None
    monkeypatch.setattr(d, "_SLOT_HEALTH", {
        "slot-1": {"status": "ok"},
        "slot-2": {"status": "bad"},
        "slot-3": {"status": "repairing"},
    })
    h._send_overloaded({"egress_proxy_url": "http://127.0.0.1:7890"}, time.time())
    assert len(sent) == 2
    _, body2 = sent[1]
    assert body2["switch_to"] is None
    assert body2["switch_to_url"] is None
    assert body2["switch_to_egress"] is None


def test_send_overloaded_skips_same_egress_and_returns_switch_to_egress(monkeypatch):
    """overloaded 快选必须跳过与请求 egress_ip 同址的健康备槽，并回传 switch_to_egress。"""
    slots = [
        {"name": "slot-1", "port": 7890, "api_port": 9090},
        {"name": "slot-2", "port": 7892, "api_port": 9092},
        {"name": "slot-3", "port": 7893, "api_port": 9093},
    ]
    monkeypatch.setattr(d, "consumer_slots", lambda: slots)
    monkeypatch.setattr(d, "_proxy_gate_slot", lambda: None)
    monkeypatch.setattr(d, "_SLOT_REDIRECT_RR", {"index": 0})
    monkeypatch.setattr(d, "_SLOT_HEALTH", {
        "slot-1": {"status": "ok", "egress": "1.1.1.1"},
        "slot-2": {"status": "ok", "egress": "1.1.1.1"},
        "slot-3": {"status": "ok", "egress": "2.2.2.2"},
    })

    sent = []
    h = d._RotateHandler.__new__(d._RotateHandler)
    monkeypatch.setattr(h, "_send", lambda code, payload: sent.append((code, payload)) or True)

    # slot-2 虽然 status=='ok' 但与请求 egress_ip 同址，应跳过并选出 slot-3
    h._send_overloaded(
        {"egress_proxy_url": "http://127.0.0.1:7890", "egress_ip": "1.1.1.1"},
        time.time(),
    )
    assert len(sent) == 1
    code, body = sent[0]
    assert code == 200
    assert body["reason"] == "overloaded"
    assert body["switch_to"] == "slot-3"
    assert body["switch_to_url"] == "http://127.0.0.1:7893"
    assert body["switch_to_egress"] == "2.2.2.2"

    # 所有其它 ok 备槽均同址时返回 None
    monkeypatch.setattr(d, "_SLOT_HEALTH", {
        "slot-1": {"status": "ok", "egress": "1.1.1.1"},
        "slot-2": {"status": "ok", "egress": "1.1.1.1"},
        "slot-3": {"status": "ok", "egress": "1.1.1.1"},
    })
    h._send_overloaded(
        {"egress_proxy_url": "http://127.0.0.1:7890", "egress_ip": "1.1.1.1"},
        time.time(),
    )
    assert len(sent) == 2
    _, body2 = sent[1]
    assert body2["switch_to"] is None
    assert body2["switch_to_url"] is None
    assert body2["switch_to_egress"] is None


def test_send_overloaded_fail_closed_ipv6_norm_and_gate_fallback(monkeypatch):
    """avoid_egress 非空时：常规槽 egress=None 须 fail-closed 跳过、IPv6 规范化去重、第七闸口合法兜底。"""
    gate = {"name": "proxy-gate", "port": 7899, "api_port": 9099, "kind": "proxy_gate"}
    slots = [
        {"name": "slot-1", "port": 7890, "api_port": 9090},
        {"name": "slot-2", "port": 7892, "api_port": 9092},
        {"name": "slot-3", "port": 7893, "api_port": 9093},
        {"name": "slot-4", "port": 7894, "api_port": 9094},
        gate,
    ]
    monkeypatch.setattr(d, "consumer_slots", lambda: slots)
    monkeypatch.setattr(d, "_proxy_gate_slot", lambda: gate)
    monkeypatch.setattr(d, "_is_pool_gate", lambda s: s.get("kind") == "proxy_gate")
    monkeypatch.setattr(d, "_SLOT_REDIRECT_RR", {"index": 0})

    sent = []
    h = d._RotateHandler.__new__(d._RotateHandler)
    monkeypatch.setattr(h, "_send", lambda code, payload: sent.append((code, payload)) or True)

    # slot-2 egress=None（fail-closed 跳过），slot-3 IPv6 非压缩/大写同址（去重跳过），应选出 slot-4
    monkeypatch.setattr(d, "_SLOT_HEALTH", {
        "slot-1": {"status": "ok", "egress": "2a09:bac5:1::1"},
        "slot-2": {"status": "ok", "egress": None},
        "slot-3": {"status": "ok", "egress": "2A09:BAC5:0001::1"},
        "slot-4": {"status": "ok", "egress": "2a09:bac5:2::2"},
        "proxy-gate": {"status": "ok", "egress": None},
    })
    h._send_overloaded(
        {"egress_proxy_url": "http://127.0.0.1:7890", "egress_ip": "2a09:bac5:1::1"},
        time.time(),
    )
    assert len(sent) == 1
    _, body = sent[0]
    assert body["switch_to"] == "slot-4"
    assert body["switch_to_url"] == "http://127.0.0.1:7894"
    assert body["switch_to_egress"] == "2a09:bac5:2::2"

    # 所有常规槽要么 egress=None 要么同址，第七闸口 status='ok', egress=None 应作为合法兜底返回
    monkeypatch.setattr(d, "_SLOT_HEALTH", {
        "slot-1": {"status": "ok", "egress": "2a09:bac5:1::1"},
        "slot-2": {"status": "ok", "egress": ""},
        "slot-3": {"status": "ok", "egress": "2A09:BAC5:0001::1"},
        "slot-4": {"status": "ok", "egress": None},
        "proxy-gate": {"status": "ok", "egress": None},
    })
    h._send_overloaded(
        {"egress_proxy_url": "http://127.0.0.1:7890", "egress_ip": "2a09:bac5:1::1"},
        time.time(),
    )
    assert len(sent) == 2
    _, body2 = sent[1]
    assert body2["switch_to"] == "proxy-gate"
    assert body2["switch_to_url"] == "http://127.0.0.1:7899"
    assert body2["switch_to_egress"] is None


def test_assign_consumer_slots_ok_probe_backfills_tag_and_egress(monkeypatch):
    """assign_consumer_slots 复探返回 OK 标 ok 时，必须同步回填 tag 与 egress。"""
    slots = [{"name": "slot-2", "port": 7892, "api_port": 9092}]
    health = {"slot-2": {"status": "unknown", "tag": None, "egress": None}}
    monkeypatch.setattr(d, "consumer_slots", lambda: slots)
    monkeypatch.setattr(d, "_slot_serving_name", lambda: "slot-1")
    monkeypatch.setattr(d, "active_warp_tag", lambda: "warp-1")
    monkeypatch.setattr(d, "_is_pool_gate", lambda s: False)
    monkeypatch.setattr(d, "_slot_current", lambda s: ("warp-2", "2a09:bac5:2::2"))
    monkeypatch.setattr(d, "_warp_ip_is_blocked", lambda ip: False)
    monkeypatch.setattr(d, "_SLOT_HEALTH", health)
    monkeypatch.setattr(d, "_probe_line_for_slots", lambda tag, ip: {"verdict": "OK", "ms": 120})
    monkeypatch.setattr(d, "_save_slot_health", lambda: None)

    d.assign_consumer_slots(force=False)

    assert health["slot-2"]["status"] == "ok"
    assert health["slot-2"]["tag"] == "warp-2"
    assert health["slot-2"]["egress"] == "2a09:bac5:2::2"


def test_assign_consumer_slots_ok_probe_discards_stale_result_on_concurrent_rotate(monkeypatch):
    """复探 I/O 期间若并发 /rotate 标 repairing 或换线，迟到的 OK 探测结果必须被丢弃。"""
    slot = {"name": "slot-2", "port": 7892, "api_port": 9092}
    monkeypatch.setattr(d, "consumer_slots", lambda: [slot])
    monkeypatch.setattr(d, "_slot_serving_name", lambda: "slot-1")
    monkeypatch.setattr(d, "active_warp_tag", lambda: "warp-1")
    monkeypatch.setattr(d, "_is_pool_gate", lambda s: False)
    monkeypatch.setattr(d, "_slot_current", lambda s: ("warp-old", "2a09:bac5:1::1"))
    monkeypatch.setattr(d, "_warp_ip_is_blocked", lambda ip: False)
    monkeypatch.setattr(d, "_save_slot_health", lambda: None)

    # Case 1: 探测期间并发标 repairing，迟到 OK 不得把 status 改回 ok 或覆写 tag/egress
    health1 = {"slot-2": {"status": "unknown", "tag": None, "egress": None, "switched_at": 100.0}}
    monkeypatch.setattr(d, "_SLOT_HEALTH", health1)

    def _probe_triggers_repairing(tag, ip):
        d._slot_mark("slot-2", "repairing", "rate429")
        return {"verdict": "OK", "sec": 0.15}

    monkeypatch.setattr(d, "_probe_line_for_slots", _probe_triggers_repairing)
    d.assign_consumer_slots(force=False)
    assert health1["slot-2"]["status"] == "repairing"
    assert health1["slot-2"]["tag"] is None
    assert health1["slot-2"]["egress"] is None
    assert "probe_sec" not in health1["slot-2"]

    # Case 2: 探测期间并发 _slot_note_switch 换到新线，迟到旧线 OK 不得把 tag/egress 覆写回旧值
    health2 = {"slot-2": {"status": "unknown", "tag": "warp-old", "egress": "2a09:bac5:1::1", "switched_at": 100.0}}
    monkeypatch.setattr(d, "_SLOT_HEALTH", health2)

    def _probe_triggers_switch(tag, ip):
        d._slot_note_switch(slot, "warp-old", "2a09:bac5:1::1", "warp-new", "2a09:bac5:9::9", 200.0)
        d._slot_mark("slot-2", "ok")
        return {"verdict": "OK", "sec": 0.25}

    monkeypatch.setattr(d, "_probe_line_for_slots", _probe_triggers_switch)
    d.assign_consumer_slots(force=False)
    assert health2["slot-2"]["status"] == "ok"
    assert health2["slot-2"]["tag"] == "warp-new"
    assert health2["slot-2"]["egress"] == "2a09:bac5:9::9"
    assert health2["slot-2"]["switched_at"] == 200.0
    assert "probe_sec" not in health2["slot-2"]

    # Case 3: 探测期间并发标 bad，迟到 OK 不得把 bad 覆写回 ok
    health3 = {"slot-2": {"status": "unknown", "tag": None, "egress": None, "switched_at": 100.0}}
    monkeypatch.setattr(d, "_SLOT_HEALTH", health3)

    def _probe_triggers_bad(tag, ip):
        d._slot_mark("slot-2", "bad", "probe_fail")
        return {"verdict": "OK", "sec": 0.18}

    monkeypatch.setattr(d, "_probe_line_for_slots", _probe_triggers_bad)
    d.assign_consumer_slots(force=False)
    assert health3["slot-2"]["status"] == "bad"
    assert health3["slot-2"]["verdict"] == "probe_fail"
    assert health3["slot-2"]["tag"] is None
    assert health3["slot-2"]["egress"] is None
    assert "probe_sec" not in health3["slot-2"]


def test_note_client_gone_thread_safe_and_rate_limited(monkeypatch):
    """[P1-1] _note_client_gone 并发下不得丢计数，且 60s 窗内只打一次限流日志。"""
    import threading

    logs = []
    monkeypatch.setattr(d, "log", lambda msg: logs.append(msg))
    monkeypatch.setattr(d, "_CLIENT_GONE", {"count": 0, "last_log": 0.0, "last_switched": 0})
    monkeypatch.setitem(d._api_stats, "client_gone", 0)
    monkeypatch.setattr(d.time, "time", lambda: 1000.0)

    def worker():
        for _ in range(200):
            d._note_client_gone({"switched": True, "reason": "overloaded", "ms": 100})

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert d._CLIENT_GONE["count"] == 1600
    assert d._api_stats_snapshot()["client_gone"] == 1600
    assert len(logs) == 1


def test_cleanup_atexit_skips_db_close_when_rotate_drain_times_out(monkeypatch):
    """[P1-2] _ROTATE_DRAIN_EVENT.wait 超时时，即便线程池已排空也不得关闭 _db_conn。"""
    closed = []

    class _FakeConn:
        def close(self):
            closed.append("closed")

    class _FastPool:
        def shutdown(self, wait=True):
            pass
        def drain(self, timeout=1.0):
            return True

    class _UnfinishedEvent:
        def wait(self, timeout=None):
            return False

    monkeypatch.setattr(d, "_ROTATE_SERVER", None)
    monkeypatch.setattr(d, "_ROTATE_THREAD", None)
    monkeypatch.setattr(d, "_ROTATE_DRAIN_EVENT", _UnfinishedEvent())
    monkeypatch.setattr(d, "_persist_api_stats", lambda *a, **k: None)
    monkeypatch.setattr(d, "_persist_ledger_shadow", lambda *a, **k: None)
    monkeypatch.setattr(d, "_health_pool", _FastPool())
    monkeypatch.setattr(d, "_io_pool", _FastPool())
    monkeypatch.setattr(d, "_db_conn", _FakeConn())

    d._cleanup_atexit()
    assert closed == []


def test_fallback_to_proxy_respects_lock_deadline_on_switch_failure(monkeypatch):
    """[P1-3] _fallback_to_proxy 切 proxy 失败且带 lock_deadline 时禁止同步 _restart_warp_inplace。"""
    restarted = []
    monkeypatch.setattr(d, "_warp", lambda: {
        "proxy_fallback_enabled": True,
        "proxy_fallback_cooldown_sec": 60,
        "members": [],
    })
    monkeypatch.setattr(d, "_load_proxy_fallback_ts", lambda: 0.0)
    monkeypatch.setattr(d, "_proxy_pool_healthy_cached", lambda lock_deadline=None: True)
    monkeypatch.setattr(d, "_switch_warp", lambda tag, lock_deadline=None: False)
    monkeypatch.setattr(d, "_restart_warp_inplace",
                        lambda active, old_ip: restarted.append((active, old_ip)) or True)

    ok = d._fallback_to_proxy({"tag": "WARP-CF-1", "port": 1081}, "2a09::1", time.time(),
                              lock_deadline=time.monotonic() + 0.5)
    assert ok is False
    assert restarted == []


def test_proxy_pool_healthy_raises_timeout_without_blocking_shutdown(monkeypatch):
    """[P1-4] _proxy_pool_healthy 在 lock_deadline 超时时立刻抛 _ApiLockTimeout，不被慢探测拖住。"""
    import pytest

    def slow_probe(node, timeout_ms):
        time.sleep(2.5)
        return 50

    monkeypatch.setattr(d, "_probe_node", slow_probe)
    t0 = time.monotonic()
    with pytest.raises(d._ApiLockTimeout):
        d._proxy_pool_healthy(sample=2, nodes=["n1", "n2"], timeout_ms=2000,
                              lock_deadline=t0 + 0.25)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"should not block on slow worker shutdown, elapsed={elapsed:.2f}s"


def test_api_debug_state_stats_boot_only_diffs_counter_keys(monkeypatch):
    """[P2] _api_debug_state 的 stats_boot 只包含累计计数器键，排除 client_gone 与 persisted_at。"""
    monkeypatch.setattr(d, "active_warp_tag", lambda *a, **k: None)
    monkeypatch.setattr(d, "_warp_line_fresh_candidates", lambda *a, **k: [])
    monkeypatch.setattr(d, "_slot_snapshot", lambda: [])
    monkeypatch.setitem(d._api_stats, "calls", 15)
    monkeypatch.setitem(d._api_stats, "client_gone", 7)
    monkeypatch.setitem(d._api_stats, "persisted_at", 1700000000.0)
    monkeypatch.setattr(d, "_API_STATS_BASELINE", {"calls": 10})

    st = d._api_debug_state()
    assert st["stats"]["client_gone"] == 7
    assert st["stats_boot"]["calls"] == 5
    assert "client_gone" not in st["stats_boot"]
    assert "persisted_at" not in st["stats_boot"]


def test_pick_healthy_slot_mem_only_advances_rr_cursor_concurrently(monkeypatch):
    """[A-P1-1] _pick_healthy_slot_mem_only 连续与并发调用必须原子推进 RR 游标并均匀分流。"""
    import collections, threading

    slots = [
        {"name": "slot-1", "port": 7890, "api_port": 9090},
        {"name": "slot-2", "port": 7892, "api_port": 9092},
        {"name": "slot-3", "port": 7893, "api_port": 9093},
        {"name": "slot-4", "port": 7894, "api_port": 9094},
    ]
    monkeypatch.setattr(d, "consumer_slots", lambda: slots)
    monkeypatch.setattr(d, "_proxy_gate_slot", lambda: None)
    monkeypatch.setattr(d, "_SLOT_REDIRECT_RR", {"index": 0})
    monkeypatch.setattr(d, "_SLOT_HEALTH", {
        "slot-1": {"status": "ok"},
        "slot-2": {"status": "ok"},
        "slot-3": {"status": "ok"},
        "slot-4": {"status": "ok"},
    })

    seq = [d._pick_healthy_slot_mem_only("slot-1")["name"] for _ in range(6)]
    assert seq == ["slot-2", "slot-3", "slot-4", "slot-2", "slot-3", "slot-4"]

    monkeypatch.setattr(d, "_SLOT_REDIRECT_RR", {"index": 0})
    picked = []
    picked_lock = threading.Lock()

    def worker():
        local = [d._pick_healthy_slot_mem_only("slot-1")["name"] for _ in range(15)]
        with picked_lock:
            picked.extend(local)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    counts = collections.Counter(picked)
    assert counts == {"slot-2": 40, "slot-3": 40, "slot-4": 40}


def test_fallback_to_proxy_cooldown_port_open_respects_lock_deadline(monkeypatch):
    """[A-P1-2] _fallback_to_proxy 冷却分支的 _port_open 必须遵守 lock_deadline 并在超预算时抛 _ApiLockTimeout。"""
    import pytest

    monkeypatch.setattr(d, "_warp", lambda: {
        "socks_host": "127.0.0.1",
        "proxy_fallback_enabled": True,
        "proxy_fallback_cooldown_sec": 300,
        "members": [
            {"tag": "WARP-CF-1", "port": 1081},
            {"tag": "WARP-CF-2", "port": 1082},
            {"tag": "WARP-CF-3", "port": 1083},
        ],
    })
    now = time.time()
    monkeypatch.setattr(d, "_load_proxy_fallback_ts", lambda: now - 10)

    # 情况 1：预算已不足（<= 0.05），不应调用 create_connection，直接抛 _ApiLockTimeout
    calls = []
    def fail_connect(addr, timeout=None):
        calls.append((addr, timeout))
        raise AssertionError("should not attempt socket connect when deadline already expired")

    monkeypatch.setattr(d.socket, "create_connection", fail_connect)
    with pytest.raises(d._ApiLockTimeout):
        d._fallback_to_proxy({"tag": "WARP-CF-1", "port": 1081}, "2a09::1", now,
                             lock_deadline=time.monotonic() + 0.01)
    assert calls == []

    # 情况 2：首个不可达端口吃光预算后，立即抛 _ApiLockTimeout，绝不继续拖慢后续成员
    seen_timeouts = []
    def slow_timeout_connect(addr, timeout=None):
        seen_timeouts.append((addr[1], timeout))
        time.sleep(min(timeout or 0.5, 0.25))
        raise TimeoutError("timed out")

    monkeypatch.setattr(d.socket, "create_connection", slow_timeout_connect)
    t0 = time.monotonic()
    with pytest.raises(d._ApiLockTimeout):
        d._fallback_to_proxy({"tag": "WARP-CF-1", "port": 1081}, "2a09::1", now,
                             lock_deadline=t0 + 0.18)
    elapsed = time.monotonic() - t0
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0][0] == 1082
    assert seen_timeouts[0][1] <= 0.18
    assert elapsed < 0.8


def test_rotate_server_drain_covers_get_post_and_thread_spawn_window(monkeypatch):
    """[A-P1-3] _RotateServer 请求级计数覆盖 GET/POST、线程启动前窗口与线程创建失败回滚。"""
    import http.client, json, os, socket, tempfile, threading
    import pytest

    monkeypatch.setattr(d, "_API_TOKEN", "tok")
    monkeypatch.setattr(d, "_ROTATE_ACTIVE_COUNT", 0)
    d._ROTATE_DRAIN_EVENT.set()

    get_entered = threading.Event()
    post_entered = threading.Event()
    release = threading.Event()

    def blocked_health():
        get_entered.set()
        release.wait(timeout=3.0)
        return {"ok": True}

    def blocked_rotate(*a, **k):
        post_entered.set()
        release.wait(timeout=3.0)
        return {"ok": True, "switched": False, "reason": "noop"}

    monkeypatch.setattr(d, "_api_health_snapshot", blocked_health)
    monkeypatch.setattr(d, "_rotate_once", blocked_rotate)
    monkeypatch.setattr(d, "_rotate_trace_fields", lambda req, res: {})

    tmpdir = tempfile.mkdtemp(prefix="asip-drain-")
    sock = os.path.join(tmpdir, "rotate.sock")
    srv = None
    srv_thread = None
    try:
        srv = d._RotateServer(sock, d._RotateHandler)
        srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_thread.start()

        results = {}

        def do_req(key, method, path, body=None):
            conn = http.client.HTTPConnection("localhost", timeout=5)
            conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.sock.connect(sock)
            headers = {"X-Asip-Token": "tok"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            results[key] = (resp.status, json.loads(resp.read()))
            conn.close()

        t_get = threading.Thread(target=do_req, args=("get", "GET", "/health"))
        t_post = threading.Thread(target=do_req, args=("post", "POST", "/rotate", "{}"))
        t_get.start()
        t_post.start()

        assert get_entered.wait(timeout=3.0)
        assert post_entered.wait(timeout=3.0)
        with d._ROTATE_ACTIVE_LOCK:
            active_now = d._ROTATE_ACTIVE_COUNT
        assert active_now == 2
        assert not d._ROTATE_DRAIN_EVENT.is_set()

        release.set()
        t_get.join(timeout=3.0)
        t_post.join(timeout=3.0)
        assert d._ROTATE_DRAIN_EVENT.wait(timeout=2.0)
        with d._ROTATE_ACTIVE_LOCK:
            assert d._ROTATE_ACTIVE_COUNT == 0
        assert results["get"][0] == 200
        assert results["post"][0] == 200

        # 线程启动前计数已递增；若线程创建失败必须立即回滚，不得泄露计数
        observed_during_spawn = []
        orig_super = d.socketserver.ThreadingMixIn.process_request

        def failing_spawn(self, request, client_address):
            with d._ROTATE_ACTIVE_LOCK:
                observed_during_spawn.append((d._ROTATE_ACTIVE_COUNT, d._ROTATE_DRAIN_EVENT.is_set()))
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(d.socketserver.ThreadingMixIn, "process_request", failing_spawn)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            srv.process_request(None, None)
        monkeypatch.setattr(d.socketserver.ThreadingMixIn, "process_request", orig_super)

        assert observed_during_spawn == [(1, False)]
        with d._ROTATE_ACTIVE_LOCK:
            assert d._ROTATE_ACTIVE_COUNT == 0
        assert d._ROTATE_DRAIN_EVENT.is_set()
    finally:
        release.set()
        if srv is not None:
            if srv_thread is not None and srv_thread.is_alive():
                srv.shutdown()
                srv_thread.join(timeout=2)
            srv.server_close()
        try:
            os.unlink(sock)
        except OSError:
            pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


def test_note_client_gone_distinguishes_switched_vs_unswitched_log(monkeypatch):
    """[B-P2-1] _note_client_gone 必须按 switched 真实区分「本次已换线」与「本次未换线」。"""
    logs = []
    now = [1000.0]
    monkeypatch.setattr(d, "log", lambda msg: logs.append(msg))
    monkeypatch.setattr(d, "_CLIENT_GONE", {"count": 0, "last_log": 0.0, "last_switched": 0})
    monkeypatch.setitem(d._api_stats, "client_gone", 0)
    monkeypatch.setattr(d.time, "time", lambda: now[0])

    d._note_client_gone({"switched": False, "reason": "overloaded", "ms": 205})
    assert len(logs) == 1
    assert "本次未换线" in logs[0]
    assert "本次已换线" not in logs[0]
    assert "reason=overloaded" in logs[0]
    assert "客户端已超时断开" in logs[0]

    now[0] = 1070.0
    d._note_client_gone({"switched": True, "reason": "rate429", "ms": 310})
    assert len(logs) == 2
    assert "本次已换线" in logs[1]
    assert "换线生效" in logs[1]
