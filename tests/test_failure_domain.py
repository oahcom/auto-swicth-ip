import pytest

from asip.failure_domain import (
    FailureDomain,
    ProbeClass,
    classify_response,
    classify_rotate_request,
    should_retire_exit,
    FailureEvent,
)


def test_http_200_classified_ok():
    assert classify_response(200, "data: {...}") == ProbeClass.OK


def test_free_usage_limit_is_exit_ip_rate_limit():
    got = classify_response(429, '{"error":{"type":"FreeUsageLimitError"}}')
    assert got == ProbeClass.EXIT_IP_RATE_LIMITED
    assert got != ProbeClass.IP_BLOCKED


def test_free_usage_limit_message_without_type_is_exit_ip_rate_limit():
    got = classify_response(429, "Free usage limit reached")
    assert got == ProbeClass.EXIT_IP_RATE_LIMITED


def test_http_429_without_body_is_unknown():
    assert classify_response(429, "") == ProbeClass.UNKNOWN


def test_http_429_rate_limit_is_exit_ip_scope():
    got = classify_response(429, '{"error":"rate limit exceeded"}')
    assert got == ProbeClass.EXIT_IP_RATE_LIMITED


def test_free_usage_limit_is_exit_ip_scope_even_on_http_403():
    assert classify_response(403, "Free usage limit reached") == ProbeClass.EXIT_IP_RATE_LIMITED


def test_free_tier_type_precedes_incidental_abuse_wording():
    body = '{"type":"FreeTierError","message":"abusive traffic"}'
    assert classify_response(403, body) == ProbeClass.EXIT_IP_RATE_LIMITED


def test_standalone_abuse_wording_remains_ip_blocked():
    assert classify_response(403, "abusive traffic") == ProbeClass.IP_BLOCKED


def test_model_quota_not_ip_blocked():
    got = classify_response(429, '{"error":"model quota exhausted"}')
    assert got == ProbeClass.MODEL_QUOTA


def test_http_403_not_automatically_ip_blocked():
    # 无 abuse 证据的普通 403 仍是请求上下文问题，不自动等于 IP 封锁
    assert classify_response(403, "forbidden") == ProbeClass.CONTEXT_REJECTED


def test_http_403_with_abuse_evidence_is_ip_blocked():
    """缺陷 C 回归：有 abuse 证据的 403 必须先判 IP_BLOCKED。"""
    assert classify_response(403, "abusive traffic") == ProbeClass.IP_BLOCKED


def test_http_503_not_ip_blocked():
    got = classify_response(503, "Service Unavailable")
    assert got == ProbeClass.TRANSPORT_ERROR
    assert got != ProbeClass.IP_BLOCKED


def test_incomplete_response_is_unknown():
    assert classify_response("bad", None) == ProbeClass.UNKNOWN


def test_ip_blocked_requires_independent_evidence():
    e = FailureEvent("r1", "slot-1", "::1", FailureDomain.EXIT_IP,
                     "quota", 0.0, None)
    assert not should_retire_exit(e)
    e2 = FailureEvent("r2", "slot-1", "::1", FailureDomain.EXIT_IP,
                      "quota", 0.0, "ev-1")
    assert should_retire_exit(e2)


def test_request_domain_never_retires():
    e = FailureEvent("r3", "slot-1", "::1", FailureDomain.REQUEST,
                     "rate429", 0.0, "ev-1")
    assert not should_retire_exit(e)


def test_rotate_request_long_retry_remains_exit_ip():
    req = {"reason": "rate429", "retry_after_ms": 18 * 3600 * 1000}
    assert classify_rotate_request(req) == FailureDomain.EXIT_IP


def test_rotate_request_short_retry_remains_exit_ip():
    req = {"reason": "rate429", "retry_after_ms": 1500}
    assert classify_rotate_request(req) == FailureDomain.EXIT_IP


def test_rotate_request_transport():
    assert classify_rotate_request({"reason": "transport"}) == FailureDomain.TRANSPORT


def test_rotate_request_unknown():
    assert classify_rotate_request({}) == FailureDomain.UNKNOWN
