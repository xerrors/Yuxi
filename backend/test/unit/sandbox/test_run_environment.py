"""独立操作的环境变量与资源边界。"""

import json
import struct
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from yuxi.modules.agents.runtime.sandbox.cube import Environment, connect_events
from yuxi.modules.agents.runtime.sandbox.cube_provider import CubeSandboxProvider
from yuxi.modules.agents.runtime.sandbox.managed_process import CommandExecution, CommandIdentity


@pytest.fixture
def provider(monkeypatch):
    """用执行协议输出实际收到的环境，其他生命周期保持最小替身。"""

    @contextmanager
    def user_lock(uid):
        """环境领取不连接数据库。"""
        yield None

    def stream(environment, command, cwd, command_id, envs, **kwargs):
        """协议输出可独立比对的配置，而非只记录调用次数。"""
        yield {"data": {"stdout": json.dumps(envs).encode()}}
        yield {"end": {"exitCode": 0}}

    repository = SimpleNamespace(
        user_lock=user_lock,
        environment=lambda *args: {"generation": 1},
        add_command=lambda *args: None,
        finish_command=lambda *args: None,
    )
    adapter = SimpleNamespace(stream=stream, cancel=lambda *args, **kwargs: None)
    value = CubeSandboxProvider(adapter=adapter, repository=repository)
    monkeypatch.setattr(value, "_ensure", lambda *args: Environment("fixture", "", ""))
    return value


def test_standalone_operations_read_latest_while_file_processes_have_clean_environment(provider, monkeypatch):
    """独立验证读取新值，文件进程不继承用户配置。"""
    current = {"RUN_VALUE": "before"}
    monkeypatch.setattr(
        "yuxi.modules.agents.runtime.sandbox.cube_provider.AgentEnvRepository.load_for_sync_runtime", lambda uid: dict(current)
    )
    assert json.loads(provider.execute("fixture", "print-env", "/", 10)[0]) == current
    current["RUN_VALUE"] = "after"
    assert json.loads(provider.execute("fixture", "print-env", "/", 10)[0]) == current
    assert json.loads(provider.execute("fixture", "print-env", "/", 10, python=True)[0]) == {}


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

    commands = [
        {"id": "stale", "uid": "one", "generation": 1, "pgid": 4242},
        {"id": "fresh", "uid": "one", "generation": 2, "pgid": 777},
    ]
    repository = SimpleNamespace(
        user_lock=user_lock,
        environment=lambda *args: {"generation": 2, "sandbox_id": "new", "traffic_token": "", "envd_token": "t"},
        commands=lambda *args, **kwargs: commands,
        remove_command=lambda connection, uid, command_id: removed.append(command_id),
    )
    adapter = SimpleNamespace(cancel=lambda *args, **kwargs: cancel_calls.append(args))
    value = CubeSandboxProvider(adapter=adapter, repository=repository)

    value._cleanup_command({"id": "stale", "uid": "one", "generation": 1, "pgid": 4242})
    assert removed == ["stale"] and cancel_calls == []

    value._cleanup_command({"id": "fresh", "uid": "one", "generation": 2, "pgid": 777})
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
    assert value.probe_managed(identity, ref, "cancelled") == CommandExecution("unknown")
