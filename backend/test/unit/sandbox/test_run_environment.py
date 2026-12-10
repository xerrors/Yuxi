"""独立操作的环境变量与资源边界。"""

import json
import struct
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from yuxi.modules.sandbox.cube.adapter import Environment, connect_events
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.modules.sandbox.managed_process import CommandIdentity, ProcessProbeResult
from yuxi.modules.schedules import script_execution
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


async def test_scheduled_script_rechecks_cube_ownership_after_prepare(provider, monkeypatch, tmp_path):
    """恢复 Cube 的等待期间撤销计划时，执行端不得发送启动请求。"""
    allowed = True
    started = tmp_path / "started"

    def prepare(*args):
        """模拟环境准备期间从另一个请求暂停任务。"""
        nonlocal allowed
        allowed = False
        return Environment("fixture", "", "")

    def stream_internal_command(*args, **kwargs):
        """启动请求的落盘回执用于观察真实传输边界。"""
        started.touch()
        raise AssertionError("暂停后不应发送启动请求")

    monkeypatch.setattr(provider, "_ensure", prepare)
    monkeypatch.setattr(provider.adapter, "stream_internal_command", stream_internal_command)
    monkeypatch.setattr(script_execution, "scheduled_check_owner", lambda *args: "fixture" if allowed else None)
    monkeypatch.setattr(script_execution, "get_sandbox_provider", lambda: provider)
    context = SimpleNamespace(
        job_id="job", worker_id="owner", payload={"uid": "fixture", "cursor": None, "scheduled_for": "2030-01-01T00:00:00Z"}
    )

    with pytest.raises(StateConflictError, match="租约已失效"):
        await script_execution.run_check_script(context, "printf harmless")
    assert not started.exists()
