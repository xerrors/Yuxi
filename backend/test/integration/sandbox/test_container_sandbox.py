"""用真实 Docker 证明 container 后端的隔离、结果与清理契约。"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from unittest.mock import patch

import httpx
import pytest

from yuxi.modules.agents.repositories.session_commands import RunnerCommandRepository
from yuxi.modules.sandbox.command_result import CommandOutput
from yuxi.modules.sandbox.container.client import ContainerSandboxClient, SandboxRunnerClient
from yuxi.modules.sandbox.container.provider import ContainerSandboxProvider, SandboxConflictError
from yuxi.modules.sandbox.container.settings import ContainerSettings
from yuxi.modules.sandbox.managed_process import CommandIdentity, CommandRequest, ProcessProbeResult
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.schedules import repository as schedule_repository
from yuxi.sandbox_runner.commands import SandboxCommandRunner
from yuxi.shared.datetime import utc_now

pytestmark = [
    pytest.mark.integration,
    pytest.mark.self_managed_resources,
    pytest.mark.skipif(
        os.environ.get("SANDBOX_CONTAINER_TEST") != "1",
        reason="需要 Docker 与预构建 sandbox 镜像；设置 SANDBOX_CONTAINER_TEST=1 后运行",
    ),
]


@pytest.fixture(autouse=True)
def activity(monkeypatch):
    """Docker 专项固定持久活动，真实 PostgreSQL 接线另行验证。"""
    states = {}
    monkeypatch.setattr(
        SandboxRepository,
        "container_activity",
        lambda _self, container_id, *, thread_id=None: states.get(container_id, states.get(thread_id, (False, None))),
    )
    return states


@pytest.fixture(scope="module")
def manager(tmp_path_factory):
    """建立隔离的宿主数据根、镜像配置与清理责任。"""
    root = tmp_path_factory.mktemp("container-sandbox")
    workdir = root / "shared" / "one" / "workspace" / "projects" / "demo"
    workdir.mkdir(parents=True)
    (workdir / "a.txt").write_text("workspace-a\n", encoding="utf-8")
    other = root / "shared" / "two" / "workspace" / "secret.txt"
    other.parent.mkdir(parents=True)
    other.write_text("other-user-secret\n", encoding="utf-8")
    (root / "skills" / "one" / "demo").mkdir(parents=True)
    (root / "skills" / "one" / "demo" / "SKILL.md").write_text("shared-skill\n", encoding="utf-8")
    image = os.environ.get("SANDBOX_CONTAINER_IMAGE", "yuxi-sandbox:0.8.1.beta2")
    digest = os.environ.get("SANDBOX_CONTAINER_IMAGE_DIGEST", "")
    run_uid = os.getuid() or 65534
    run_gid = os.getgid() or 65534
    if os.getuid() == 0:
        for path in (root, *root.rglob("*")):
            os.chown(path, run_uid, run_gid)
    value = ContainerSandboxProvider(
        ContainerSettings(
            token="integration-token-1234567890",
            socket_path=os.environ.get("SANDBOX_CONTAINER_SOCKET", "/var/run/docker.sock"),
            image=image,
            image_digest=digest,
            network="none",
            memory_bytes=256 * 1024 * 1024,
            cpus=0.5,
            pids_limit=64,
            home_bytes=16 * 1024 * 1024,
            tmp_bytes=16 * 1024 * 1024,
            max_containers=8,
            max_execs=4,
            idle_seconds=300,
            host_data_dir=str(root),
            host_skill_dir=str(root / "skills"),
            data_mount=str(root),
            skill_mount=str(root / "skills"),
            run_uid=run_uid,
            run_gid=run_gid,
        ),
    )
    try:
        yield value, root, workdir
    finally:
        for container in value.engine.list_containers(scope=value.scope):
            value.engine.remove_container(container["Id"])


def run(manager, run_id, command, *, timeout=30, budget=65536, workdir="projects/demo"):
    """经过 managed 入口执行真实命令并核对退出证据。"""
    request, resource, output = managed(manager, run_id, command, timeout=timeout, budget=budget, workdir=workdir)
    manager.execute_managed(request, resource, output.append, lambda: True)
    output.append(b"", final=True)
    result = manager.probe_managed(request.identity, resource, "inspect")
    return {"output": output.snapshot.tail, "exit_code": result.exit_code, "truncated": output.snapshot.truncated}


def managed(manager, run_id, command, *, timeout=30, budget=65536, workdir="projects/demo"):
    """准备真实 Docker exec，使用 Runner 约定的输出与资源句柄。"""
    identity = CommandIdentity(uuid.uuid4().hex, "one", run_id)
    request = CommandRequest(identity, workdir, timeout, command, {"TEST_ENV": "value"})
    resource = manager.prepare_managed(request, uuid.uuid4().hex)
    return request, resource, CommandOutput(budget)


def remove_environment(manager, environment_key):
    """拆除测试拥有的容器，生产由空闲巡检负责。"""
    for info in manager.engine.list_containers(scope=manager.scope):
        if info["Labels"].get("yuxi.environment_key") == environment_key:
            manager.engine.remove_container(info["Id"])


async def test_failed_exit_code_read_keeps_sibling_command(manager, monkeypatch):
    """停止时持续读取不到 Docker 退出码，同容器的命令仍能写完文件。"""
    value, _, directory = manager
    run_id = uuid.uuid4().hex
    started = directory / f"{run_id}-started"
    done = directory / f"{run_id}-finished"
    release = directory / f"{run_id}-release"
    runner = SandboxCommandRunner(value, RunnerCommandRepository(), max_jobs=1)
    try:
        sibling, sibling_resource, sibling_output = managed(
            value, run_id, f"touch {started.name}; while [ ! -f {release.name} ]; do sleep .1; done; printf done > {done.name}"
        )
        request, resource, output = managed(value, run_id, "printf ended")
        assert sibling_resource["container_id"] == resource["container_id"]
        with ThreadPoolExecutor(1) as pool:
            running = pool.submit(value.execute_managed, sibling, sibling_resource, sibling_output.append, lambda: True)
            try:
                deadline = time.monotonic() + 15
                while not started.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                assert started.exists()

                def unavailable(_exec_id):
                    """Docker inspect 故障，无法确认命令的退出码。"""
                    raise httpx.ReadTimeout("injected Docker exec inspect timeout")

                value.execute_managed(request, resource, output.append, lambda: True)
                assert (output.snapshot.tail, output.snapshot.position) == ("ended", 5)
                with monkeypatch.context() as patcher:
                    patcher.setattr(value.engine, "exec_status", unavailable)
                    result = await runner._settle(request.identity, resource, "cancelled")
            finally:
                release.touch()
            running.result(timeout=10)
            assert done.read_text() == "done"
            assert value.probe_managed(sibling.identity, sibling_resource, "inspect") == ProcessProbeResult("exited", 0)
            assert result == ProcessProbeResult("unknown", cleanup_pending=True)
            assert await runner._settle(request.identity, resource, "cancelled") == ProcessProbeResult("exited", 0)
    finally:
        await runner.close()
        remove_environment(value, run_id)
        for path in (started, done, release):
            path.unlink(missing_ok=True)


def test_workspace_roundtrip_isolation_and_fail_closed_canaries(manager):
    """双向字节一致，工作区外与其他用户、socket、元数据均不可达。"""
    value, _, workdir = manager
    run_id = str(uuid.uuid4())

    command = r"""
