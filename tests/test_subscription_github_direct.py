"""GitHub 域名走本机 runner 代理的路由回归。

历史：vm43 直连 github.com 不可靠（系统 DNS 返回 IP 超时），本机
127.0.0.1:17891（GitHub Actions runner 的 HTTP 代理）实测稳定，
故 GitHub 域名在路由层指向 github-runner-proxy。
"""
import json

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
            if r.get("outbound") == parse_subscription.GITHUB_RUNNER_PROXY_TAG
            and set(parse_subscription.DIRECT_GITHUB_SUFFIXES)
            <= set(r.get("domain_suffix") or [])]
    assert len(hits) == 1, f"应有且仅有一条 GitHub 代理规则: {rules}"
    return hits[0]


def test_github_rule_uses_runner_proxy_and_ordered(monkeypatch):
    cfg = _make(monkeypatch, acct_ports=3)
    rules = cfg["route"]["rules"]
    rule = _github_rule(rules)
    idx = rules.index(rule)
    sniff = next(i for i, r in enumerate(rules) if r.get("action") == "sniff")
    acct = next(i for i, r in enumerate(rules)
                if "mixed-in-acct1" in (r.get("inbound") or []))
    assert sniff < idx < acct, f"GitHub 规则必须 sniff 之后、account 兜底之前: {rules}"
    assert rule.get("domain") is None, "恢复为 domain_suffix 规则，不再有 exact domain"
    assert cfg["route"]["final"] == "proxy"

    out = next(o for o in cfg["outbounds"]
               if o.get("tag") == parse_subscription.GITHUB_RUNNER_PROXY_TAG)
    assert out["type"] in ("http", "socks"), f"outbound 类型必须是 http/socks: {out}"
    assert out["server"] == "127.0.0.1"
    assert out["server_port"] == 17891


def test_github_rule_covers_required_domains_and_drops_ip_pin(monkeypatch):
    """domain_suffix 裸域写法同时覆盖裸域与子域；旧的 IP 钉死方案已移除。"""
    cfg = _make(monkeypatch)
    rule = _github_rule(cfg["route"]["rules"])
    suffixes = rule["domain_suffix"]
    for host in ("github.com", "api.github.com", "raw.githubusercontent.com"):
        assert any(host == s or host.endswith("." + s) for s in suffixes), host

    dumped = json.dumps(cfg)
    for dead in ("github-hosts", "github-direct", "GITHUB_PINNED_IPS"):
        assert dead not in dumped, f"旧 IP 固定方案残留: {dead}"
    assert not any(s.get("tag") == "github-hosts"
                   for s in cfg["dns"]["servers"]), "不应再创建 github-hosts DNS server"
    assert not hasattr(parse_subscription, "GITHUB_PINNED_IPS")
    # DNS 不改动：GitHub 不进入 dns.rules，仍走 dns-default
    assert not [r for r in cfg["dns"]["rules"]
                if any("github" in s for s in (r.get("domain_suffix") or []))]
