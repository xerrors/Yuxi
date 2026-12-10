"""Sandbox runner 的容器生命周期、挂载边界、执行与清理。"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shlex
import socket
import stat
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse
from weakref import WeakValueDictionary

from yuxi.infrastructure.filesystem import open_directory_fd
from yuxi.modules.agents.repositories.environment import AgentEnvRepository
from yuxi.modules.sandbox.container.engine import DockerEngine, EngineError
from yuxi.modules.sandbox.container.settings import ContainerSettings
from yuxi.modules.sandbox.managed_process import (
    GUEST_ENV_PREFIX,
    CommandIdentity,
    CommandRequest,
    ProcessProbeResult,
    confirm_command_exit,
    guest_probe_command,
    guest_run_command,
    parse_command_probe,
)
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.workspace.paths import normalize_workdir_path, workspace_uid_dirname
from yuxi.modules.workspace.runtime_paths import PERSONAL_SKILLS_PATH, WORKSPACE_PATH, normalize_runtime_path, runtime_workdir_path
from yuxi.modules.workspace.usage_changes import workspace_mutation
from yuxi.shared.datetime import format_utc_datetime

logger = logging.getLogger(__name__)

ENVIRONMENT_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
COMMAND_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
MAX_COMMAND_BYTES = 4 * 1024 * 1024
MAX_ENV_BYTES = 1024 * 1024
MAX_TIMEOUT_SECONDS = 3600
RESERVED_ENV_KEYS = frozenset({"YUXI_EXECUTION_ID", "YUXI_RUN_ID", "YUXI_UID"})
CONTAINER_NAME_PREFIX = "yuxi-sandbox-"
_ONE_SHOT_PURPOSES = frozenset({"skill-fetch", "env-verify", "scheduled-check"})
_INIT_PERSONAL_SKILLS = f"mkdir -p /home/user/.agents && ln -sT {PERSONAL_SKILLS_PATH} /home/user/.agents/skills"
_CHECK_EXEC_ENV = ["HOME=/home/user", "TMPDIR=/tmp", "LANG=C.UTF-8", "PATH=/usr/local/bin:/usr/bin:/bin"]

_SKILL_EXEC_WRAPPER = """import os,signal,subprocess,sys,time
from pathlib import Path
if os.getpgrp()!=os.getpid():
    os.setpgid(0,0)
process=subprocess.Popen(sys.argv[2:])
try:
    code=process.wait(timeout=int(sys.argv[1]))
except subprocess.TimeoutExpired:
    code=124
def followers():
    '''读取本命令组中除可信 leader 外尚未结束的进程。'''
    found=[]
    for p in Path('/proc').iterdir():
        if not p.name.isdigit() or int(p.name)==os.getpid(): continue
        try:
            if os.getpgid(int(p.name))==os.getpgrp():
                stat=(p/'stat').read_text().rsplit(')',1)[1].split()
                if stat[0] not in ('Z','X'): found.append(int(p.name))
        except (OSError,ValueError): pass
    return found
# leader 退出前确认同组后台进程停止，子进程清空环境也不能逃过收尾。
for sig in (signal.SIGTERM,signal.SIGKILL):
    for pid in followers():
        try: os.kill(pid,sig)
        except ProcessLookupError: pass
    time.sleep(.1)
