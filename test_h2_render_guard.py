"""H2 渲染的护栏（2026-11-04 实测踩到的）。

1. `free_devices()` 必须把**某几种目录/单元**排除在外，否则会把正在承载
   生产流量的设备当成空闲，渲染出「两条 usque 抢同一个 CF 设备」的拓扑。
2. 设备不够时**不许**缩小线上规模：渲染器按 0..n-1 编号，与线上编号重叠，
   一安装就把后面的线停掉。
3. 但「设备不够」不能把**台账里已经属于这批线的设备**算成不可用：原地重渲染
   换的是节点，一台设备都不换。只算空闲设备会得出 1 台，然后被第 2 条拒掉。
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

PROJECT = Path(__file__).resolve().parent


def _render_mod():
    sys.path.insert(0, str(PROJECT))
    spec = importlib.util.spec_from_file_location(
        "render_h2_lines", PROJECT / "deploy" / "render_h2_lines.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_probe_devices_are_never_reported_free(tmp_path, monkeypatch):
    """usque-probe* 是探测工具的独占设备池，不能被分给生产线路。"""
    mod = _render_mod()
    warp = tmp_path / ".warp"
    for name in ("usque10", "usque-probe1", "usque-probe2"):
        d = warp / name
        d.mkdir(parents=True)
        (d / "config.json").write_text("{}")
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    # 单元目录指向空的 tmp：否则会读到本机生产单元，结论取决于这台机器的
    # 部署状态（换台机器跑同一条用例会得到不同答案）。
    free = mod.free_devices(tmp_path / "units")
    assert free == ["usque10"], f"探测设备被当成空闲: {free}"


def test_device_without_usque_gets_the_symlink_not_dropped(tmp_path, monkeypatch):
    """只有 config.json 的设备目录要补上 usque 软链，不能直接发出去当空闲。

    2026-11-05 远端 9 台 `usque-h2new*` 注册成功但没建链接，渲染器把它们当空闲
    分给 10 条新线，单元起上去就是 `status=127` 无限重启（journal 里是
    `No such file or directory`），而 daemon 只看到这些线「取不到出口」。
    """
    mod = _render_mod()
    warp = tmp_path / ".warp"
    (warp / "usque-new").mkdir(parents=True)
    (warp / "usque-new" / "config.json").write_text("{}")
    monkeypatch.setattr(mod, "PROJECT", tmp_path)

    free = mod.free_devices(tmp_path / "units")
    assert free == ["usque-new"], free
    assert (warp / "usque-new" / "usque").is_symlink(), "没补链接"


def test_preview_does_not_repair_missing_usque_symlink(tmp_path, monkeypatch):
    """--print 只预览；不得因 free_devices 顺手创建 usque 软链。"""
    mod = _render_mod()
    warp = tmp_path / ".warp"
    device = warp / "usque-preview"
    device.mkdir(parents=True)
    (device / "config.json").write_text("{}")
    monkeypatch.setattr(mod, "PROJECT", tmp_path)

    free = mod.free_devices(tmp_path / "units", repair_links=False)

    assert free == ["usque-preview"]
    assert not (device / "usque").exists()
    assert not (device / "usque").is_symlink()


def test_broken_usque_symlink_is_rebuilt_not_passed_through(tmp_path, monkeypatch):
    """断链（软链在、目标不在）必须重建，不能当成「已经有链接」跳过。

    `exists()` 跟随软链、`is_symlink()` 不跟随：两者并列取反时，断链会同时
    满足「不存在」和「是软链」而跳过重建 —— 设备照样被发出去，单元照样
    `status=127`，症状与「完全没有链接」一模一样。
    """
    mod = _render_mod()
    warp = tmp_path / ".warp"
    d = warp / "usque-broken"
    d.mkdir(parents=True)
    (d / "config.json").write_text("{}")
    (d / "usque").symlink_to("../nowhere/usque")     # 目标不存在
    assert not (d / "usque").exists() and (d / "usque").is_symlink()
    # 共享二进制放到位，重建后链接才解析得开（没有它就只能断言 readlink）。
    (warp / "usque").mkdir()
    (warp / "usque" / "usque").write_text("")
    monkeypatch.setattr(mod, "PROJECT", tmp_path)

    free = mod.free_devices(tmp_path / "units")
    assert free == ["usque-broken"], free
    link = d / "usque"
    assert link.is_symlink() and link.exists(), f"断链没重建: {link} → {link.readlink()}"


def test_active_h2_units_occupy_their_devices(tmp_path, monkeypatch):
    """在跑 usque-h2-* 的设备必须算「已占用」。

    只扫 usque-warp* 时，19 条 H2 的 19 台设备全被报成空闲 —— 实测正是如此。
    """
    mod = _render_mod()
    warp = tmp_path / ".warp"
    for name in ("usque10", "usque11"):
        (warp / name).mkdir(parents=True)
        (warp / name / "config.json").write_text("{}")
    units = tmp_path / "units"
    units.mkdir()
    (units / "usque-h2-0.service").write_text(
        "WorkingDirectory=/x/.warp/usque10\n")
    monkeypatch.setattr(mod, "PROJECT", tmp_path)

    real_run = mod.subprocess.run
    monkeypatch.setattr(mod.subprocess, "run",
                        lambda *a, **k: type("R", (), {"stdout": "active"})())
    try:
        free = mod.free_devices(units)
    finally:
        monkeypatch.setattr(mod.subprocess, "run", real_run)
    assert free == ["usque11"], f"H2 占用的设备被当成空闲: {free}"


def test_new_colo_gets_a_member_and_old_ones_keep_their_numbers(tmp_path,
                                                                monkeypatch):
    """块模型里新冒出来的 colo 必须自动补成员，且既有编号一位都不许动。

    2026-11-05 实测：块模型 29 条 h2 渠道，`warp-outbound.json` 只有 19 个成员，
    BOM/FRA/GIG/LHR 四个新 colo 永远渲染不出来 —— `fixed_order` 只认既有成员。
    """
    mod = _render_mod()
    warp = tmp_path / ".warp"
    warp.mkdir()
    (warp / "warp-outbound.json").write_text(json.dumps([
        {"tag": "WARP-H2-NRT-0"}, {"tag": "WARP-H2-NRT-13"},
        {"tag": "WARP-H2-LAX-15"},
    ]))
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    # 新测 colo 不再隐式扩成生产成员；显式渠道目标才授权新增。
    monkeypatch.setattr(mod.warp_blocks, "load_channel_overrides",
                        lambda: {"BOM": {"h2_channels": 1}})
    chs = [{"colo": c} for c in ("NRT", "NRT", "LAX", "BOM")]
    order, added = mod._member_order(chs)
    assert [t for t, _ in order[:3]] == ["WARP-H2-NRT-0", "WARP-H2-NRT-13",
                                         "WARP-H2-LAX-15"]
    # 续号从既有最大编号 +1 起：16，不是 1，也不是成员个数
    assert added == ["WARP-H2-BOM-16"], added
    assert order[3] == ("WARP-H2-BOM-16", "BOM")


def test_expansion_runs_even_when_block_map_yields_channels(tmp_path,
                                                            monkeypatch):
    """扩张逻辑不能只活在「块模型一条也没筛出」那个分支里。

    2026-11-05 实测两台机器同一份代码：本地 31 条、远端 22 条。差的 9 条正是
    块模型没覆盖的新 colo —— 扩张代码原文写在 `if not out:` 里面，而块模型
    通常总能筛出几条，于是生产上从没执行过。远端 block-map 有 43 个 h2 节点、
    8 个 colo，投产的却只有块模型那一份 22 条。
    """
    mod = _render_mod()
    monkeypatch.setattr(mod.warp_blocks, "load_map", lambda: {
        "a.nrt:443-any": {"colo": "NRT", "carrier": "h2"},
        "b.nrt:443-any": {"colo": "NRT", "carrier": "h2"},
        "c.bom:443-any": {"colo": "BOM", "carrier": "h2"},
    })
    # 块模型只筛出 NRT 那一条；BOM 不在它返回的列表里。
    monkeypatch.setattr(mod.warp_blocks, "channels",
                        lambda cfg, nodes, **kwargs: [{"tag": "WARP-H2-NRT-0",
                                             "node": "a.nrt:443-any",
                                             "index": 0, "family": "v4"}])
    monkeypatch.setitem(mod.CFG["warp"].setdefault("blocks", {}),
                        "channels_per_block", 2)
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    monkeypatch.setitem(mod.CFG["warp"], "blocks",
                        {**mod.CFG["warp"]["blocks"], "table": [
                            {"colo": "NRT"}, {"colo": "BOM"}]})
    out = mod.h2_channels()
    assert [c["tag"] for c in out][0] == "WARP-H2-NRT-0"
    assert "WARP-H2-BOM-1" in [c["tag"] for c in out], \
        f"块模型筛出 1 条时扩张逻辑没跑，实际 {[c['tag'] for c in out]}"


def test_missing_node_skips_one_line_not_the_whole_batch(tmp_path, monkeypatch):
    """落地节点从订阅里消失时只跳过那一条线。

    2026-11-05 远端部署实测：`normal.cn.greatgameupload.org:25526-any` 既不在
    主配置也不在沉睡池，`node_outbound` 抛 KeyError 冒到 `render()` 外面 ——
    H2 渲染整批失败，22 条线一条都没写，输出里只有一段 traceback。
    """
    mod = _render_mod()
    warp = tmp_path / ".warp"
    (warp / "h2").mkdir(parents=True)
    for name in ("usque10", "usque11"):
        (warp / name).mkdir()
        (warp / name / "config.json").write_text("{}")
    (warp / "warp-outbound.json").write_text(json.dumps([
        {"tag": "WARP-H2-NRT-0"}, {"tag": "WARP-H2-NRT-1"}]))
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    monkeypatch.setattr(mod, "free_devices", lambda *a, **k: ["usque10", "usque11"])
    monkeypatch.setattr(mod, "h2_channels", lambda: [
        {"tag": "WARP-H2-NRT-0", "member_tag": "WARP-H2-NRT-0", "colo": "NRT",
         "node": "n-gone", "nodes": ["n-gone"]},
        {"tag": "WARP-H2-NRT-1", "member_tag": "WARP-H2-NRT-1", "colo": "NRT",
         "node": "n-ok", "nodes": ["n-ok"]},
    ])

    def _ob(tag):
        if tag == "n-gone":
            raise KeyError(tag)
        return {"type": "socks", "tag": tag}

    monkeypatch.setattr(mod, "node_outbound", _ob)
    monkeypatch.setattr(mod, "_alive_many", lambda *a, **k: {})
    rc = mod.render(print_only=True)
    assert rc == 0, f"只读预览应显示可用部分 (rc={rc})"

    # 实际渲染不能把不完整结果写成新台账/配置。
    rc = mod.render()
    assert rc == 1, "生产渲染必须拒绝缺少当前节点定义的部分结果"
    assert not (warp / "h2" / "singbox.json").exists()
    assert not (warp / "h2" / "channels.json").exists()


def _render_full(tmp_path, monkeypatch, mod, nodes):
    """在 tmp 项目里真的落盘渲染一次，返回生成的 singbox.json。"""
    warp = tmp_path / ".warp"
    (warp / "h2").mkdir(parents=True)
    for name in ("usque10", "usque11"):
        (warp / name).mkdir()
        (warp / name / "config.json").write_text("{}")
    (warp / "warp-outbound.json").write_text(json.dumps([
        {"tag": "WARP-H2-NRT-0"}, {"tag": "WARP-H2-NRT-1"}]))
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    monkeypatch.setattr(mod, "free_devices",
                        lambda *a, **k: ["usque10", "usque11"])
    monkeypatch.setattr(mod, "get_singbox_secret", lambda: "test-secret")
    monkeypatch.setattr(mod, "_alive_many", lambda *a, **k: {})
    monkeypatch.setattr(mod, "h2_channels", lambda: [
        {"tag": "WARP-H2-NRT-0", "member_tag": "WARP-H2-NRT-0", "colo": "NRT",
         "node": "n1", "nodes": ["n1", "n2"]},
        {"tag": "WARP-H2-NRT-1", "member_tag": "WARP-H2-NRT-1", "colo": "NRT",
         "node": "n2", "nodes": ["n2", "n3"]},
    ])
    monkeypatch.setattr(mod, "node_outbound",
                        lambda t: {"type": "socks", "tag": t})
    monkeypatch.setenv("ASIP_SYSTEM_UNIT_DIR", str(units))
    assert mod.render() == 0
    return json.loads((warp / "h2" / "singbox.json").read_text())


def test_each_line_routes_through_a_selector(tmp_path, monkeypatch):
    """换 H2 节点必须能只动一条线：规则落在 selector 上，而不是直接指出站。

    直接指出站时，换节点只能改共享配置并重启 asip-h2-singbox —— 31 条线一起
    断（既定事实 13d 第 2 条）。selector 让 daemon 用 `PUT /proxies/<sel>`
    切到已声明的候选出站，进程不动。
    """
    mod = _render_mod()
    cfg = _render_full(tmp_path, monkeypatch, mod, None)
    outb = {o["tag"]: o for o in cfg["outbounds"]}
    sels = [o for o in cfg["outbounds"] if o["type"] == "selector"]
    assert len(sels) == 2, f"每条线一个 selector，实际 {len(sels)}"
    for rule in cfg["route"]["rules"]:
        assert outb[rule["outbound"]]["type"] == "selector", rule
    # 候选池全量声明：不在配置里的出站 PUT 不过去（sing-box 回 400）。
    # 同块多条线共用整个块池（`pools_by_colo`），当前节点排在各自池首。
    assert outb["h2-sel-0"]["outbounds"] == ["h2-n1", "h2-n2", "h2-n3"]
    assert outb["h2-sel-0"]["default"] == "h2-n1"
    assert outb["h2-sel-1"]["outbounds"] == ["h2-n2", "h2-n1", "h2-n3"]
    assert outb["h2-sel-1"]["default"] == "h2-n2"
    # 出站按节点全局去重：n2 被两条线共用，只写一份。
    assert [o["tag"] for o in cfg["outbounds"]].count("h2-n2") == 1
    assert cfg["experimental"]["clash_api"]["secret"] == "test-secret"


def test_h2_switch_is_a_selector_put_and_never_restarts(monkeypatch):
    """H2 换节点 = PUT selector；成功即生效，不重启 usque、不重启共享 sing-box。"""
    import daemon

    calls = []

    class Fake:
        def request_json(self, method, path, body=None, **k):
            calls.append((method, path, body))
            return 204, None

    monkeypatch.setattr(daemon, "_h2_clash", lambda: Fake())
    m = {"tag": "WARP-H2-NRT-0", "kind": "h2", "index": 0}
    assert daemon._h2_select(m, "n2") == "ok"
    assert calls == [("PUT", "proxies/h2-sel-0", {"name": "h2-n2"})], calls
    # 节点不在候选池 → 400 → "gone"（该重渲染，而不是重试）
    Fake.request_json = lambda *a, **k: (400, None)
    assert daemon._h2_select(m, "nope") == "gone"


def test_h2_repair_switches_node_before_restarting(monkeypatch):
    """取不到出口时先换节点：重启 usque 换的是同一节点上的新会话，救不了。"""
    import daemon

    monkeypatch.setattr(daemon, "_warp", lambda: {"node_rotation_interval_sec": 60})
    monkeypatch.setattr(daemon, "_warp_member",
                        lambda t: {"tag": t, "kind": "h2", "index": 3})
    monkeypatch.setattr(daemon, "_h2_clash", lambda: type("F", (), {
        "selector_state": lambda self, s: (["h2-a", "h2-b", "h2-c"], "h2-a")})())
    moved, inval, restarts = [], [], []
    monkeypatch.setattr(daemon, "_rehome_one",
                        lambda t, n: (moved.append(n), "ok")[1])
    monkeypatch.setattr(daemon, "_invalidate_warp_line_ip",
                        lambda t: inval.append(t))
    monkeypatch.setattr(daemon, "_warp_line_restart",
                        lambda *a, **k: restarts.append(a))
    daemon._NODE_NEXT_CHECK.clear()
    assert daemon._h2_repair({"tag": "WARP-H2-X-3", "kind": "h2", "index": 3})
    # 按池序轮转：当前 a 的下一个是 b
    assert moved == ["b"] and inval == ["WARP-H2-X-3"]
    assert restarts == [], "换节点路径不该重启任何东西"
    # 当前是池尾时回绕到池首
    monkeypatch.setattr(daemon, "_h2_clash", lambda: type("F", (), {
        "selector_state": lambda self, s: (["h2-a", "h2-b"], "h2-b")})())
    daemon._NODE_NEXT_CHECK.clear()
    daemon._h2_repair({"tag": "WARP-H2-X-3", "kind": "h2", "index": 3})
    assert moved[-1] == "a", moved
    # 节流：一个 interval 内不再换
    daemon._NODE_NEXT_CHECK["WARP-H2-X-3"] = 9e18
    assert not daemon._h2_repair({"tag": "WARP-H2-X-3", "kind": "h2",
                                  "index": 3})


def test_h2_exhausted_pool_stops_the_restart_loop(monkeypatch):
    """整池试遍仍取不到出口 → 判定「重启没意义」，不再每轮重启 usque。

    H2 的落地节点在共享 sing-box 的 selector 里，`warp_wg` 台账里没有它们，
    所以 `_line_node_cannot_carry` 查台账永远 `node=None`、恒返回 False ——
    实测 2026-11-05 SLC-11/12/24 的 4 个 bilibili 节点 TCP 全死，`ever_ip`
    始终 False，仍每 ~2 分钟重启一次 usque-h2-N（fail_streak 1500+）。
    """
    import daemon

    monkeypatch.setattr(daemon, "_warp", lambda: {"node_rotation_interval_sec": 60})
    monkeypatch.setattr(daemon, "_warp_member",
                        lambda t: {"tag": t, "kind": "h2", "index": 3})
    names = ["h2-a", "h2-b"]
    cur = {"now": "h2-a"}
    monkeypatch.setattr(daemon, "_h2_clash", lambda: type("F", (), {
        "selector_state": lambda self, s: (names, cur["now"])})())
    monkeypatch.setattr(daemon, "_rehome_one", lambda t, n: "ok")
    monkeypatch.setattr(daemon, "_invalidate_warp_line_ip", lambda t: None)
    # 换成新字典而不是 `.clear()`：这三个是模块级全局，clear 会漏到下一条用例
    # （实测本用例先跑时，`test_h2_repair_switches_node_before_restarting`
    # 看到 `_H2_TRIED` 里残留的 c，换节点断言从 b 变成 c 而转红）。
    monkeypatch.setattr(daemon, "_NODE_NEXT_CHECK", {})
    monkeypatch.setattr(daemon, "_H2_TRIED", {})
    monkeypatch.setattr(daemon, "_H2_POOL_DEAD", {})
    m = {"tag": "WARP-H2-X-3", "kind": "h2", "index": 3}
    # 还没试过候选：不能判死（刚启动/池子刚重渲染）。
    assert daemon._line_node_cannot_carry(m["tag"]) is False
    assert daemon._h2_repair(m)                       # a → b
    assert daemon._line_node_cannot_carry(m["tag"]) is False
    cur["now"] = "h2-b"
    daemon._NODE_NEXT_CHECK.clear()
    assert daemon._h2_repair(m)                       # b → a
    # 整池都试过且都不通：重启 usque 换的只是同一个死节点上的新会话。
    daemon._NODE_NEXT_CHECK.clear()
    assert not daemon._h2_repair(m), "整池试遍后不该再换"
    assert daemon._line_node_cannot_carry(m["tag"]) is True
    # 池子重渲染多出一个新节点 → 换得出去、判死随之解除（自愈，无需重启）。
    names.append("h2-c")
    cur["now"] = "h2-a"
    daemon._NODE_NEXT_CHECK.clear()
    assert daemon._h2_repair(m)
    assert daemon._line_node_cannot_carry(m["tag"]) is False
    # 重试窗口到点后自动重走整池（否则节点恢复后这条线永久停产）。
    import time as _t
    daemon._H2_POOL_DEAD[m["tag"]] = _t.time() - daemon._H2_POOL_DEAD_RETRY_SEC - 1
    daemon._NODE_NEXT_CHECK.clear()
    assert daemon._h2_repair(m)
    assert daemon._line_node_cannot_carry(m["tag"]) is False
    # **从没出过口的线一律不重启**：重启 usque 拿到的是同一节点上的新会话，
    # 问题在节点/链路。实测 2026-11-05 换节点后 1~2s 就重启，新节点根本没被
    # 探测过就被掐掉，1779 次重启一次也没出过口。这条**不依赖整池试遍**。
    daemon._H2_POOL_DEAD.clear()
    monkeypatch.setattr(daemon, "_warp_line_state",
                        lambda t: {m["tag"]: {"ever_ip": False,
                                              "last_probe_ts": 12345.0}}.get(t, {}))
    assert daemon._line_node_cannot_carry(m["tag"]) is True, \
        "探过但从没出过口 → 重启没意义，换节点才算动作"
    # 出过口的线相反：更可能是本机会话僵死，重启是唯一修法 —— 只有整池
    # 试遍（`_H2_POOL_DEAD`）才判死。
    monkeypatch.setattr(daemon, "_warp_line_state",
                        lambda t: {m["tag"]: {"ever_ip": True,
                                              "last_probe_ts": 12345.0}}.get(t, {}))
    assert daemon._line_node_cannot_carry(m["tag"]) is False, \
        "出过口且池子没试遍 → 允许重启（可能只是本机会话僵死）"
    daemon._H2_POOL_DEAD[m["tag"]] = _t.time()
    assert daemon._line_node_cannot_carry(m["tag"]) is True, \
        "出过口但整池试遍 → 重启也换不到能承载的节点"
    # 还没探过的线不判死（刚 apply 完，last_probe_ts 为空不说明任何问题）。
    daemon._H2_POOL_DEAD.clear()
    monkeypatch.setattr(daemon, "_warp_line_state",
                        lambda t: {m["tag"]: {"ever_ip": False}}.get(t, {}))
    assert daemon._line_node_cannot_carry(m["tag"]) is False, \
        "没探过不能判死"


def test_noaddr_lock_release_switches_node_first(monkeypatch):
    """「连续 5h 取不到出口」的锁到期时，H2 先后换节点再解锁。

    只解锁不换节点的话，下一轮探测还是同一个死节点：3 次 unknown → 换节点 →
    整池试遍 → 又 5h 无地址被锁，一圈回到原点。实测 2026-11-05 NRT-13 /
    SLC-11 / TPE-5 / TPE-6 各停了约 700 分钟没有任何探测。
    """
    import time
    import daemon

    repaired = []
    monkeypatch.setattr(daemon, "_warp", lambda: {
        "channel_ban_hold_enabled": True, "members": []})
    monkeypatch.setattr(daemon, "_warp_member",
                        lambda t: {"tag": t, "kind": "h2", "index": 3})
    monkeypatch.setattr(daemon, "_h2_repair",
                        lambda m: (repaired.append(m["tag"]), True)[1])
    monkeypatch.setattr(daemon, "_backfill_close", lambda t: False)
    monkeypatch.setattr(daemon, "_backfill_reconcile", lambda n: None)
    monkeypatch.setattr(daemon, "_backfill_open", lambda *a, **k: None)
    stale = time.time() - 60
    daemon._WARP_LINE_STATE.clear()
    daemon._WARP_LINE_STATE["WARP-H2-TPE-5"] = {
        "ban_hold_until": stale, "stop_probe": True,
        "ban_noaddr_since": stale - 5 * 3600, "ban_noaddr": 0.0}
    daemon._rehome_held_lines()
    assert repaired == ["WARP-H2-TPE-5"], "解锁前没先换节点"
    assert daemon._WARP_LINE_STATE["WARP-H2-TPE-5"]["stop_probe"] is False

    # quota 锁不换节点：地址被烧时节点本身是好的，换掉等于白丢一条链路。
    repaired.clear()
    daemon._WARP_LINE_STATE.clear()
    daemon._WARP_LINE_STATE["WARP-H2-LAX-15"] = {
        "ban_hold_until": stale, "stop_probe": True, "ban_noaddr_since": 0.0}
    daemon._rehome_held_lines()
    assert repaired == [], "quota 锁不该换节点"


def test_ledger_devices_count_as_capacity(tmp_path, monkeypatch):
    """台账里的设备必须算进容量，否则原地重渲染被 `n < live_n` 拒掉。

    线上实测：19 条线、19 台设备全在台账里，`free_devices()` 只剩 1 台新设备，
    于是 n=1 < live_n=19，渲染器拒绝工作 —— 而其实一台设备都不用换。
    """
    mod = _render_mod()
    warp = tmp_path / ".warp"
    (warp / "h2").mkdir(parents=True)
    for name in ("usque10", "usque11"):
        (warp / name).mkdir()
        (warp / name / "config.json").write_text("{}")
    (warp / "h2" / "channels.json").write_text(json.dumps([
        {"index": 0, "device": "usque10"},
        {"index": 1, "device": "usque11"},
    ]))
    # 成员顺序来自这份出站表：没有它 fixed_order 为空，一条都排不出来。
    (warp / "warp-outbound.json").write_text(json.dumps([
        {"tag": "WARP-H2-NRT-0"}, {"tag": "WARP-H2-NRT-1"},
    ]))
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    # 空闲设备 0 台：全部被 active 单元占着。
    monkeypatch.setattr(mod, "free_devices", lambda *a, **k: [])
    monkeypatch.setattr(mod, "h2_channels", lambda: [
        {"tag": "WARP-H2-NRT-0", "member_tag": "WARP-H2-NRT-0", "colo": "NRT",
         "node": "n1", "nodes": ["n1"]},
        {"tag": "WARP-H2-NRT-1", "member_tag": "WARP-H2-NRT-1", "colo": "NRT",
         "node": "n2", "nodes": ["n2"]},
    ])
    monkeypatch.setattr(mod, "node_outbound", lambda t: {"type": "socks",
                                                         "tag": t})
    monkeypatch.setattr(mod, "_alive_many", lambda *a, **k: {})
    # 护栏本身必须仍然拦得住：这里要的是「不触发」，不是「绕过」。
    rc = mod.render(print_only=True)
    assert rc == 0, f"台账设备没被算进容量，渲染被拒 (rc={rc})"


def test_selectors_preload_cross_colo_nodes_but_ledger_pool_stays_local(tmp_path, monkeypatch):
    """跨 Colo 调整必须先预载全局候选，但普通修复池仍绑定当前 Colo。"""
    mod = _render_mod()
    warp = tmp_path / ".warp"
    (warp / "h2").mkdir(parents=True)
    for name in ("usque10", "usque11"):
        (warp / name).mkdir()
        (warp / name / "config.json").write_text("{}")
    (warp / "warp-outbound.json").write_text(json.dumps([
        {"tag": "WARP-H2-NRT-0"}, {"tag": "WARP-H2-IST-1"},
    ]))
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    monkeypatch.setattr(mod, "free_devices", lambda *a, **k: ["usque10", "usque11"])
    monkeypatch.setitem(mod.CFG["warp"], "h2_colo_global_selector_pool_enabled", True)
    monkeypatch.setattr(mod, "get_singbox_secret", lambda: "test-secret")
    monkeypatch.setattr(mod, "_alive_many", lambda *a, **k: {})
    monkeypatch.setattr(mod, "h2_channels", lambda: [
        {"tag": "WARP-H2-NRT-0", "member_tag": "WARP-H2-NRT-0", "colo": "NRT",
         "node": "nrt-a", "nodes": ["nrt-a", "nrt-b"]},
        {"tag": "WARP-H2-IST-1", "member_tag": "WARP-H2-IST-1", "colo": "IST",
         "node": "ist-a", "nodes": ["ist-a"]},
    ])
    monkeypatch.setattr(mod, "node_outbound",
                        lambda t: {"type": "socks", "tag": t})
    monkeypatch.setenv("ASIP_SYSTEM_UNIT_DIR", str(units))

    assert mod.render() == 0
    cfg = json.loads((warp / "h2" / "singbox.json").read_text())
    ledger = json.loads((warp / "h2" / "channels.json").read_text())
    selectors = {o["tag"]: o for o in cfg["outbounds"] if o.get("type") == "selector"}
    nrt_selector = selectors["h2-sel-0"]
    assert "h2-ist-a" in nrt_selector["outbounds"]
    assert nrt_selector["default"] == "h2-nrt-a"
    nrt_row = next(r for r in ledger if r["member_tag"] == "WARP-H2-NRT-0")
    assert nrt_row["pool"] == ["nrt-a", "nrt-b"]
    assert "h2-ist-a" in nrt_row["candidates"]


def test_global_selector_pool_is_preloaded_but_rebalance_stays_off(tmp_path, monkeypatch):
    """Cross-Colo candidates persist without enabling automatic traffic moves."""
    mod = _render_mod()
    warp = tmp_path / ".warp"
    (warp / "h2").mkdir(parents=True)
    for name in ("usque10", "usque11"):
        (warp / name).mkdir()
        (warp / name / "config.json").write_text("{}")
    (warp / "warp-outbound.json").write_text(json.dumps([
        {"tag": "WARP-H2-NRT-0"}, {"tag": "WARP-H2-IST-1"},
    ]))
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    monkeypatch.setattr(mod, "free_devices", lambda *a, **k: ["usque10", "usque11"])
    monkeypatch.setattr(mod, "get_singbox_secret", lambda: "test-secret")
    monkeypatch.setattr(mod, "_alive_many", lambda *a, **k: {})
    monkeypatch.setattr(mod, "h2_channels", lambda: [
        {"tag": "WARP-H2-NRT-0", "member_tag": "WARP-H2-NRT-0", "colo": "NRT",
         "node": "nrt-a", "nodes": ["nrt-a", "nrt-b"]},
        {"tag": "WARP-H2-IST-1", "member_tag": "WARP-H2-IST-1", "colo": "IST",
         "node": "ist-a", "nodes": ["ist-a"]},
    ])
    monkeypatch.setattr(mod, "node_outbound",
                        lambda t: {"type": "socks", "tag": t})
    monkeypatch.setenv("ASIP_SYSTEM_UNIT_DIR", str(units))

    assert mod.CFG["warp"].get("h2_colo_global_selector_pool_enabled", False)
    assert mod.CFG["warp"].get("h2_colo_rebalance_enabled", False) is True
    for rebalance_flag in (False, True):
        monkeypatch.setitem(mod.CFG["warp"], "h2_colo_rebalance_enabled", rebalance_flag)
        assert mod.render() == 0
        cfg = json.loads((warp / "h2" / "singbox.json").read_text())
        selectors = {o["tag"]: o for o in cfg["outbounds"] if o.get("type") == "selector"}
        assert selectors["h2-sel-0"]["outbounds"] == ["h2-nrt-a", "h2-nrt-b", "h2-ist-a"]


def test_renderer_blocks_unapproved_additions_before_any_write_or_registration(
        tmp_path, monkeypatch):
    """生产渲染器本身必须拦截，不能只依赖 daemon 调用链的审批闸门。

    remote-deploy.sh、h2-install.sh 和人工 CLI 都会直接调用 renderer；
    此处证明未审批的新 tag 在写台账/注册设备之前就 fail closed。
    """
    mod = _render_mod()
    warp = tmp_path / ".warp"
    (warp / "h2").mkdir(parents=True)
    (warp / "h2" / "channels.json").write_text("[]")
    (warp / "warp-outbound.json").write_text("[]")
    (tmp_path / "singbox-config.json").write_text(
        json.dumps({"dns": {"servers": []}, "outbounds": []}))
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    monkeypatch.setattr(mod, "h2_channels", lambda: [
        {"colo": "GIG", "node": "gig.example:443", "nodes": ["gig.example:443"]}
    ])
    free_calls = []
    monkeypatch.setattr(mod, "free_devices",
                        lambda unit_dir: free_calls.append(unit_dir) or [])
    monkeypatch.setattr(mod, "_alive_many", lambda nodes: {})
    monkeypatch.setattr(mod, "_member_order", lambda chs: (
        [("WARP-H2-GIG-169", "GIG")], ["WARP-H2-GIG-169"]))
    monkeypatch.setitem(mod.CFG["warp"], "h2_auto_add_approved_channels", [])
    calls = []
    monkeypatch.setattr(mod.subprocess, "run", lambda *a, **k: calls.append(a) or None)

    rc = mod._render_unlocked(print_only=False)

    assert rc == 1
    assert free_calls == [], "审批失败前不得触发设备扫描/软链修复"
    assert calls == [], "审批失败前不得注册设备或调用外部命令"
    assert (warp / "h2" / "channels.json").read_text() == "[]"
    assert not (warp / "h2" / "singbox.json").exists()


def test_renderer_approval_requires_every_exact_tag():
    mod = _render_mod()
    added = ["WARP-H2-GIG-169", "WARP-H2-SYD-170"]
    assert mod._h2_addition_approval(added, ["WARP-H2-GIG-169"]) == (
        False, ["WARP-H2-SYD-170"])
    assert mod._h2_addition_approval(added, added) == (True, [])
    assert mod._h2_addition_approval(added, "*") == (
        False, added)



def test_renderer_refuses_partial_device_capacity_even_when_shrink_is_allowed(
        tmp_path, monkeypatch):
    """显式 rm 可缩容，但不能把设备不足误当成授权部分渲染。"""
    mod = _render_mod()
    warp = tmp_path / ".warp"
    (warp / "h2").mkdir(parents=True)
    device = warp / "usque10"
    device.mkdir()
    (device / "config.json").write_text("{}")
    original_ledger = [
        {"index": 0, "member_tag": "WARP-H2-NRT-0", "channel": "WARP-H2-NRT-0",
         "colo": "NRT", "device": "usque10", "unit": "usque-h2-0.service"},
        {"index": 1, "member_tag": "WARP-H2-NRT-1", "channel": "WARP-H2-NRT-1",
         "colo": "NRT", "device": "usque11", "unit": "usque-h2-1.service"},
    ]
    ledger_path = warp / "h2" / "channels.json"
    ledger_path.write_text(json.dumps(original_ledger))
    (warp / "warp-outbound.json").write_text(json.dumps([
        {"tag": "WARP-H2-NRT-0"}, {"tag": "WARP-H2-NRT-1"},
    ]))
    (tmp_path / "singbox-config.json").write_text(
        json.dumps({"dns": {"servers": []}, "outbounds": []}))
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    monkeypatch.setattr(mod, "free_devices", lambda *a, **k: [])
    monkeypatch.setattr(mod, "h2_channels", lambda: [
        {"tag": "WARP-H2-NRT-0", "member_tag": "WARP-H2-NRT-0", "colo": "NRT",
         "node": "n1", "nodes": ["n1"]},
        {"tag": "WARP-H2-NRT-1", "member_tag": "WARP-H2-NRT-1", "colo": "NRT",
         "node": "n2", "nodes": ["n2"]},
    ])
    monkeypatch.setattr(mod, "node_outbound", lambda t: {"type": "socks", "tag": t})
    monkeypatch.setattr(mod, "_alive_many", lambda *a, **k: {})
    monkeypatch.setattr(mod, "get_singbox_secret", lambda: "test-secret")
    monkeypatch.setenv("ASIP_SYSTEM_UNIT_DIR", str(units))
    monkeypatch.setenv("ASIP_H2_ALLOW_SHRINK", "1")

    rc = mod.render()

    assert rc == 1
    assert json.loads(ledger_path.read_text()) == original_ledger
    assert not (warp / "h2" / "singbox.json").exists()


def test_renderer_refuses_saved_device_owned_by_another_active_unit(tmp_path, monkeypatch):
    """台账设备不能因为属于旧 H2 记录就绕过 CF/探测 unit 的占用检查。"""
    mod = _render_mod()
    warp = tmp_path / ".warp"
    (warp / "h2").mkdir(parents=True)
    for name in ("usque10", "usque11"):
        device = warp / name
        device.mkdir()
        (device / "config.json").write_text("{}")
    original_ledger = [
        {"index": 0, "member_tag": "WARP-H2-NRT-0", "channel": "WARP-H2-NRT-0",
         "colo": "NRT", "device": "usque10", "unit": "usque-h2-0.service"},
        {"index": 1, "member_tag": "WARP-H2-NRT-1", "channel": "WARP-H2-NRT-1",
         "colo": "NRT", "device": "usque11", "unit": "usque-h2-1.service"},
    ]
    ledger_path = warp / "h2" / "channels.json"
    ledger_path.write_text(json.dumps(original_ledger))
    (warp / "warp-outbound.json").write_text(json.dumps([
        {"tag": "WARP-H2-NRT-0"}, {"tag": "WARP-H2-NRT-1"},
    ]))
    (tmp_path / "singbox-config.json").write_text(
        json.dumps({"dns": {"servers": []}, "outbounds": []}))
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setattr(mod, "PROJECT", tmp_path)
    monkeypatch.setattr(mod, "free_devices", lambda *a, **k: [])
    monkeypatch.setattr(mod, "device_holders", lambda _unit_dir: {
        "usque10": ["usque-h2-0.service", "usque-warp-4.service"],
        "usque11": ["usque-h2-1.service"],
    })
    monkeypatch.setattr(mod, "h2_channels", lambda: [
        {"tag": "WARP-H2-NRT-0", "member_tag": "WARP-H2-NRT-0", "colo": "NRT",
         "node": "n1", "nodes": ["n1"]},
        {"tag": "WARP-H2-NRT-1", "member_tag": "WARP-H2-NRT-1", "colo": "NRT",
         "node": "n2", "nodes": ["n2"]},
    ])
    monkeypatch.setattr(mod, "node_outbound", lambda t: {"type": "socks", "tag": t})
    monkeypatch.setattr(mod, "_alive_many", lambda *a, **k: {})
    monkeypatch.setattr(mod, "get_singbox_secret", lambda: "test-secret")
    monkeypatch.setenv("ASIP_SYSTEM_UNIT_DIR", str(units))

    rc = mod.render()

    assert rc == 1
    assert json.loads(ledger_path.read_text()) == original_ledger
    assert not (warp / "h2" / "singbox.json").exists()
