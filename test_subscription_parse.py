#!/usr/bin/env python3
"""订阅解析确定性单元测试（无网络、<5s）。

覆盖 2026-10-16 订阅换 token 时发现的 5 个阻断性 bug 的回归护栏：
- parse_vless 缺失 → PARSERS 字面量在导入时 NameError，整个解析脚本崩溃
- 单个订阅源失败（403/超时）→ 中断全部源，配置永远写不出去
- refresh_subscription 不检查 returncode → 崩溃报成「✓ 刷新完毕」
- parse_trojan 写 transport.type="tcp" → sing-box check FATAL，起不来
- 生成的配置含非法 transport → sing-box 无法启动
"""
import os
import subprocess

import pytest

import json

import daemon
import parse_subscription as ps

# sing-box 只接受这些 transport，显式 "tcp" 是非法值
VALID_TRANSPORTS = {"ws", "grpc", "http", "quic", "httpupgrade"}


@pytest.fixture(autouse=True)
def _isolate_production_log(tmp_path, monkeypatch):
    """daemon.log 重定向到 tmp。

    刷新路径会调 daemon.log()，而 logger 上的 RotatingFileHandler 指向生产
    daemon.log（O_APPEND）。实测 test_shrunken_refresh_rejected 的夹具
    （19 节点 → 1）曾以 "刷新节点数骤降 (19 → 1)" 的形式写进生产日志，
    读日志时会把它当成真实订阅故障排查。
    """
    import logging
    lg = logging.getLogger("auto-switch-ip")
    saved = lg.handlers[:]
    lg.handlers = []
    monkeypatch.setattr(daemon, "_logger", None)
    monkeypatch.setitem(daemon.CFG, "log_file", str(tmp_path / "daemon.log"))
    yield
    for h in lg.handlers:
        h.close()
    lg.handlers = saved


def _bad_transports(config: dict) -> list[str]:
    bad = []
    for o in config["outbounds"]:
        t = o.get("transport", {}).get("type")
        if t and t not in VALID_TRANSPORTS:
            bad.append(f"{o['tag']}:{t}")
    return bad


# ============= 1. 解析器完整性（防 NameError 崩溃） =============
def test_all_parsers_are_callable():
    assert ps.PARSERS, "PARSERS 不应为空"
    for scheme, fn in ps.PARSERS.items():
        assert callable(fn), f"{scheme} 的解析器不可调用: {fn!r}"


def test_parse_vless_is_defined():
    """vless 是订阅常见协议；缺失会让整个模块导入失败。"""
    assert callable(getattr(ps, "parse_vless", None))


def test_parse_vless_tls_and_reality():
    url = ("vless://uuid-1@h.example.com:443"
           "?type=tcp&security=reality&sni=x.com&pbk=PBKEY&sid=ab12&fp=chrome#node")
    out = ps.parse_vless(url)
    assert out["type"] == "vless"
    assert out["uuid"] == "uuid-1"
    assert out["tls"]["enabled"] is True
    assert out["tls"]["reality"]["public_key"] == "PBKEY"
    assert out["tls"]["reality"]["short_id"] == "ab12"
    assert "transport" not in out, "tcp 不应生成 transport"


def test_parse_vless_ws_transport():
    url = "vless://uuid-2@h.example.com:443?type=ws&security=tls&path=/p&host=a.com#n"
    out = ps.parse_vless(url)
    assert out["transport"]["type"] == "ws"
    assert out["transport"]["path"] == "/p"
    assert out["transport"]["headers"]["Host"] == "a.com"


def test_ws_path_decoded_once():
    """parse_qs 已 URL 解码；再调 unquote 会把 %252F 二次解码成 /。"""
    url = "vless://u@h.example.com:443?type=ws&path=%2Fa%252Fb#n"
    out = ps.parse_vless(url)
    assert out["transport"]["path"] == "/a%2Fb", \
        f"二次解码: 期望 /a%2Fb (原文 %2Fa%252Fb), 实际 {out['transport']['path']!r}"


# ============= 2. parse_trojan transport（曾导致 sing-box FATAL） =============
@pytest.mark.parametrize("query", ["", "?type=tcp"])
def test_parse_trojan_no_tcp_transport(query):
    out = ps.parse_trojan(f"trojan://pw@h.example.com:443{query}#n")
    assert "transport" not in out, "tcp 是非法 transport，会导致 sing-box 启动 FATAL"


def test_parse_trojan_ws_transport():
    out = ps.parse_trojan("trojan://pw@h.example.com:443?type=ws&path=/p&host=a.com#n")
    assert out["transport"]["type"] == "ws"
    assert out["transport"]["headers"]["Host"] == "a.com"


# ============= 2b. shadowsocks plugin_opts（sing-box 要求字符串） =============
def test_ss_plugin_opts_is_string():
    """sing-box 的 plugin_opts 是分号拼接字符串；传 dict 会 FATAL。"""
    out = ps.parse_shadowsocks(
        "ss://YWVzLTI1Ni1nY206cHc@h.example.com:8388"
        "?plugin=obfs-local%3Bobfs%3Dhttp%3Bobfs-host%3Dx.com#n")
    assert out["plugin"] == "obfs-local"
    assert out["plugin_opts"] == "obfs=http;obfs-host=x.com"
    assert isinstance(out["plugin_opts"], str), \
        f"plugin_opts 必须是 str, 实际 {type(out['plugin_opts']).__name__}"


# ============= 2c. vmess base64-JSON（v2rayN/Clash 主流格式） =============
def test_vmess_base64_json_parsed():
    """base64-JSON 是 vmess 主流格式；不识别会把整个串当 hostname。"""
    import base64 as _b64
    import json as _json
    payload = {"v": "2", "ps": "东京", "add": "1.2.3.4", "port": "443",
               "id": "12345678-1234-1234-1234-123456789abc", "aid": "0",
               "net": "ws", "host": "a.com", "path": "/p", "tls": "tls", "sni": "x.com"}
    url = "vmess://" + _b64.b64encode(_json.dumps(payload).encode()).decode()
    out = ps.parse_vmess(url)
    assert out["server"] == "1.2.3.4", f"server 应为 1.2.3.4, 实际 {out['server']!r}"
    assert out["server_port"] == 443
    assert out["uuid"] == payload["id"]
    assert out["tls"]["enabled"] is True
    assert out["transport"]["type"] == "ws"


