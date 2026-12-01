from probe_bigbody import verdict


def test_freetier_error_is_egress_rate_limit_even_on_http_403():
    response = {
        "status": 403,
        "head": '{"type":"error","error":{"type":"FreeTierError",'
                '"message":"detected abusive traffic from this IP address"}}',
    }
    assert verdict(response) == "EGRESS_RATE_LIMIT"


def test_free_usage_limit_error_is_egress_rate_limit():
    response = {
        "status": 429,
        "head": '{"type":"error","error":{"type":"FreeUsageLimitError"}}',
    }
    assert verdict(response) == "EGRESS_RATE_LIMIT"


def test_standalone_abusive_traffic_is_abuse_403():
    response = {"status": 403, "head": '{"error":"abusive traffic from this IP"}'}
    assert verdict(response) == "ABUSE_403"


def test_unclassified_429_stays_other():
    assert verdict({"status": 429, "head": "too many requests"}) == "429_OTHER"
