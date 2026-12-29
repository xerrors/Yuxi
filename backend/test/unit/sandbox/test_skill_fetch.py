"""固定 Skill 获取协议、最小挂载和请求回收约束。"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import TypeAdapter, ValidationError

from test.support.sandbox import RequestRepository, run_request
from test.unit.sandbox.test_sandbox_runner_manager import FakeEngine, settings
from yuxi.modules.sandbox.container.provider import ContainerSandboxProvider
from yuxi.modules.sandbox.managed_process import ProcessProbeResult
from yuxi.modules.sandbox.provider import SandboxValidationError
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.sandbox.skills import cleanup_request_workspace
from yuxi.modules.workspace.usage_changes import pending_workspace_changes
from yuxi.sandbox_runner.operations import DownloadSkills, ListSkills, SearchSkills, SkillOperation, fetch_skills
from yuxi.shared.errors import UpstreamError

REQUEST_ID = "remote-skill-" + "a" * 32


class SkillEngine(FakeEngine):
    """记录可信 CLI 的实际 argv 和环境，不执行外部下载。"""

    def __init__(self):
        """保留容器配置与失败注入位置。"""
        super().__init__()
        self.execution = None
        self.fail_at = None

    def create_exec(self, container_id, **kwargs):
        """保留协议参数，模拟获取进程创建失败。"""
        if self.execution is not None:
            return "probe-exec"
        self.execution = kwargs
        if self.fail_at == "create":
            raise RuntimeError("create failed")
        return "fetch-exec"

    def start_exec(self, exec_id, **kwargs):
        """返回固定的 CLI 输出或模拟读取超时。"""
        if exec_id == "probe-exec":
            return b'["exited",0]', False
        if self.fail_at == "read":
            raise TimeoutError("read failed")
        kwargs["observe"](b"Available Skills\n\ndemo\n")
        return b"", False

    def exec_status(self, exec_id):
        """只有可靠的进程终态才能成为获取结果。"""
        if self.fail_at == "inspect":
            raise RuntimeError("inspect failed")
        return {"ContainerID": "cid1", "Running": False, "ExitCode": 0}


@pytest.fixture
def fetch_manager(tmp_path, monkeypatch):
    """请求没有 Run，目录只覆盖本次获取所需的两个子目录。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    request = tmp_path / "shared/one/workspace/.remote-skills" / REQUEST_ID
    (request / "workspace").mkdir(parents=True)
    (tmp_path / "shared/one/workspace/private.txt").write_text("PRIVATE_WORKSPACE_MARKER")
    engine = SkillEngine()
    manager = ContainerSandboxProvider(settings(tmp_path), engine=engine)

    def reject_command_lookup(_repository, container_id, *, thread_id=None):
        """获取流程不查询会话命令活动。"""
        pytest.fail("Skill 获取不属于 Agent Run")

    monkeypatch.setattr(SandboxRepository, "container_activity", reject_command_lookup)
    return manager, engine, request


@pytest.mark.parametrize(
    "operation,arguments",
    [
        (ListSkills(action="list", source="https://github.com/owner/repo"), ["add", "https://github.com/owner/repo", "--list"]),
        (
            DownloadSkills(action="download", source="https://modelscope.cn/skills/demo", names=["demo"]),
            ["add", "https://modelscope.cn/skills/demo", "--skill", "demo", "-g", "-y", "--copy", "-a", "universal"],
        ),
        (SearchSkills(action="search", query="web; touch /tmp/injected"), ["find", "web; touch /tmp/injected"]),
    ],
)
async def test_fetch_uses_one_request_mount_and_fixed_cli_without_run(fetch_manager, operation, arguments):
    """可联网的获取进程看不到工作区、共享 Skill 或应用环境。"""
    manager, engine, request = fetch_manager
    result = await run_request(manager, fetch_skills("one", REQUEST_ID, operation))
    assert result == {"output": "Available Skills\n\ndemo\n", "exit_code": 0, "truncated": False}
    config = engine.configs[0]
    mounts = config["HostConfig"]["Mounts"]
    assert len(mounts) == 1
    assert Path(mounts[0]["Source"]) == request
    assert mounts[0]["Target"] == f"/home/user/workspace/.remote-skills/{REQUEST_ID}"
    assert config["HostConfig"]["NetworkMode"] == "bridge"
    assert config["HostConfig"]["ReadonlyRootfs"] is True
    assert config["HostConfig"]["CapDrop"] == ["ALL"]
    assert "yuxi.run_id" not in config["Labels"]
    assert config["Labels"]["yuxi.purpose"] == "request"
    assert time.time() < float(config["Labels"]["yuxi.expires_at"]) <= time.time() + 360
    assert engine.execution["cmd"][5:] == ["run", "300", "/usr/local/bin/skills", *arguments]
    assert not any(key.startswith(("POSTGRES_", "SANDBOX_RUNNER_TOKEN=", "OPENAI_")) for key in engine.execution["env"])
    assert not (request.parents[1] / "agents").exists()
    assert "TMPDIR=/tmp" in config["Env"]
    assert engine.removed == ["cid1"]
    assert engine.container is None
    assert [change.uid for change in pending_workspace_changes()] == ["one"]