set +e
cat a.txt
printf 'container-bytes' > b.txt
printf 'container-c\n' > c.txt
echo "--- canaries ---"
cat /home/user/shared/two/workspace/secret.txt 2>&1
cat /home/user/workspace/../../shared/two/workspace/secret.txt 2>&1
cat /var/run/docker.sock 2>&1
cat /.env 2>&1
ls /sandbox-data 2>&1
timeout 2 bash -c 'exec 3<>/dev/tcp/169.254.169.254/80' 2>&1
ps -eo pid,user,args
"""
    result = run(value, run_id, command)
    assert result["exit_code"] == 0
    assert "workspace-a" in result["output"]
    assert "other-user-secret" not in result["output"]
    assert "No such file or directory" in result["output"]
    assert "Network is unreachable" in result["output"] or "Connection refused" in result["output"]
    assert "docker-init" in result["output"]
    assert (workdir / "b.txt").read_bytes() == b"container-bytes"
    assert hashlib.sha256((workdir / "b.txt").read_bytes()).hexdigest() == hashlib.sha256(b"container-bytes").hexdigest()

    (workdir / "host.txt").write_text("host-bytes\n", encoding="utf-8")
    echoed = run(value, run_id, "cat host.txt")
    assert echoed["output"] == "host-bytes\n"
    assert hashlib.sha256(echoed["output"].encode()).hexdigest() == hashlib.sha256(b"host-bytes\n").hexdigest()

    skills = run(value, run_id, "cat /home/user/skills/demo/SKILL.md")
    assert skills["output"] == "shared-skill\n"
    remove_environment(value, run_id)


def test_workspace_usage_marker_follows_real_container_lifecycle(manager, monkeypatch):
    """保温容器仍持有工作区挂载，删除容器后再确认用量标记。"""
    from types import SimpleNamespace

    from yuxi.modules.workspace.usage_changes import acknowledge_workspace_change, pending_workspace_changes

    value, root, workdir = manager
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(root))
    for previous in pending_workspace_changes():
        acknowledge_workspace_change(previous)
    assert pending_workspace_changes() == []

    provider = ContainerSandboxClient(client=SimpleNamespace(workspace_mount_owners=value.workspace_mount_owners))
    run_id = str(uuid.uuid4())
    try:
        container = managed(value, run_id, "true")[1]
        (change,) = pending_workspace_changes()
        assert change.uid == "one" and change.generation
        assert provider.active_workspace_uids(["one", "two"]) == {"one"}
        assert run(value, run_id, "printf sandbox > usage-proof.txt")["exit_code"] == 0
        assert (workdir / "usage-proof.txt").read_bytes() == b"sandbox"
        docker = ["docker", "--host", f"unix://{value.settings.socket_path}"]
        subprocess.run([*docker, "stop", "--time", "1", container["container_id"]], check=True, capture_output=True, timeout=10)
        # 旧版 Docker 的 stop 可能先于列表状态更新返回。
        subprocess.run([*docker, "wait", container["container_id"]], check=True, capture_output=True, timeout=10)
        stopped = value.engine.inspect_container(container["container_id"])
        assert stopped["State"]["Status"] == "exited"
        assert provider.active_workspace_uids(["one", "two"]) == {"one"}
    finally:
        remove_environment(value, run_id)

    assert provider.active_workspace_uids(["one", "two"]) == set()
    (latest,) = pending_workspace_changes()
    assert latest.uid == "one" and latest.generation != change.generation
    acknowledge_workspace_change(latest)
    assert pending_workspace_changes() == []


def test_inspect_proves_user_network_caps_and_resource_limits(manager):
    """Docker inspect 与容器内 cgroup 共同证明隔离配置。"""
    value, _, _ = manager
    run_id = str(uuid.uuid4())
    created = managed(value, run_id, "true")[1]
    inspected = json.loads(subprocess.check_output(["docker", "inspect", created["container_id"]], text=True))[0]
    host = inspected["HostConfig"]
    assert inspected["Config"]["User"] == f"{value.settings.run_uid}:{value.settings.run_gid}"
    assert host["ReadonlyRootfs"] is True
    assert host["CapDrop"] == ["ALL"]
    assert "no-new-privileges" in host["SecurityOpt"]
    assert host["NetworkMode"] == "none"
    assert host["PidsLimit"] == 64
    assert host["Memory"] == 256 * 1024 * 1024
    assert host["NanoCpus"] == 500_000_000
    assert host["Init"] is True
    assert set(host["Tmpfs"]) == {"/home/user", "/tmp"}
    mounts = {item["Destination"]: item for item in inspected["Mounts"]}
    assert set(mounts) == {"/home/user/workspace/projects/demo", "/home/user/skills", "/home/user/workspace/agents/skills"}
    assert mounts["/home/user/workspace/agents/skills"]["RW"] is True
    assert mounts["/home/user/workspace/projects/demo"]["RW"] is True
    assert mounts["/home/user/skills"]["RW"] is False

    result = run(
        value,
        run_id,
        "id; cat /sys/fs/cgroup/memory.max; cat /sys/fs/cgroup/pids.max; cat /sys/fs/cgroup/cpu.max; "
        "touch /etc/should-fail 2>&1; echo rootfs=$?",
        budget=65536,
    )
    assert f"uid={value.settings.run_uid} gid={value.settings.run_gid}" in result["output"]
    assert str(256 * 1024 * 1024) in result["output"]
    assert "64" in result["output"]
    assert "50000 100000" in result["output"]
    assert "Read-only file system" in result["output"]
    remove_environment(value, run_id)


def test_timeout_output_budget_and_cleanup(manager):
    """超时杀掉命令组，输出截断显式可见，删除后无容器残留。"""
    value, _, _ = manager
    run_id = str(uuid.uuid4())
    natural, resource, output = managed(value, run_id, "printf prefix-middle-tail; exit 124", budget=6)
    value.execute_managed(natural, resource, output.append, lambda: True)
    assert value.probe_managed(natural.identity, resource, "inspect") == ProcessProbeResult("exited", 124)
    assert output.snapshot.tail == "e-tail"
    assert output.snapshot.position == len("prefix-middle-tail")
    assert output.snapshot.truncated

    timed, resource, output = managed(value, run_id, "printf ready; sleep 30", timeout=1)
    value.execute_managed(timed, resource, output.append, lambda: True)
    assert value.probe_managed(timed.identity, resource, "inspect") == ProcessProbeResult("timed_out")
    assert output.snapshot.tail == "ready"

    # 来宾写出超时回执后，Docker 报告主管进程被杀，两份证据冲突。
    original = value.engine.exec_status(resource["exec_id"])
    with patch.object(value.engine, "exec_status", return_value={**original, "ExitCode": 137}):
        assert value.probe_managed(timed.identity, resource, "inspect") == ProcessProbeResult("unknown")

    assert "sleep 30" not in run(value, run_id, "ps -eo args || true")["output"]
    value.release_managed(timed.identity, resource)
    assert value.engine.inspect_container(resource["container_id"]) is not None
    with patch("yuxi.modules.sandbox.container.provider.time.time", return_value=time.time() + value.settings.idle_seconds + 1):
        assert value.sweep_containers() == 1
    assert value.engine.inspect_container(resource["container_id"]) is None


@pytest.mark.parametrize("grant_permit", [False, True], ids=["revoked", "cancelled_during_launch"])
def test_stop_before_container_exec_launch_has_no_side_effect(manager, grant_permit):
    """撤销许可和进程启动竞态都禁止真实文件副作用。"""
    value, _, workdir = manager
    run_id = uuid.uuid4().hex
    target = workdir / f"should-not-exist-{run_id}"
    request, resource, output = managed(value, run_id, f"echo side-effect > {target.name}")

    def before_start():
        """模拟 Runner 在 Docker exec 发送前收到已提交的停止。"""
        if grant_permit:
            assert value.probe_managed(request.identity, resource, "cancelled") == ProcessProbeResult("cancelled")
        return grant_permit

    try:
        value.execute_managed(request, resource, output.append, before_start)
        if grant_permit:
            assert value.probe_managed(request.identity, resource, "inspect") == ProcessProbeResult("cancelled")
        assert not target.exists()
    finally:
        remove_environment(value, run_id)
        target.unlink(missing_ok=True)


def test_managed_stop_keeps_parallel_command_and_protects_container(manager, activity):
    """停止只影响指定命令组，同一环境继续为兄弟进程保留。"""
    value, _, directory = manager
    run_id = uuid.uuid4().hex
    stopped_ready = directory / f"{run_id}-stopped-ready"
    sibling_ready = directory / f"{run_id}-sibling-ready"
    release = directory / f"{run_id}-release"
    result = directory / f"{run_id}-result"
    unwanted = directory / f"{run_id}-unwanted"
    script = f"trap '' TERM; touch {stopped_ready.name}; sleep 30; printf stray > {unwanted.name}"
    target, resource, target_output = managed(value, run_id, "exec env -i /bin/sh -c " + shlex.quote(script))
    sibling, other_resource, sibling_output = managed(
        value,
        run_id,
        f"touch {sibling_ready.name}; while [ ! -f {release.name} ]; do sleep .05; done; printf survived > {result.name}",
    )
    try:
        with ThreadPoolExecutor(2) as pool:
            first = pool.submit(value.execute_managed, target, resource, target_output.append, lambda: True)
            second = pool.submit(value.execute_managed, sibling, other_resource, sibling_output.append, lambda: True)
            deadline = time.monotonic() + 10
            while not (stopped_ready.exists() and sibling_ready.exists()) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert stopped_ready.exists() and sibling_ready.exists()
            value.probe_managed(target.identity, resource, "cancelled")
            first.result(timeout=10)
            assert value.probe_managed(target.identity, resource, "inspect") == ProcessProbeResult("cancelled")
            assert not second.done() and not unwanted.exists()
            activity[resource["container_id"]] = (True, utc_now())
            with patch(
                "yuxi.modules.sandbox.container.provider.time.time",
                return_value=time.time() + value.settings.idle_seconds + 1,
            ):
                assert value.sweep_containers() == 0
            assert value.engine.inspect_container(resource["container_id"])["State"]["Running"]
            release.touch()
            second.result(timeout=10)
            assert result.read_text() == "survived"
            activity[resource["container_id"]] = (False, utc_now())
            value.release_managed(sibling.identity, other_resource)
            assert value.engine.inspect_container(other_resource["container_id"]) is not None
    finally:
        release.touch()
        activity.pop(resource["container_id"], None)
        remove_environment(value, run_id)
        for path in (stopped_ready, sibling_ready, release, result, unwanted):
            path.unlink(missing_ok=True)


def test_managed_isolation_stops_frozen_supervisor_and_keeps_parallel_command(manager):
    """常规停止卡住时，强制收尾只清理原进程组。"""
    value, _, directory = manager
    run_id = uuid.uuid4().hex
    release = directory / f"{run_id}-release"
    target, resource, target_output = managed(value, run_id, 'kill -STOP "$PPID" && printf "%s\\n" "$PPID"; exec sleep 30')
    sibling, sibling_resource, sibling_output = managed(
        value, run_id, f"echo ready; while [ ! -f {release.name} ]; do sleep .05; done; echo survived"
    )
    assert resource["container_id"] == sibling_resource["container_id"]
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(value.execute_managed, target, resource, target_output.append, lambda: True)
        second = pool.submit(value.execute_managed, sibling, sibling_resource, sibling_output.append, lambda: True)
        try:
            deadline = time.monotonic() + 10
            while not (target_output.snapshot.tail.endswith("\n") and sibling_output.snapshot.tail == "ready\n"):
                assert time.monotonic() < deadline, "两个 Docker exec 未就绪"
                time.sleep(0.05)
            group = int(target_output.snapshot.tail)
            assert run(value, run_id, f"ps -o stat= -p {group}")["output"].startswith("T")
            # 软停止请求在送达来宾前超时，强制收尾仍须只停止原组。
            assert value.isolate_managed(target.identity, resource) == ProcessProbeResult("unknown")
            info = value.engine.inspect_container(resource["container_id"])
            assert info is not None and info["State"]["Running"], "隔离终止了同 Run 的容器"
            first.result(timeout=10)
            assert run(value, run_id, f"ps -eo pgid=,stat= | awk '$1 == {group} && $2 !~ /^[ZX]/'")["output"] == ""
            release.touch()
            second.result(timeout=10)
            assert value.probe_managed(sibling.identity, sibling_resource, "inspect") == ProcessProbeResult("exited", 0)
            assert sibling_output.snapshot.tail == "ready\nsurvived\n"
        finally:
            remove_environment(value, run_id)
            release.unlink(missing_ok=True)


def test_timeout_stops_continuous_output(manager):
    """持续输出不会无限延长执行，超时保留已截断输出。"""
    value, _, _ = manager
    run_id = str(uuid.uuid4())
    started = time.monotonic()
    request, resource, output = managed(value, run_id, "while true; do echo flood; done", timeout=2, budget=1024)
    value.execute_managed(request, resource, output.append, lambda: True)
    assert time.monotonic() - started < 15
    assert value.probe_managed(request.identity, resource, "inspect") == ProcessProbeResult("timed_out")
    assert output.snapshot.truncated
    remove_environment(value, run_id)


def test_environment_reuse_and_expiry_preserve_only_workspace(manager, activity):
    """同会话共享临时空间，另一个会话只共享 Workdir，过期重建也保留 Workdir。"""
    value, _, workdir = manager
    first, second = uuid.uuid4().hex, uuid.uuid4().hex
    try:
        assert run(value, first, "printf tmp > /tmp/session-proof; printf durable > workspace-proof")["exit_code"] == 0
        original = managed(value, first, "true")[1]
        other = managed(value, second, "true")[1]
        assert original["container_id"] != other["container_id"]
        assert run(value, first, "cat /tmp/session-proof")["output"] == "tmp"
        assert run(value, second, "test ! -e /tmp/session-proof && cat workspace-proof")["output"] == "durable"

        activity[original["container_id"]] = (False, utc_now())
        with patch("yuxi.modules.sandbox.container.provider.time.time", return_value=time.time() + value.settings.idle_seconds + 1):
            assert value.sweep_containers() == 2
        replacement = managed(value, first, "true")[1]
        assert replacement["container_id"] != original["container_id"]
        assert run(value, first, "test ! -e /tmp/session-proof && cat workspace-proof")["output"] == "durable"
    finally:
        (workdir / "workspace-proof").unlink(missing_ok=True)
        remove_environment(value, first)
        remove_environment(value, second)


def test_deployments_with_same_run_id_are_isolated(manager, tmp_path):
    """真实 daemon 上相同 Run ID 的两个部署互不枚举、限流或清理。"""
    value, _, _ = manager
    (tmp_path / "shared/one/workspace/projects/demo").mkdir(parents=True)
    (tmp_path / "skills").mkdir()
    other = ContainerSandboxProvider(
        replace(
            value.settings,
            host_data_dir=str(tmp_path),
            data_mount=str(tmp_path),
            host_skill_dir=str(tmp_path / "skills"),
            skill_mount=str(tmp_path / "skills"),
            max_containers=1,
        ),
    )
    run_id = str(uuid.uuid4())
    try:
        first = managed(value, run_id, "true")[1]
        second = managed(other, run_id, "true")[1]
        assert first["container_id"] != second["container_id"]
        assert {item["id"] for item in other.list_containers()["containers"]} == {second["container_id"]}
        assert first["container_id"] in {item["id"] for item in value.list_containers()["containers"]}
        assert second["container_id"] not in {item["id"] for item in value.list_containers()["containers"]}
        # 让两个容器都到期，验证批量回收仍只触达自己的部署范围。
        with patch("yuxi.modules.sandbox.container.provider.time.time", return_value=time.time() + other.settings.idle_seconds + 1):
            assert other.sweep_containers() == 1
        assert other.engine.inspect_container(second["container_id"]) is None
        assert value.engine.inspect_container(first["container_id"])["State"]["Running"] is True
        # 同一宿主数据根的 runner 重启继续识别自己的容器。
        restarted = ContainerSandboxProvider(value.settings)
        assert managed(restarted, run_id, "true")[1]["container_id"] == first["container_id"]
    finally:
        remove_environment(value, run_id)
        remove_environment(other, run_id)


@pytest.mark.parametrize("ignore_term", [False, True])
def test_completed_command_stops_background_group_without_touching_parallel_command(manager, ignore_term):
    """正常结束停止清空环境的后台命令组，同 Run 并发命令可以继续。"""
    from concurrent.futures import ThreadPoolExecutor

    value, _, workdir = manager
    run_id = str(uuid.uuid4())
    prefix = uuid.uuid4().hex
    ready = workdir / f"ready-{prefix}"
    late = workdir / f"late-{prefix}"
    trigger = workdir / f"trigger-{prefix}"
    parallel_ready = workdir / f"parallel-ready-{prefix}"
    release = workdir / f"release-{prefix}"
    parallel_result = workdir / f"parallel-result-{prefix}"
    script = ("trap '' TERM; " if ignore_term else "") + (
        f"touch {ready.name}; while [ ! -f {trigger.name} ]; do sleep .02; done; printf late > {late.name}"
    )
    command = (
        "env -i /bin/sh -c " + shlex.quote(script) + " >/dev/null 2>&1 </dev/null & "
        f"while [ ! -f {ready.name} ]; do sleep .02; done; printf done; exit 7"
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        parallel = executor.submit(
            run,
            value,
            run_id,
            f"touch {parallel_ready.name}; while [ ! -f {release.name} ]; do sleep .02; done; "
            f"printf survivor > {parallel_result.name}; printf other",
        )
        try:
            deadline = time.monotonic() + 5
            while not parallel_ready.exists() and not parallel.done() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert parallel_ready.exists()
            assert run(value, run_id, command) == {"output": "done", "exit_code": 7, "truncated": False}
            assert not parallel.done(), "本次命令的清理不能终止同 Run 的另一命令"
            # 返回后才允许副作用，区分取消处理期间的写入与虚假收尾。
            trigger.touch()
            time.sleep(0.5)
            assert not late.exists(), "命令返回后后台进程仍在写 Workdir"
            release.touch()
            assert parallel.result(timeout=10) == {"output": "other", "exit_code": 0, "truncated": False}
            assert parallel_result.read_text() == "survivor"
        finally:
            release.touch()
            remove_environment(value, run_id)
            for path in (ready, late, trigger, parallel_ready, release, parallel_result):
                path.unlink(missing_ok=True)


def test_reconciliation_snapshot_cannot_remove_replacement_container(manager, monkeypatch):
    """真实旧容器快照被替换后，回收和迟到的控制请求都只能作用于原 ID。"""
    value, _, _ = manager
    run_id = str(uuid.uuid4())
    replacement = {}
    list_containers = value.engine.list_containers

    def replace_after_listing(*, scope):
        """枚举后删除旧容器并用同名容器替换。"""
        snapshot = list_containers(scope=scope)
        monkeypatch.setattr(value.engine, "list_containers", list_containers)
        remove_environment(value, run_id)
        replacement.update(managed(value, run_id, "true")[1])
        return snapshot

    try:
        old_request, old, output = managed(value, run_id, "printf stale")
        monkeypatch.setattr(value.engine, "list_containers", replace_after_listing)
        assert value.sweep_containers() == 0
        assert replacement["container_id"] != old["container_id"]
        assert value.engine.inspect_container(replacement["container_id"])["State"]["Running"] is True
        value.execute_managed(old_request, old, output.append, lambda: pytest.fail("原 Docker ID 已移除，不得领取"))
        assert value.isolate_managed(old_request.identity, old) == ProcessProbeResult("unknown")
        assert value.engine.inspect_container(replacement["container_id"])["State"]["Running"] is True
    finally:
        remove_environment(value, run_id)


def test_pids_limit_is_enforced(manager):
    """fork 数量受到 cgroup pids 限制。"""
    value, _, _ = manager
    run_id = str(uuid.uuid4())
    fork_script = """import os,time
