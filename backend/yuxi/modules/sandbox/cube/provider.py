"""单节点用户 VM 的持久生命周期。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import uuid
from collections.abc import Callable
from contextlib import closing, nullcontext
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

import httpx

from yuxi.infrastructure.filesystem import open_directory_fd
from yuxi.infrastructure.runtime_settings import get_int_env, get_user_data_dir
from yuxi.modules.sandbox.browser import RunOwner, browser_identity
from yuxi.modules.sandbox.cube.adapter import USER, CubeAdapter, CubeInstanceNotFound, Environment
from yuxi.modules.sandbox.managed_process import (
    GUEST_ENV_PREFIX,
    CommandIdentity,
    ProcessProbeResult,
    guest_probe_command,
    guest_run_command,
    parse_command_probe,
)
from yuxi.modules.sandbox.provider import ProcessSpec
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.workspace.paths import ensure_user_workspace, get_user_skills_root_dir, user_workdir_host_dir, workspace_uid_dirname
from yuxi.modules.workspace.runtime_paths import SHARED_SKILLS_PATH, WORKSPACE_PATH
from yuxi.modules.workspace.usage_changes import workspace_mutation
from yuxi.shared.datetime import format_utc_datetime, utc_now
from yuxi.shared.errors import StateConflictError, UpstreamError

_TRANSITIONAL_STATES = {"creating", "rebuilding", "resuming", "pausing"}


def installation_id(sandbox_id: str) -> str:
    """登记和休眠检查共享同一安装标识，外部服务不接触 Cube 内部 ID。"""
    return hashlib.sha256(sandbox_id.encode()).hexdigest()


def _rebuild_token(uid: str, row: dict, observed: str | None) -> str | None:
    """仅正常运行与休眠可共用确认。失踪或中断需要重新确认，未知状态禁止删除。"""
    if observed in {"running", "paused"}:
        target = "available"
    elif observed is None:
        target = "missing"
    elif observed == "failed":
        target = row["state"]
    else:
        return None
    identity = [uid, target, row["generation"], row["sandbox_id"], row.get("operation_id")]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _environment_actions(uid: str, row: dict | None, observed: str | None, active_operations: int) -> dict:
    """启动和唤醒共用入口。只有运行中的原实例可接受浏览器绑定。"""
    if not row:
        return {"start": {"enabled": True}, "browser": {"enabled": True}, "browser_viewer": {"enabled": True}}
    actions = {}
    if observed in {"running", "paused"}:
        actions["disk_usage"] = {"enabled": True}
        actions["browser"] = {"enabled": True}
        actions["browser_viewer"] = {"enabled": True}
        # 恢复回执可能丢失。控制面已运行但本地仍记为休眠时，显式启动可核准原实例。
        if observed == "paused" or row["state"] == "paused":
            actions["start"] = {"enabled": True}
        else:
            actions["browser"]["token"] = browser_identity(uid, row["generation"], row["sandbox_id"])
    if active_operations:
        actions["rebuild"] = {"enabled": False, "reason": "仍有操作正在使用环境，请等待执行和清理完成"}
    elif observed in _TRANSITIONAL_STATES:
        actions["rebuild"] = {"enabled": False, "reason": "环境状态正在变化，请稍后重试"}
    elif token := _rebuild_token(uid, row, observed):
        actions["rebuild"] = {"enabled": True, "token": token}
    else:
        actions["rebuild"] = {"enabled": False, "reason": "尚未确认环境状态，请刷新后重试"}
    return actions


class CubeSandboxProvider:
    """管理用户 VM 生命周期，并为 Runner 提供进程执行和探测。"""

    backend = "cube"
    maintenance_interval_seconds = 30

    def __init__(
        self,
        adapter: CubeAdapter | None = None,
        repository: SandboxRepository | None = None,
        *,
        pause_checks: tuple[Callable[[str], bool], ...] = (),
    ):
        """装配真实执行与持久边界。"""
        self.adapter = adapter or CubeAdapter()
        self.repository = repository or SandboxRepository()
        self.pause_checks = pause_checks

    def prepare_managed(self, process: ProcessSpec, ref: str) -> dict:
        """按用户准备持久 VM 并绑定代次；此时尚无用户进程。"""
        identity = process.identity
        if identity.kind == "session":
            user_workdir_host_dir(identity.uid, process.mount)
        with self.repository.user_lock(identity.uid) as connection:
            generation, environment = self._ensure(connection, identity.uid)
        return {"backend": "cube", "generation": generation, "cube_id": environment.sandbox_id, "ref": ref}

    def execute_managed(
        self,
        process: ProcessSpec,
        resource: dict,
        observe: Callable[[bytes], None],
        before_start: Callable[[], bool],
        process_started: Callable[[int], None],
    ) -> int | None:
        """按原 VM 代次使用普通账号，envd 发起前调用 Runner 的领取函数。"""
        environment = self._managed_environment(process.identity, resource)
        if environment is None:
            return None
        executable, *arguments = guest_run_command(
            resource["ref"], argv=process.argv, timeout=process.timeout, new_posix_session=process.identity.kind == "request"
        )
        exit_code = None
        with closing(
            self.adapter.stream_guest_program(
                environment,
                user=USER,
                command=executable,
                arguments=arguments,
                cwd=process.cwd,
                envs={f"{GUEST_ENV_PREFIX}{key}": value for key, value in process.envs.items()},
                timeout=process.timeout + 10,
                before_start=before_start,
            )
        ) as events:
            for event in events:
                if "start" in event:
                    process_started(event["start"]["pid"])
                data = event.get("data", {})
                for channel in ("stdout", "stderr"):
                    if channel in data:
                        observe(data[channel])
                if "end" in event:
                    exit_code = event["end"]["exitCode"]
        return exit_code

    def probe_managed(self, identity: CommandIdentity, resource: dict, mode: str) -> ProcessProbeResult:
        """在原 VM 中请求停止或回读进程事实，代次改变后不触达新 VM。"""
        environment = self._managed_environment(identity, resource)
        if environment is None:
            return ProcessProbeResult("unknown")
        return self._probe(environment, resource["ref"], mode, resource.get("pgid"))

    def _probe(self, environment: Environment, ref: str, mode: str, pgid: int | None) -> ProcessProbeResult:
        """以原句柄核对会话命令或内部操作的来宾回执。"""
        executable, *arguments = guest_probe_command(ref, mode, pgid)
        try:
            code, output = self.adapter.run_guest_program(environment, user=USER, command=executable, arguments=arguments, timeout=5)
        except CubeInstanceNotFound:
            # 控制面确认原 VM 已删除，命令没有可回收的进程，退出结果仍未知。
            return ProcessProbeResult("unknown")
        if code != 0:
            raise UpstreamError("Cube 命令状态无法确认")
        return parse_command_probe(output)

    def isolate_managed(self, identity: CommandIdentity, resource: dict) -> ProcessProbeResult:
        """保留个人 VM；无法确认原进程已停时继续持有清理责任。"""
        result = self.probe_managed(identity, resource, "force")
        if result.status == "running":
            return ProcessProbeResult("unknown", cleanup_pending=True)
        return result

    def release_managed(self, identity: CommandIdentity, resource: dict | None) -> None:
        """清理本次临时回执；Cube 环境按用户生命周期保留。"""
        if resource is not None:
            self.probe_managed(identity, resource, "purge")

    def record_command_release(self, connection, uid: str, resource: dict, observed_at: datetime) -> None:
        """在命令结算事务中记录原 Cube 实例的活动。"""
        if resource.get("backend") == self.backend:
            self.repository.update_activity(connection, uid, resource["generation"], resource["cube_id"], observed_at)

    def _managed_environment(self, identity: CommandIdentity, resource: dict) -> Environment | None:
        """核对持久代次和执行节点实例 ID，复用的用户 VM 不接受旧句柄。"""
        if (
            resource.get("backend") != "cube"
            or type(resource.get("generation")) is not int
            or not re.fullmatch(r"[0-9a-f]{32}", resource["ref"])
        ):
            raise StateConflictError("原命令 VM 引用无效", code="sandbox_changed")
        with self.repository.connect() as connection:
            row = self.repository.environment(connection, identity.uid)
        if row is None or row["generation"] != resource["generation"] or row["sandbox_id"] != resource["cube_id"]:
            return None
        return self._reference(row)

    def health(self) -> None:
        """启动 readiness 同时核对 Cube 配置、控制面、模板和真实数据代理。"""
        self._mount_roots()
        self.adapter.health()

    def vm_stats(self) -> dict[str, int | str]:
        """读取执行节点 VM 计数，Cube 适配器拥有远端查询。"""
        return {**self.adapter.vm_stats(), "scope": "node"}

    def start_environment(self, uid: str) -> tuple[int, str]:
        """本人显式启动和首次执行共用创建、恢复逻辑，不依赖外部服务。"""
        with self.repository.user_lock(uid, wait=False) as connection:
            if connection is None:
                raise StateConflictError("环境正在操作，请重试", code="sandbox_busy")
            generation, environment = self._ensure(connection, uid)
            return generation, environment.sandbox_id

    def restore_external_session(self, uid: str, *, expected: tuple[int, str], owner: RunOwner | None, online: bool) -> bool:
        """只恢复原实例，锁内启用休眠保护。返回是否还需进入来宾核对绑定。"""
        if not self.pause_checks:
            raise StateConflictError("当前运行环境缺少休眠检查，无法保护外部会话", code="sandbox_service_unsupported")
        with self.repository.user_lock(uid, wait=False) as connection:
            if connection is None:
                raise StateConflictError("环境正在操作，请重试", code="sandbox_busy")
            row = self.repository.environment(connection, uid)
            if row is None or (row["generation"], row["sandbox_id"]) != expected:
                raise StateConflictError("环境状态已改变，请重试", code="sandbox_changed")
            self._require_run_owner(connection, uid, owner)
            reuse = online and row["state"] == "running" and not row["error"]
            if not reuse:
                self._resume(connection, uid, row, owner)
            # 在线复用同样受保护。巡检必须在同一用户锁内确认外部会话已经结束。
            self.repository.require_pause_check(connection, uid)
            return not reuse

    def run_guest_program(
        self,
        uid: str,
        generation: int,
        *,
        user: str,
        command: str,
        arguments: list[str],
        timeout: float,
        stdin_data: bytes | None = None,
        touch_idle: bool = False,
        owner: RunOwner | None = None,
    ) -> tuple[int, bytes]:
        """在已运行的目标 VM 执行受信程序。不登记模型命令，也不创建或唤醒实例；只有显式成功才延长空闲计时。"""
        with self.repository.user_lock(uid, wait=False) as connection:
            if connection is None:
                raise StateConflictError("环境正在操作，请重试", code="sandbox_busy")
            row = self.repository.environment(connection, uid)
            if row is None or row["generation"] != generation or row["state"] != "running" or not row["sandbox_id"]:
                raise StateConflictError("环境状态已改变，请重试", code="sandbox_changed")
            require_owner = partial(self._require_run_owner, connection, uid, owner)
            require_owner()
            exit_code, output = self._execute_guest_program(
                self._reference(row),
                user=user,
                command=command,
                arguments=arguments,
                timeout=timeout,
                stdin_data=stdin_data,
                before_start=require_owner,
            )
            if touch_idle and exit_code == 0:
                row["last_active_at"] = utc_now()
                self.repository.save_environment(connection, row)
            return exit_code, output

    def _execute_guest_program(self, environment: Environment, **options) -> tuple[int, bytes]:
        """统一屏蔽来宾传输错误中的地址、凭据与原始输出。"""
        try:
            return self.adapter.run_guest_program(environment, **options)
        except (OSError, RuntimeError, ValueError, httpx.HTTPError):
            raise UpstreamError("Cube 来宾程序执行未确认", code="sandbox_service_unavailable") from None

    def running_environment(self, uid: str, expected: tuple[int, str]) -> Environment:
        """只读取仍在运行的原实例，休眠、重建或换代均使旧连接失效。"""
        with self.repository.connect() as connection:
            row = self.repository.environment(connection, uid)
        if row is None or (row["generation"], row["sandbox_id"]) != expected or row["state"] != "running":
            raise StateConflictError("环境状态已改变，请重试", code="sandbox_changed")
        return self._reference(row)

    def run_on_running_instance(
        self,
        uid: str,
        expected: tuple[int, str],
        *,
        user: str,
        command: str,
        arguments: list[str],
        timeout: float,
        stdin_data: bytes | None = None,
        touch_idle: bool = False,
    ) -> tuple[int, bytes]:
        """观看期间不长期持有环境锁。只在原实例上执行，操作前后均核对代次。"""
        check_instance = partial(self.running_environment, uid, expected)
        result = self._execute_guest_program(
            check_instance(),
            user=user,
            command=command,
            arguments=arguments,
            timeout=timeout,
            stdin_data=stdin_data,
            before_start=check_instance,
        )
        if touch_idle and result[0] == 0:
            with self.repository.connect() as connection:
                if not self.repository.touch_running_environment(connection, uid, expected):
                    raise StateConflictError("环境状态已改变，请重试", code="sandbox_changed")
        else:
            check_instance()
        return result

    def _live_state(self, row: dict) -> str | None:
        """只有控制面确认原实例已删除才返回空，失联时禁止据此重建。"""
        try:
            return self.adapter.state(self._reference(row)).lower()
        except CubeInstanceNotFound:
            return None
        except Exception as exc:
            raise UpstreamError("沙盒服务暂不可用，请稍后重试") from exc

    def _observed_state(self, row: dict | None, *, interrupted: bool) -> str | None:
        """状态展示与重建确认使用同一控制面事实，空值只表示已确认删除。"""
        if not row:
            return "not_created"
        if row["state"] in _TRANSITIONAL_STATES and interrupted:
            return "failed"
        if row["state"] in {"running", "paused"}:
            return self._live_state(row)
        return row["state"]

    def status(self, uid: str) -> dict:
        """查询状态不触碰 connect，因此不唤醒 VM。"""
        with self.repository.connect() as connection:
            row = self.repository.environment(connection, uid)
            active_operations = self.repository.active_operation_count(connection, uid)
        interrupted = False
        if row and row["state"] in _TRANSITIONAL_STATES:
            with self.repository.user_lock(uid, wait=False) as connection:
                if connection is not None:
                    row = self.repository.environment(connection, uid)
                    interrupted = bool(row and row["state"] in _TRANSITIONAL_STATES)
        observed = self._observed_state(row, interrupted=interrupted)
        state = "failed" if observed is None else observed
        error = row["error"] if row else None
        if interrupted:
            error = "上次环境操作已中断，请核对执行节点后重建"
        elif observed is None:
            error = "原运行环境已不存在，请确认后重建"
        busy = bool(active_operations) or state in _TRANSITIONAL_STATES
        idle_seconds = get_int_env("SANDBOX_IDLE_SECONDS", 300)
        deadline = (
            row["last_active_at"] + timedelta(seconds=idle_seconds) if row and state == "running" and not busy and not error else None
        )
        return {
            "backend": self.backend,
            "state": state,
            "generation": row["generation"] if row else 0,
            "error": error,
            "scope": "user",
            "actions": _environment_actions(uid, row, observed, active_operations),
            "active_operations": active_operations,
            "busy": busy,
            "last_active_at": format_utc_datetime(row["last_active_at"]) if row else None,
            "paused_at": format_utc_datetime(row["paused_at"]) if row and state == row["state"] == "paused" else None,
            "idle_timeout_seconds": idle_seconds,
            "idle_deadline_at": format_utc_datetime(deadline),
            "server_time": format_utc_datetime(utc_now()),
        }

    def active_workspace_uids(self, uids: list[str]) -> set[str]:
        """按持久环境状态识别尚未确认休眠的 Workspace 写入者。"""
        return self.repository.active_workspace_uids(uids)

    def rebuild(self, uid: str, *, rebuild_token: str) -> dict:
        """空闲时替换 VM，宿主 Workspace 与 Skills 不参与删除。"""
        with self.repository.user_lock(uid) as connection:
            if self.repository.active_operation_count(connection, uid):
                raise StateConflictError("仍有操作正在使用环境，请先停止并等待清理完成", code="sandbox_busy")
            row = self.repository.environment(connection, uid)
            observed = self._observed_state(row, interrupted=True)
            if not row or not rebuild_token or rebuild_token != _rebuild_token(uid, row, observed):
                raise StateConflictError("运行环境已改变，请刷新后重新确认", code="sandbox_changed")
            self._require_projection(uid)
            if observed is not None:
                row["state"] = "rebuilding"
                self.repository.save_environment(connection, row)
                try:
                    if row["sandbox_id"]:
                        self.adapter.destroy(self._reference(row))
                    else:
                        # 控制面曾断连，先核对该操作的真实实例，避免重复创建。
                        for sandbox_id in self.adapter.find_created(row["operation_id"]):
                            self.adapter.destroy(Environment(sandbox_id, "", row["envd_token"]))
                except Exception as exc:
                    self._failed(connection, row, exc)
                    raise UpstreamError("旧环境删除未确认，重建未继续") from exc
            self._create(connection, uid, generation=row["generation"] + 1)
        return self.status(uid)

    def _ensure(self, connection, uid: str) -> tuple[int, Environment]:
        """调用方持有用户锁。只有普通启动和命令执行可以创建新实例。"""
        row = self.repository.environment(connection, uid)
        if row is None:
            self._require_projection(uid)
            return 1, self._create(connection, uid, generation=1)
        return self._resume(connection, uid, row, None)

    def _resume(self, connection, uid: str, row: dict, owner: RunOwner | None) -> tuple[int, Environment]:
        """复用锁内读取的原实例，控制面查询后、唤醒前再核验执行租约。"""
        if row["state"] not in {"running", "paused"}:
            raise StateConflictError("环境操作未完成或已失败，请核对后在设置中显式重建", code="sandbox_unavailable")
        environment = self._reference(row)
        try:
            # 0.9 恢复中断时详情可持续返回 503，只有显式 connect 能让上游核对原实例。
            state = "paused" if row["state"] == "paused" else self.adapter.state(environment)
            self._require_run_owner(connection, uid, owner)
            if state not in {"running", "paused"}:
                raise RuntimeError("Cube 实例未就绪")
            with workspace_mutation(uid) if state == "paused" else nullcontext():
                if state == "paused":
                    row["state"] = "resuming"
                    self.repository.save_environment(connection, row)
                    self.adapter.resume(environment)
                row.update(state="running", last_active_at=utc_now(), paused_at=None, error=None)
                self.repository.save_environment(connection, row)
            return row["generation"], environment
        except StateConflictError:
            raise
        except Exception as exc:
            self._failed(connection, row, exc)
            raise UpstreamError("原用户环境无法恢复；不会自动创建空环境") from exc

    @staticmethod
    def _mount_roots() -> tuple[str, str]:
        """默认使用一键安装节点的共享目录。"""
        roots = (
            os.getenv("CUBE_NODE_USER_DATA_DIR", "/data/shared/yuxi/threads"),
            os.getenv("CUBE_NODE_SKILL_PROJECTION_DIR", "/data/shared/yuxi/skill-projections"),
        )
        if not all(root and Path(root).is_absolute() for root in roots):
            raise RuntimeError("Cube 节点的用户文件与 Skill 投影根必须配置为绝对路径")
        return roots

    @staticmethod
    def _require_projection(uid: str) -> None:
        """投影由应用进程准备，Runner 在删除旧实例前只核对挂载来源。"""
        root = get_user_skills_root_dir(uid)
        if root.is_symlink() or not root.is_dir():
            raise UpstreamError("技能投影目录不可用，请核对共享挂载")

    def _create(self, connection, uid: str, *, generation: int) -> Environment:
        """先持久化操作身份，再创建并在初始化前保存实例引用。"""
        safe_uid = workspace_uid_dirname(uid)
        ensure_user_workspace(uid)
        roots = self._mount_roots()
        mounts = [
            {"hostPath": f"{roots[0]}/shared/{safe_uid}/workspace", "mountPath": WORKSPACE_PATH, "readOnly": False},
            {"hostPath": f"{roots[1]}/{safe_uid}", "mountPath": SHARED_SKILLS_PATH, "readOnly": True},
        ]
        row = dict(
            uid=uid,
            generation=generation,
            sandbox_id=None,
            traffic_token="",
            envd_token=secrets.token_urlsafe(32),
            state="creating",
            operation_id=uuid.uuid4().hex,
            last_active_at=utc_now(),
            paused_at=None,
            error=None,
        )
        with workspace_mutation(uid):
            # 镜像中的 ~/.agents/skills 链接在首次安装前就要有可写的目标目录。
            personal_parts = ("shared", safe_uid, "workspace", "agents", "skills")
            os.close(open_directory_fd(get_user_data_dir(), personal_parts, create=True))
            self.repository.save_environment(connection, row)

            def created(reference):
                """Cube 返回实例即落盘，初始化失败也可显式回收。"""
                row.update(sandbox_id=reference.sandbox_id, traffic_token=reference.traffic_token)
                self.repository.save_environment(connection, row)

            try:
                environment = self.adapter.create(
                    mounts=mounts,
                    metadata={"yuxi-uid": safe_uid, "yuxi-operation": row["operation_id"], "yuxi-generation": str(generation)},
                    envd_token=row["envd_token"],
                    on_created=created,
                )
                row.update(state="running", last_active_at=utc_now())
                self.repository.save_environment(connection, row)
                return environment
            except Exception as exc:
                self._failed(connection, row, exc)
                raise UpstreamError("运行环境创建失败，请联系管理员检查 Cube 节点后重建环境", code="sandbox_create_failed") from exc

    def _require_run_owner(self, connection, uid: str, owner: RunOwner | None) -> None:
        """只在 Worker 操作时核对 Run 和执行者，独立用户操作沿用其授权入口。"""
        if owner is not None:
            self.repository.require_run_owner(connection, uid, owner.run_id, owner.worker_id)

    def _failed(self, connection, row, exc) -> None:
        """仅保存脱敏诊断，不把上游响应凭据写入业务错误。"""
        state = {"resuming": "paused", "pausing": "running"}.get(row["state"], row["state"])
        if state not in {"running", "paused"}:
            state = "failed"
        row.update(state=state, error=f"{type(exc).__name__}: Cube 操作失败，请核对执行节点")
        self.repository.save_environment(connection, row)

    @staticmethod
    def _reference(row: dict) -> Environment:
        """控制凭据只在执行侧装配。"""
        return Environment(row["sandbox_id"], row["traffic_token"], row["envd_token"])

    def maintain_environments(self) -> None:
        """仅对没有执行或清理责任的环境尝试休眠。"""
        failures = 0
        idle_timeout = timedelta(seconds=get_int_env("SANDBOX_IDLE_SECONDS", 300))
        idle_before = utc_now() - idle_timeout
        for candidate in self.repository.idle_candidates(idle_before):
            uid = candidate["uid"]
            with self.repository.user_lock(uid, wait=False) as connection:
                if connection is None:
                    continue
                # 先读操作占用，再读实例时间；已结清命令的活动时间必须可见。
                if self.repository.active_operation_count(connection, uid):
                    continue
                row = self.repository.environment(connection, uid)
                if (
                    row is None
                    or row["state"] != "running"
                    or row["generation"] != candidate["generation"]
                    or row["last_active_at"] > idle_before
                ):
                    continue
                environment = self._reference(row)
                try:
                    # 保持用户锁直到暂停完成，避免新请求使用检查前的在线状态。
                    if row["pause_check_required"]:
                        if not self.pause_checks:
                            raise RuntimeError("外部会话需要的休眠检查未配置")
                        installation = installation_id(environment.sandbox_id)
                        if any(not check(installation) for check in self.pause_checks):
                            continue
                except (OSError, RuntimeError, ValueError, httpx.HTTPError):
                    failures += 1
                    continue
                if not self.repository.begin_idle_pause(connection, row, idle_before):
                    continue
                row["state"] = "pausing"
                try:
                    paused = self.adapter.pause(environment)
                    row.update(state="paused", paused_at=utc_now() if paused else None, error=None)
                    self.repository.save_environment(connection, row)
                except Exception as exc:
                    self._failed(connection, row, exc)
                    failures += 1
        if failures:
            raise UpstreamError(f"环境维护未完成：{failures} 项，请核对执行节点")
