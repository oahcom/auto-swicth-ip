import urllib.error
from unittest.mock import MagicMock

import pytest

import parse_subscription
import slot7_latency_rotate as rotate


@pytest.mark.parametrize("status", [429, 403])
def test_verify_egress_http_errors_return_five_tuple(monkeypatch, status):
    trace = MagicMock()
    trace.__enter__.return_value.read.return_value = b"loc=US\ncolo=SJC\n"
    error = urllib.error.HTTPError(
        "https://chatgpt.com/backend-api/sentinel/chat-requirements",
        status, "error", {}, None,
    )
    monkeypatch.setattr(
        rotate.PROXY_OPENER, "open", MagicMock(side_effect=[trace, error])
    )
    result = rotate.verify_egress()
    assert len(result) == 5
    assert result == (
        False, "US", "SJC", status,
        f"chat-requirements HTTP {status}",
    )


def test_make_config_account_ports(monkeypatch):
    monkeypatch.setattr(parse_subscription, "_load_dormant_outbounds", lambda: [])
    monkeypatch.setattr(parse_subscription, "_load_warp_outbounds", lambda: [])
    monkeypatch.setattr(parse_subscription, "_load_dormant_state", lambda _: set())
    monkeypatch.setattr(parse_subscription, "write_sub_stats", lambda *a: None)
    nodes = [
        {"type": "shadowsocks", "tag": f"sg-{i}", "server": f"1.1.1.{i}",
         "server_port": 443}
        for i in range(1, 13)
    ] + [
        {"type": "shadowsocks", "tag": "hk-test", "server": "2.2.2.2",
         "server_port": 443},
        {"type": "shadowsocks", "tag": "WARP-test", "server": "3.3.3.3",
         "server_port": 443},
    ]
    cfg = parse_subscription.make_config(
        nodes, listen_port=7897, clash_port=9097, include_lan=False,
        acct_ports=10,
    )
    inbound_ports = {
        item["listen_port"] for item in cfg["inbounds"]
        if item["tag"].startswith("mixed-in-acct")
    }
    assert inbound_ports == set(range(7901, 7911))
    selectors = {
        item["tag"]: item for item in cfg["outbounds"]
        if item.get("tag", "").startswith("proxy-acct")
    }
    assert set(selectors) == {f"proxy-acct{i}" for i in range(1, 11)}
    for selector in selectors.values():
        assert "direct" in selector["outbounds"]
        assert not any(
            name.lower().startswith("hk-") or "warp" in name.lower()
            for name in selector["outbounds"]
        )
    rules = cfg["route"]["rules"]
    for i in range(1, 11):
        assert {
            "inbound": [f"mixed-in-acct{i}"],
            "outbound": f"proxy-acct{i}",
        } in rules
    assert any(
        item.get("tag") == "mixed-in" and item.get("listen_port") == 7897
        for item in cfg["inbounds"]
    )
    assert any(
        item.get("tag") == "proxy"
        for item in cfg["outbounds"]
    )

def test_account_ports_env(monkeypatch):
    monkeypatch.delenv("SLOT7_ACCT_PORTS", raising=False)
    assert parse_subscription._account_ports_from_env() == 16
    for value, expected in (("0", 0), ("7", 7), ("bad", 16), ("-1", 16)):
        monkeypatch.setenv("SLOT7_ACCT_PORTS", value)
        assert parse_subscription._account_ports_from_env() == expected

def test_make_config_sixteen_ports_share_three_eligible_nodes(monkeypatch):
    monkeypatch.setattr(parse_subscription, "_load_dormant_outbounds", lambda: [])
    monkeypatch.setattr(parse_subscription, "_load_warp_outbounds", lambda: [])
    monkeypatch.setattr(parse_subscription, "_load_dormant_state", lambda _: set())
    monkeypatch.setattr(parse_subscription, "write_sub_stats", lambda *a: None)
    nodes = [
        {"type": "shadowsocks", "tag": f"sg-{i}",
         "server": f"1.1.1.{i}", "server_port": 443}
        for i in range(1, 4)
    ] + [
        {"type": "shadowsocks", "tag": "hk-x",
         "server": "2.2.2.2", "server_port": 443},
        {"type": "shadowsocks", "tag": "WARP-x",
         "server": "3.3.3.3", "server_port": 443},
    ]
    cfg = parse_subscription.make_config(
        nodes, listen_port=7897, clash_port=9097, include_lan=False,
        acct_ports=16,
    )
    selectors = [x for x in cfg["outbounds"]
                 if x.get("tag", "").startswith("proxy-acct")]
    assert len(selectors) == 16
    for i, selector in enumerate(selectors):
        assert selector["outbounds"] == [
            "sg-1", "sg-2", "sg-3", "direct"
        ]
        assert selector["default"] == f"sg-{i % 3 + 1}"


