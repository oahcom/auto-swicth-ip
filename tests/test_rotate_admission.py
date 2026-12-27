import concurrent.futures
import io
import json
import socket
import threading
import time

import pytest

import daemon


class _StopLoop(Exception):
    """测试用：终止只运行有限轮次的后台循环。"""


class _FakeCondition:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def wait(self, timeout=None):
        raise _StopLoop()

    def notify_all(self):
        pass


class _FakePool:
    def __init__(self, result=None, on_submit=None):
        self.result = result
        self.on_submit = on_submit
        self.submitted = []

    def submit(self, fn, /, *args, **kwargs):
        self.submitted.append((fn, args, kwargs))
        if self.on_submit is not None:
            return self.on_submit(fn, *args, **kwargs)
        future = concurrent.futures.Future()
        future.set_result(self.result)
        return future

    def stats(self):
        return {"capacity": 16, "depth": len(self.submitted), "available": 0}


def _make_handler(monkeypatch, req=None, *, authenticated=True):
    """构造不绑定真实 socket 的 handler 测试替身。"""
    handler = type("HandlerStub", (), {})()
    handler.path = "/rotate"
    handler.headers = {
        "Content-Length": str(len(json.dumps(req or {}).encode("utf-8"))),
    }
    handler.rfile = io.BytesIO(json.dumps(req or {}).encode("utf-8"))
    handler.close_connection = False
    handler.sent = []

    handler._authed = lambda: authenticated
    handler._send = lambda code, payload: (
        handler.sent.append((code, payload)) or True
    )

    return handler


def _read_http_response(sock):
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data.extend(chunk)

    if b"\r\n\r\n" not in data:
        return bytes(data), b""

    head, body = bytes(data).split(b"\r\n\r\n", 1)
    content_length = 0
    for line in head.split(b"\r\n")[1:]:
        if line.lower().startswith(b"content-length:"):
            content_length = int(line.split(b":", 1)[1].strip())
            break

    while len(body) < content_length:
        chunk = sock.recv(4096)
        if not chunk:
            break
        body += chunk

    return head, body[:content_length]


def _post_request(sock, token):
    body = b"{}"
    request = (
        b"POST /rotate HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"X-Asip-Token: " + token.encode("utf-8") + b"\r\n"
        b"Content-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
        b"\r\n" + body
    )
    sock.sendall(request)


def test_bounded_pool_accepts_eight_running_and_eight_queued_tasks():
    pool = daemon._BoundedPool(
        max_workers=8,
        name_prefix="test-rotate",
        queue=16,
    )
    release = threading.Event()
    started = []
    started_lock = threading.Lock()

    def task():
        with started_lock:
            started.append(threading.current_thread().name)
        assert release.wait(timeout=5)
        return "done"

    try:
        futures = [pool.submit(task) for _ in range(16)]

        assert all(future is not None for future in futures)

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with started_lock:
                if len(started) == 8:
                    break
            time.sleep(0.01)

        with started_lock:
            assert len(started) == 8

        assert pool.submit(task) is None
        assert pool.stats()["depth"] == 16

        release.set()
        assert [future.result(timeout=5) for future in futures] == [
            "done"
        ] * 16

        assert pool.stats()["depth"] == 0
    finally:
        release.set()
        pool.shutdown(wait=True)


def test_bounded_pool_submit_after_shutdown_returns_none_without_leak():
    """关闭时线程池已 shutdown，submit 捕获 RuntimeError 安全返回 None 且不泄漏信号量。"""
    pool = daemon._BoundedPool(max_workers=2, name_prefix="test-shutdown", queue=4)
    # 模拟底层 executor 已关闭但 _closed 尚未置位的竞态窗口
    pool._executor.shutdown(wait=True)
    assert pool.submit(lambda: "noop") is None
    assert pool.stats()["depth"] == 0
    assert pool.stats()["available"] == 4
    # 再次提交依然安全返回 None
    assert pool.submit(lambda: "noop") is None
    assert pool.stats()["depth"] == 0