@pytest.mark.parametrize("failure", ["create", "read", "inspect"])
async def test_fetch_failure_removes_container_before_return(fetch_manager, failure):
    """启动、输出读取和终态失败均不能遗留联网容器。"""
    manager, engine, _ = fetch_manager
    engine.fail_at = failure
    with pytest.raises((RuntimeError, TimeoutError, UpstreamError), match="failed|可靠结果"):
        await run_request(
            manager,
            fetch_skills(uid="one", request_id=REQUEST_ID, operation=SearchSkills(action="search", query="demo")),
        )
    assert engine.container is None
    assert engine.removed == ["cid1"]


@pytest.mark.parametrize(
    "payload",
    [
        {"args": ["bash", "-c", "echo arbitrary"]},
        {"action": "remove", "names": ["demo"]},
        {"action": "search", "query": "--help"},
        {"action": "list", "source": "file:///app"},
        {"action": "list", "source": "https://["},
        {"action": "search", "query": "\0"},
        {"action": "search", "query": "x" * 4097},
        {"action": "list", "source": "https://user:pass@example.com/repo"},
        {"action": "list", "source": "https://github.com/owner/repo", "args": ["--all"]},
        {"action": "download", "source": "https://github.com/owner/repo", "names": ["../escape"]},
    ],
)
def test_fetch_rejects_arbitrary_commands_and_options(payload):
    """认证后的替代调用路径也只能使用固定获取协议。"""
    with pytest.raises(ValidationError):
        TypeAdapter(SkillOperation).validate_python(payload)


@pytest.mark.parametrize("expires_at", [pytest.param(str(time.time() - 1), id="expired"), "invalid"])
def test_expired_fetch_is_removed_without_run_lookup(fetch_manager, expires_at):
    """runner 崩溃遗留的请求按自己的期限回收。"""
    manager, engine, _ = fetch_manager
    engine.create_container(
        name="fetch-orphan",
        config={
            "Labels": {"yuxi.managed": "true", "yuxi.scope": manager.scope, "yuxi.purpose": "skill-fetch", "yuxi.expires_at": expires_at}
        },
    )
    assert manager.sweep_containers() == 1
    assert engine.container is None


async def test_fetch_rejects_request_path_traversal_before_creating_container(fetch_manager):
    """请求标识不能选择另一目录或扩展挂载范围。"""
    manager, engine, _ = fetch_manager
    with pytest.raises(SandboxValidationError, match="请求标识非法"):
        await run_request(
            manager,
            fetch_skills(uid="one", request_id="../other-request", operation=SearchSkills(action="search", query="demo")),
        )
    assert engine.configs == []


async def test_cancelled_download_removes_late_writes_only_after_exit(fetch_manager):
    """API 删除临时目录后，模拟仍未停止的 CLI 最后一次写入。"""
    _, _, directory = fetch_manager
    started = threading.Event()
    stopped = threading.Event()
    repository = RequestRepository()
    operation = fetch_skills("one", REQUEST_ID, SearchSkills(action="search", query="example"))

    def execute(request, resource, observe, claim, process_started):
        assert claim()
        started.set()
        assert stopped.wait(5)
        return 0

    def stop(identity, resource, mode):
        assert mode == "cancelled" and repository.pending
        directory.mkdir()
        (directory / "late-write").write_text("late")
        stopped.set()
        return ProcessProbeResult("cancelled")

    provider = SimpleNamespace(prepare_managed=lambda *_: {}, execute_managed=execute, probe_managed=stop, release_managed=lambda *_: None)
    task = asyncio.create_task(run_request(provider, operation, repository))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        (directory / "workspace").rmdir()
        directory.rmdir()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stopped.is_set() and not directory.exists() and not repository.pending
        cleanup_request_workspace("one", REQUEST_ID)
        cleanup_request_workspace("one", "../private.txt")
        assert (directory.parents[1] / "private.txt").read_text() == "PRIVATE_WORKSPACE_MARKER"
    finally:
        stopped.set()
