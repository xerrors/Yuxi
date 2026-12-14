"""验证实时 VM 计数只读取控制面，并在上游失败时明确拒绝。"""

import pytest

from test.unit.sandbox.test_cube_health import http_server
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.modules.sandbox.cube.adapter import CubeAdapter, CubeConfig
from yuxi.shared.errors import UpstreamError

LIST = "/v2/sandboxes?state=running%2Cpaused%2Cpausing%2Cunknown"


def test_cube_follows_cursor_and_filters_failed_creation():
    """第 101 个实例也计入总数，断连后能按操作编号找到异常实例。"""
    last = {"sandboxID": "last", "state": "unknown", "metadata": {"yuxi-operation": "abc"}}
    routes = {
        LIST: (200, [{"state": "running"}] * 100, {"x-next-token": "page2"}),
        LIST + "&nextToken=page2": (200, [last]),
        LIST + "&metadata=yuxi-operation%3Dabc": (200, [last]),
    }
    with http_server(routes) as port:
        adapter = CubeAdapter(CubeConfig(api_url=f"http://127.0.0.1:{port}"))
        assert adapter.vm_stats() == {"active_vms": 100, "total_vms": 101}
        assert adapter.find_created("abc") == ["last"]
        last["metadata"]["yuxi-operation"] = "other"
        with pytest.raises(RuntimeError, match="身份未确认"):
            adapter.find_created("abc")


def test_cube_rejects_repeated_cursor():
    """控制面重复返回上一页时不能重复计数或一直请求。"""
    page = (200, [], {"x-next-token": "same"})
    with http_server({LIST: page, LIST + "&nextToken=same": page}) as port:
        with pytest.raises(ValueError, match="游标重复"):
            CubeAdapter(CubeConfig(api_url=f"http://127.0.0.1:{port}")).vm_stats()


@pytest.mark.parametrize(
    "instances,expected",
    [
        ([], {"active_vms": 0, "total_vms": 0}),
        (
            [{"state": "running"}, {"state": "paused"}, {"state": "running"}, {"state": "creating"}],
            {"active_vms": 2, "total_vms": 4},
        ),
        ([{"state": "paused"}], {"active_vms": 0, "total_vms": 1}),
    ],
)
def test_vm_stats_count_all_instances_without_connect(instances, expected):
    """只提供列表 GET 的服务即可计数，休眠和过渡实例不算运行中。"""
    with http_server({LIST: (200, instances)}) as port:
        adapter = CubeAdapter(CubeConfig(api_url=f"http://127.0.0.1:{port}"))
        assert adapter.vm_stats() == expected


@pytest.mark.parametrize("payload", [{}, [None], [{}], [{"state": None}]])
def test_vm_stats_reject_invalid_control_response(payload):
    """畸形响应不能变成零值或遗漏实例的成功计数。"""
    with http_server({LIST: (200, payload)}) as port:
        adapter = CubeAdapter(CubeConfig(api_url=f"http://127.0.0.1:{port}"))
        with pytest.raises(ValueError, match="实例列表格式异常"):
            adapter.vm_stats()


@pytest.mark.asyncio
async def test_vm_stats_report_unavailable_instead_of_zero(monkeypatch):
    """Runner 不可用时，统计接口保留错误原因。"""
    with http_server({"/v1/stats": (503, {})}) as port:
        monkeypatch.setenv("SANDBOX_RUNNER_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", "fixture-runner-token")
        with pytest.raises(UpstreamError, match="运行环境统计暂不可用") as result:
            await SandboxClient().vm_stats()
        assert isinstance(result.value.__cause__, UpstreamError)