def test_vmess_standard_url_format_still_works():
    out = ps.parse_vmess(
        "vmess://uuid-1@h.example.com:443?alterId=0&security=auto&type=ws&path=/p&host=a.com#n")
    assert out["server"] == "h.example.com"
    assert out["uuid"] == "uuid-1"


def test_vmess_garbage_returns_empty():
    """解析失败必须返回空 dict（被 make_config 丢弃），不能产出半成品节点。"""
    out = ps.parse_vmess("vmess://bm90LWpzb24")
    assert not out.get("server"), f"垃圾输入不应产出 server, 实际 {out.get('server')!r}"


def test_make_config_drops_incomplete_nodes():
    """残缺节点（无 server/port）必须被丢弃，否则 daemon 会拿它轮换、白白浪费切换。"""
    good = ps.parse_trojan("trojan://pw@a.example.com:443#t")
    bad = {"type": "vmess", "tag": "garbage", "server": "", "server_port": None}
    cfg = ps.make_config([good, bad], listen_port=7890, clash_port=9090)
    tags = [o["tag"] for o in cfg["outbounds"]]
    assert "garbage" not in tags, "残缺节点泄漏进配置"
    assert "a.example.com:443-tr" in tags, "合法节点被误删"


# ============= 2d. reality 块以 pbk 为准 =============
def test_reality_from_clash_source_kept():
    """Clash-YAML 源的 reality 节点被转成 security=tls 但仍带 pbk，不能丢 reality 块。"""
    proxy = {"type": "vless", "name": "r", "server": "1.2.3.4", "port": 443, "uuid": "u",
             "tls": True, "network": "tcp", "servername": "x.com",
             "reality-opts": {"public-key": "REALKEY", "short-id": "ab"}}
    out = ps.parse_vless(ps._clash_proxy_to_url(proxy))
    assert "reality" in out["tls"], "Clash 源 reality 节点丢失 reality 块"
    assert out["tls"]["reality"]["public_key"] == "REALKEY"


def test_reality_without_pbk_omitted():
    """security=reality 但无 pbk 时不得下发 reality 块 —— sing-box 会 FATAL。"""
    out = ps.parse_vless("vless://u@h.example.com:443?type=tcp&security=reality&sni=x.com#n")
    assert "reality" not in out.get("tls", {}), "空 pbk 会致 sing-box invalid public_key"


# ============= 3. 单源失败不中断全流程 =============
def test_dead_source_still_writes_config(tmp_path):
    """真实端到端（离线）：一个死源 + 一个本地活源 → 脚本 rc=0 且写出配置。

    回归点：此前单个源 403 会中断全部源，配置永远写不出去。
    """
    import base64
    import http.server
    import socketserver
    import threading
    import json as _json

    sub = base64.b64encode(
        b"trojan://pw@hk.example.com:443?sni=x.com#alive-node\n"
    ).decode()
    (tmp_path / "sub").write_text(sub)

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(tmp_path), **k)

        def log_message(self, *a):
            pass

    with socketserver.TCPServer(("127.0.0.1", 0), Quiet) as srv:
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        out = tmp_path / "cfg.json"
        r = subprocess.run(
            ["python3", ps.__file__,
             "--out", str(out),
             "--urls",
             "http://127.0.0.1:1/dead-sub",          # 必然连接失败
             f"http://127.0.0.1:{port}/sub"],        # 活源
            capture_output=True, text=True, timeout=60)

    assert r.returncode == 0, f"单源失败不应中断全流程: {r.stderr[-400:]}"
    assert out.exists(), "活源存在时必须写出配置"
    tags = [o["tag"] for o in _json.loads(out.read_text())["outbounds"]]
    assert any("hk.example.com" in t for t in tags), f"活源节点丢失: {tags}"


def test_long_base64_subscription_is_not_truncated(monkeypatch):
    """大订阅（>2000 字符 base64）必须完整解码，不能被 HTTP 层截断。"""
    import base64

    from asip.http import HttpResult

    urls = [f"trojan://pw@n{i}.example.com:443#node-{i}" for i in range(120)]
    blob = base64.b64encode("\n".join(urls).encode()).decode()
    assert len(blob) > 2000, "用例前提：订阅体必须超过旧的截断阈值"
    monkeypatch.setattr(ps, "request_json",
                        lambda *a, **k: HttpResult(status=200, text=blob))

    nodes = ps.fetch_and_decode_sub("https://example.invalid/sub")
    assert len(nodes) == len(urls), f"节点被截断: {len(nodes)}/{len(urls)}"


# ============= 4. 源快照：一次性订阅链接的最后一道保险 =============
def test_source_snapshot_rescues_a_dead_link(monkeypatch, tmp_path):
    """拉取成功写过快照后，链接失效时仍能拿回上一轮内容。

    实测 2026-11-04：一次性订阅链接第二次拉就 403，旧逻辑直接 continue，
    49 个节点从生产配置里消失。快照让「拉不到」退化成「用上一轮」。
    """
    monkeypatch.setenv("ASIP_SUB_CACHE_DIR", str(tmp_path))
    url = "https://x.invalid/api/dktv?sby=SECRETTOKEN"
    monkeypatch.setattr(ps, "_fetch_raw", lambda u: "NODE-LIST-1")
    raw, origin = ps._fetch_or_cache(url)
    assert (raw, origin) == ("NODE-LIST-1", "ok")

    def boom(u):
        raise RuntimeError("HTTP 403 token is error")
    monkeypatch.setattr(ps, "_fetch_raw", boom)
    raw, origin = ps._fetch_or_cache(url)
    assert raw == "NODE-LIST-1"
    assert origin.startswith("cache:")