n=0
for _ in range(200):
    try:
        child=os.fork()
        if child==0:
            time.sleep(30)
            os._exit(0)
        n+=1
    except OSError:
        break
print('children='+str(n))
"""
    fork = run(value, run_id, "python3 -c " + shlex.quote(fork_script), timeout=20)
    assert "children=" in fork["output"]
    assert int(fork["output"].split("children=")[1].split()[0]) < 200
    remove_environment(value, run_id)


def test_memory_limit_is_enforced(manager):
    """超过容器内存上限的进程被 OOM 杀死，下一次执行仍可用。"""
    value, _, _ = manager
    run_id = str(uuid.uuid4())
    oom = run(value, run_id, "python3 -c 'bytearray(2*1024**3)'", timeout=20)
    assert oom["exit_code"] == 137
    assert run(value, run_id, "echo recovered")["output"] == "recovered\n"
    remove_environment(value, run_id)


def test_runner_http_queries_respect_auth_and_workspace_mounts(manager, monkeypatch):
    """认证查询返回实际挂载归属，目录事实无需读取持久命令。"""
    from fastapi.testclient import TestClient

    from yuxi.sandbox_runner import main as runner_main

    runner, root, _ = manager
    monkeypatch.setattr(runner_main.app.state, "provider", runner, raising=False)
    client = TestClient(runner_main.app)
    headers = {"Authorization": f"Bearer {runner.settings.token}"}
    assert client.get("/v1/workspace-mount-owners").status_code == 401

    run_id = str(uuid.uuid4())
    _, resource, _ = managed(runner, run_id, "true")
    listing = client.get("/v1/containers", headers=headers)
    (container,) = listing.json()["containers"]
    assert container["id"] == resource["container_id"] and container["active"] is False
    assert client.post(f"/v1/runs/{run_id}/exec", headers=headers).status_code == 404

    def unavailable_command_table(*args, **kwargs):
        raise AssertionError("挂载归属不读取命令台账")

    monkeypatch.setattr(SandboxRepository, "container_activity", unavailable_command_table)
    runner_client = SandboxRunnerClient()
    monkeypatch.setattr(runner_client, "_request", lambda method, path, **_: client.request(method, path, headers=headers))
    provider = ContainerSandboxClient(client=runner_client)

    for purpose, mounts, expected in (
        ("env-verify", [], {"one"}),
        (
            "skill-fetch",
            [{"Type": "bind", "Source": str(root / "shared/two/workspace"), "Target": "/home/user/workspace/.remote-skills/probe"}],
            {"one", "two"},
        ),
    ):
        isolated = runner.engine.create_container(
            name=f"mount-probe-{purpose}-{run_id}",
            config={
                "Image": runner.image_id,
                "Labels": {"yuxi.managed": "true", "yuxi.scope": runner.scope, "yuxi.uid": "two", "yuxi.purpose": purpose},
                "HostConfig": {"Mounts": mounts},
            },
        )
        try:
            assert provider.active_workspace_uids(["one", "two"]) == expected
        finally:
            runner.engine.remove_container(isolated["Id"])
    remove_environment(runner, run_id)


def test_matches_plain_docker_exit_code_and_output(manager):
    """同一镜像与命令的 stdout/stderr 合并结果和退出码一致。"""
    value, _, _ = manager
    run_id = str(uuid.uuid4())
    command = "printf 'out\\n'; printf 'err\\n' >&2; exit 7"
    result = run(value, run_id, command)
    plain = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            os.environ.get("SANDBOX_CONTAINER_IMAGE", "yuxi-sandbox:0.8.1.beta2"),
            "bash",
            "-lc",
            command,
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=60,
    )
    assert result["exit_code"] == plain.returncode == 7
    # 合并流保留两路内容；stdout/stderr 在 Docker 多路复用帧中的到达顺序不承诺一致。
    assert sorted(result["output"].splitlines()) == sorted(plain.stdout.splitlines())
    remove_environment(value, run_id)


def test_sweep_protects_environment_between_prepare_and_claim(manager, activity):
    """准备好的 Docker exec 在领取前受待启动命令保护。"""
    value, _, _ = manager
    key = uuid.uuid4().hex
    request, resource, output = managed(value, key, "printf claimed")
    activity[key] = (True, None)
    try:
        with patch("yuxi.modules.sandbox.container.provider.time.time", return_value=time.time() + value.settings.idle_seconds + 1):
            assert value.sweep_containers() == 0
        value.execute_managed(request, resource, output.append, lambda: True)
        assert value.probe_managed(request.identity, resource, "inspect") == ProcessProbeResult("exited", 0)
        assert output.snapshot.tail == "claimed"
    finally:
        remove_environment(value, key)


@pytest.mark.parametrize("workdir", ["projects/demo", "agents/skills"])
def test_global_skill_directory_persists_between_run_containers(manager, workdir):
    """标准入口写入宿主个人目录，重建 Run 后保留，其他用户不可见。"""
    value, root, _ = manager
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    skill = root / "shared/one/workspace/agents/skills/directory-probe/SKILL.md"
    try:
        written = run(
            value,
            first,
            "mkdir -p ~/.agents/skills/directory-probe && printf persistent-skill > ~/.agents/skills/directory-probe/SKILL.md",
            workdir=workdir,
        )
        assert written["exit_code"] == 0, written
        assert skill.read_text() == "persistent-skill"
        remove_environment(value, first)
        reread = run(value, second, "cat ~/.agents/skills/directory-probe/SKILL.md", workdir=workdir)
        assert reread["exit_code"] == 0, reread
        assert reread["output"].strip() == "persistent-skill"
        assert not (root / "shared/two/workspace/agents/skills/directory-probe").exists()
        assert (root / "shared/two/workspace/secret.txt").read_text() == "other-user-secret\n"
    finally:
        remove_environment(value, first)
        remove_environment(value, second)


def test_skills_cli_global_install_writes_real_personal_files(manager):
    """真实 npm CLI 安装本地包，宿主独立回读原字节和实际目录。"""
    value, root, workdir = manager
    source = workdir / "cli-source"
    source.mkdir(exist_ok=True)
    content = "---\nname: cli-probe\ndescription: CLI integration fixture\n---\nCLI_FILE_MARKER\n"
    (source / "SKILL.md").write_text(content)
    cli = ContainerSandboxProvider(
        replace(value.settings, network="bridge", home_bytes=256 * 1024 * 1024, memory_bytes=512 * 1024 * 1024),
    )
    run_id = str(uuid.uuid4())
    try:
        installed = run(cli, run_id, "npx -y skills add ./cli-source -g -y", timeout=300)
        assert installed["exit_code"] == 0, installed
        directory = root / "shared/one/workspace/agents/skills/cli-probe"
        assert directory.is_dir() and not directory.is_symlink()
        assert (directory / "SKILL.md").read_text() == content
        removed = run(cli, run_id, "npx -y skills remove cli-probe -g -y", timeout=120)
        assert removed["exit_code"] == 0, removed
        assert not directory.exists()
    finally:
        remove_environment(cli, run_id)


def test_scheduled_check_uses_no_agent_run_and_cleans_up(manager, monkeypatch):
    """真实一次性容器执行有归属的脚本，仅返回 stdout 并在结束后回收。"""
    value, _, _ = manager
    job_id = uuid.uuid4().hex
    fields = {
        "job_id": job_id,
        "cursor": {"key": "baseline"},
        "scheduled_for": "2030-06-01T00:01:00Z",
        "script": """test ! -e /home/user/workspace/projects/demo/a.txt || exit 9
printf 'ignored diagnostic' >&2
printf '%s' "$YUXI_CHECK_CURSOR"
""",
    }
    digest = hashlib.sha256(fields["script"].encode()).hexdigest()
    monkeypatch.setattr(
        schedule_repository,
        "scheduled_check_owner",
        lambda _connect, _job_id, owner, script_digest: "one" if owner == "live" and script_digest == digest else None,
    )
    before = {container["id"] for container in value.list_containers()["containers"]}
    with pytest.raises(SandboxConflictError, match="租约已失效"):
        value.check_schedule_script(owner="stale", **fields)
    with pytest.raises(SandboxConflictError, match="租约已失效"):
        value.check_schedule_script(owner="live", **{**fields, "script": "printf test"})
    assert value.check_schedule_script(owner="live", **fields) == {
        "output": '{"key": "baseline"}',
        "exit_code": 0,
        "truncated": False,
    }
    assert {container["id"] for container in value.list_containers()["containers"]} == before
