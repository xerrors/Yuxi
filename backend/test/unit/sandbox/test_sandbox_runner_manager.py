"""Sandbox runner 的挂载、资源限制与幂等生命周期。"""

from __future__ import annotations

import os
import time
from dataclasses import replace
from pathlib import Path

import pytest

from yuxi.modules.agents.repositories.session_commands import RunnerCommandRepository
from yuxi.modules.agents.runtime.sandbox.managed_process import CommandIdentity, CommandRequest
from yuxi.sandbox_runner.manager import (
    ContainerManager,
    SandboxCapacityError,
    SandboxConflictError,
    SandboxError,
    SandboxValidationError,
)
from yuxi.sandbox_runner.settings import RunnerSettings
from yuxi.shared.datetime import utc_now


class FakeEngine:
    """记录容器配置，不访问真实 Docker。"""

    def __init__(self, container: dict | None = None):
        self.container = container
        self.configs: list[dict] = []
        self.removed: list[str] = []
        self.created = 0
        self.probe_result = (0, "")
        self.probes: list[list[str]] = []

    def image_identity(self, image):
        return {"id": "sha256:" + "a" * 64, "repo_digests": []}

    def version(self):
        return {"Version": "test"}

    def ping(self):
        return "OK"

    def inspect_container(self, reference):
        if self.container and reference in {self.container["Id"], self.container["Name"].lstrip("/")}:
            return self.container
        return None

    def list_containers(self, *, scope):
        if not self.container:
            return []
        if self.container["Config"]["Labels"].get("yuxi.scope") != scope:
            return []
        return [
            {
                "Id": self.container["Id"],
                "State": "running" if self.container["State"].get("Running") else "exited",
                "Labels": self.container["Config"]["Labels"],
            }
        ]

    def create_container(self, *, name, config):
        self.created += 1
        self.configs.append(config)
        self.container = {
            "Id": f"cid{self.created}",
            "Config": {"Labels": config["Labels"]},
            "State": {"Running": True, "Status": "running"},
            "Name": f"/{name}",
        }
        return {"Id": self.container["Id"]}

    def create_exec(self, container_id, **kwargs):
        return f"{container_id}-exec"

    def start_container(self, container_id):
        self.container["State"] = {"Running": True, "Status": "running"}

    def remove_container(self, container_id):
        self.removed.append(container_id)
        self.container = None

    def run_probe(self, container_id, *, cmd, env, workdir, user, timeout=15, output_budget=65536):
        self.probes.append(cmd)
        return self.probe_result


def settings(tmp_path: Path, *, uid: int | None = None, max_containers: int = 2) -> RunnerSettings:
    """构造与宿主机当前用户一致的测试配置。"""
    skills = tmp_path / "skills"
    skills.mkdir(exist_ok=True)
    return RunnerSettings(
        token="t" * 32,
        socket_path="/nonexistent",
        image="yuxi-sandbox:test",
        image_digest="",
        network="none",
        memory_bytes=256 * 1024 * 1024,
        cpus=0.5,
        pids_limit=64,
        home_bytes=16 * 1024 * 1024,
        tmp_bytes=16 * 1024 * 1024,
        max_containers=max_containers,
        max_execs=2,
        idle_seconds=300,
        host_data_dir=str(tmp_path),
        host_skill_dir=str(skills),
        data_mount=str(tmp_path),
        skill_mount=str(skills),
        run_uid=uid if uid is not None else os.getuid(),
        run_gid=os.getgid(),
    )


@pytest.fixture(autouse=True)
def activity(monkeypatch):
    """固定持久活动事实，测试只替换 PostgreSQL 边界。"""
    states = {}
    monkeypatch.setattr(RunnerCommandRepository, "health", lambda _self: None)
    monkeypatch.setattr(
        RunnerCommandRepository,
        "container_activity",
        lambda _self, container_id, *, thread_id=None: states.get(container_id, (False, None)),
    )
    return states


def prepare(manager, *, uid="one", key="session-1", workdir="projects/demo"):
    """通过 Manager 命令入口准备容器和实际句柄。"""
    request = CommandRequest(CommandIdentity("c" * 32, uid, key), workdir, 10, "true", {})
    return manager.prepare_managed(request, "f" * 32)


@pytest.fixture
def manager(tmp_path):
    """建立真实 Workdir 与授权 Skill 投影。"""
    workdir = tmp_path / "shared" / "one" / "workspace" / "projects" / "demo"
    workdir.mkdir(parents=True)
    (workdir / "a.txt").write_text("bytes")
    (tmp_path / "skills" / "one" / "demo").mkdir(parents=True)
    engine = FakeEngine()
    value = ContainerManager(settings(tmp_path), engine=engine)
    return value, engine, workdir


