"""Sandbox runner 的容器生命周期、挂载边界、执行与清理。"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import re
import socket
import stat
import threading
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from weakref import WeakValueDictionary

from yuxi.infrastructure.filesystem import open_directory_fd
from yuxi.modules.sandbox.container.engine import DockerEngine, EngineError
from yuxi.modules.sandbox.container.settings import ContainerSettings
from yuxi.modules.sandbox.managed_process import (
    GUEST_ENV_PREFIX,
    CommandIdentity,
    ProcessProbeResult,
    confirm_command_exit,
    guest_probe_command,
    guest_run_command,
    parse_command_probe,
)
from yuxi.modules.sandbox.provider import ProcessSpec, SandboxError, SandboxValidationError
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.workspace.paths import workspace_uid_dirname
from yuxi.modules.workspace.runtime_paths import PERSONAL_SKILLS_PATH, SHARED_SKILLS_PATH, WORKSPACE_PATH, normalize_runtime_path
from yuxi.modules.workspace.usage_changes import workspace_mutation
from yuxi.shared.datetime import format_utc_datetime, utc_now

logger = logging.getLogger(__name__)

ENVIRONMENT_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
ENV_KEY_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
MAX_ENV_BYTES = 1024 * 1024
RESERVED_ENV_KEYS = frozenset({"YUXI_EXECUTION_ID", "YUXI_RUN_ID", "YUXI_UID"})
CONTAINER_NAME_PREFIX = "yuxi-sandbox-"
_INIT_PERSONAL_SKILLS = f"mkdir -p /home/user/.agents && ln -sT {PERSONAL_SKILLS_PATH} /home/user/.agents/skills"


class SandboxConflictError(SandboxError):
    """环境归属、挂载或容器状态冲突。"""

    status_code = 409


class SandboxCapacityError(SandboxError):
    """受管容器数量达到部署上限。"""

    status_code = 429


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
        self._capacity_lock = threading.Lock()
        self._active_execs: set[tuple[str, str]] = set()
        self.local_data_root = self._local_root(settings.data_mount)
        self.local_skill_root = self._local_skill_root(settings.skill_mount)
        self.host_data_root = self._host_root(settings.data_mount, settings.host_data_dir)
        self.host_skill_root = self._host_skill_root(settings.skill_mount, settings.host_skill_dir)
        # 数据槽位已有单 runner 约束；宿主路径使 Compose 与直接运行的身份一致。
        self.scope = hashlib.sha256(os.path.normpath(str(self.host_data_root)).encode()).hexdigest()[:24]
        identity = self.engine.image_identity(settings.image)
        self._verify_image(identity)
        self.image_id = identity["id"]

    def health(self) -> None:
        """确认 daemon 与启动时固定的镜像仍然可用。"""
        self.engine.ping()
        identity = self.engine.image_identity(self.image_id)
        if identity["id"] != self.image_id:
            raise SandboxError("sandbox 镜像 ID 已改变")

    def _prepare_temporary(self, process: ProcessSpec, ref: str, env: list[str]) -> dict:
        """一次性环境只挂载显式指定的工作目录，清理期限兜底回收启动前失联的容器。"""
        identity = process.identity
        uid = identity.uid
        safe_uid = workspace_uid_dirname(uid)
        mounts = []
        if process.mount is not None:
            local, host, _ = self._validated_workdir(safe_uid, process.mount)
            os.close(open_directory_fd(local, ("workspace",)))
            mounts.append({"Type": "bind", "Source": str(host), "Target": f"{WORKSPACE_PATH}/{process.mount}", "ReadOnly": False})
        network = self.settings.network if process.network == "default" else process.network
        config = self._runtime_config(mounts, network=network)
        with self._capacity_lock:
            if self.vm_stats()["active_vms"] >= self.settings.max_containers:
                raise SandboxCapacityError("容器并发已达到部署上限")
            config["Labels"] = {
                "yuxi.managed": "true",
                "yuxi.scope": self.scope,
                "yuxi.uid": safe_uid,
                "yuxi.purpose": "request",
                "yuxi.request_id": identity.command_id,
                "yuxi.expires_at": str(time.time() + process.timeout + 60),
            }
            with workspace_mutation(uid, data_root=self.local_data_root) if mounts else nullcontext():
                container_id = self.engine.create_container(name=self._container_name(identity.command_id), config=config)["Id"]
                try:
                    self.engine.start_container(container_id)
                    exec_id = self._create_exec(container_id, process, ref, env)
                except Exception:
                    self.engine.remove_container(container_id)
                    raise
        return {"backend": "container", "container_id": container_id, "exec_id": exec_id, "ref": ref}

    def prepare_managed(self, process: ProcessSpec, ref: str) -> dict:
        """在环境锁内确认挂载并分配 exec 句柄，不启动来宾进程。"""
        identity = process.identity
        uid = self._validate_uid(identity.uid)
        env = self._trusted_env(process.envs, uid=uid) if process.envs or identity.kind == "session" else []
        if identity.kind == "request":
            return self._prepare_temporary(process, ref, env)
        name = self._environment_name(uid, identity.environment_key)
        with self._environment_lock(name), workspace_mutation(uid, data_root=self.local_data_root):
            container_id = self._ensure_environment(uid, identity.environment_key, process.mount, name)
            exec_id = self._create_exec(container_id, process, ref, env)
        return {"backend": "container", "container_id": container_id, "exec_id": exec_id, "ref": ref}

    def _create_exec(self, container_id: str, process: ProcessSpec, ref: str, env: list[str]) -> str:
        """为已核实的容器准备同一份来宾启动参数。"""
        return self.engine.create_exec(
            container_id,
            cmd=guest_run_command(ref, argv=process.argv, timeout=process.timeout),
            env=[f"{GUEST_ENV_PREFIX}{entry}" for entry in env],
            workdir=self._container_cwd(process.cwd),
            user=f"{self.settings.run_uid}:{self.settings.run_gid}",
        )

    def execute_managed(
        self,
        process: ProcessSpec,
        resource: dict,
        observe: Callable[[bytes], None],
        before_start: Callable[[], bool],
        process_started: Callable[[int], None] | None = None,
    ) -> None:
        """执行已领取的 Docker exec，退出码由 probe_managed 独立核验。"""
        identity = process.identity
        container_id = resource["container_id"]
        key = (container_id, identity.command_id)
        with self._exec_lock:
            if key in self._active_execs or sum(current == container_id for current, _ in self._active_execs) >= self.settings.max_execs:
                raise SandboxCapacityError("同一环境的并发命令已达到上限")
            self._active_execs.add(key)
        try:
            with workspace_mutation(identity.uid, data_root=self.local_data_root) if process.mount else nullcontext():
                name = (
                    self._environment_name(identity.uid, identity.environment_key)
                    if identity.kind == "session"
                    else self._container_name(identity.command_id)
                )
                with self._environment_lock(name):
                    if self._managed_container(identity, resource) is None or not before_start():
                        return
                self.engine.start_exec(
                    resource["exec_id"],
                    read_timeout=process.timeout + 10,
                    output_budget=0,
                    deadline=time.monotonic() + process.timeout + 10,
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
        result = self._read_command_probe(resource["container_id"], resource["ref"], mode)
        if mode == "purge" or result.status == "running":
            return result
        # 原 exec 记录已清除时，来宾探针仍能核实进程组。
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
        if identity.kind == "request":
            # 独占容器可整体销毁，不依赖失联的 exec 回执。
            self.release_managed(identity, resource)
            return ProcessProbeResult("unknown")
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
        if resource is None:
            return
        if identity.kind == "request":
            if self._managed_container(identity, resource) is not None:
                self.engine.remove_container(resource["container_id"])
            return
        self.probe_managed(identity, resource, "purge")

    def _read_command_probe(self, container_id: str, ref: str, mode: str) -> ProcessProbeResult:
        """以固定的时间和输出预算读取来宾探针回执。"""
        exec_id = self.engine.create_exec(
            container_id,
            cmd=guest_probe_command(ref, mode),
            env=[],
            workdir="/tmp",
            user=f"{self.settings.run_uid}:{self.settings.run_gid}",
        )
        output, truncated = self.engine.start_exec(exec_id, read_timeout=5, output_budget=128, deadline=time.monotonic() + 5)
        if truncated:
            raise SandboxError("容器内命令状态超出探针限制")
        return parse_command_probe(output)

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
        if identity.kind == "request":
            if labels.get("yuxi.purpose") == "request" and labels.get("yuxi.request_id") == identity.command_id:
                return info
            raise SandboxConflictError("原一次性容器归属无法确认")
        if (
            labels.get("yuxi.purpose") == "session"
            and labels.get("yuxi.environment_key") == identity.environment_key
            and labels.get("yuxi.environment_name") == self._environment_name(identity.uid, identity.environment_key)
        ):
            return info
        raise SandboxConflictError("原命令容器归属无法确认")

    def active_workspace_uids(self, uids: list[str]) -> set[str]:
        """从 Docker 核对仍持有可写 Workspace 挂载的用户，包括保温期间。"""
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
        return {uid for uid in uids if workspace_uid_dirname(uid) in owners}

    def status(self, uid: str) -> dict:
        """状态只读取 runner 与数据库，不创建容器。"""
        with self.repository.connect() as connection:
            active_operations = self.repository.active_operation_count(connection, uid)
        safe_uid = workspace_uid_dirname(uid)
        busy = bool(active_operations)
        running = False
        last_active = None
        error = None
        for info in self.engine.list_containers(scope=self.scope):
            labels = info.get("Labels") or {}
            if labels.get("yuxi.uid") != safe_uid or "yuxi.expires_at" in labels:
                continue
            if str(info.get("State")).lower() != "running":
                error = "存在已停止的容器，下一次执行会创建新的会话环境"
                continue
            running = True
            active, observed = self._container_activity(info["Id"], labels)
            busy |= active
            if observed is not None and (last_active is None or observed > last_active):
                last_active = observed
        deadline = last_active + timedelta(seconds=self.settings.idle_seconds) if last_active and not busy else None
        return {
            "backend": "container",
            "scope": "session",
            "actions": {},
            "state": "running" if running else "not_created",
            "generation": 1,
            "error": error,
            "active_operations": active_operations,
            "busy": busy,
            "last_active_at": format_utc_datetime(last_active),
            "paused_at": None,
            "idle_timeout_seconds": self.settings.idle_seconds,
            "idle_deadline_at": format_utc_datetime(deadline),
            "server_time": format_utc_datetime(utc_now()),
        }

    def vm_stats(self) -> dict[str, int | str]:
        """统计当前部署运行中的容器和全部受管容器。"""
        containers = self.engine.list_containers(scope=self.scope)
        running = sum(str(item.get("State", "")).lower() == "running" for item in containers)
        return {"active_vms": running, "total_vms": len(containers), "scope": "deployment"}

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
            if self.vm_stats()["active_vms"] >= self.settings.max_containers:
                raise SandboxCapacityError("容器并发已达到部署上限")
            container_id = self.engine.create_container(name=name, config=config)["Id"]
            try:
                self.engine.start_container(container_id)
                exit_code = self.engine.run_probe(
                    container_id,
                    cmd=["/bin/sh", "-ec", _INIT_PERSONAL_SKILLS],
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
        if self._is_one_shot(labels):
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
    def _is_one_shot(labels: dict) -> bool:
        """用清扫期限识别一次性容器，包含升级前登记的容器。"""
        return labels.get("yuxi.purpose") != "session" and "yuxi.expires_at" in labels

    @staticmethod
    def _label_timestamp(labels: dict, key: str) -> float:
        """解析清扫时间标签，无效值按缺省时间处理。"""
        try:
            return float(labels.get(key) or 0)
        except (TypeError, ValueError):
            return 0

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
        target = f"{WORKSPACE_PATH}/{workdir}"
        if workdir and target != PERSONAL_SKILLS_PATH:
            _, host_workdir, workdir_identity = self._validated_workdir(safe_uid, workdir)
            source_identity.append(workdir_identity)
            mounts.append(
                {
                    "Type": "bind",
                    "Source": str(host_workdir),
                    "Target": target,
                    "ReadOnly": False,
                }
            )
        skill_mount = self._host_skills_for(safe_uid)
        if skill_mount is not None:
            host_skills, skill_identity = skill_mount
            source_identity.append(skill_identity)
            mounts.append({"Type": "bind", "Source": str(host_skills), "Target": SHARED_SKILLS_PATH, "ReadOnly": True})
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

    def _environment_lock(self, name: str) -> threading.Lock:
        """同一环境的创建与回收串行，空闲锁由弱引用自动释放。"""
        with self._lock_guard:
            lock = self._environment_locks.get(name)
            if lock is None:
                lock = threading.Lock()
                self._environment_locks[name] = lock
            return lock

    @staticmethod
    def _trusted_env(envs: dict[str, str], *, uid: str) -> list[str]:
        """过滤保留键并注入可信用户，执行标识由来宾进程设置。"""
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
        result.append(f"YUXI_UID={uid}")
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

    def _verify_image(self, identity: dict) -> None:
        """生产环境必须固定 digest，其他环境也要核对显式配置的 digest。"""
        expected = self.settings.image_digest
        if "@sha256:" in self.settings.image:
            expected = "sha256:" + self.settings.image.split("@sha256:", 1)[1]
        if not expected:
            if self.settings.environment == "production":
                raise SandboxError("生产环境必须固定 sandbox 镜像 digest")
            return
        if identity["id"] == expected:
            return
        for digest in identity.get("repo_digests") or []:
            if isinstance(digest, str) and digest.endswith(f"@{expected}"):
                return
        raise SandboxError("sandbox 镜像 digest 与配置不匹配")


__all__ = [
    "ContainerSandboxProvider",
    "SandboxCapacityError",
    "SandboxConflictError",
    "SandboxError",
    "SandboxValidationError",
]