def test_snapshot_is_per_source_not_shared(monkeypatch, tmp_path):
    """两个源各自快照：一个挂了不能把另一个的内容冒充成它的。"""
    monkeypatch.setenv("ASIP_SUB_CACHE_DIR", str(tmp_path))
    a, b = "https://a.invalid/s?t=1", "https://b.invalid/s?t=2"
    monkeypatch.setattr(ps, "_fetch_raw",
                        lambda u: "A" if "a.invalid" in u else "B")
    ps._fetch_or_cache(a)
    ps._fetch_or_cache(b)

    def only_b(u):
        if "a.invalid" in u:
            raise RuntimeError("HTTP 403")
        return "B2"
    monkeypatch.setattr(ps, "_fetch_raw", only_b)
    assert ps._fetch_or_cache(a)[0] == "A"
    assert ps._fetch_or_cache(b)[0] == "B2"


def test_snapshot_file_is_private_and_does_not_leak_the_token(monkeypatch, tmp_path):
    """快照里就是节点正文，文件名不能带 URL（URL 里有 token）。"""
    monkeypatch.setenv("ASIP_SUB_CACHE_DIR", str(tmp_path))
    url = "https://x.invalid/api/dktv?sby=SECRETTOKEN"
    monkeypatch.setattr(ps, "_fetch_raw", lambda u: "NODES")
    ps._fetch_or_cache(url)
    files = list(tmp_path.iterdir())
    assert len(files) == 1
    assert "SECRET" not in files[0].name and "x.invalid" not in files[0].name
    assert files[0].stat().st_mode & 0o077 == 0, "快照必须 0600"


def test_dead_source_without_snapshot_still_raises(monkeypatch, tmp_path):
    """从没成功过、又没有快照 → 必须抛，让调用方跳过该源并报出来。"""
    monkeypatch.setenv("ASIP_SUB_CACHE_DIR", str(tmp_path))

    def boom(u):
        raise RuntimeError("HTTP 403 token is null")
    monkeypatch.setattr(ps, "_fetch_raw", boom)
    with pytest.raises(RuntimeError, match="无快照"):
        ps._fetch_or_cache("https://never.invalid/s")


# ============= 4. refresh_subscription 检查 returncode =============
def test_loopback_nodes_filtered(monkeypatch):
    """订阅源套餐过期时会返回 ss://...@127.0.0.1:6666 占位节点，必须过滤。"""
    monkeypatch.setattr(ps, "_load_warp_outbounds", lambda: [])  # 本地 WARP 出口也是 127.0.0.1，隔离掉
    assert ps._is_loopback("127.0.0.1") and ps._is_loopback("::1") and ps._is_loopback("localhost")
    assert not ps._is_loopback("1.2.3.4") and not ps._is_loopback("hk.example.com")
    good = ps.parse_trojan("trojan://pw@a.example.com:443#t")
    loop = ps.parse_shadowsocks("ss://YWVzLTEyOC1nY206cHc@127.0.0.1:6666#expired")
    cfg = ps.make_config([good, loop], listen_port=7890, clash_port=9090)
    # 本地辅助出口（WARP、GitHub runner 代理）本身指向 127.0.0.1，不属于占位节点
    assert not any("127.0.0.1" in o.get("server", "")
                   for o in cfg["outbounds"]
                   if o.get("tag") != ps.GITHUB_RUNNER_PROXY_TAG)


def test_count_outbounds():
    """节点计数用于判断刷新是否骤降（订阅源故障时返回占位节点）。"""
    import json as _json
    assert daemon._count_outbounds("/nonexistent/x.json") == 0


def test_shrunken_refresh_rejected(monkeypatch, tmp_path):
    """节点数骤降时必须拒绝覆盖配置，保留现有节点池。

    实测事故：dasho 套餐过期返回占位节点，刷新把 56 节点池覆盖成 1 个无效节点，
    代理直接断掉。
    """
    import json as _json
    cfg = tmp_path / "cfg.json"
    cfg.write_text(_json.dumps({"outbounds": [
        {"type": "trojan", "tag": f"n{i}", "server": f"1.2.3.{i}", "server_port": 443}
        for i in range(1, 20)] + [{"type": "direct", "tag": "direct"}]}))
    monkeypatch.setitem(daemon.CFG["singbox"], "config_file", str(cfg))
    # 订阅源已改为必须环境注入（config.py 不再内置 token 默认值）。
    monkeypatch.setattr(daemon, "_SUB_URLS", ["https://example.invalid/sub"])

    def fake_run(cmd, **k):
        out = cmd[cmd.index("--out") + 1]
        with open(out, "w") as f:                       # 模拟故障源产出 1 个节点
            _json.dump({"outbounds": [{"type": "ss", "tag": "x",
                                       "server": "1.2.3.4", "server_port": 1}]}, f)
        class R:
            returncode = 0
            stderr = ""
            stdout = ""
        return R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(daemon, "restart_singbox", lambda: pytest.fail("不应重启 sing-box"))
    original = cfg.read_text()
    assert daemon.refresh_subscription() is False
    assert cfg.read_text() == original, "骤降的配置覆盖了现有节点池"
    assert not (tmp_path / "cfg.json.tmp").exists(), "临时文件未清理"


def test_parse_failure_makes_refresh_return_false(monkeypatch, tmp_path):
    """rc != 0 时必须返回 False，不得声称刷新成功。

    日志走 stdout（pytest 下 `_side_effects_off()` 恒真），不写生产 daemon.log。
    """
    class R:
        returncode = 1
        stderr = "NameError: name 'parse_vless' is not defined"
        stdout = ""

    # pytest 下 `_side_effects_off()` 恒真，日志只进 stdout、不写 daemon.log
    # （2026-10-28 四轮审查定的），所以这里断言 stdout，不重定向任何文件。
    monkeypatch.setattr(daemon, "_logger", None)          # 强制重新 _init_logger
    # config_file 必须一并重定向：refresh 失败路径会 _discard(config_file + ".tmp")，
    # 不重定向就会删掉生产 singbox-config.json.tmp（含刚拉取的节点凭据）
    monkeypatch.setitem(daemon.CFG["singbox"], "config_file", str(tmp_path / "cfg.json"))
    monkeypatch.setattr(daemon, "_SUB_URLS", ["https://example.invalid/sub"])

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: R())
    monkeypatch.setattr(daemon, "restart_singbox",
                        lambda: pytest.fail("不应重启 sing-box"))
    assert daemon.refresh_subscription() is False
    assert not os.path.exists(tmp_path / "daemon.log"), \
        "pytest 下不得写日志文件（会把假故障写进生产账本）"