def test_acct_slots_rotate_independently(monkeypatch):
    selected = {"proxy": "main-node"}
    selected.update({
        f"proxy-acct{i}": f"node-{i}" for i in range(1, 11)
    })
    all_nodes = [f"node-{i}" for i in range(1, 13)]

    def fake_req(path, method="GET", data=None, timeout=6):
        if path == "/proxies":
            return {"proxies": {
                tag: {"now": name, "all": all_nodes}
                for tag, name in selected.items()
                if tag.startswith("proxy-acct")
            }}
        tag = path.split("/")[2].split("?")[0]
        if method == "PUT":
            selected[tag] = data["name"]
            return {}
        if tag == "proxy":
            return {"now": selected["proxy"], "all": all_nodes}
        return {"now": selected[tag], "all": all_nodes}

    def fake_verify(url=None):
        if (
            url == "http://127.0.0.1:7904"
            and selected["proxy-acct4"] == "node-4"
        ):
            return False, "US", "SJC", 403, "chat-requirements HTTP 403"
        return True, "US", "SJC", 200, "verified"

    monkeypatch.setattr(rotate, "req", fake_req)
    monkeypatch.setattr(rotate, "measure", lambda name: 50)
    monkeypatch.setattr(rotate, "verify_egress", fake_verify)
    rotate.check_once({
        "node": "main-node", "high_delay_streak": 0,
        "quarantine": {}, "acct_slots": {},
    })

    assert selected["proxy-acct4"] == "node-11"
    assert all(
        selected[f"proxy-acct{i}"] == f"node-{i}"
        for i in (1, 2, 3, 5, 6, 7, 8, 9, 10)
    )
    account_nodes = [selected[f"proxy-acct{i}"] for i in range(1, 11)]
    assert len(set(account_nodes)) == 10


def test_acct_slots_initial_duplicates_are_resolved(monkeypatch):
    selected = {"proxy": "main-node"}
    selected.update({
        f"proxy-acct{i}": ("node-1" if i <= 2 else f"node-{i}")
        for i in range(1, 11)
    })
    all_nodes = [f"node-{i}" for i in range(1, 13)]

    def fake_req(path, method="GET", data=None, timeout=6):
        if path == "/proxies":
            return {"proxies": {
                tag: {"now": name, "all": all_nodes}
                for tag, name in selected.items()
                if tag.startswith("proxy-acct")
            }}
        tag = path.split("/")[2].split("?")[0]
        if method == "PUT":
            selected[tag] = data["name"]
            return {}
        if tag == "proxy":
            return {"now": selected["proxy"], "all": all_nodes}
        return {"now": selected[tag], "all": all_nodes}

    monkeypatch.setattr(rotate, "req", fake_req)
    monkeypatch.setattr(rotate, "measure", lambda name: 50)
    monkeypatch.setattr(
        rotate, "verify_egress",
        lambda url=None: (True, "US", "SJC", 200, "verified"),
    )
    rotate.check_once({
        "node": "main-node", "high_delay_streak": 0,
        "quarantine": {}, "acct_slots": {},
    })
    account_nodes = [selected[f"proxy-acct{i}"] for i in range(1, 11)]
    assert len(set(account_nodes)) == 10