if followers(): raise RuntimeError('ordinary child processes remain')
sys.exit(code if code>=0 else 128-code)
"""


class SandboxError(RuntimeError):
    """runner 对调用方暴露的受控错误。"""

    status_code = 500


class SandboxValidationError(SandboxError):
    """请求参数或路径不满足挂载与执行契约。"""

    status_code = 400


class SandboxConflictError(SandboxError):
    """环境归属、挂载或容器状态冲突。"""

    status_code = 409


class SandboxCapacityError(SandboxError):
    """受管容器数量达到部署上限。"""

    status_code = 429


def _schedule_check_exit(result: ProcessProbeResult) -> int:
    """把来宾回执收成检查退出码。超时沿用 124，避免被当成命中。"""
    if result.status == "exited" and type(result.exit_code) is int:
        return result.exit_code
    if result.status == "timed_out":
        return 124
    raise SandboxError("计划检查未取得可靠退出状态")


class ContainerSandboxProvider:
    """只由 runner 进程装配，是容器生命周期的唯一 Owner。"""

    def __init__(
        self,
        settings: ContainerSettings,
        *,
        engine: DockerEngine | None = None,
    ):
        """校验镜像与挂载根，缓存不可变的镜像 ID。"""
        self.settings = settings
        self.repository = SandboxRepository()
        self.engine = engine or DockerEngine(settings.socket_path)
        self._exec_lock = threading.Lock()
        self._lock_guard = threading.Lock()
        self._environment_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
        self._check_locks: WeakValueDictionary[str, threading.Lock] = WeakValueDictionary()
        self._capacity_lock = threading.Lock()
        self._active_execs: set[tuple[str, str]] = set()
        self.local_data_root = self._local_root(settings.data_mount)
        self.local_skill_root = self._local_skill_root(settings.skill_mount)
        self.host_data_root = self._host_root(settings.data_mount, settings.host_data_dir)
        self.host_skill_root = self._host_skill_root(settings.skill_mount, settings.host_skill_dir)
        # 数据槽位已有单 runner 约束；宿主路径使 Compose 与直接运行的身份一致。
        self.scope = hashlib.sha256(os.path.normpath(str(self.host_data_root)).encode()).hexdigest()[:24]
        identity = self.engine.image_identity(settings.image)
        self.image_id = identity["id"]
        self.image_reference = settings.image
        self.image_pinned = self._verify_image(identity)
        if not self.image_pinned and self.settings.environment == "production":
            raise SandboxError("生产环境必须固定 sandbox 镜像 digest")
        self._engine_version = self.engine.version()

    def health(self) -> dict:
        """确认 daemon 与启动时固定的镜像仍然可用。"""
        self.engine.ping()
        identity = self.engine.image_identity(self.image_id)
        if identity["id"] != self.image_id:
            raise SandboxError("sandbox 镜像 ID 已改变")
        return {
            "ok": True,
            "docker_version": self._engine_version.get("Version"),
            "image": self.image_id,
            "image_reference": self.image_reference,
            "image_pinned": self.image_pinned,
            "network": self.settings.network,
            "max_containers": self.settings.max_containers,
        }

    def fetch_skills(self, *, uid: str, request_id: str, args: list[str]) -> dict:
        """只运行固定获取 CLI，独占请求挂载，结束和异常均销毁容器。"""
        self._validate_uid(uid)
        if re.fullmatch(r"remote-skill-[0-9a-f]{32}", request_id) is None:
            raise SandboxValidationError("Skill 获取请求标识非法")
        self._validate_skill_cli_args(args)
        workdir = f".remote-skills/{request_id}"
        local, host, _ = self._validated_workdir(workspace_uid_dirname(uid), workdir)
        directory_fd = open_directory_fd(local, ("workspace",))
        os.close(directory_fd)

        home = f"/home/user/workspace/{workdir}"
        mounts = [{"Type": "bind", "Source": str(host), "Target": home, "ReadOnly": False}]
        # 只有固定下载 CLI 可联网，聊天容器继续使用部署网络策略。
        config = self._runtime_config(mounts, network="bridge")
        config["Labels"] = {
            "yuxi.managed": "true",
            "yuxi.scope": self.scope,
            "yuxi.uid": workspace_uid_dirname(uid),
            "yuxi.purpose": "skill-fetch",
            "yuxi.request_id": request_id,
        }
        with self._capacity_lock:
            if self._running_count() >= self.settings.max_containers:
                raise SandboxCapacityError("容器并发已达到部署上限")
            config["Labels"]["yuxi.expires_at"] = str(time.time() + 360)
            with workspace_mutation(uid, data_root=self.local_data_root):
                created = self.engine.create_container(name=self._container_name(request_id), config=config)
                container_id = created["Id"]
                try:
                    self.engine.start_container(container_id)
                except Exception:
                    self.engine.remove_container(container_id)
                    raise

        try:
            exec_id = self.engine.create_exec(
                container_id,
                cmd=["python3", "-c", _SKILL_EXEC_WRAPPER, "300", "/usr/local/bin/skills", *args[3:]],
                env=[
                    f"HOME={home}",
                    "CI=1",
                    "DISABLE_TELEMETRY=1",
                    "GIT_TERMINAL_PROMPT=0",
                    "GIT_CONFIG_NOSYSTEM=1",
                    "GIT_CONFIG_GLOBAL=/dev/null",
                    "GIT_ALLOW_PROTOCOL=https",
                ],
                workdir=f"{home}/workspace",
                user=f"{self.settings.run_uid}:{self.settings.run_gid}",
            )
            output, truncated = self.engine.start_exec(
                exec_id,
                read_timeout=315,
                output_budget=1024 * 1024,
                deadline=time.monotonic() + 315,
            )
            exit_code = self.engine.inspect_exec(exec_id)
            return {"output": output.decode("utf-8", errors="replace"), "exit_code": exit_code, "truncated": truncated}
        finally:
            self.engine.remove_container(container_id)

    def verify_env(self, *, uid: str, digests: dict[str, str]) -> dict[str, bool]:
        """在无挂载、无网络的容器里用普通账号验证新 Shell 的环境。"""
        uid = self._validate_uid(uid)
        ref = uuid.uuid4().hex
        envs = AgentEnvRepository.load_for_sync_runtime(uid)
        env = self._trusted_env(envs, command_id=ref, uid=uid)
        # 命令参数只携带摘要。环境值经与正式命令相同的路径注入。
        code = """import hashlib, json, os, sys