def test_refresh_passes_urls_via_file_not_argv(monkeypatch, tmp_path):
    """订阅 token 不得出现在子进程 argv（ps 对同机用户可见）。

    改为 0600 临时文件传参，解析结束立即删除；argv 里只留文件路径。
    """
    seen = {}

    class R:
        returncode = 1
        stderr = "Error: boom"
        stdout = ""

    def fake_run(cmd, **k):
        seen["cmd"] = list(cmd)
        path = cmd[cmd.index("--urls-file") + 1]
        seen["path"] = path
        seen["mode"] = os.stat(path).st_mode & 0o777
        seen["content"] = open(path, encoding="utf-8").read()
        return R()

    token_url = "https://sub.example/pq/0123456789abcdef?token=supersecret"
    monkeypatch.setattr(daemon, "_SUB_URLS", [token_url])
    monkeypatch.setitem(daemon.CFG["singbox"], "config_file", str(tmp_path / "cfg.json"))
    monkeypatch.setattr(subprocess, "run", fake_run)

    assert daemon.refresh_subscription() is False
    assert "--urls" not in seen["cmd"], "不得再用 --urls 传 token"
    assert all("supersecret" not in part for part in seen["cmd"]), \
        f"argv 泄漏 token: {seen['cmd']}"
    assert seen["mode"] == 0o600, "URL 文件必须 0600"
    assert "supersecret" in seen["content"], "URL 文件内容应完整"
    assert not os.path.exists(seen["path"]), "临时 URL 文件未清理"



# ============= 5. 生成配置对 sing-box 合法 =============
def test_make_config_no_invalid_transport():
    nodes = [
        ps.parse_trojan("trojan://pw@a.example.com:443#t"),
        ps.parse_anytls("anytls://pw@b.example.com:443#a"),
        ps.parse_vless("vless://u@c.example.com:443?type=tcp&security=tls#v"),
    ]
    bad = _bad_transports(ps.make_config(nodes, listen_port=7890, clash_port=9090))
    assert not bad, f"非法 transport: {bad}"