def test_rotate_server_rejects_thirty_third_connection_and_releases_slots(
    monkeypatch,
    tmp_path,
):
    """_RotateServer 接入层硬上限 32：第 33 个连接返回 503 且退出后槽位与活跃计数全释放。"""
    socket_path = str(tmp_path / "rotate-test.sock")
    token = "test-token"
    monkeypatch.setattr(daemon, "_API_TOKEN", token)
    monkeypatch.setattr(daemon, "_slot_by_proxy_url", lambda _: None)
    monkeypatch.setattr(daemon, "_rotate_trace_fields", lambda req, res: {})

    entered = 0
    entered_lock = threading.Lock()
    all_entered = threading.Event()
    release = threading.Event()

    def blocking_rotate_once(*args, **kwargs):
        nonlocal entered
        with entered_lock:
            entered += 1
            if entered == 32:
                all_entered.set()
        assert release.wait(timeout=8)
        return {"ok": True, "restart_required": False}

    monkeypatch.setattr(daemon, "_rotate_once", blocking_rotate_once)

    server = daemon._RotateServer(socket_path, daemon._RotateHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    clients = []
    try:
        for _ in range(32):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.settimeout(5)
            client.connect(socket_path)
            _post_request(client, token)
            clients.append(client)

        assert all_entered.wait(timeout=5)
        assert daemon._rotate_active_count() == 32

        # 第 33 个连接应由接入层直接返回 503，不泄漏槽位。
        extra = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        extra.settimeout(5)
        extra.connect(socket_path)
        try:
            _post_request(extra, token)
        except (BrokenPipeError, ConnectionResetError):
            # 服务端在 accept 后立即回写 503 并关闭连接，Unix socket sendall 可能竞态遇 EPIPE，
            # 503 响应体已在内核接收缓冲中，仍须完整校验响应头与 JSON。
            pass

        head, body = _read_http_response(extra)
        assert b"503 Service Unavailable" in head
        overload = json.loads(body.decode("utf-8"))
        assert overload == {
            "ok": False,
            "reason": "overloaded",
            "retry_after_ms": 3000,
        }
        extra.close()

        release.set()
        for client in clients:
            head, body = _read_http_response(client)
            assert b"200" in head
            assert json.loads(body.decode("utf-8"))["ok"] is True
            client.close()

        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (server._request_slots._value == 32
                    and daemon._rotate_active_count() == 0):
                break
            time.sleep(0.01)

        assert server._request_slots._value == 32
        assert daemon._rotate_active_count() == 0
    finally:
        release.set()
        for client in clients:
            try:
                client.close()
            except OSError:
                pass
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)

    assert not server_thread.is_alive()


@pytest.mark.parametrize(
    ("configured", "expected_max"),
    [(64, 32), (32, 32), (2, 2)],
)
def test_warp_probe_loop_respects_hard_concurrency_limit(
    monkeypatch,
    configured,
    expected_max,
):
    old_probing = set(daemon._WARP_PROBING)
    daemon._WARP_PROBING.clear()

    members = [{"tag": f"WARP-{i}"} for i in range(40)]
    submitted_counts = []

    class CapturePool:
        def submit(self, fn, /, *args, **kwargs):
            submitted_counts.append(len(daemon._WARP_PROBING))
            return object()

    monkeypatch.setattr(daemon, "_warp_probe_pool", CapturePool())
    monkeypatch.setattr(daemon, "_warp", lambda: {
        "probe_concurrency": configured,
        "prober_idle_wait_sec": 30,
    })
    monkeypatch.setattr(daemon, "active_warp_tag", lambda: None)
    monkeypatch.setattr(daemon, "_probe_targets", lambda now: members)
    monkeypatch.setattr(daemon, "_line_enabled", lambda member: True)
    monkeypatch.setattr(
        daemon,
        "_warp_member_unit_running",
        lambda member, now: True,
    )
    monkeypatch.setattr(
        daemon,
        "_warp_line_needs_probe",
        lambda tag, now: (True, now),
    )
    monkeypatch.setattr(
        daemon.time,
        "sleep",
        lambda seconds: (_ for _ in ()).throw(_StopLoop()),
    )

    try:
        with pytest.raises(_StopLoop):
            daemon._warp_prober_loop()

        assert submitted_counts
        assert max(submitted_counts) <= expected_max
        assert len(daemon._WARP_PROBING) <= expected_max
        assert len(submitted_counts) == expected_max
    finally:
        daemon._WARP_PROBING.clear()
        daemon._WARP_PROBING.update(old_probing)


