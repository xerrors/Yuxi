"""验证 Cube 来宾程序通过数据代理执行时保留超时和凭据。"""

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
    monkeypatch.setattr(adapter, "_control", lambda *args, **kwargs: {"sandboxID": "vm", "domain": "cube.example", "state": "running"})

    def send(transport, request):
        """无需真实连接即可回读传输收到的请求，而非发送前的参数。"""
        assert request.url.host == "127.0.0.1" and request.url.port == 18081
        assert request.headers["Host"] == "49983-vm.cube.example"
        assert request.headers["X-API-Key"] == "control-test"
        assert request.headers["e2b-traffic-access-token"] == "traffic-test"
        assert request.extensions["timeout"]["read"] == 15
        raise httpx.ReadTimeout("fixture waits for response headers")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
    with pytest.raises(httpx.ReadTimeout):
        adapter.run_guest_program(Environment("vm", "traffic-test", "envd-test"), **GUEST_PROGRAM)