def test_generated_config_passes_singbox_check(tmp_path):
    """端到端护栏：写出的 config 必须通过 sing-box check。"""
    binary = daemon.CFG["singbox"]["binary"]
    nodes = [ps.parse_trojan("trojan://pw@a.example.com:443#t")]
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(
        __import__("json").dumps(ps.make_config(nodes, listen_port=7890, clash_port=9090))
    )
    r = subprocess.run([binary, "check", "-c", str(cfg_file)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"sing-box check 失败: {r.stderr.strip()[:300]}"


def test_opencode_dns_resolve_rule_present():
    """opencode 域名必须本地解析（DoH）后把 IP 交给节点。

    仅保留 sniff 时 sing-box 会把域名原样透传给出口节点、本地零 DNS 查询，
    节点侧解析结果不可控。route 里必须有 resolve 动作。
    """
    nodes = [ps.parse_trojan("trojan://pw@a.example.com:443#t")]
    cfg = ps.make_config(nodes, listen_port=7890, clash_port=9090)
    actions = [r.get("action") for r in cfg["route"]["rules"]]
    assert "resolve" in actions, f"route 缺少 resolve 动作: {cfg['route']['rules']}"
    assert any(".opencode.ai" in (r.get("domain_suffix") or [])
               for r in cfg["route"]["rules"] if r.get("action") == "resolve"), \
        "resolve 动作未限定到 .opencode.ai"
    # 多 dns server 时必须显式指定默认解析器，否则 sing-box 1.12+ 拒启
    assert cfg["route"].get("default_domain_resolver"), "缺少 route.default_domain_resolver"


def test_dns_server_has_no_detour_field():
    """dns server 带 detour:\"direct\" 时 sing-box check 通过但 run 时 FATAL。"""
    nodes = [ps.parse_trojan("trojan://pw@a.example.com:443#t")]
    cfg = ps.make_config(nodes, listen_port=7890, clash_port=9090)
    dns = cfg.get("dns", {})
    assert dns.get("servers"), "缺少 dns servers"
    assert any(s.get("tag") == "dns-opencode" for s in dns["servers"]), \
        "缺少 dns-opencode server"
    for s in dns["servers"]:
        assert "detour" not in s, f"dns server {s.get('tag')} 带 detour，运行时将 FATAL"


# ============= 6. config 校验护栏（promote 前用 sing-box check） =============
def test_config_check_rejects_invalid_pbk(tmp_path):
    """非法 reality pbk 会让整个配置 FATAL；guard 必须在覆盖前拦下。"""
    import json as _json
    n = ps.parse_vless("vless://u@h.example.com:443?type=tcp&security=reality&pbk=not_base64!!#n")
    cfg = ps.make_config([n], listen_port=7890, clash_port=9090)
    f = tmp_path / "cfg.json"
    f.write_text(_json.dumps(cfg))
    assert daemon._config_check_error(str(f)), "非法 pbk 的配置应被 sing-box check 拒绝"


def test_config_check_accepts_valid(tmp_path):
    import json as _json
    n = ps.parse_trojan("trojan://pw@a.example.com:443#t")
    cfg = ps.make_config([n], listen_port=7890, clash_port=9090)
    f = tmp_path / "ok.json"
    f.write_text(_json.dumps(cfg))
    assert daemon._config_check_error(str(f)) == "", "合法配置不应被拒"


def test_transport_for_all_valid_types():
    """http/quic/httpupgrade 曾被静默丢弃 —— 节点入池但每次连接都失败。"""
    for net in ps.VALID_TRANSPORTS:
        t = ps._transport_from_query({"type": [net]})
        assert t and t["type"] == net, f"{net} transport 丢失"


def test_transport_none_for_invalid_types():
    """tcp 是非法 transport（sing-box FATAL）；未知类型也不应下发。"""
    for net in ("tcp", "weird", ""):
        assert ps._transport_from_query({"type": [net]}) is None


def test_is_loopback_handles_non_string():
    """vmess JSON 里 add 可能是数字；不做类型防护会让 make_config 整体崩溃。"""
    assert ps._is_loopback(1234567) is False
    assert ps._is_loopback(None) is False
    cfg = ps.make_config([{"type": "vmess", "tag": "t", "server": 1234567, "server_port": 443,
                           "uuid": "u", "alter_id": 0, "security": "auto"}],
                         listen_port=7890, clash_port=9090)
    assert cfg["outbounds"], "数字 server 不应导致 make_config 崩溃"


# ============= 7. 并发刷新与 Clash transport 转发 =============
def test_refresh_locked_is_nonblocking():
    """已有刷新在跑时第二次调用应立刻返回 False，而不是排队等锁。"""
    import threading
    import time as _time
    with daemon._REFRESH_LOCK:
        t0 = _time.time()
        assert daemon.refresh_subscription() is False
        assert _time.time() - t0 < 0.5, "非阻塞获取锁失败（阻塞等待了）"


def test_clash_transport_roundtrip():
    """Clash YAML 源的 ws/grpc 节点转 URL 后必须保留 transport。

    此前 _clash_proxy_to_url 不转发 network，节点入池但每次连接都失败。
    """
    for ptype, net in [("trojan", "ws"), ("trojan", "grpc"),
                       ("vmess", "ws"), ("vmess", "grpc"),
                       ("vless", "ws"), ("vless", "grpc")]:
        proxy = {"type": ptype, "name": "n", "server": "1.2.3.4", "port": 443, "network": net}
        proxy["password" if ptype == "trojan" else "uuid"] = "x"
        if net == "ws":
            proxy["ws-opts"] = {"path": "/p", "headers": {"Host": "a.com"}}
        else:
            proxy["grpc-opts"] = {"grpc-service-name": "svc"}
        url = ps._clash_proxy_to_url(proxy)
        out = ps.PARSERS[ptype](url)
        assert out.get("transport", {}).get("type") == net, \
            f"{ptype} {net} transport 丢失: URL={url}"


def test_stderr_reason_picks_exception_line():
    """traceback 的异常行可能不在最后（后续警告会淹没它）。"""
    s = "Traceback:\n  File x\nNameError: boom\ntrailing warning"
    assert daemon._stderr_reason(s) == "NameError: boom"
    assert daemon._stderr_reason("") == "no stderr"

# ============= 8. 局域网入站（7891） =============
def _lan_nodes():
    return [ps.parse_trojan("trojan://pw@a.example.com:443#t")]

def test_lan_inbound_absent_without_auth_file(monkeypatch, tmp_path):
    """缺认证文件时不建局域网入站 —— 无认证的 0.0.0.0 监听等于开放代理。

    同时不得留下悬空的来源护栏：那条 reject 规则按 inbound tag 匹配，入站都
    没生成时它永远不命中，是纯垃圾（sing-box check 也不会报）。
    """
    import config
    monkeypatch.setattr(config, "LAN_AUTH_FILE", str(tmp_path / "missing"))
    cfg = ps.make_config(_lan_nodes(), listen_port=7890, clash_port=9090)
    assert len(cfg["inbounds"]) == 1, f"不应有 LAN 入站: {cfg['inbounds']}"
    assert cfg["inbounds"][0]["listen"] == "127.0.0.1"
    assert not [r for r in cfg["route"]["rules"] if r.get("action") == "reject"], \
        f"入站未生成时不该有来源护栏: {cfg['route']['rules']}"

def test_lan_inbound_present_with_auth_file(monkeypatch, tmp_path):
    """认证文件齐备时，LAN 入站必须 0.0.0.0 + users，且与环回口分立。"""
    import config
    auth = tmp_path / "auth"
    auth.write_text("lanuser:testpass")
    monkeypatch.setattr(config, "LAN_AUTH_FILE", str(auth))
    cfg = ps.make_config(_lan_nodes(), listen_port=7890, clash_port=9090)
    lan = [i for i in cfg["inbounds"] if i.get("listen") == "0.0.0.0"]
    assert len(lan) == 1, f"缺少 LAN 入站: {cfg['inbounds']}"
    assert lan[0]["listen_port"] == config.CFG["singbox"]["lan_port"]
    assert lan[0]["users"] == [{"username": "lanuser", "password": "testpass"}]
    # 环回口不得被改动或要求认证
    loop = [i for i in cfg["inbounds"] if i["listen"] == "127.0.0.1"]
    assert len(loop) == 1 and "users" not in loop[0], f"环回入站不应变化: {loop}"

def test_lan_inbound_skipped_when_port_zero(monkeypatch, tmp_path):
    """lan_port=0 显式关闭，即使认证文件存在也不建。"""
    import config
    auth = tmp_path / "auth"
    auth.write_text("lanuser:testpass")
    monkeypatch.setattr(config, "LAN_AUTH_FILE", str(auth))
    monkeypatch.setitem(config.CFG["singbox"], "lan_port", 0)
    cfg = ps.make_config(_lan_nodes(), listen_port=7890, clash_port=9090)
    assert all(i["listen"] != "0.0.0.0" for i in cfg["inbounds"]), cfg["inbounds"]

def test_lan_guard_rejects_non_private_source(monkeypatch, tmp_path):
    """来源不在私网段时 reject，且规则必须排在 sniff 之前。"""
    import config
    auth = tmp_path / "auth"
    auth.write_text("u:p")
    monkeypatch.setattr(config, "LAN_AUTH_FILE", str(auth))
    cfg = ps.make_config(_lan_nodes(), listen_port=7890, clash_port=9090)
    rules = cfg["route"]["rules"]
    guard = [r for r in rules if r.get("action") == "reject"]
    assert len(guard) == 1, f"缺少来源护栏: {rules}"
    assert rules.index(guard[0]) < next(i for i, r in enumerate(rules)
                                        if r.get("action") == "sniff"), "护栏必须先于 sniff"
    g = guard[0]
    assert g["type"] == "logical" and g["mode"] == "and"
    inbound_rule = g["rules"][0]
    cidr_rule = g["rules"][1]
    assert ps.LAN_INBOUND_TAG in inbound_rule["inbound"]
    assert cidr_rule["invert"] is True
    assert set(cidr_rule["source_ip_cidr"]) >= {"192.168.0.0/16", "10.0.0.0/8"}

def test_lan_guard_absent_when_port_zero(monkeypatch):
    """关着端口时不该有悬空的 reject 规则引用不存在的入站。"""
    import config
    monkeypatch.setitem(config.CFG["singbox"], "lan_port", 0)
    cfg = ps.make_config(_lan_nodes(), listen_port=7890, clash_port=9090)
    assert not [r for r in cfg["route"]["rules"] if r.get("action") == "reject"], cfg["route"]["rules"]

def test_lan_inbound_passes_singbox_check(monkeypatch, tmp_path):
    """端到端：带 LAN 入站 + 护栏的配置必须通过 sing-box check。"""
    import config
    auth = tmp_path / "auth"
    auth.write_text("lanuser:testpass")
    monkeypatch.setattr(config, "LAN_AUTH_FILE", str(auth))
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(__import__("json").dumps(
        ps.make_config(_lan_nodes(), listen_port=7890, clash_port=9090)))
    binary = daemon.CFG["singbox"]["binary"]
    r = subprocess.run([binary, "check", "-c", str(cfg_file)],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"sing-box check 失败: {r.stderr.strip()[:300]}"

def test_drop_guard_yields_when_live_config_has_no_warp(monkeypatch, tmp_path):
    """修复动作触发的刷新，在「线上没有 WARP 出口」时必须被放行。

    2026-11-03 实测：自愈重建直接跑裸的 parse_subscription.py，绕过了骤降
    护栏，把 94 → 26 的产出推上线。改成走 refresh_subscription 后，护栏
    必须仍能拦住普通的骤降，只在「线上 0 条 WARP、新产出有 WARP」时让路。
    """
    import json as _json
    # 线上：19 个节点，一个 WARP 出口都没有（就是那次事故后的形态）
    cfg = tmp_path / "cfg.json"
    cfg.write_text(_json.dumps({
        "outbounds": [
            {"type": "selector", "tag": daemon.CFG["singbox"]["selector"],
             "outbounds": [f"n{i}" for i in range(1, 20)] + ["direct"]},
        ] + [{"type": "trojan", "tag": f"n{i}", "server": f"1.2.3.{i}",
              "server_port": 443} for i in range(1, 20)]
          + [{"type": "direct", "tag": "direct"}]}))
    monkeypatch.setitem(daemon.CFG["singbox"], "config_file", str(cfg))
    monkeypatch.setattr(daemon, "_SUB_URLS", ["https://example.invalid/sub"])
    monkeypatch.setattr(daemon, "_read_pool_history", lambda: [])
    monkeypatch.setattr(daemon, "_record_pool_sample", lambda n: None)
    monkeypatch.setattr(daemon, "_rebind_wg_lines_after_refresh", lambda: None)
    monkeypatch.setattr(daemon, "_log_pool_diff", lambda a, b: None)
    monkeypatch.setattr(daemon, "_config_check_error", lambda p: None)
    monkeypatch.setattr(daemon, "restart_singbox", lambda: True)

    def fake_run(cmd, **k):
        out = cmd[cmd.index("--out") + 1]
        body = {"outbounds": [
            {"type": "socks", "tag": "WARP-CF", "server": "127.0.0.1",
             "server_port": 1080, "version": "5"},
            {"type": "selector", "tag": daemon.CFG["singbox"]["selector"],
             "outbounds": ["WARP-CF", "direct"]},
        ]}
        with open(out, "w") as f:
            _json.dump(body, f)
        # 起草期六份必须一起写：daemon 成组校验、成组提升，缺任一份整组拒绝。
        for i in range(1, len(daemon.consumer_slots())):
            with open(daemon.consumer_slot_config_path(out, i) + ".tmp", "w") as f:
                _json.dump(body, f)
        # 生成侧总会写 stats；缺了会让 daemon 退回「数出站条数」并本轮不判定。
        with open(str(out) + ".stats.json", "w") as f:
            _json.dump({"sub_nodes": 1, "dormant_source_nodes": 0,
                        "pool_nodes": 1, "dead_nodes": 0, "fallback": False}, f)

        class R:
            returncode = 0
            stderr = ""
            stdout = ""
        return R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    # 1 条远低于 19*0.5 → 本会被拦；因为线上无 WARP，必须放行
    assert daemon.refresh_subscription(reason="WARP 出口自愈") is True
    saved = _json.loads(cfg.read_text())
    assert any(o.get("type") == "socks" for o in saved["outbounds"]), \
        "带 WARP 的配置被骤降护栏拦下了"
    # 成组提升：槽位配置一起上线，且不残留草稿 / 回滚副本。
    for i in range(1, len(daemon.consumer_slots())):
        slot_path = tmp_path / ("cfg.json-slot%d.json" % (i + 1))
        assert slot_path.exists(), "槽位 %d 的配置没跟着提升" % (i + 1)
        assert _json.loads(slot_path.read_text())["outbounds"], slot_path
        assert not (tmp_path / (slot_path.name + ".tmp")).exists(), "残留草稿"
    assert not list(tmp_path.glob("*.rollback")), "残留回滚副本"


def test_drop_guard_still_blocks_repair_without_warp_gain(monkeypatch, tmp_path):
    """修复动作拿不到任何 WARP 出口时，护栏照旧拦 —— 否则「自愈」等于关护栏。"""
    import json as _json
    cfg = tmp_path / "cfg.json"
    cfg.write_text(_json.dumps({
        "outbounds": [
            {"type": "socks", "tag": "WARP-CF", "server": "127.0.0.1",
             "server_port": 1080, "version": "5"},
            {"type": "selector", "tag": daemon.CFG["singbox"]["selector"],
             "outbounds": [f"n{i}" for i in range(1, 20)] + ["direct"]},
        ] + [{"type": "trojan", "tag": f"n{i}", "server": f"1.2.3.{i}",
              "server_port": 443} for i in range(1, 20)]
          + [{"type": "direct", "tag": "direct"}]}))
    monkeypatch.setitem(daemon.CFG["singbox"], "config_file", str(cfg))
    monkeypatch.setattr(daemon, "_SUB_URLS", ["https://example.invalid/sub"])
    monkeypatch.setattr(daemon, "_read_pool_history", lambda: [])
    monkeypatch.setattr(daemon, "_record_pool_sample", lambda n: None)
    monkeypatch.setattr(daemon, "_rebind_wg_lines_after_refresh", lambda: None)
    monkeypatch.setattr(daemon, "restart_singbox", lambda: pytest.fail("不应重启"))

    def fake_run(cmd, **k):
        out = cmd[cmd.index("--out") + 1]
        with open(out, "w") as f:                       # 产出同样没有 WARP
            _json.dump({"outbounds": [
                {"type": "selector", "tag": daemon.CFG["singbox"]["selector"],
                 "outbounds": ["n1", "direct"]},
                {"type": "trojan", "tag": "n1", "server": "1.2.3.1",
                 "server_port": 443}]}, f)
        with open(str(out) + ".stats.json", "w") as f:
            _json.dump({"sub_nodes": 1, "dormant_source_nodes": 0,
                        "pool_nodes": 1, "dead_nodes": 0, "fallback": False}, f)

        class R:
            returncode = 0
            stderr = ""
            stdout = ""
        return R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    original = cfg.read_text()
    assert daemon.refresh_subscription(reason="WARP 出口自愈") is False
    assert cfg.read_text() == original


def test_repair_uses_guard_not_raw_parse():
    """自愈重建不得再直接跑 parse_subscription.py —— 那会绕过骤降护栏。"""
    src = open("daemon.py", encoding="utf-8").read()
    start = src.index("def _rebuild_warp_outbounds()")
    body = src[start:src.index("\ndef ", start + 10)]
    assert "refresh_subscription(" in body, "重建主配置必须走护栏版刷新"
    assert '"parse_subscription.py")' not in body, "不得直连裸解析"


def test_get_lan_auth_rejects_malformed(tmp_path, monkeypatch):
    """空串、无冒号、空口令都应返回 None，而不是造出半截凭据。"""
    import config
    for content in ("", "nopassword", ":onlypass", "onlyuser:"):
        f = tmp_path / "auth"
        f.write_text(content)
        monkeypatch.setattr(config, "LAN_AUTH_FILE", str(f))
        assert config.get_lan_auth() is None, f"格式非法应判 None: {content!r}"
    f2 = tmp_path / "auth2"
    f2.write_text("user:pa:ss")
    monkeypatch.setattr(config, "LAN_AUTH_FILE", str(f2))
    assert config.get_lan_auth() == ("user", "pa:ss"), "口令允许含冒号，首个冒号分隔"


# ============= 6. 一键插入订阅（sing-box 源 + 追加源台账） =============
def test_singbox_outbounds_extracts_dialers_with_stable_tag():
    """flag=sing 的源直接下发 sing-box JSON：出站原样收下，tag 必须稳定。

    机场给的 tag 是 `剩余流量：59.98 GB` 这种**每次刷新都变**的展示名。
    tag 是 daemon 判死表 / block-map / selector 的共用身份键，跟着流量数字
    漂等于每轮都把整池当成新节点。这里钉住「统一成 host:port-协议」。
    """
    raw = json.dumps({"outbounds": [
        {"type": "selector", "tag": "节点选择", "outbounds": ["A"]},
        {"type": "urltest", "tag": "自动选择", "outbounds": ["A"]},
        {"type": "direct", "tag": "direct"},
        {"type": "trojan", "tag": "剩余流量：59.98 GB",
         "server": "a.example.com", "server_port": 443, "password": "x"},
        {"type": "anytls", "tag": "🇭🇰 HK 01",
         "server": "b.example.com", "server_port": 20470, "password": "y"},
    ]})
    got = ps.singbox_outbounds(raw)
    assert [o["tag"] for o in got] == ["a.example.com:443-tr",
                                       "b.example.com:20470-any"]
    # 非 sing-box 正文不能误判
    assert ps.singbox_outbounds("trojan://pw@a.com:443#x") == []
    assert ps.singbox_outbounds("not json") == []


def test_extra_subscription_urls_reads_ledger_file(tmp_path, monkeypatch):
    """.extra_subscriptions 是插订阅的落点：daemon 每次刷新现读，不必重启。"""
    import config
    ledger = tmp_path / "extra"
    ledger.write_text("# 注释行不算\n"
                      "https://a.example/sub?token=1\n"
                      "https://a.example/sub?token=1\n"     # 重复项去掉
                      "https://b.example/sub\n")
    monkeypatch.setattr(config, "EXTRA_SUBS_FILE", str(ledger))
    monkeypatch.delenv("ASIP_EXTRA_SUB_URLS", raising=False)
    assert config.extra_subscription_urls() == [
        "https://a.example/sub?token=1", "https://b.example/sub"]
    # 环境变量优先且排在最前
    monkeypatch.setenv("ASIP_EXTRA_SUB_URLS", "https://env.example/sub")
    assert config.extra_subscription_urls()[0] == "https://env.example/sub"


def test_daemon_reads_extra_sources_at_refresh_time(monkeypatch):
    """daemon 的固定源在 import 期冻结，追加源必须每次现读 —— 否则插完
    订阅还要重启 daemon，而重启会掐断在途 SSE。"""
    monkeypatch.setattr(daemon, "_SUB_URLS", ["https://fixed.example/sub"])
    monkeypatch.setenv("ASIP_EXTRA_SUB_URLS", "https://extra.example/sub")
    assert daemon._sub_urls() == ["https://fixed.example/sub",
                                  "https://extra.example/sub"]


def test_merge_diag_builds_block_entry_for_new_node(tmp_path):
    """新节点必须能被 diag 建档入块，否则永远分不到渠道。

    块表原先只认 build_map 的输入文件，而新插入订阅的节点不在那些文件里；
    merge_diag 又只写 wg_ok/wg_n 不写 colo —— 结果是「测了但入不了块」。
    """
    import warp_blocks as wb
    path = tmp_path / "block-map.json"
    path.write_text(json.dumps({"nodes": {
        "old:443-vl": {"colo": "NRT", "category": "regular", "ok": 2, "n": 2}}}))
    rows = [
        # 新节点：两轮都拿到 trace，colo=SIN
        {"tag": "new:443-any", "family": "v6", "rounds": [
            {"ok": True, "stage": "ok", "colo": "SIN", "ip": "1.2.3.4"},
            {"ok": True, "stage": "ok", "colo": "SIN", "ip": "1.2.3.4"}]},
        # 已有节点：diag 不能覆盖它已入块的 colo
        {"tag": "old:443-vl", "family": "v6", "rounds": [
            {"ok": True, "stage": "ok", "colo": "LAX", "ip": "9.9.9.9"}]},
        # 全失败：不入块
        {"tag": "dead:443-tr", "family": "v6", "rounds": [
            {"ok": False, "stage": "handshake", "colo": None}]},
    ]
    wb.merge_diag(path, rows)
    nodes = json.loads(path.read_text())["nodes"]
    assert nodes["new:443-any"]["colo"] == "SIN"
    assert nodes["new:443-any"]["category"] == "regular"
    assert nodes["old:443-vl"]["colo"] == "NRT", "diag 不得覆盖已入块的 colo"
    assert "dead:443-tr" not in nodes, "0 次成功不入块"


def test_display_name_only_drops_status_placeholders():
    """信息节点的判据是「状态词 + 冒号」，不是前缀。

    只按前缀匹配会把 `官网线路`、`订阅节点1`、`重置专用` 这些真实节点名
    一起清空 —— 机场换命名习惯时就会静默误伤。
    """
    import parse_subscription as ps
    for real in ("官网线路", "订阅节点1", "重置专用", "流量包-美国", "HK-G1"):
        assert ps.display_name(real) == real
    for info in ("剩余流量：59.98 GB", "套餐到期：2026-12-03",
                 "距离下次重置剩余：29 天", "官网：etcloud.one", ""):
        assert ps.display_name(info) == ""


def test_anytls_clash_proxy_to_url_roundtrip():
    proxy = {
        "name": "HK-G1",
        "type": "anytls",
        "server": "hk-aws-122.acczzz.com",
        "port": 443,
        "password": "secret+pw/1=",
        "sni": "hk-aws-122.hi2026.net",
        "skip-cert-verify": True,
        "client-fingerprint": "firefox",
        "alpn": ["h2", "http/1.1"],
    }
    url = ps._clash_proxy_to_url(proxy)
    assert url is not None and url.startswith("anytls://")
    parsed = ps.parse_anytls(url)
    assert parsed["type"] == "anytls"
    assert parsed["server"] == "hk-aws-122.acczzz.com"
    assert parsed["server_port"] == 443
    assert parsed["password"] == "secret+pw/1="
    assert parsed["tls"]["server_name"] == "hk-aws-122.hi2026.net"
    assert parsed["tls"]["insecure"] is True
    assert parsed["tls"]["utls"]["fingerprint"] == "firefox"
    assert parsed["tls"]["alpn"] == ["h2", "http/1.1"]


def test_fetch_raw_okz_ua_and_retry_on_500_504(monkeypatch):
    from asip.http import HttpResult
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append((url, kwargs.get("headers")))
        if len(calls) == 1:
            return HttpResult(status=504, text="gateway timeout")
        if len(calls) == 2:
            return HttpResult(status=500, text="server error")
        return HttpResult(status=200, text="proxies: []")

    monkeypatch.setattr(ps, "request_json", fake_request)
    monkeypatch.setattr(ps.time, "sleep", lambda _: None)
    body = ps._fetch_raw("https://s-dywrwizazu.cn-shanghai.fcapp.run/okz/sub?token=test")
    assert body == "proxies: []"
    assert len(calls) == 3
    assert all(h == {"User-Agent": "clash.meta/1.18"} for _, h in calls)


def test_resolve_airport_predefined_hosts_offline_fallback(monkeypatch):
    import config as cfg_mod

    def fail_urlopen(*args, **kwargs):
        raise OSError("offline")

    def fail_getaddrinfo(*args, **kwargs):
        raise OSError("dns down")

    monkeypatch.setattr(cfg_mod.urllib.request, "urlopen", fail_urlopen)
    monkeypatch.setattr(cfg_mod.socket, "getaddrinfo", fail_getaddrinfo)
    pre = cfg_mod.resolve_airport_predefined_hosts()
    assert pre["hao.juhazf.cn"] == ["103.26.8.231"]
    for host in cfg_mod.AIRPORT_FRONT_HOSTS:
        assert pre[host] == ["16.76.161.57"]


def test_make_config_airport_dns_hosts_and_outbound_resolvers(monkeypatch):
    import config as cfg_mod
    monkeypatch.setattr(
        cfg_mod,
        "resolve_airport_predefined_hosts",
        lambda: {"hao.juhazf.cn": ["103.26.8.231"], "cn.bing.com": ["16.76.161.57"]},
    )
    nodes = [
        {"type": "anytls", "tag": "cn.bing.com:443-any", "server": "cn.bing.com",
         "server_port": 443, "password": "x", "domain_resolver": "dns-airport"},
        {"type": "anytls", "tag": "us.bing.com:443-any", "server": "us.bing.com",
         "server_port": 443, "password": "x"},
        {"type": "anytls", "tag": "bili:443-any", "server": "Bilibili-image-cdn.juhazf.cn",
         "server_port": 443, "password": "x"},
        {"type": "anytls", "tag": "jp-aws-110.acczzz.com:443-any",
         "server": "jp-aws-110.acczzz.com", "server_port": 443, "password": "x"},
    ]
    cfg = ps.make_config(nodes, listen_port=7890, clash_port=9090)
    servers = {s["tag"]: s for s in cfg["dns"]["servers"]}
    assert servers["dns-airport-hosts"]["type"] == "hosts"
    assert servers["dns-airport-hosts"]["predefined"]["hao.juhazf.cn"] == ["103.26.8.231"]
    assert servers["dns-airport"]["server"] == "hao.juhazf.cn"
    assert servers["dns-airport"]["path"] == "/inst"
    assert servers["dns-airport"]["domain_resolver"] == "dns-airport-hosts"
    obs = {o["tag"]: o for o in cfg["outbounds"] if o.get("server")}
    assert obs["cn.bing.com:443-any"]["domain_resolver"] == "dns-airport-hosts"
    assert obs["us.bing.com:443-any"]["domain_resolver"] == "dns-airport-hosts"
    assert obs["bili:443-any"]["domain_resolver"] == "dns-airport-hosts"
    assert obs["jp-aws-110.acczzz.com:443-any"]["domain_resolver"] == "dns-airport"
