"""独立操作的环境变量与资源边界。"""

import asyncio
import json
import struct
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import httpx
import pytest
from cubesandbox import Config

from yuxi.modules.sandbox.cube.adapter import CubeAdapter, Environment, connect_events
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.managed_process import CommandIdentity, ProcessProbeResult
from yuxi.shared.errors import StateConflictError


@pytest.fixture
def provider(monkeypatch):
    """用执行协议输出实际收到的环境，其他生命周期保持最小替身。"""

    @contextmanager
    def user_lock(uid):
        """环境领取不连接数据库。"""
        yield None

    def stream(environment, child, cwd, command_id, envs, **kwargs):
        """协议输出可独立比对的配置，而非只记录调用次数。"""
        yield {"data": {"stdout": json.dumps({"argv": child, "env": envs}).encode()}}
        yield {"end": {"exitCode": 0}}

    repository = SimpleNamespace(
        user_lock=user_lock,
        connect=lambda: None,
        environment=lambda *args: {"generation": 1},
        add_command=lambda *args: None,
        finish_command=lambda *args: None,
    )
    adapter = SimpleNamespace(stream_internal_command=stream, cancel_internal_command=lambda *args, **kwargs: None)
    value = CubeSandboxProvider(adapter=adapter, repository=repository)
    monkeypatch.setattr(value, "_ensure", lambda *args: Environment("fixture", "", ""))
    return value


def test_standalone_operations_pass_argv_and_choose_environment(provider, monkeypatch):
    """内部入口保留参数边界，并按调用点显式选择环境。"""
    current = {"RUN_VALUE": "before"}
    monkeypatch.setattr("yuxi.modules.sandbox.cube.provider.AgentEnvRepository.load_for_sync_runtime", lambda uid: dict(current))
    shell = ["/bin/bash", "-lc", "printf '%s' \"$RUN_VALUE\""]
    output, _, _ = provider._run_internal_operation("fixture", shell, "/", 10, kind="process", load_user_env=True)
    assert json.loads(output) == {"argv": shell, "env": current}
    current["RUN_VALUE"] = "after"
    output, _, _ = provider._run_internal_operation("fixture", shell, "/", 10, kind="process", load_user_env=True)
    assert json.loads(output) == {"argv": shell, "env": current}

    direct = ["/usr/bin/python3", "-c", "import sys; print(sys.argv[1])", "path with spaces"]
    output, _, _ = provider._run_internal_operation("fixture", direct, "/", 10, kind="file", load_user_env=False)
    assert json.loads(output) == {"argv": direct, "env": {}}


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


def test_stale_generation_command_handle_is_removed_without_touching_new_environment():
    """旧代次句柄的目标环境已随重建销毁，清理必须收敛移除而不是永久失败。"""
    cancel_calls = []
    removed = []

    @contextmanager
    def user_lock(uid):
        yield None

    commands = {
        "stale": {"generation": 1, "pgid": 4242},
        "fresh": {"generation": 2, "pgid": 777},
    }
    repository = SimpleNamespace(
        user_lock=user_lock,
        environment=lambda *args: {"generation": 2, "sandbox_id": "new", "traffic_token": "", "envd_token": "t"},
        command=lambda connection, uid, command_id: commands.get(command_id),
        remove_command=lambda connection, uid, command_id: removed.append(command_id),
    )
    adapter = SimpleNamespace(cancel_internal_command=lambda *args, **kwargs: cancel_calls.append(args))
    value = CubeSandboxProvider(adapter=adapter, repository=repository)

    value._cleanup_command("one", "stale")
    assert removed == ["stale"] and cancel_calls == []

    value._cleanup_command("one", "fresh")
    assert removed == ["stale", "fresh"]
    assert cancel_calls == [(Environment("new", "", "t"), 777, "fresh")]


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
        return Environment("fixture", "", "")

    def authorize() -> None:
        """模拟业务调用方复核本次命令的执行许可。"""
        if not allowed:
            raise StateConflictError("命令许可已撤销")

    def start(request):
        """回放 envd 的真实输出帧和退出协议。"""
        assert request.url.path == "/process.Process/Start"
        launches.append(json.loads(request.content[5:]))
        bodies = (b'{"event":{"data":{"stdout":"b3V0"}}}', b'{"event":{"end":{"exitCode":7}}}')
        frames = b"".join(struct.pack(">BI", 0, len(body)) + body for body in bodies)
        return httpx.Response(200, stream=httpx.ByteStream(frames))

    def connect(_environment):
        """模拟连接完成时的租约状态，并使用真实适配器拼装启动请求。"""
        nonlocal allowed
        allowed = revoke_at != "after_connect"
        return SimpleNamespace(
            close=lambda: None,
            get_host=lambda _port: "envd.test",
        )

    adapter = CubeAdapter(Config(api_key=None, proxy_node_ip=None))
    monkeypatch.setattr(provider, "_ensure", prepare)
    monkeypatch.setattr(adapter, "connect", connect)
    monkeypatch.setattr(adapter, "_process_client", lambda _environment: httpx.Client(transport=httpx.MockTransport(start)))
    monkeypatch.setattr(adapter, "cancel_internal_command", provider.adapter.cancel_internal_command)
    provider.adapter = adapter
    operation = provider.run_isolated_command(uid="fixture", argv=argv, timeout=10, output_budget=2, before_start=authorize)

    if revoke_at:
        with pytest.raises(StateConflictError, match="命令许可已撤销"):
            await operation
        assert not launches
        return

    assert await operation == ("ou", 7, True)
    (launch,) = launches
    assert launch["stdin"] is False
    assert launch["process"]["args"][2:] == ["wrap", *argv]
    assert launch["process"]["cwd"] == "/tmp"
    assert set(launch["process"]["envs"]) == {"YUXI_EXECUTION_ID"}


async def test_isolated_cube_cancellation_during_authorization_waits_for_cleanup(provider, monkeypatch, tmp_path):
    """取消发生在启动授权查询期间时，阻止迟到的启动并结清持久句柄。"""
    loop = asyncio.get_running_loop()
    authorizing_start = asyncio.Event()
    resume_authorization = Event()
    connected = Event()
    published = tmp_path / "started"
    pending = set()

    def authorize() -> None:
        """只在发送来宾启动之前模拟慢查询。"""
        if connected.is_set():
            loop.call_soon_threadsafe(authorizing_start.set)
            assert resume_authorization.wait(5)

    def stream(*args, before_start, **kwargs):
        """来宾启动请求留下可回读的标记。"""
        connected.set()
        before_start()
        published.touch()
        yield {"end": {"exitCode": 0}}

    monkeypatch.setattr(provider.adapter, "stream_internal_command", stream)
    monkeypatch.setattr(provider.repository, "add_command", lambda conn, row: pending.add(row["id"]))
    monkeypatch.setattr(provider.repository, "finish_command", lambda uid, command_id: pending.remove(command_id))
    operation = asyncio.create_task(
        provider.run_isolated_command(uid="fixture", argv=["/bin/true"], timeout=10, output_budget=256, before_start=authorize)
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