@pytest.mark.parametrize("environment", ["development", "production"])
def test_unpinned_or_mismatched_image_fails_startup(tmp_path, environment):
    """生产未固定 digest 或显式 digest 不匹配时 runner 不提供执行能力。"""
    (tmp_path / "shared" / "one" / "workspace" / "projects" / "demo").mkdir(parents=True)
    config = replace(settings(tmp_path), environment=environment)
    if environment == "production":
        with pytest.raises(SandboxError, match="digest"):
            ContainerManager(config, engine=FakeEngine())
    else:
        ContainerManager(config, engine=FakeEngine())
    config = replace(config, image_digest="sha256:" + "b" * 64)
    with pytest.raises(SandboxError, match="digest"):
        ContainerManager(config, engine=FakeEngine())


def test_create_mounts_workdir_personal_skills_and_readonly_shared_skills(manager):
    """容器挂载当前 Workdir、个人技能与只读共享投影。"""
    value, engine, workdir = manager
    result = prepare(value, uid="one", key="run-1", workdir="projects/demo")
    assert result["container_id"] == "cid1"
    config = engine.configs[0]
    mounts = {(item["Target"], item["ReadOnly"]) for item in config["HostConfig"]["Mounts"]}
    assert mounts == {
        ("/home/user/workspace/projects/demo", False),
        ("/home/user/skills", True),
        ("/home/user/workspace/agents/skills", False),
    }
    assert config["Image"] == "sha256:" + "a" * 64
    assert config["User"] == f"{os.getuid()}:{os.getgid()}"
    assert config["HostConfig"]["ReadonlyRootfs"] is True
    assert config["HostConfig"]["CapDrop"] == ["ALL"]
    assert config["HostConfig"]["SecurityOpt"] == ["no-new-privileges"]
    assert config["HostConfig"]["NetworkMode"] == "none"
    assert config["HostConfig"]["PidsLimit"] == 64
    assert config["HostConfig"]["Memory"] == 256 * 1024 * 1024
    assert config["HostConfig"]["NanoCpus"] == 500_000_000
    workdir_mount = next(item for item in config["HostConfig"]["Mounts"] if item["Target"].endswith("/demo"))
    assert Path(workdir_mount["Source"]) == workdir


def test_local_workdir_is_separate_from_docker_host_source(tmp_path):
    """Runner 通过本地挂载核对边界，Docker 通过宿主 Source 挂载。"""
    local_root = tmp_path / "local-data"
    local_skills = tmp_path / "local-skills"
    workdir = local_root / "shared" / "one" / "workspace" / "projects" / "demo"
    workdir.mkdir(parents=True)
    (local_skills / "one").mkdir(parents=True)
    config = replace(
        settings(tmp_path),
        data_mount=str(local_root),
        host_data_dir=str(tmp_path / "host-only-not-mounted"),
        skill_mount=str(local_skills),
        host_skill_dir=str(tmp_path / "host-skills"),
    )
    engine = FakeEngine()
    value = ContainerManager(config, engine=engine)
    local, host, _ = value._validated_workdir("one", "projects/demo")
    assert local == workdir
    assert host == tmp_path / "host-only-not-mounted" / "shared" / "one" / "workspace" / "projects" / "demo"
    prepare(value, uid="one", key="run-1", workdir="projects/demo")
    mount = next(item for item in engine.configs[0]["HostConfig"]["Mounts"] if item["Target"].endswith("/demo"))
    assert Path(mount["Source"]) == host


def test_same_environment_reuses_container_with_same_mounts(manager):
    """同一会话按固定挂载复用，当前 Workdir 不匹配则拒绝。"""
    value, engine, workdir = manager
    first = prepare(value)
    second = prepare(value)
    assert first["container_id"] == second["container_id"]
    assert engine.created == 1
    (workdir.parent / "other").mkdir()
    with pytest.raises(SandboxConflictError, match="workdir"):
        prepare(value, workdir="projects/other")
    assert engine.removed == []


