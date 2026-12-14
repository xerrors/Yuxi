"""独立操作的环境变量与资源边界。"""

import asyncio
import json
import struct
from contextlib import contextmanager, nullcontext
from threading import Event
from types import SimpleNamespace

import httpx
import pytest

from test.support.sandbox import RequestRepository, run_request
from yuxi.modules.sandbox.cube.adapter import CubeAdapter, Environment, connect_events
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.managed_process import CommandIdentity, Operation, ProcessProbeResult
from yuxi.sandbox_runner import operations
from yuxi.shared.errors import StateConflictError


@pytest.fixture
def provider(monkeypatch):
    """用执行协议输出实际收到的环境，其他生命周期保持最小替身。"""

    @contextmanager
    def user_lock(uid):
        """环境领取不连接数据库。"""
        yield None

    def stream(environment, *, arguments, cwd, envs, **kwargs):
        """协议输出可独立比对的配置，而非只记录调用次数。"""
        kwargs["before_start"]()
        assert arguments[4:6] == ["run-session", "10"]
        yield {"data": {"stdout": json.dumps({"argv": arguments[6:], "env": envs}).encode()}}
        yield {"end": {"exitCode": 0}}

    repository = SimpleNamespace(
        user_lock=user_lock,
        connect=nullcontext,
        environment=lambda *args: {"generation": 1, "sandbox_id": "fixture", "traffic_token": "", "envd_token": ""},
    )
    adapter = SimpleNamespace(stream_guest_program=stream, run_guest_program=lambda *args, **kwargs: (0, b'["exited",0]'))
    value = CubeSandboxProvider(adapter=adapter, repository=repository)
    monkeypatch.setattr(value, "_ensure", lambda *args: (1, Environment("fixture", "", "")))
    return value


async def test_standalone_operations_pass_argv_and_choose_environment(provider, monkeypatch):
    """显式验证使用当前环境，隔离操作不加载变量。"""
    current = {"RUN_VALUE": "before"}
    monkeypatch.setattr(operations.AgentEnvRepository, "load_for_sync_runtime", lambda uid: dict(current))
    for value in ("before", "after"):
        current["RUN_VALUE"] = value
        op = operations.verify_env("fixture", {"RUN_VALUE": "0" * 64})
        assert op.envs == current
    direct = ["/usr/bin/python3", "-c", "import sys; print(sys.argv[1])", "path with spaces"]
    result = await run_request(provider, Operation(operations.identity("fixture"), direct, "/", 10, 4096))
    assert json.loads(result["output"]) == {"argv": direct, "env": {}}


@pytest.mark.parametrize(
    ("end", "exit_code"),
    [({"status": "exit status 124"}, 124), ({"exitCode": -1, "status": "signal: terminated"}, 143)],
)
def test_cube_frames_decode_output_and_normalize_exit(end, exit_code):
    """普通退出和 envd 的信号终态都转换为 POSIX 退出码。"""
    data = b'{"event":{"data":{"stdout":"b3V0","stderr":"ZXJy"}}}'
    end_frame = json.dumps({"event": {"end": end}}).encode()
    chunks = iter(struct.pack(">BI", 0, len(body)) + body for body in (data, end_frame))

    assert list(connect_events(chunks)) == [
        {"data": {"stdout": b"out", "stderr": b"err"}},
        {"end": {**end, "exitCode": exit_code}},
    ]


def test_cube_frame_rejects_invalid_native_exit_code():
    """布尔值不能成为退出码，所有调用方共用该校验。"""
    end = b'{"event":{"end":{"exitCode":true}}}'
    frame = struct.pack(">BI", 0, len(end)) + end

    with pytest.raises(RuntimeError, match="退出码无效"):
        list(connect_events(iter([frame])))


def test_stale_managed_command_cannot_reach_a_new_cube_generation():
    """Runner 的旧控制句柄不得触达同用户新一代 Cube。"""
    row = {"generation": 2, "sandbox_id": "replacement", "traffic_token": "", "envd_token": "t"}

    @contextmanager
    def connect():
        """由新代次记录模拟数据库已完成环境重建。"""
        yield None

    def unexpected_probe(*args, **kwargs):
        """原代次失配时，不应向 Cube 送任何进程控制。"""
        pytest.fail("stale command contacted the replacement Cube")

    value = CubeSandboxProvider(
        adapter=SimpleNamespace(run_guest_program=unexpected_probe),
        repository=SimpleNamespace(connect=connect, environment=lambda *_: row),
    )
    identity = CommandIdentity("a" * 32, "one", "thread")
    ref = {"backend": "cube", "generation": 1, "cube_id": "original", "ref": "b" * 32, "pgid": 4242}
    assert value.probe_managed(identity, ref, "cancelled") == ProcessProbeResult("unknown")


