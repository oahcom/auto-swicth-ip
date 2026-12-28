"""GitHub 域名直连路由回归：gh/git 不再经机场上游。

背景：vm43 上 slot-7（127.0.0.1:7897）经机场 AnyTLS 上游，每 16–24 分钟
出现 reset/refused 突发，release-train turbo 的 GitHub 请求被连带打断；
vm43 直连 GitHub 实测可用，故 GitHub 域名在路由层直连。
"""
import parse_subscription


def _nodes():
    return [
        {"type": "shadowsocks", "tag": f"sg-{i}", "server": f"1.1.1.{i}",
         "server_port": 443}
        for i in range(1, 4)
    ]


def _make(monkeypatch, **kwargs):
    monkeypatch.setattr(parse_subscription, "_load_dormant_outbounds", lambda: [])
    monkeypatch.setattr(parse_subscription, "_load_warp_outbounds", lambda: [])
    monkeypatch.setattr(parse_subscription, "_load_dormant_state", lambda _: set())
    monkeypatch.setattr(parse_subscription, "write_sub_stats", lambda *a: None)
    return parse_subscription.make_config(
        _nodes(), listen_port=7897, clash_port=9097, include_lan=False, **kwargs)


def _github_rule(rules):
    hits = [r for r in rules
            if r.get("outbound") == "direct"
            and set(parse_subscription.DIRECT_GITHUB_SUFFIXES)
            <= set(r.get("domain_suffix") or [])]
    assert len(hits) == 1, f"应有且仅有一条 GitHub 直连规则: {rules}"
    return hits[0]


def test_github_direct_rule_present_and_ordered(monkeypatch):
    cfg = _make(monkeypatch, acct_ports=3)
    rules = cfg["route"]["rules"]
    rule = _github_rule(rules)
    idx = rules.index(rule)
    sniff = next(i for i, r in enumerate(rules) if r.get("action") == "sniff")
    acct = next(i for i, r in enumerate(rules)
                if "mixed-in-acct1" in (r.get("inbound") or []))
    assert sniff < idx < acct, f"GitHub 规则必须 sniff 之后、account 兜底之前: {rules}"
    assert cfg["route"]["final"] == "proxy"


def test_github_direct_rule_covers_required_domains(monkeypatch):
    """domain_suffix 裸域写法同时覆盖裸域与子域（sing-box 语义）。"""
    cfg = _make(monkeypatch)
    rule = _github_rule(cfg["route"]["rules"])
    suffixes = rule["domain_suffix"]
    for host in ("github.com", "api.github.com", "raw.githubusercontent.com"):
        assert any(host == s or host.endswith("." + s) for s in suffixes), host
    # DNS 不被送进机场 DoH，仍走 dns-default 系统解析
    assert not [r for r in cfg["dns"]["rules"]
                if any("github" in s for s in (r.get("domain_suffix") or []))]


def _exact_github_rule(rules):
    hits = [r for r in rules
            if r.get("domain") == ["github.com"]
            and r.get("outbound") == parse_subscription.GITHUB_DIRECT_TAG]
    assert len(hits) == 1, f"应有且仅有一条 github.com 精确直连规则: {rules}"
    return hits[0]


def test_github_exact_domain_pinned_ip_rule_and_order(monkeypatch):
    """裸域 github.com 走钉死 IP 的 github-direct，且位于 suffix/acct 之前。"""
    cfg = _make(monkeypatch, acct_ports=3)
    rules = cfg["route"]["rules"]
    exact = _exact_github_rule(rules)
    suffix = _github_rule(rules)
    idx, sidx = rules.index(exact), rules.index(suffix)
    sniff = next(i for i, r in enumerate(rules) if r.get("action") == "sniff")
    acct = next(i for i, r in enumerate(rules)
                if "mixed-in-acct1" in (r.get("inbound") or []))
    assert sniff < idx < sidx < acct, f"精确规则必须 sniff 之后、suffix 与 acct 之前: {rules}"
    assert exact.get("domain_suffix") is None, "必须是精确 domain，不是 domain_suffix"

    # direct outbound 带 domain_resolver 指向 hosts server
    out = next(o for o in cfg["outbounds"]
               if o.get("tag") == parse_subscription.GITHUB_DIRECT_TAG)
    assert out["type"] == "direct"
    assert out["domain_resolver"] == parse_subscription.GITHUB_HOSTS_TAG
    assert out.get("server") is None and out.get("server_port") is None

    # hosts DNS server 映射与钉死 IP 列表
    hosts = next(s for s in cfg["dns"]["servers"]
                 if s.get("tag") == parse_subscription.GITHUB_HOSTS_TAG)
    assert hosts["type"] == "hosts"
    assert hosts["predefined"]["github.com"] == list(parse_subscription.GITHUB_PINNED_IPS)
    assert list(parse_subscription.GITHUB_PINNED_IPS) == [
        "20.207.73.82", "20.205.243.166", "20.27.177.113", "20.26.156.215",
    ]
    # hosts server 不进入 dns.rules，不改变其他域名解析
    assert not [r for r in cfg["dns"]["rules"]
                if r.get("server") == parse_subscription.GITHUB_HOSTS_TAG]