def test_changed_skill_projection_cannot_replace_busy_container(manager, activity):
    """共享目录变化时，原容器尚有清理责任则保留原物理实例。"""
    value, engine, workdir = manager
    first = prepare(value)
    (value.local_skill_root / "one").rename(value.local_skill_root / "old")
    (value.local_skill_root / "one").mkdir()
    activity[first["container_id"]] = (True, utc_now())

    with pytest.raises(SandboxConflictError, match="仍有待结清"):
        prepare(value)
    assert engine.removed == []

    activity[first["container_id"]] = (False, utc_now())
    second = prepare(value)
    assert second["container_id"] != first["container_id"]
    assert engine.removed == [first["container_id"]]


def test_create_rejects_symlink_workdir(manager, tmp_path):
    """Workdir 解析遇到符号链接必须拒绝。"""
    value, _, _ = manager
    target = tmp_path / "outside"
    target.mkdir()
    (tmp_path / "shared" / "one" / "workspace" / "link").symlink_to(target, target_is_directory=True)
    with pytest.raises(SandboxValidationError, match="符号链接"):
        prepare(value, uid="one", key="run-1", workdir="link")


def test_create_rejects_traversal_and_unknown_uid(manager):
    """Workdir 词法越界与空 uid 不进入 Docker。"""
    value, _, _ = manager
    with pytest.raises(SandboxValidationError, match="workdir"):
        prepare(value, uid="one", key="run-1", workdir="../two")
    with pytest.raises(SandboxValidationError, match="uid"):
        prepare(value, uid="", key="run-1", workdir="projects/demo")


def test_capacity_limit_rejects_new_container(tmp_path):
    """达到全局容器上限时显式拒绝，不排队创建。"""
    (tmp_path / "shared" / "one" / "workspace" / "projects" / "demo").mkdir(parents=True)

    class Full(FakeEngine):
        def inspect_container(self, reference):
            return None

        def list_containers(self, *, scope):
            return [{"Id": f"cid{index}", "State": "running", "Labels": {"yuxi.managed": "true"}} for index in range(2)]

    value = ContainerManager(settings(tmp_path, max_containers=2), engine=Full())
    with pytest.raises(SandboxCapacityError):
        prepare(value, uid="one", key="run-2", workdir="projects/demo")


def test_sweep_uses_last_completed_operation_across_runner_restart(manager, activity, monkeypatch):
    """重启后从最后一次持久活动开始计时，容器创建时间不提前触发回收。"""
    value, engine, _ = manager
    container_id = prepare(value)["container_id"]
    engine.container["Config"]["Labels"]["yuxi.created_at"] = str(time.time() - 1000)
    activity[container_id] = (False, utc_now())
    restarted = ContainerManager(value.settings, engine=engine)

    assert restarted.sweep_containers() == 0
    assert restarted.list_containers()["containers"][0]["active"] is False
    monkeypatch.setattr("yuxi.sandbox_runner.manager.time.time", lambda: activity[container_id][1].timestamp() + 301)
    assert restarted.sweep_containers() == 1
    assert engine.removed == [container_id]


def test_sweep_drains_legacy_container_without_reusing_it(manager, activity):
    """升级遗留的 Run 容器等原命令清理完就回收，且新命令不复用它。"""
    value, engine, _ = manager
    legacy = engine.create_container(
        name=value._container_name("run-1"),
        config={
            "Labels": {
                "yuxi.managed": "true",
                "yuxi.scope": value.scope,
                "yuxi.uid": "one",
                "yuxi.run_id": "run-1",
                "yuxi.owner": "legacy-runner",
            },
        },
    )["Id"]
    activity[legacy] = (True, utc_now())
    assert value.sweep_containers() == 0
    assert engine.inspect_container(legacy) is not None
    assert value._environment_name("one", "run-1") != engine.container["Name"].lstrip("/")

    activity[legacy] = (False, utc_now())
    assert value.sweep_containers() == 1
    assert engine.inspect_container(legacy) is None


def test_sweep_continues_after_invalid_snapshot_entry(manager, monkeypatch):
    """单条异常对外可见，后续已终结 Run 的容器仍被回收。"""
    value, engine, _ = manager
    created = prepare(value, uid="one", key="run-1", workdir="projects/demo")
    snapshot = engine.list_containers(scope=value.scope)
    monkeypatch.setattr(engine, "list_containers", lambda *, scope: [{}, *snapshot])
    engine.container["Config"]["Labels"]["yuxi.created_at"] = str(time.time() - 301)

    with pytest.raises(ExceptionGroup, match="清扫未完成") as raised:
        value.sweep_containers()
    assert len(raised.value.exceptions) == 1
    assert isinstance(raised.value.exceptions[0], KeyError)
    assert engine.inspect_container(created["container_id"]) is None