@pytest.mark.parametrize("revoke_at", [None, "before_prepare", "after_connect"])
async def test_isolated_cube_command_only_starts_with_current_authorization(provider, monkeypatch, revoke_at):
    """回读 envd 启动参数，环境准备前与建连后均可拒绝命令。"""
    allowed = revoke_at != "before_prepare"
    launches = []
    argv = ["/usr/bin/python3", "-I", "-c", "print('out', end='')", "a 'quoted' $value"]

    def prepare(*args):
        """初始授权无效时不得分配或唤醒 VM。"""
        assert allowed
        return 1, Environment("fixture", "", "")

    def authorize() -> str:
        """模拟业务调用方复核本次命令的执行许可。"""
        if not allowed:
            raise StateConflictError("命令许可已撤销")
        return "fixture"

    def start(request):
        """回放 envd 的真实输出帧和退出协议。"""
        assert request.url.path == "/process.Process/Start"
        launches.append(json.loads(request.content[5:]))
        bodies = (b'{"event":{"data":{"stdout":"b3V0"}}}', b'{"event":{"end":{"exitCode":7}}}')
        frames = b"".join(struct.pack(">BI", 0, len(body)) + body for body in bodies)
        return httpx.Response(200, stream=httpx.ByteStream(frames))

    def state(_environment):
        """控制面完成查询时业务授权可能已经失效。"""
        nonlocal allowed
        allowed = revoke_at != "after_connect"
        return "running"

    adapter = CubeAdapter()
    monkeypatch.setattr(provider, "_ensure", prepare)
    monkeypatch.setattr(adapter, "state", state)
    monkeypatch.setattr(adapter, "_proxy", lambda _: httpx.Client(base_url="http://envd.test", transport=httpx.MockTransport(start)))

    def cleanup(*args, **kwargs):
        assert not revoke_at, "启动被拒绝时不应再执行来宾程序"
        return 0, b'["exited",7]'

    monkeypatch.setattr(adapter, "run_guest_program", cleanup)
    provider.adapter = adapter
    operation = run_request(provider, Operation(operations.identity("fixture"), argv, "/tmp", 10, 2, authorize=authorize))

    if revoke_at:
        with pytest.raises(StateConflictError, match="命令许可已撤销"):
            await operation
        assert not launches
        return

    assert await operation == {"output": "ut", "exit_code": 7, "truncated": True}
    (launch,) = launches
    assert launch["stdin"] is False
    assert launch["process"]["args"][4:] == ["run-session", "10", *argv]
    assert launch["process"]["cwd"] == "/tmp"
    assert launch["process"]["envs"] == {}


async def test_isolated_cube_cancellation_during_authorization_waits_for_cleanup(provider, monkeypatch, tmp_path):
    """取消发生在启动授权查询期间时，阻止迟到的启动并结清持久句柄。"""
    loop = asyncio.get_running_loop()
    authorizing_start = asyncio.Event()
    resume_authorization = Event()
    connected = Event()
    published = tmp_path / "started"
    repository = RequestRepository()
    pending = repository.pending

    def authorize() -> str:
        """只在发送来宾启动之前模拟慢查询。"""
        if connected.is_set():
            loop.call_soon_threadsafe(authorizing_start.set)
            assert resume_authorization.wait(5)
        return "fixture"

    def stream(*args, before_start, **kwargs):
        """来宾启动请求留下可回读的标记。"""
        connected.set()
        if not before_start():
            return
        published.touch()
        yield {"end": {"exitCode": 0}}

    monkeypatch.setattr(provider.adapter, "stream_guest_program", stream)
    operation = asyncio.create_task(
        run_request(provider, Operation(operations.identity("fixture"), ["/bin/true"], "/tmp", 10, 256, authorize=authorize), repository)
    )
    try:
        await asyncio.wait_for(authorizing_start.wait(), 5)
        operation.cancel()
        await asyncio.sleep(0)
        assert pending and not operation.done()
    finally:
        resume_authorization.set()

    with pytest.raises(asyncio.CancelledError):
        await operation
    assert not published.exists() and not pending