def test_duplicate_account_slot_restores_current_when_all_candidates_fail(monkeypatch):
    selected = {
        "proxy": "main-node",
        **{
            f"proxy-acct{i}": ("node-1" if i <= 2 else f"node-{i}")
            for i in range(1, 11)
        },
    }
    all_nodes = [f"node-{i}" for i in range(1, 13)]
    state = {
        "node": "main-node",
        "high_delay_streak": 0,
        "quarantine": {},
        "acct_slots": {},
    }

    def fake_req(path, method="GET", data=None, timeout=6):
        if path == "/proxies":
            return {"proxies": {
                tag: {"now": name, "all": all_nodes}
                for tag, name in selected.items()
                if tag.startswith("proxy-acct")
            }}
        tag = path.split("/")[2].split("?")[0]
        if method == "PUT":
            selected[tag] = data["name"]
            return {}
        return {"now": selected[tag], "all": all_nodes}

    def fake_verify(url=None):
        # Keep the main selector and all initially assigned account nodes healthy.
        if url != "http://127.0.0.1:7902":
            return True, "US", "SJC", 200, "verified"

        # Fail only candidate egress checks for proxy-acct2.
        if selected["proxy-acct2"] in {"node-2", "node-11", "node-12"}:
            return False, "US", "SJC", 403, "verification failed"
        return True, "US", "SJC", 200, "verified"

    monkeypatch.setattr(rotate, "req", fake_req)
    monkeypatch.setattr(rotate, "measure", lambda name: 50)
    monkeypatch.setattr(rotate, "verify_egress", fake_verify)

    rotate.check_once(state)

    # acct1 remains healthy on node-1; acct2's failed candidates are quarantined
    # and its original, non-quarantined selector is restored despite duplication.
    assert selected["proxy-acct1"] == "node-1"
    assert selected["proxy-acct2"] == "node-1"
    assert not rotate.quarantined(state, "node-1")
    assert all(
        rotate.quarantined(state, name)
        for name in ("node-2", "node-11", "node-12")
    )


