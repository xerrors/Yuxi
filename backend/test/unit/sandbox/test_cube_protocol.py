"""固定协议验证：来宾程序经 CubeProxy 路由且保留 HTTP 超时。"""

import httpx
import pytest

from yuxi.modules.sandbox.cube.adapter import CubeAdapter, Environment

GUEST_PROGRAM = {
    "user": "service-account",
    "command": "/opt/service/check",
    "arguments": ["check", "an argument; $HOME"],
    "timeout": 5,
}


def test_guest_program_through_cube_proxy_preserves_http_timeout(monkeypatch):
    """检查实际进入 HTTP 传输的地址、路由头、凭据和超时。"""
    adapter = CubeAdapter()
    adapter.config.proxy_node_ip = "127.0.0.1"
    adapter.config.proxy_port = 18081
    adapter.config.api_key = "control-test"
    monkeypatch.setattr(adapter, "state", lambda _environment: "running")

    def send(transport, request):
        """无需真实连接即可回读传输收到的请求，而非发送前的参数。"""
        assert request.url.host == "127.0.0.1" and request.url.port == 18081
        assert request.url.path == "/process.Process/Start"
        assert request.headers["E2b-Sandbox-Id"] == "vm"
        assert request.headers["E2b-Sandbox-Port"] == "49983"
        assert request.headers["E2b-Traffic-Access-Token"] == "traffic-test"
        assert "X-API-Key" not in request.headers
        assert request.extensions["timeout"]["read"] == 15
        raise httpx.ReadTimeout("fixture waits for response headers")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    with pytest.raises(httpx.ReadTimeout):
        adapter.run_guest_program(Environment("vm", "traffic-test", "envd-test"), **GUEST_PROGRAM)
