"""真实 HTTP 响应证明控制面在线不能掩盖代理启动失败。"""

import json
import socket
import struct
import threading
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import httpx
import pytest

from yuxi.modules.sandbox.cube.adapter import CubeAdapter, CubeConfig, Environment
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.managed_process import CommandIdentity, ProcessProbeResult
from yuxi.shared.errors import StateConflictError, UpstreamError


@contextmanager
def http_server(routes, requests=None):
    """运行本机 HTTP 服务，None 响应用于复现代理空断连。"""

    class Handler(BaseHTTPRequestHandler):
        """只处理测试中固定的服务契约。"""

        def do_GET(self):
            """返回 HTTP 结果或主动关闭尚未响应的连接。"""
            if requests is not None:
                requests.append((self.command, self.path, self.headers))
            result = routes.get(self.path, (404, {}))
            if result is None:
                self.connection.shutdown(socket.SHUT_RDWR)
                self.close_connection = True
                return
            status, payload, *headers = result
            body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
            self.send_response(status)
            for key, value in (headers[0] if headers else {}).items():
                self.send_header(key, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET

        def log_message(self, format, *args):
            """测试不写 HTTP 访问日志。"""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def adapter(api_port, proxy_port):
    """把适配器连接到本机独立的控制面和代理。"""
    return CubeAdapter(
        CubeConfig(
            api_url=f"http://127.0.0.1:{api_port}",
            proxy_node_ip="127.0.0.1",
            proxy_port=proxy_port,
            template_id="fixture-template",
        )
    )


CONTROL_ROUTES = {
    "/health": (200, {"status": "ok", "sandboxes": 0}),
    "/templates/aliases/fixture-template": (200, {"templateID": "fixture-template"}),
}


def test_readiness_accepts_live_control_plane_and_proxy(tmp_path):
    """API、模板与代理都能响应时页面允许创建环境。"""
    with http_server(CONTROL_ROUTES) as api_port, http_server({"/": (400, {"error": "bad request"})}) as proxy_port:
        assert adapter(api_port, proxy_port).health()["status"] == "ok"


def test_readiness_rejects_proxy_empty_disconnect_even_with_healthy_api(tmp_path):
    """代理复现空断连时不能继续向用户宣称 Cube 已就绪。"""
    with http_server(CONTROL_ROUTES) as api_port, http_server({"/": None}) as proxy_port:
        with pytest.raises(RuntimeError, match="CubeProxy"):
            adapter(api_port, proxy_port).health()


def test_cube_command_isolation_requires_control_plane_confirmation_of_deletion():
    """原 VM 接口断连要保留清理，明确 404 才证明原 VM 已隔离。"""
    row = {"generation": 1, "sandbox_id": "original", "traffic_token": "", "envd_token": "t"}

    @contextmanager
    def connect():
        """保留原 VM 的数据库引用以触发实际控制面查询。"""
        yield None

    instance = "/sandboxes/original"
    routes = {instance: None}
    repository = SimpleNamespace(connect=connect, environment=lambda *_: row)
    identity = CommandIdentity("a" * 32, "one", "thread")
    resource = {"backend": "cube", "generation": 1, "cube_id": "original", "ref": "b" * 32, "pgid": 4242}

    with http_server(routes) as port:
        provider = CubeSandboxProvider(adapter=adapter(port, port), repository=repository)
        with pytest.raises(httpx.TransportError):
            provider.isolate_managed(identity, resource)
        routes[instance] = (404, {"message": "sandbox not found"})
        assert provider.isolate_managed(identity, resource) == ProcessProbeResult("unknown")


def test_cube_routes_to_original_vm_and_separates_credentials():
    """固定地址按实例路由，管理密钥不进入代理，休眠实例不发 Start。"""
    control, proxy = [], []
    vm = Environment("original", "traffic", "envd")
    state = {"sandboxID": vm.sandbox_id, "state": "running"}
    body = b'{"event":{"end":{"exitCode":0}}}'
    start = "/process.Process/Start"
    routes = {start: (200, struct.pack(">BI", 0, len(body)) + body)}
    with http_server({"/sandboxes/original": (200, state)}, control) as api_port, http_server(routes, proxy) as proxy_port:
        client = adapter(api_port, proxy_port)
        client.config.api_key = "control"
        assert client.run_user_probe(vm, "true", timeout=10) == (0, b"")
        state["state"] = "paused"
        with pytest.raises(StateConflictError):
            client.run_user_probe(vm, "true", timeout=10)
    assert [(method, path) for method, path, _ in control] == [("GET", "/sandboxes/original")] * 2
    assert all(headers["X-API-Key"] == "control" and "X-Access-Token" not in headers for _, _, headers in control)
    (request,) = proxy
    assert request[:2] == ("POST", start)
    headers = request[2]
    assert "X-API-Key" not in headers
    assert headers["E2b-Sandbox-Id"] == "original"
    assert headers["E2b-Sandbox-Port"] == "49983"
    assert headers["E2b-Traffic-Access-Token"] == "traffic"
    assert headers["X-Access-Token"] == "envd"


def test_retry_after_only_retries_reads_and_explicit_resume():
    """控制面短暂繁忙时限制重试次数，不能重放创建。"""
    requests = []
    routes = {path: (503, {}, {"Retry-After": "0"}) for path in ("/sandboxes/original", "/sandboxes/original/connect", "/sandboxes")}
    with http_server(routes, requests) as port:
        client = adapter(port, port)
        vm = Environment("original", "", "")
        with pytest.raises(httpx.HTTPStatusError):
            client.state(vm)
        with pytest.raises(httpx.HTTPStatusError):
            client.resume(vm)
        with pytest.raises(httpx.HTTPStatusError):
            client.create(mounts=[], metadata={}, envd_token="", on_created=lambda _: None)
    assert [path for _, path, _ in requests] == ["/sandboxes/original"] * 2 + ["/sandboxes/original/connect"] * 2 + ["/sandboxes"]


def test_interrupted_resume_reconnects_only_on_explicit_prepare(monkeypatch):
    """恢复中断后详情可能持续 503，用户显式准备时才由 connect 修复。"""

    row = {"generation": 2, "state": "paused", "sandbox_id": "original", "traffic_token": "", "envd_token": "t"}
    instance = "/sandboxes/original"
    calls = []
    routes = {instance: (503, {"message": "resume has not been confirmed"}), instance + "/connect": (200, {"sandboxID": "original"})}
    protected = []
    repo = SimpleNamespace(
        user_lock=lambda uid, wait: nullcontext(object()),
        environment=lambda *_: row,
        save_environment=lambda *_: None,
        require_pause_check=lambda _, uid: protected.append(uid),
    )
    monkeypatch.setattr("yuxi.modules.sandbox.cube.provider.workspace_mutation", lambda _: nullcontext())
    with http_server(routes, calls) as port:
        provider = CubeSandboxProvider(adapter=adapter(port, port), repository=repo)
        with pytest.raises(httpx.HTTPStatusError):
            provider.adapter.state(provider._reference(row))
        assert [method for method, *_ in calls] == ["GET"]
        routes[instance] = (200, {"sandboxID": "original", "state": "running"})
        with pytest.raises(StateConflictError) as disabled:
            provider.restore_external_session("owner", expected=(2, "original"), owner=None, online=True)
        assert disabled.value.code == "sandbox_service_unsupported"
        provider.pause_checks = (lambda _: True,)
        with pytest.raises(StateConflictError, match="环境状态已改变"):
            provider.restore_external_session("owner", expected=(1, "original"), owner=None, online=True)
        assert not protected
        assert provider.restore_external_session("owner", expected=(2, "original"), owner=None, online=True)
        assert not provider.restore_external_session("owner", expected=(2, "original"), owner=None, online=True)
        assert protected == ["owner", "owner"]
    assert row["state"] == "running"
    assert [(method, path) for method, path, _ in calls[1:]] == [("POST", instance + "/connect"), ("GET", instance)]


def test_internal_cleanup_requires_control_plane_proof_of_missing_vm():
    """代理的 404 不能解除清理责任，原实例明确已删除时允许结清。"""
    vm = Environment("original", "", "")
    routes = {"/sandboxes/original": (200, {"state": "running", "sandboxID": "original"})}
    with http_server(routes) as port:
        provider = CubeSandboxProvider(adapter=adapter(port, port))
        with pytest.raises(httpx.HTTPStatusError):
            provider._probe(vm, "a" * 32, "force", 42)
        routes["/sandboxes/original"] = (404, {})
        assert provider._probe(vm, "a" * 32, "force", 42) == ProcessProbeResult("unknown")


def test_create_rejects_malformed_id_before_persisting_reference():
    """创建结果不能把路径注入后续实例操作。"""
    created = []
    with http_server({"/sandboxes": (201, {"sandboxID": "../other"})}) as port:
        with pytest.raises(RuntimeError, match="身份未确认"):
            adapter(port, port).create(mounts=[], metadata={}, envd_token="", on_created=created.append)
    assert not created


def test_single_endpoint_derives_proxy_and_supports_split_nodes(monkeypatch):
    """常规部署只需要控制面地址，分离部署允许单独覆盖数据代理。"""
    for key in ("CUBE_PROXY_PORT_HTTP", "CUBE_PROXY_NODE_IP"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CUBE_ENDPOINT", "http://cube.test:3000/")
    assert CubeConfig().api_url == "http://cube.test:3000"
    assert CubeConfig().proxy_url == "http://cube.test:80"
    monkeypatch.setenv("CUBE_PROXY_NODE_IP", "proxy.test")
    monkeypatch.setenv("CUBE_PROXY_PORT_HTTP", "18080")
    assert CubeConfig().proxy_url == "http://proxy.test:18080"


def test_missing_vm_requires_confirmation_and_recheck_before_rebuild(monkeypatch, tmp_path):
    """临时故障无重建许可，原实例重新出现或代次改变后旧确认也不能删除它。"""
    from yuxi.shared.datetime import utc_now

    monkeypatch.setenv("YUXI_SKILL_PROJECTION_DIR", str(tmp_path))
    (tmp_path / "one").mkdir()
    path = "/sandboxes/original"
    routes = {path: (503, {})}
    row = dict(generation=2, state="running", sandbox_id="original", traffic_token="", envd_token="", error=None, last_active_at=utc_now())
    repo = SimpleNamespace(
        connect=nullcontext,
        user_lock=lambda uid: nullcontext(),
        environment=lambda *_: row,
        active_operation_count=lambda *_: 0,
    )
    created = []
    with http_server(routes) as port:
        provider = CubeSandboxProvider(adapter=adapter(port, port), repository=repo)
        with pytest.raises(UpstreamError):
            provider.status("one")
        routes[path] = (404, {})
        failed = provider.status("one")
        assert failed["state"] == "failed" and failed["actions"]["rebuild"]["enabled"] and failed["generation"] == 2
        assert row["state"] == "running"
        with pytest.raises(StateConflictError):
            provider.rebuild("one", rebuild_token="0" * 64)
        routes[path] = (200, {"sandboxID": "original", "state": "running"})
        with pytest.raises(StateConflictError):
            provider.rebuild("one", rebuild_token=failed["actions"]["rebuild"]["token"])
        routes[path] = (404, {})
        monkeypatch.setattr(provider, "_create", lambda conn, uid, generation: created.append(generation))
        provider.rebuild("one", rebuild_token=failed["actions"]["rebuild"]["token"])
        assert created == [3]


def test_start_reconciles_lost_resume_receipt_before_browser_authorization(monkeypatch):
    """远端已运行但恢复回执丢失，查询不能放行登记或自行写入运行状态。"""
    row = dict(generation=1, state="paused", sandbox_id="original", traffic_token="", envd_token="", error="timeout", last_active_at=None)
    repo = SimpleNamespace(
        connect=nullcontext,
        user_lock=lambda uid, wait: nullcontext(object()),
        environment=lambda *_: row,
        active_operation_count=lambda *_: 0,
        save_environment=lambda *_: None,
    )
    monkeypatch.setattr("yuxi.modules.sandbox.cube.provider.workspace_mutation", lambda _: nullcontext())
    node = SimpleNamespace(state=lambda env: "running", resume=lambda env: None)
    provider = CubeSandboxProvider(adapter=node, repository=repo)
    status = provider.status("owner")
    assert status["state"] == "running" and row["state"] == "paused"
    assert status["actions"]["start"]["enabled"] and "token" not in status["actions"]["browser"]
    assert provider.start_environment("owner") == (1, "original")
    actions = provider.status("owner")["actions"]
    assert "start" not in actions and actions["browser"]["token"] and row["error"] is None


def test_rebuild_confirmation_tracks_instance_not_sleep_or_activity():
    """另一标签页已重建时，旧的正常环境确认同样不能删除新环境。"""
    from yuxi.shared.datetime import utc_now

    row = dict(generation=1, state="running", sandbox_id="first", traffic_token="", envd_token="", error=None, last_active_at=utc_now())
    repo = SimpleNamespace(
        connect=nullcontext,
        user_lock=lambda uid: nullcontext(),
        environment=lambda *_: row,
        active_operation_count=lambda *_: 0,
    )
    node = SimpleNamespace(state=lambda env: row["state"])
    provider = CubeSandboxProvider(adapter=node, repository=repo)
    initial = provider.status("one")
    assert initial["scope"] == "user" and initial["actions"]["rebuild"]["enabled"]
    token = initial["actions"]["rebuild"]["token"]
    row.update(state="paused", paused_at=utc_now(), last_active_at=utc_now())
    assert provider.status("one")["actions"]["rebuild"]["token"] == token
    for changed_state in ("pausing", "unknown"):
        node.state = lambda env: changed_state
        action = provider.status("one")["actions"]["rebuild"]
        assert not action["enabled"] and action["reason"] and "token" not in action
        with pytest.raises(StateConflictError):
            provider.rebuild("one", rebuild_token=token)
    node.state = lambda env: "running"
    row.update(generation=2, sandbox_id="second", state="running")
    with pytest.raises(StateConflictError) as rejected:
        provider.rebuild("one", rebuild_token=token)
    assert rejected.value.code == "sandbox_changed"