def test_generated_account_ports_config_passes_singbox_check(tmp_path, monkeypatch):
    import json
    import subprocess
    import daemon

    monkeypatch.setattr(parse_subscription, "_load_dormant_outbounds", lambda: [])
    monkeypatch.setattr(parse_subscription, "_load_warp_outbounds", lambda: [])
    monkeypatch.setattr(parse_subscription, "_load_dormant_state", lambda _: set())
    monkeypatch.setattr(parse_subscription, "write_sub_stats", lambda *a: None)

    binary = daemon.CFG["singbox"]["binary"]
    nodes = [
        parse_subscription.parse_trojan(
            "trojan://pw@a.example.com:443#t"
        )
    ]
    cfg = parse_subscription.make_config(
        nodes,
        listen_port=7897,
        clash_port=9097,
        include_lan=False,
        acct_ports=10,
    )
    cfg_file = tmp_path / "cfg.json"
    cfg_file.write_text(json.dumps(cfg))

    result = subprocess.run(
        [binary, "check", "-c", str(cfg_file)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"sing-box check 失败: {result.stderr.strip()[:300]}"
    )


def test_make_config_account_ports_excludes_hk_warp_when_no_eligible_nodes(
    monkeypatch,
):
    monkeypatch.setattr(
        parse_subscription, "_load_dormant_outbounds", lambda: []
    )
    monkeypatch.setattr(
        parse_subscription, "_load_warp_outbounds", lambda: []
    )
    monkeypatch.setattr(
        parse_subscription, "_load_dormant_state", lambda _: set()
    )
    monkeypatch.setattr(
        parse_subscription, "write_sub_stats", lambda *a: None
    )

    nodes = [
        {
            "type": "shadowsocks",
            "tag": "hk-1",
            "server": "1.1.1.1",
            "server_port": 443,
        },
        {
            "type": "shadowsocks",
            "tag": "WARP-1",
            "server": "2.2.2.2",
            "server_port": 443,
        },
    ]

    cfg = parse_subscription.make_config(
        nodes,
        listen_port=7897,
        clash_port=9097,
        include_lan=False,
        acct_ports=10,
    )

    selectors = {
        item["tag"]: item
        for item in cfg["outbounds"]
        if item.get("tag", "").startswith("proxy-acct")
    }

    assert set(selectors) == {
        f"proxy-acct{i}" for i in range(1, 11)
    }
    for selector in selectors.values():
        assert selector["outbounds"] == ["direct"]
        assert selector["default"] == "direct"
        assert not any(
            name.lower().startswith("hk-") or "warp" in name.lower()
            for name in selector["outbounds"]
        )

def test_discovers_twelve_account_slots_in_numeric_order(monkeypatch):
    proxies = {
        f"proxy-acct{i}": {
            "now": f"node-{i}",
            "all": [f"node-{j}" for j in range(1, 14)],
        }
        for i in range(12, 0, -1)
    }
    def fake_req(path, method="GET", data=None, timeout=6):
        if path == "/proxies":
            return {"proxies": proxies}
        if path == "/proxies/proxy":
            return {"now": "main-node", "all": ["main-node", "node-13"]}
        return {}

    monkeypatch.setattr(rotate, "req", fake_req)
    monkeypatch.setattr(rotate, "measure", lambda name: 50)
    monkeypatch.setattr(
        rotate, "verify_egress",
        lambda url=None: (True, "US", "SJC", 200, "verified"),
    )
    state = {"quarantine": {}, "acct_slots": {}}
    rotate._check_account_slots(rotate.ensure_state(state))
    assert list(state["acct_slots"]) == [
        f"proxy-acct{i}" for i in range(1, 13)
    ]

def test_legacy_no_account_slots_is_silent_and_main_rotates(monkeypatch, capsys):
    selected = {"proxy": "main-node"}
    all_nodes = ["main-node", "node-1", "node-2"]
    def fake_req(path, method="GET", data=None, timeout=6):
        if path == "/proxies":
            return {"proxies": {}}
        if method == "PUT":
            selected["proxy"] = data["name"]
            return {}
        return {"now": selected["proxy"], "all": all_nodes}

    def fake_verify(url=None):
        if selected["proxy"] == "main-node":
            return False, "US", "SJC", 403, "HTTP 403"
        return True, "US", "SJC", 200, "verified"

    monkeypatch.setattr(rotate, "req", fake_req)
    monkeypatch.setattr(rotate, "measure", lambda name: 50)
    monkeypatch.setattr(rotate, "verify_egress", fake_verify)
    rotate.check_once({
        "node": "main-node", "high_delay_streak": 0,
        "quarantine": {}, "acct_slots": {},
    })
    output = capsys.readouterr().out
    assert "account selector discovery failed" not in output
    assert selected["proxy"] != "main-node"

def test_bad_account_slot_falls_back_to_verified_shared_node(monkeypatch):
    selected = {"proxy": "main-node", "proxy-acct1": "healthy",
                "proxy-acct2": "bad-node"}
    all_nodes = ["healthy", "bad-node", "unique"]
    def fake_req(path, method="GET", data=None, timeout=6):
        if path == "/proxies":
            return {"proxies": {
                tag: {"now": name, "all": all_nodes}
                for tag, name in selected.items()
                if tag.startswith("proxy-acct")
            }}
        if method == "PUT":
            selected[path.rsplit("/", 1)[-1]] = data["name"]
            return {}
        tag = path.rsplit("/", 1)[-1]
        return {"now": selected[tag], "all": all_nodes}

    def fake_verify(url=None):
        if url == "http://127.0.0.1:7902":
            if selected["proxy-acct2"] == "bad-node":
                return False, "US", "SJC", 403, "HTTP 403"
            if selected["proxy-acct2"] == "unique":
                return False, "US", "SJC", 403, "HTTP 403"
        return True, "US", "SJC", 200, "verified"

    monkeypatch.setattr(rotate, "req", fake_req)
    monkeypatch.setattr(rotate, "measure", lambda name: 50)
    monkeypatch.setattr(rotate, "verify_egress", fake_verify)
    rotate._check_account_slots(rotate.ensure_state({
        "quarantine": {}, "acct_slots": {},
    }))
    assert selected["proxy-acct1"] == "healthy"
    assert selected["proxy-acct2"] == "healthy"


def test_acct_slots_rotate_independently_on_429(monkeypatch):
    selected = {"proxy": "main-node"}
    selected.update({
        f"proxy-acct{i}": f"node-{i}" for i in range(1, 11)
    })
    all_nodes = [f"node-{i}" for i in range(1, 13)]

    def fake_req(path, method="GET", data=None, timeout=6):
        if path == "/proxies":
            return {"proxies": {
                tag: {"now": name, "all": all_nodes}
                for tag, name in selected.items()
                if tag.startswith("proxy-acct")
            }}
        tag = path.split("/")[2].split("?")[0]
        if method == "PUT":
            selected[tag] = data["name"]
            return {}
        return {"now": selected[tag], "all": all_nodes}

    def fake_verify(url=None):
        if (
            url == "http://127.0.0.1:7905"
            and selected["proxy-acct5"] == "node-5"
        ):
            return False, "US", "SJC", 429, "HTTP 429"
        return True, "US", "SJC", 200, "verified"

    monkeypatch.setattr(rotate, "req", fake_req)
    monkeypatch.setattr(rotate, "measure", lambda name: 50)
    monkeypatch.setattr(rotate, "verify_egress", fake_verify)

    rotate.check_once({
        "node": "main-node",
        "high_delay_streak": 0,
        "quarantine": {},
        "acct_slots": {},
    })

    assert selected["proxy-acct5"] != "node-5"
    assert all(
        selected[f"proxy-acct{i}"] == f"node-{i}"
        for i in (1, 2, 3, 4, 6, 7, 8, 9, 10)
    )
    account_nodes = [
        selected[f"proxy-acct{i}"] for i in range(1, 11)
    ]
    assert len(set(account_nodes)) == 10


def test_acct_slots_rotate_independently_on_high_latency(monkeypatch):
    selected = {"proxy": "main-node"}
    selected.update({
        f"proxy-acct{i}": f"node-{i}" for i in range(1, 11)
    })
    all_nodes = [f"node-{i}" for i in range(1, 13)]
    state = {
        "node": "main-node",
        "high_delay_streak": 0,
        "quarantine": {},
        "acct_slots": {},
    }

    def fake_req(path, method="GET", data=None, timeout=6):
        if path == "/proxies":
            return {"proxies": {
                tag: {"now": name, "all": all_nodes}
                for tag, name in selected.items()
                if tag.startswith("proxy-acct")
            }}
        tag = path.split("/")[2].split("?")[0]
        if method == "PUT":
            selected[tag] = data["name"]
            return {}
        return {"now": selected[tag], "all": all_nodes}

    def fake_measure(name):
        return 2500 if name == "node-6" else 50

    monkeypatch.setattr(rotate, "req", fake_req)
    monkeypatch.setattr(rotate, "measure", fake_measure)
    monkeypatch.setattr(
        rotate, "verify_egress",
        lambda url=None: (True, "US", "SJC", 200, "verified"),
    )

    rotate.check_once(state)

    assert selected["proxy-acct6"] == "node-6"
    assert all(
        selected[f"proxy-acct{i}"] == f"node-{i}"
        for i in (1, 2, 3, 4, 5, 7, 8, 9, 10)
    )

    rotate.check_once(state)

    assert selected["proxy-acct6"] != "node-6"
    assert all(
        selected[f"proxy-acct{i}"] == f"node-{i}"
        for i in (1, 2, 3, 4, 5, 7, 8, 9, 10)
    )
    account_nodes = [
        selected[f"proxy-acct{i}"] for i in range(1, 11)
    ]
    assert len(set(account_nodes)) == 10


def test_check_once_legacy_config_without_acct_selectors(monkeypatch):
    selected = {"proxy": "main-node"}
    all_nodes = ["main-node", "node-1", "node-2", "node-3"]

    def fake_req(path, method="GET", data=None, timeout=6):
        if path == "/proxies":
            return {"proxies": {}}
        tag = path.split("/")[2].split("?")[0]
        if tag.startswith("proxy-acct"):
            raise urllib.error.URLError("not found")
        if method == "PUT":
            selected[tag] = data["name"]
            return {}
        return {"now": selected[tag], "all": all_nodes}

    def fake_verify(url=None):
        if selected["proxy"] == "main-node":
            return False, "US", "SJC", 403, "HTTP 403"
        return True, "US", "SJC", 200, "verified"

    monkeypatch.setattr(rotate, "req", fake_req)
    monkeypatch.setattr(rotate, "measure", lambda name: 50)
    monkeypatch.setattr(rotate, "verify_egress", fake_verify)

    state = {
        "node": "main-node",
        "high_delay_streak": 0,
        "quarantine": {},
        "acct_slots": {},
    }

    rotate.check_once(state)

    assert selected["proxy"] != "main-node"