def test_warp_probe_exception_and_pool_full_clear_probing_tags(monkeypatch):
    old_probing = set(daemon._WARP_PROBING)
    daemon._WARP_PROBING.clear()

    member = {"tag": "WARP-test"}
    monkeypatch.setattr(
        daemon,
        "_warp",
        lambda: {"probe_concurrency": 4, "prober_idle_wait_sec": 30},
    )
    monkeypatch.setattr(daemon, "active_warp_tag", lambda: None)
    monkeypatch.setattr(daemon, "_probe_targets", lambda now: [member])
    monkeypatch.setattr(daemon, "_line_enabled", lambda item: True)
    monkeypatch.setattr(
        daemon,
        "_warp_member_unit_running",
        lambda item, now: True,
    )
    monkeypatch.setattr(
        daemon,
        "_warp_line_needs_probe",
        lambda tag, now: (True, now),
    )
    monkeypatch.setattr(daemon, "_WARP_LINE_CV", _FakeCondition())
    monkeypatch.setattr(daemon, "_WARP_LINE_STATE", {})

    captured = []

    class CapturePool:
        def submit(self, fn, /, *args, **kwargs):
            captured.append(fn)
            return object()

    monkeypatch.setattr(daemon, "_warp_probe_pool", CapturePool())

    try:
        with pytest.raises(_StopLoop):
            daemon._warp_prober_loop()

        assert "WARP-test" in daemon._WARP_PROBING
        assert len(captured) == 1

        monkeypatch.setattr(
            daemon,
            "_probe_one_line",
            lambda item: (_ for _ in ()).throw(RuntimeError("probe failed")),
        )
        monkeypatch.setattr(daemon, "log", lambda *args, **kwargs: None)

        captured[0]()
        assert "WARP-test" not in daemon._WARP_PROBING

        # 池满时 submit 返回 None，循环必须立即清除 probing 标记。
        daemon._WARP_PROBING.clear()

        class FullPool:
            def submit(self, fn, /, *args, **kwargs):
                return None

        monkeypatch.setattr(daemon, "_warp_probe_pool", FullPool())

        with pytest.raises(_StopLoop):
            daemon._warp_prober_loop()

        assert "WARP-test" not in daemon._WARP_PROBING
    finally:
        daemon._WARP_PROBING.clear()
        daemon._WARP_PROBING.update(old_probing)


def test_health_pool_has_sixteen_workers_and_256_capacity():
    assert daemon._health_pool._executor._max_workers == 16
    assert daemon._health_pool._capacity == 256


def test_memory_observation_logs_at_most_once_per_minute(monkeypatch):
    logs = []
    clock = iter([100.0, 110.0, 159.9, 160.1])

    monkeypatch.setattr(daemon, "_MEMORY_OBS_LAST", 0.0)
    monkeypatch.setattr(daemon.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(daemon, "log", lambda message: logs.append(message))

    daemon._log_memory_observation()
    daemon._log_memory_observation()
    daemon._log_memory_observation()
    daemon._log_memory_observation()

    assert len(logs) == 2
    assert all("memory rss=" in message for message in logs)
    assert all("threads=" in message for message in logs)
    assert all("rotate_inflight=" in message for message in logs)


def test_memory_observation_proc_read_failures_do_not_raise(monkeypatch):
    import builtins

    logs = []

    def failing_open(*args, **kwargs):
        raise OSError("procfs unavailable")

    monkeypatch.setattr(builtins, "open", failing_open)
    monkeypatch.setattr(daemon, "_MEMORY_OBS_LAST", 0.0)
    monkeypatch.setattr(daemon.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(daemon, "log", lambda message: logs.append(message))

    # /proc 和 cgroup 文件均不可读时，观测函数不得使调用循环退出。
    daemon._log_memory_observation()

    assert len(logs) == 1
    assert "memory rss=0kB" in logs[0]
    assert "anon=0kB" in logs[0]
    assert "cgroup=-1kB" in logs[0]
    assert "threads=0" in logs[0]
    assert "rotate_inflight=0" in logs[0]


def test_memory_observation_reports_live_rotate_active_count(monkeypatch):
    logs = []
    monkeypatch.setattr(daemon, "_MEMORY_OBS_LAST", 0.0)
    monkeypatch.setattr(daemon.time, "monotonic", lambda: 2000.0)
    monkeypatch.setattr(daemon, "log", lambda message: logs.append(message))

    with daemon._rotate_active_request():
        daemon._log_memory_observation()

    assert len(logs) == 1
    assert "rotate_inflight=1" in logs[0]