def test_independent_data_roots_cannot_manage_each_others_containers(manager, tmp_path):
    """共享 daemon 时，独立数据槽位不能枚举、复用或删除另一槽位的容器。"""
    value, engine, _ = manager
    created = prepare(value, uid="one", key="run-1", workdir="projects/demo")
    other_root = tmp_path / "other-deployment"
    other_root.mkdir()
    other = ContainerManager(settings(other_root), engine=engine)

    assert other.list_containers() == {"containers": []}
    assert other.stats() == {"active_containers": 0, "total_containers": 0}
    engine.container["Config"]["Labels"]["yuxi.created_at"] = str(int(time.time()) - 601)
    assert other.sweep_containers() == 0
    assert engine.inspect_container(created["container_id"]) is not None
    assert engine.removed == []


def test_container_without_deployment_scope_cannot_be_removed_or_reused(manager):
    """直接删除入口不能接管未标注部署身份的历史容器。"""
    value, engine, _ = manager
    prepare(value, uid="one", key="run-1", workdir="projects/demo")
    engine.container["Config"]["Labels"].pop("yuxi.scope", None)
    assert value.sweep_containers() == 0
    with pytest.raises(SandboxConflictError, match="scope"):
        prepare(value, uid="one", key="run-1", workdir="projects/demo")
    assert engine.removed == []


def test_trusted_env_rejects_reserved_override_and_keeps_markers_last(tmp_path):
    """用户环境不能覆盖 runner 的执行标识。"""
    value = ContainerManager.__new__(ContainerManager)
    value.settings = settings(tmp_path)
    env = value._trusted_env(
        {"A": "B", "YUXI_EXECUTION_ID": "forged"},
        command_id="c" * 32,
        uid="one",
    )
    assert env.count(f"YUXI_EXECUTION_ID={'c' * 32}") == 1
    assert "YUXI_EXECUTION_ID=forged" not in env
    with pytest.raises(SandboxValidationError):
        value._trusted_env({"BAD-KEY": "x"}, command_id="c" * 32, uid="one")


@pytest.mark.parametrize("label_kind", ["slash", "dotdot", "dot", "backslash", "nul", "overlong"])
def test_invalid_uid_cannot_open_workdir_outside_data_root(manager, label_kind):
    """带斜杠或 .. 的 uid 标签不能打开数据根之外的路径。"""
    value, _, _ = manager
    label_uid = {
        "slash": "../../outside",
        "dotdot": "..",
        "dot": ".",
        "backslash": "one\\two",
        "nul": "bad\0uid",
        "overlong": "a" * 129,
    }[label_kind]
    with pytest.raises(SandboxValidationError, match="uid 非法"):
        value._validated_workdir(label_uid, "projects/demo")


def test_container_cwd_rejects_traversal(manager):
    """容器 cwd 不接受词法越界或对象 URL。"""
    value, _, _ = manager
    for cwd in ("", "   ", "relative", "/home/user/../etc", "https://host/a", "/home/user/a\\b", "/home/user/\0"):
        with pytest.raises(SandboxValidationError, match="^cwd 非法$") as error:
            value._container_cwd(cwd)
        assert error.value.__cause__ is None
        assert error.value.__context__ is None
    assert value._container_cwd(" /home//user/./workspace/ ") == "/home/user/workspace"
    assert value._container_cwd("/") == "/"


@pytest.mark.parametrize("component", ["agents", "skills"])
def test_personal_skill_mount_rejects_symlinked_components(manager, tmp_path, component):
    """用户可写目录不能通过链接将别的目录挂进容器。"""
    value, engine, workdir = manager
    workspace = workdir.parents[1]
    target = tmp_path / "outside"
    target.mkdir()
    (target / "sentinel").write_text("keep")
    link = workspace / "agents" if component == "agents" else workspace / "agents" / "skills"
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(SandboxValidationError, match="个人 Skill"):
        prepare(value, uid="one", key="run-1", workdir="projects/demo")
    assert not engine.configs
    assert (target / "sentinel").read_text() == "keep"


def test_skill_link_initialization_failure_removes_container(manager):
    """映射建立失败不能返回可用环境，已创建的容器必须回收。"""
    value, engine, _ = manager
    engine.probe_result = (1, "failed")
    with pytest.raises(SandboxError, match="个人 Skill"):
        prepare(value, uid="one", key="run-1", workdir="projects/demo")
    assert engine.container is None
    assert engine.removed == ["cid1"]