expected = json.loads(sys.argv[1])
print(json.dumps({
    key: key in os.environ and hashlib.sha256(os.environ[key].encode()).hexdigest() == digest
    for key, digest in expected.items()
}))
"""
        command = shlex.join(["/usr/bin/python3", "-I", "-c", code, json.dumps(digests)])
        config = self._runtime_config([], network="none")
        config["Labels"] = {
            "yuxi.managed": "true",
            "yuxi.scope": self.scope,
            "yuxi.uid": workspace_uid_dirname(uid),
            "yuxi.purpose": "env-verify",
            "yuxi.expires_at": str(time.time() + 120),
        }
        with self._capacity_lock:
            if self._running_count() >= self.settings.max_containers:
                raise SandboxCapacityError("容器并发已达到部署上限")
            container_id = self.engine.create_container(name=self._container_name(f"env-verify-{ref}"), config=config)["Id"]
            try:
                self.engine.start_container(container_id)
            except Exception:
                self.engine.remove_container(container_id)
                raise

        try:
            exec_id = self.engine.create_exec(
                container_id,
                cmd=guest_run_command(ref, command=command, timeout=30),
                env=[f"{GUEST_ENV_PREFIX}{entry}" for entry in env],
                workdir="/home/user",
                user=config["User"],
            )
            output, truncated = self.engine.start_exec(exec_id, read_timeout=35, output_budget=32_768, deadline=time.monotonic() + 35)
            if self.engine.inspect_exec(exec_id) != 0 or truncated:
                raise SandboxError("环境变量验证未取得有效结果")
            try:
                matches = json.loads(output)
            except ValueError:
                raise SandboxError("环境变量验证结果无效") from None
            if (
                not isinstance(matches, dict)
                or matches.keys() != digests.keys()
                or any(type(value) is not bool for value in matches.values())
            ):
                raise SandboxError("环境变量验证结果无效")
            return matches
        finally:
            self.engine.remove_container(container_id)

    def check_schedule_script(self, *, job_id: str, owner: str, script: str, cursor, scheduled_for: str) -> dict:
        """用一次性容器和来宾命令协议执行计划检查，不挂载用户目录。"""
        from yuxi.modules.schedules import repository as schedule_repository
        from yuxi.modules.schedules.script_execution import (
            SCRIPT_LAUNCHER,
            SCRIPT_MAX_BYTES,
            SCRIPT_OUTPUT_BYTES,
            SCRIPT_TIMEOUT_SECONDS,
        )

        if not isinstance(job_id, str) or re.fullmatch(r"[0-9a-f]{32}", job_id) is None:
            raise SandboxValidationError("计划检查参数非法")
        if not isinstance(owner, str) or not owner or "\0" in owner:
            raise SandboxValidationError("计划检查参数非法")
        if not isinstance(script, str) or "\0" in script or len(script.encode()) > SCRIPT_MAX_BYTES:
            raise SandboxValidationError("计划检查参数非法")
        if not isinstance(scheduled_for, str) or not scheduled_for or "\0" in scheduled_for:
            raise SandboxValidationError("计划检查参数非法")
        try:
            payload = json.dumps(
                {"script": script, "cursor": cursor, "scheduled_for": scheduled_for},
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError):
            raise SandboxValidationError("计划检查参数非法") from None
        command = shlex.join(["/usr/bin/python3", "-I", "-c", SCRIPT_LAUNCHER, payload])
        if len(payload.encode()) > 96 * 1024 or len(command.encode()) > 120_000:
            raise SandboxValidationError("计划检查输入超出大小限制")

        with self._check_lock(job_id):
            digest = hashlib.sha256(script.encode()).hexdigest()
            checked = schedule_repository.scheduled_check_owner(self.repository.connect, job_id, owner, digest)
            if not isinstance(checked, str) or not checked.strip():
                raise SandboxConflictError("计划检查作业租约已失效")
            uid = self._validate_uid(checked)
            ref = uuid.uuid4().hex
            config = self._runtime_config([], network=self.settings.network)
            config["Labels"] = {
                "yuxi.managed": "true",
                "yuxi.scope": self.scope,
                "yuxi.uid": workspace_uid_dirname(uid),
                "yuxi.purpose": "scheduled-check",
                "yuxi.expires_at": str(time.time() + 120),
            }
            with self._capacity_lock:
                if self._running_count() >= self.settings.max_containers:
                    raise SandboxCapacityError("容器并发已达到部署上限")
                container_id = self.engine.create_container(name=self._container_name(f"check-{ref}"), config=config)["Id"]
                try:
                    self.engine.start_container(container_id)
                except Exception:
                    self.engine.remove_container(container_id)
                    raise

            try:
                exec_id = self.engine.create_exec(
                    container_id,
                    cmd=guest_run_command(ref, command=command, timeout=SCRIPT_TIMEOUT_SECONDS),
                    env=_CHECK_EXEC_ENV,
                    workdir="/home/user",
                    user=config["User"],
                )
                if schedule_repository.scheduled_check_owner(self.repository.connect, job_id, owner, digest) != checked:
                    raise SandboxConflictError("计划检查作业租约已失效")
                output, truncated = self.engine.start_exec(
                    exec_id,
                    read_timeout=SCRIPT_TIMEOUT_SECONDS + 5,
                    output_budget=SCRIPT_OUTPUT_BYTES,
                    deadline=time.monotonic() + SCRIPT_TIMEOUT_SECONDS + 5,
                )
                supervisor_exit = self.engine.inspect_exec(exec_id)
                probe_id = self.engine.create_exec(
                    container_id,
                    cmd=guest_probe_command(ref, "inspect"),
                    env=[],
                    workdir="/tmp",
                    user=config["User"],
                )
                probe_output, probe_truncated = self.engine.start_exec(
                    probe_id,
                    read_timeout=5,
                    output_budget=128,
                    deadline=time.monotonic() + 5,
                )
                if probe_truncated:
                    raise SandboxError("计划检查状态超出探针限制")
                try:
                    probed = confirm_command_exit(parse_command_probe(probe_output), supervisor_exit)
                except RuntimeError as exc:
                    raise SandboxError("计划检查未取得可靠退出状态") from exc
                return {
                    "output": output.decode("utf-8", errors="replace"),
                    "exit_code": _schedule_check_exit(probed),
                    "truncated": truncated,
                }
            finally:
                self.engine.remove_container(container_id)

    def prepare_managed(self, request: CommandRequest, ref: str) -> dict:
        """在环境锁内确认挂载并分配 exec 句柄，不启动来宾进程。"""
        identity = request.identity
        self._validate_uid(identity.uid)
        name = self._environment_name(identity.uid, identity.environment_key)
        self._validate_command(identity.command_id, request.command, request.timeout)
        try:
            workdir = normalize_workdir_path(request.workdir)
        except ValueError as exc:
            raise SandboxValidationError("workdir 非法") from exc
        cwd = self._container_cwd(runtime_workdir_path(workdir))
        env = self._trusted_env(request.envs, command_id=identity.command_id, uid=identity.uid)
        with self._environment_lock(name), workspace_mutation(identity.uid, data_root=self.local_data_root):
            container_id = self._ensure_environment(identity.uid, identity.environment_key, workdir, name)
            exec_id = self.engine.create_exec(
                container_id,
                cmd=guest_run_command(ref, command=request.command, timeout=request.timeout),
                env=[f"{GUEST_ENV_PREFIX}{entry}" for entry in env],
                workdir=cwd,
                user=f"{self.settings.run_uid}:{self.settings.run_gid}",
            )
        return {"backend": "container", "container_id": container_id, "exec_id": exec_id, "ref": ref}

    def execute_managed(
        self,
        request: CommandRequest,
        resource: dict,
        observe: Callable[[bytes], None],
        before_start: Callable[[], bool],
        process_started: Callable[[int], None] | None = None,
    ) -> None:
        """执行已领取的 Docker exec，退出码由 probe_managed 独立核验。"""
        identity = request.identity
        container_id = resource["container_id"]
        key = (container_id, identity.command_id)
        with self._exec_lock:
            if key in self._active_execs or sum(current == container_id for current, _ in self._active_execs) >= self.settings.max_execs:
                raise SandboxCapacityError("同一环境的并发命令已达到上限")
            self._active_execs.add(key)
        try:
            with workspace_mutation(identity.uid, data_root=self.local_data_root):
                name = self._environment_name(identity.uid, identity.environment_key)
                with self._environment_lock(name):
                    if self._managed_container(identity, resource) is None or not before_start():
                        return
                self.engine.start_exec(
                    resource["exec_id"],
                    read_timeout=request.timeout + 10,
                    output_budget=0,
                    deadline=time.monotonic() + request.timeout + 10,
                    observe=observe,
                )
        finally:
            with self._exec_lock:
                self._active_execs.remove(key)

    def probe_managed(self, identity: CommandIdentity, resource: dict, mode: str) -> ProcessProbeResult:
        """仅探测原容器的独立命令组；容器消失意味着资源已隔离。"""
        info = self._managed_container(identity, resource)
        if info is None or not self._container_running(info):
            return ProcessProbeResult("unknown")
        exec_id = self.engine.create_exec(
            resource["container_id"],
            cmd=guest_probe_command(resource["ref"], mode),
            env=[],
            workdir="/tmp",
            user=f"{self.settings.run_uid}:{self.settings.run_gid}",
        )
        # 仅控制探针输出协议回执，原 exec 的 inspect 断开时仍能核实进程组。
        output, truncated = self.engine.start_exec(exec_id, read_timeout=5, output_budget=128, deadline=time.monotonic() + 5)
        if truncated:
            raise SandboxError("容器内命令状态超出探针限制")
        result = parse_command_probe(output)
        if mode == "purge" or result.status == "running":
            return result
        try:
            original = self.engine.exec_status(resource["exec_id"])
        except EngineError as exc:
            if exc.status_code != 404:
                raise
            return result
        if original.get("ContainerID") != resource["container_id"]:
            raise SandboxConflictError("原 Docker exec 所属容器未确认")
        if original["Running"]:
            return ProcessProbeResult("running")
        return confirm_command_exit(result, original.get("ExitCode"))

    def isolate_managed(self, identity: CommandIdentity, resource: dict) -> ProcessProbeResult:
        """强制停止原进程组，无法确认的清理由 Runner 重试。"""
        result = self.probe_managed(identity, resource, "force")
        # guest 发出 SIGKILL 后，Docker 仍可能短暂报告原 exec 正在运行。
        deadline = time.monotonic() + 0.5
        while result.status == "running" and time.monotonic() < deadline:
            time.sleep(0.05)
            result = self.probe_managed(identity, resource, "inspect")
        if result.status == "running":
            return ProcessProbeResult("unknown", cleanup_pending=True)
        return result

    def release_managed(self, identity: CommandIdentity, resource: dict | None) -> None:
        """终态提交后释放原容器的来宾回执，容器由空闲巡检回收。"""
        if resource is not None:
            self.probe_managed(identity, resource, "purge")

    def _managed_container(self, identity: CommandIdentity, resource: dict) -> dict | None:
        """只接受同一会话环境的原 Docker 容器。"""
        if resource.get("backend") != "container" or not re.fullmatch(r"[0-9a-f]{32}", resource["ref"]):
            raise SandboxConflictError("原命令容器引用无效")
        info = self.engine.inspect_container(resource["container_id"])
        if info is None:
            return None
        labels = self._labels(info)
        if (
            info.get("Id") != resource["container_id"]
            or labels.get("yuxi.managed") != "true"
            or labels.get("yuxi.scope") != self.scope
            or labels.get("yuxi.uid") != workspace_uid_dirname(identity.uid)
        ):
            raise SandboxConflictError("原命令容器归属无法确认")
        if (
            labels.get("yuxi.purpose") == "session"
            and labels.get("yuxi.environment_key") == identity.environment_key
            and labels.get("yuxi.environment_name") == self._environment_name(identity.uid, identity.environment_key)
        ):
            return info
        raise SandboxConflictError("原命令容器归属无法确认")

    def list_containers(self) -> dict:
        """读取受管容器的物理状态和实际命令或清理占用。"""
        containers = []
        for info in self.engine.list_containers(scope=self.scope):
            labels = info.get("Labels") or {}
            state = str(info.get("State", "unknown")).lower()
            container_id = info["Id"]
            last_active = None
            idle_deadline = None
            if labels.get("yuxi.purpose") in _ONE_SHOT_PURPOSES:
                active = state == "running"
            else:
                active, last_active = self._container_activity(container_id, labels)
                if last_active is not None and not active:
                    idle_deadline = last_active + timedelta(seconds=self.settings.idle_seconds)
            containers.append(
                {
                    "id": container_id,
                    "state": state,
                    "labels": labels,
                    "active": active,
                    "last_active_at": format_utc_datetime(last_active),
                    "idle_deadline_at": format_utc_datetime(idle_deadline),
                }
            )
        return {"containers": containers}

    def workspace_mount_owners(self) -> list[str]:
        """从 Docker 读取仍持有可写 Workspace 挂载的用户目录名。"""
        owners = set()
        for info in self.engine.list_containers(scope=self.scope):
            owner = (info.get("Labels") or {}).get("yuxi.uid")
            if not owner:
                continue
            for mount in info.get("Mounts") or ():
                destination = mount["Destination"]
                if (
                    mount["Type"] == "bind"
                    and mount["RW"]
                    and (destination == WORKSPACE_PATH or destination.startswith(f"{WORKSPACE_PATH}/"))
                ):
                    owners.add(owner)
                    break
        return sorted(owners)

    def stats(self) -> dict[str, int]:
        """统计当前部署运行中的容器和全部受管容器。"""
        containers = self.engine.list_containers(scope=self.scope)
        running = sum(str(item.get("State", "")).lower() == "running" for item in containers)
        return {"active_containers": running, "total_containers": len(containers)}

    @property
    def maintenance_interval_seconds(self) -> int:
        """按空闲时限巡检容器，最多等待 30 秒。"""
        return min(30, self.settings.idle_seconds)

    def maintain_environments(self) -> None:
        """回收空闲或已排空的容器，并记录实际清扫数量。"""
        removed = self.sweep_containers()
        if removed:
            logger.info("Removed idle or retired sandbox containers: count=%s", removed)

    def sweep_containers(self) -> int:
        """逐个复核原 Docker ID，回收空闲环境和已排空的旧 Run 容器。"""
        removed = 0
        failures = []
        for snapshot in self.engine.list_containers(scope=self.scope):
            try:
                container_id = snapshot["Id"]
                labels = snapshot.get("Labels") or {}
                name = container_id
                if labels.get("yuxi.purpose") == "session":
                    name = labels["yuxi.environment_name"]
                with self._environment_lock(name):
                    removed += self._sweep_container(container_id, name)
            except Exception as exc:
                failures.append(exc)
        if failures:
            raise ExceptionGroup("容器沙盒清扫未完成", failures)
        return removed

    def _ensure_environment(self, uid: str, environment_key: str, workdir: str, name: str) -> str:
        """在环境锁内按当前挂载配置复用或创建容器，返回物理 Docker ID。"""
        config = self._container_config(uid=uid, environment_key=environment_key, workdir=workdir, name=name)
        existing = self.engine.inspect_container(name)
        if existing is not None:
            labels = self._labels(existing)
            expected = config["Labels"]
            for key in (
                "yuxi.managed",
                "yuxi.scope",
                "yuxi.uid",
                "yuxi.purpose",
                "yuxi.environment_key",
                "yuxi.environment_name",
                "yuxi.workdir",
            ):
                if labels.get(key) != expected[key]:
                    raise SandboxConflictError(f"同名容器标签冲突：{key}")
            if self._container_running(existing):
                if labels.get("yuxi.mounts") == expected["yuxi.mounts"]:
                    return existing["Id"]
                active, _ = self.repository.container_activity(existing["Id"])
                if active:
                    raise SandboxConflictError("容器挂载已变化且仍有待结清的命令")
            self.engine.remove_container(existing["Id"])

        with self._capacity_lock:
            if self._running_count() >= self.settings.max_containers:
                raise SandboxCapacityError("容器并发已达到部署上限")
            container_id = self.engine.create_container(name=name, config=config)["Id"]
            try:
                self.engine.start_container(container_id)
                exit_code = self.engine.run_probe(
                    container_id,
                    cmd=["/bin/sh", "-ec", _INIT_PERSONAL_SKILLS],
                    env=[],
                    workdir="/home/user",
                    user=config["User"],
                )
                if exit_code != 0:
                    raise SandboxError("个人 Skill 目录映射失败")
                info = self.engine.inspect_container(container_id)
                if info is None or info["Id"] != container_id or not self._container_running(info):
                    raise SandboxError("容器启动后未运行")
            except Exception:
                self.engine.remove_container(container_id)
                raise
        return container_id

    def _sweep_container(self, container_id: str, name: str) -> bool:
        """在环境锁内复核最新标签和持久命令状态，拒绝删除占用中的容器。"""
        info = self.engine.inspect_container(container_id)
        if info is None or info["Id"] != container_id:
            return False
        labels = self._labels(info)
        if labels.get("yuxi.managed") != "true" or labels.get("yuxi.scope") != self.scope:
            return False

        now = time.time()
        purpose = labels.get("yuxi.purpose")
        if purpose in _ONE_SHOT_PURPOSES:
            if self._label_timestamp(labels, "yuxi.expires_at") > now:
                return False
        elif purpose == "session":
            if labels.get("yuxi.environment_name") != name:
                return False
            active, last_active = self._container_activity(container_id, labels)
            if active:
                return False
            if self._container_running(info) and last_active is not None and now < last_active.timestamp() + self.settings.idle_seconds:
                return False
        else:
            # 升级前的 Run 容器不再复用，等待原命令与清理责任排空。
            if purpose is not None or not (labels.get("yuxi.run_id") and labels.get("yuxi.owner")):
                return False
            active, _ = self.repository.container_activity(container_id)
            if active:
                return False
        self.engine.remove_container(container_id)
        return True

    def _container_activity(self, container_id: str, labels: dict) -> tuple[bool, datetime | None]:
        """持久命令终态提供空闲起点，未领取的容器从创建时间算起。"""
        thread_id = None
        if labels.get("yuxi.purpose") == "session":
            thread_id = labels.get("yuxi.environment_key") or None
        active, observed = self.repository.container_activity(container_id, thread_id=thread_id)
        if observed is not None:
            return active, observed
        created = self._label_timestamp(labels, "yuxi.created_at")
        return active, datetime.fromtimestamp(created, tz=UTC) if created > 0 else None

    @staticmethod
    def _label_timestamp(labels: dict, key: str) -> float:
        """解析清扫时间标签，无效值按缺省时间处理。"""
        try:
            return float(labels.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _validate_skill_cli_args(args: list[str]) -> None:
        """wire 边界仅接受发现、搜索及指定 Skill 下载，禁止扩展为任意命令。"""
        if not 5 <= len(args) <= 205 or args[:3] != ["npx", "-y", "skills"] or any("\0" in arg or len(arg) > 4096 for arg in args):
            raise SandboxValidationError("Skills CLI 参数非法")
        if args[3] == "find" and len(args) == 5 and args[4].strip() and not args[4].startswith("-"):
            return
        if args[3] != "add":
            raise SandboxValidationError("Skills CLI 只允许发现、搜索和下载")
        try:
            source = urlparse(args[4])
        except ValueError as exc:
            raise SandboxValidationError("Skills CLI 来源必须是 HTTPS 地址") from exc
        if source.scheme != "https" or not source.hostname or source.username or source.password or source.query or source.fragment:
            raise SandboxValidationError("Skills CLI 来源必须是 HTTPS 地址")
        if args[5:] == ["--list"]:
            return
        selections = args[5:-3]
        if args[-3:] != ["-g", "-y", "--copy"] or not selections or len(selections) % 2:
            raise SandboxValidationError("Skills CLI 下载参数非法")
        for index in range(0, len(selections), 2):
            if selections[index] != "--skill" or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", selections[index + 1]) is None:
                raise SandboxValidationError("Skills CLI 技能选择非法")

    def _container_config(self, *, uid: str, environment_key: str, workdir: str, name: str) -> dict:
        """装配固定镜像、固定用户、资源限制和最小挂载。"""
        mounts = []
        source_identity = []
        safe_uid = workspace_uid_dirname(uid)
        personal_parts = ("shared", safe_uid, "workspace", "agents", "skills")
        try:
            personal_fd = open_directory_fd(self.local_data_root, personal_parts, create=True)
            try:
                # runner 可用 root 建目录，但个人文件必须由沙盒普通账号写入。
                if os.geteuid() == 0:
                    os.fchown(personal_fd, self.settings.run_uid, self.settings.run_gid)
                personal_info = os.fstat(personal_fd)
                source_identity.append((personal_info.st_dev, personal_info.st_ino))
            finally:
                os.close(personal_fd)
        except OSError as exc:
            raise SandboxValidationError("个人 Skill 目录不可用或包含符号链接") from exc
        mounts.append(
            {
                "Type": "bind",
                "Source": str(self.host_data_root.joinpath(*personal_parts)),
                "Target": PERSONAL_SKILLS_PATH,
                "ReadOnly": False,
            }
        )
        if workdir and f"/home/user/workspace/{workdir}" != PERSONAL_SKILLS_PATH:
            _, host_workdir, workdir_identity = self._validated_workdir(safe_uid, workdir)
            source_identity.append(workdir_identity)
            mounts.append(
                {
                    "Type": "bind",
                    "Source": str(host_workdir),
                    "Target": f"/home/user/workspace/{workdir}",
                    "ReadOnly": False,
                }
            )
        skill_mount = self._host_skills_for(safe_uid)
        if skill_mount is not None:
            host_skills, skill_identity = skill_mount
            source_identity.append(skill_identity)
            mounts.append({"Type": "bind", "Source": str(host_skills), "Target": "/home/user/skills", "ReadOnly": True})
        labels = {
            "yuxi.managed": "true",
            "yuxi.scope": self.scope,
            "yuxi.uid": safe_uid,
            "yuxi.purpose": "session",
            "yuxi.environment_key": environment_key,
            "yuxi.environment_name": name,
            "yuxi.workdir": workdir,
            "yuxi.mounts": hashlib.sha256(repr((mounts, source_identity)).encode()).hexdigest(),
            "yuxi.created_at": str(time.time()),
        }
        config = self._runtime_config(mounts, network=self.settings.network)
        config["Labels"] = labels
        return config

    def _runtime_config(self, mounts: list[dict], *, network: str) -> dict:
        """复用沙盒资源限制和固定用户，挂载由调用者选择。"""
        return {
            "Image": self.image_id,
            "Cmd": ["/bin/sh", "-c", "trap 'exit 0' TERM INT; while true; do sleep 3600; done"],
            "Env": ["HOME=/home/user", "TMPDIR=/tmp", "LANG=C.UTF-8"],
            "WorkingDir": "/home/user",
            "User": f"{self.settings.run_uid}:{self.settings.run_gid}",
            "HostConfig": {
                "Mounts": mounts,
                "Tmpfs": {
                    "/home/user": (
                        f"rw,exec,nosuid,nodev,size={self.settings.home_bytes},mode=0755,uid={self.settings.run_uid},gid={self.settings.run_gid}"
                    ),
                    "/tmp": f"rw,noexec,nosuid,nodev,size={self.settings.tmp_bytes}",
                },
                "NetworkMode": network,
                "ReadonlyRootfs": True,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"],
                "PidsLimit": self.settings.pids_limit,
                "Memory": self.settings.memory_bytes,
                "MemorySwap": self.settings.memory_bytes,
                "NanoCpus": int(self.settings.cpus * 1_000_000_000),
                "Init": True,
                "AutoRemove": False,
                "IpcMode": "private",
            },
        }

    @staticmethod
    def _validate_command(command_id: str, command: str, timeout_seconds: int) -> None:
        """校验命令标识、命令体和执行时限。"""
        if not COMMAND_ID_PATTERN.fullmatch(command_id):
            raise SandboxValidationError("command_id 格式非法")
        if not isinstance(command, str) or not command:
            raise SandboxValidationError("command 不能为空")
        if "\0" in command:
            raise SandboxValidationError("command 包含非法字符")
        if len(command.encode("utf-8")) > MAX_COMMAND_BYTES:
            raise SandboxValidationError("command 超过长度限制")
        if not 1 <= timeout_seconds <= MAX_TIMEOUT_SECONDS:
            raise SandboxValidationError(f"timeout_seconds 必须在 1 到 {MAX_TIMEOUT_SECONDS} 之间")

    @staticmethod
    def _validate_uid(uid: str) -> str:
        """uid 只作为身份值，目录名由 Workspace Owner 派生。"""
        value = str(uid or "").strip()
        if not value or len(value) > 128 or "\0" in value:
            raise SandboxValidationError("uid 非法")
        return value

    @staticmethod
    def _container_cwd(cwd: str) -> str:
        """复用 runtime 路径契约，保留 runner 的 cwd 错误。"""
        try:
            return normalize_runtime_path(cwd)
        except ValueError:
            pass
        raise SandboxValidationError("cwd 非法")

    def _validated_workdir(self, safe_uid: str, workdir: str) -> tuple[Path, Path, tuple[int, int]]:
        """逐段 no-follow 打开 Workdir，返回 runner 本地路径与 Docker 宿主路径。"""
        # 清理读到的标签必须已是创建时的目录名，不能把斜杠或 .. 再解释成路径。
        try:
            canonical_uid = workspace_uid_dirname(safe_uid)
        except ValueError as exc:
            raise SandboxValidationError("uid 非法") from exc
        if canonical_uid != safe_uid:
            raise SandboxValidationError("uid 非法")
        safe_uid = self._validate_uid(safe_uid)
        relative = PurePosixPath(workdir)
        if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise SandboxValidationError("workdir 非法")
        try:
            fd = open_directory_fd(self.local_data_root, ("shared", safe_uid, "workspace", *relative.parts))
            try:
                info = os.fstat(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise SandboxConflictError("已绑定的 Workdir 不存在") from exc
            if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise SandboxValidationError("Workdir 包含符号链接或非目录组件") from exc
            raise
        local = self.local_data_root / "shared" / safe_uid / "workspace" / workdir
        host = self.host_data_root / "shared" / safe_uid / "workspace" / workdir
        return local, host, (info.st_dev, info.st_ino)

    def _host_skills_for(self, safe_uid: str) -> tuple[Path, tuple[int, int]] | None:
        """只有已存在的授权投影才挂载，避免 Docker 创建空宿主目录。"""
        if self.host_skill_root is None or self.local_skill_root is None:
            return None
        local = self.local_skill_root / safe_uid
        try:
            info = os.lstat(local)
        except OSError:
            return None
        if not stat.S_ISDIR(info.st_mode):
            return None
        return self.host_skill_root / safe_uid, (info.st_dev, info.st_ino)

    def _environment_name(self, uid: str, environment_key: str) -> str:
        """确定性名称隔离不同部署、UID 和会话，标签在复用时再次核对。"""
        if not ENVIRONMENT_KEY_PATTERN.fullmatch(environment_key):
            raise SandboxValidationError("环境复用键非法")
        uid_key = hashlib.sha256(f"{uid}\0{environment_key}".encode()).hexdigest()
        return self._container_name(f"session-{uid_key}")

    def _container_name(self, key: str) -> str:
        """为同一 daemon 的独立部署保留不同命名空间。"""
        return f"{CONTAINER_NAME_PREFIX}{self.scope}-{key}"

    @staticmethod
    def _labels(info: dict) -> dict:
        """读取 inspect 的 Labels，缺失时返回空字典。"""
        config = info.get("Config") or {}
        labels = config.get("Labels") or {}
        return labels if isinstance(labels, dict) else {}

    @staticmethod
    def _container_running(info: dict) -> bool:
        """只把 Docker 明确报告 running 视为可复用。"""
        return bool((info.get("State") or {}).get("Running"))

    def _running_count(self) -> int:
        """统计受管运行中容器，作为全局并发上限。"""
        return sum(str(item.get("State", "")).lower() == "running" for item in self.engine.list_containers(scope=self.scope))

    def _environment_lock(self, name: str) -> threading.Lock:
        """同一环境的创建与回收串行，空闲锁由弱引用自动释放。"""
        return self._named_lock(self._environment_locks, name)

    def _check_lock(self, job_id: str) -> threading.Lock:
        """同一计划检查不能并行启动两个一次性容器。"""
        return self._named_lock(self._check_locks, job_id)

    def _named_lock(self, locks: WeakValueDictionary[str, threading.Lock], name: str) -> threading.Lock:
        """按名称复用互斥锁，不再引用时由弱引用释放。"""
        with self._lock_guard:
            lock = locks.get(name)
            if lock is None:
                lock = threading.Lock()
                locks[name] = lock
            return lock

    def _trusted_env(self, envs: dict[str, str], *, command_id: str, uid: str) -> list[str]:
        """校验用户环境，并让 runner 标识覆盖同名用户键。"""
        if not isinstance(envs, dict):
            raise SandboxValidationError("envs 必须是对象")
        result = []
        total = 0
        for key, value in envs.items():
            if not isinstance(key, str) or not ENV_KEY_PATTERN.fullmatch(key):
                raise SandboxValidationError("环境变量名非法")
            if key in RESERVED_ENV_KEYS:
                continue
            if not isinstance(value, str) or "\0" in value or len(value) > 32768:
                raise SandboxValidationError("环境变量值非法")
            item = f"{key}={value}"
            total += len(item.encode("utf-8")) + 1
            if total > MAX_ENV_BYTES:
                raise SandboxValidationError("环境变量总量超过限制")
            result.append(item)
        result.extend(
            [
                f"YUXI_EXECUTION_ID={command_id}",
                f"YUXI_UID={uid}",
            ]
        )
        return result

    def _local_root(self, mount: str) -> Path:
        """读取 runner 内可见的数据根，用于 no-follow 挂载路径校验。"""
        root = Path(mount)
        if not root.is_dir():
            raise SandboxError(f"数据挂载根不存在：{root}")
        return root.resolve()

    def _local_skill_root(self, mount: str) -> Path | None:
        """Skill 投影可选；缺失时不影响文件工具与命令执行。"""
        root = Path(mount)
        return root.resolve() if root.is_dir() else None

    def _host_root(self, mount: str, override: str | None) -> Path:
        """得到 Docker daemon 视角的宿主数据根。"""
        if override:
            return Path(override)
        source = self._self_mount_source(mount)
        if source is None:
            raise SandboxError(f"无法从 runner 自身挂载解析宿主路径：{mount}")
        return Path(source)

    def _host_skill_root(self, mount: str, override: str | None) -> Path | None:
        """得到只读 Skill 投影的宿主路径。"""
        if override:
            return Path(override)
        if self.local_skill_root is None:
            return None
        source = self._self_mount_source(mount)
        return Path(source) if source else None

    def _self_mount_source(self, destination: str) -> str | None:
        """通过自身容器 inspect 反查 bind mount 的宿主 Source。"""
        hostname = socket.gethostname()
        info = self.engine.inspect_container(hostname)
        if info is None:
            return None
        for mount in info.get("Mounts") or []:
            if mount.get("Destination") == destination and mount.get("Source"):
                return str(mount["Source"])
        return None

    def _verify_image(self, identity: dict) -> bool:
        """优先按显式 digest 校验；仅本地构建且未配置 digest 时固定当前 ID。"""
        expected = self.settings.image_digest
        if "@sha256:" in self.settings.image:
            expected = "sha256:" + self.settings.image.split("@sha256:", 1)[1]
        if not expected:
            return False
        if identity["id"] == expected:
            return True
        for digest in identity.get("repo_digests") or []:
            if isinstance(digest, str) and digest.endswith(f"@{expected}"):
                return True
        raise SandboxError("sandbox 镜像 digest 与配置不匹配")


__all__ = [
    "ContainerSandboxProvider",
    "SandboxCapacityError",
    "SandboxConflictError",
    "SandboxError",
    "SandboxValidationError",
]
