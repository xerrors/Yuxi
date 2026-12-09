"""单节点用户 VM 的持久生命周期。模型命令和独立来宾操作分两路进入。"""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import shlex
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import closing, nullcontext, suppress
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Literal

import httpx

from yuxi.infrastructure.filesystem import await_io
from yuxi.infrastructure.runtime_settings import get_int_env
from yuxi.modules.agents.repositories.environment import AgentEnvRepository
from yuxi.modules.sandbox.context import sandbox_run_owner
from yuxi.modules.sandbox.cube.adapter import USER, CubeAdapter, CubeInstanceNotFound, Environment
from yuxi.modules.sandbox.environment import validate_cube_configuration
from yuxi.modules.sandbox.managed_process import (
    GUEST_ENV_PREFIX,
    CommandIdentity,
    CommandRequest,
    ProcessProbeResult,
    guest_probe_command,
    guest_run_command,
    parse_command_probe,
)
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.workspace.paths import ensure_user_workspace, get_user_skills_root_dir, user_workdir_host_dir, workspace_uid_dirname
from yuxi.modules.workspace.runtime_paths import SHARED_SKILLS_PATH, WORKSPACE_PATH, runtime_workdir_path
from yuxi.modules.workspace.usage_changes import workspace_mutation
from yuxi.shared.datetime import format_utc_datetime, utc_now
from yuxi.shared.errors import StateConflictError, UpstreamError

_TRANSITIONAL_STATES = {"creating", "rebuilding", "resuming", "pausing"}


class CubeSandboxProvider:
    """PostgreSQL 拥有用户 VM，进程内只保留无状态客户端。

    模型命令走 prepare_managed 到 release_managed，登记在 session_commands。
    磁盘、环境变量、skills 和隔离命令走 _run_internal_operation，登记在 sandbox_commands。
    """

    backend = "cube"
    maintenance_interval_seconds = 30

    def __init__(self, adapter: CubeAdapter | None = None, repository: SandboxRepository | None = None):
        """装配真实执行与持久边界。"""
        self.adapter = adapter or CubeAdapter()
        self.repository = repository or SandboxRepository()

    def prepare_managed(self, request: CommandRequest, ref: str) -> dict:
        """按用户准备持久 VM 并绑定代次；此时尚无用户进程。"""
        identity = request.identity
        user_workdir_host_dir(identity.uid, request.workdir)
        with self.repository.user_lock(identity.uid) as connection:
            environment = self._ensure(connection, identity.uid)
            row = self.repository.environment(connection, identity.uid)
        return {"backend": "cube", "generation": row["generation"], "cube_id": environment.sandbox_id, "ref": ref}

    def execute_managed(
        self,
        request: CommandRequest,
        resource: dict,
        observe: Callable[[bytes], None],
        before_start: Callable[[], bool],
        process_started: Callable[[int], None],
    ) -> int | None:
        """按原 VM 代次使用普通账号，envd 发起前调用 Runner 的领取函数。"""
        environment = self._managed_environment(request.identity, resource)
        if environment is None:
            return None
        executable, *arguments = guest_run_command(resource["ref"], argv=request.argv, timeout=request.timeout)
        exit_code = None
        with closing(
            self.adapter.stream_guest_program(
                environment,
                user=USER,
                command=executable,
                arguments=arguments,
                cwd=runtime_workdir_path(request.workdir),
                envs={f"{GUEST_ENV_PREFIX}{key}": value for key, value in request.envs.items()},
                timeout=request.timeout + 10,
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
        executable, *arguments = guest_probe_command(resource["ref"], mode, resource.get("pgid"))
        try:
            code, output = self.adapter.run_guest_program(environment, user=USER, command=executable, arguments=arguments, timeout=5)
        except CubeInstanceNotFound:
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

    def health(self) -> dict:
        """启动 readiness 同时核对 Cube 配置、控制面、模板和真实数据代理。"""
        validate_cube_configuration()
        return self.adapter.health()

    def vm_stats(self) -> dict[str, int]:
        """读取执行节点 VM 计数，Cube 适配器拥有远端查询。"""
        return self.adapter.vm_stats()

    def get(self, uid: str) -> Environment:
        """显式创建或恢复用户原实例，不静默替换损坏环境。"""
        with self.repository.user_lock(uid) as connection:
            return self._ensure(connection, uid)

    def prepare_instance(self, uid: str, *, expected: tuple[int, str] | None = None) -> tuple[int, str]:
        """核对预期实例和执行租约后创建或唤醒 VM，只返回代次与实例 ID。"""
        with self.repository.user_lock(uid, wait=False) as connection:
            if connection is None:
                raise StateConflictError("环境正在操作，请重试", code="sandbox_busy")
            if expected is not None:
                row = self.repository.environment(connection, uid)
                if row is None or (row["generation"], row["sandbox_id"]) != expected:
                    raise StateConflictError("环境状态已改变，请重试", code="sandbox_changed")
            self._require_run_owner(connection, uid)
            environment = self._ensure(connection, uid)
            return self.repository.environment(connection, uid)["generation"], environment.sandbox_id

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
    ) -> tuple[int, bytes]:
        """在已运行的目标 VM 执行受信程序。不登记模型命令，也不创建或唤醒实例；只有显式成功才延长空闲计时。"""
        with self.repository.user_lock(uid, wait=False) as connection:
            if connection is None:
                raise StateConflictError("环境正在操作，请重试", code="sandbox_busy")
            row = self.repository.environment(connection, uid)
            if row is None or row["generation"] != generation or row["state"] != "running" or not row["sandbox_id"]:
                raise StateConflictError("环境状态已改变，请重试", code="sandbox_changed")
            require_owner = partial(self._require_run_owner, connection, uid)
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

    def run_on_running_instance(
        self,
        uid: str,
        expected: tuple[int, str],
        *,
        user: str,
        command: str,
        arguments: list[str],
        timeout: float,
        stdin_data: bytes,
        touch_idle: bool,
    ) -> tuple[int, bytes]:
        """在固定代次/实例上执行有界内部命令；前后复核，不持生命周期锁、不创建或唤醒 VM。"""
        with self.repository.connect() as connection:
            check_instance = partial(self._browser_view_environment, connection, uid, expected)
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
                if not self.repository.touch_running_environment(connection, uid, expected):
                    raise StateConflictError("环境状态已改变，请重试", code="sandbox_changed")
            else:
                check_instance()
            return result

    def browser_view_endpoint(self, uid: str, *, expected: tuple[int, str]) -> dict:
        """仅向后端返回预期运行实例的私有查看端点，不创建或恢复环境。"""
        with self.repository.connect() as connection:
            environment = self._browser_view_environment(connection, uid, expected)
            try:
                endpoint = self.adapter.browser_view_endpoint(environment)
            except (OSError, RuntimeError, ValueError, httpx.HTTPError):
                raise UpstreamError("浏览器查看服务暂时不可用", code="browser_view_unavailable") from None
            self._browser_view_environment(connection, uid, expected)
            return endpoint

    def status(self, uid: str) -> dict:
        """查询状态不触碰 connect，因此不唤醒 VM。"""
        with self.repository.connect() as connection:
            row = self.repository.environment(connection, uid)
            runs = self.repository.active_runs(connection, uid)
            active_operations = self.repository.active_operation_count(connection, uid)
        state = row["state"] if row else "not_created"
        error = row["error"] if row else None
        if row and state in _TRANSITIONAL_STATES:
            # 拿不到锁说明过渡操作仍在其他进程进行，保持原状态；拿到锁仍是过渡态说明
            # 操作进程已中断。这里只改响应不落库，持久失败由 _ensure 的显式拒绝和 rebuild 承担。
            with self.repository.user_lock(uid, wait=False) as connection:
                if connection is not None:
                    row = self.repository.environment(connection, uid)
                    if row and row["state"] in _TRANSITIONAL_STATES:
                        state, error = "failed", "上次环境操作已中断，请核对执行节点后重建"
                    else:
                        state, error = (row["state"], row["error"]) if row else ("not_created", None)
        rebuild_required = state == "failed"
        if row and row["sandbox_id"] and state in {"running", "paused"}:
            try:
                state = self.adapter.state(self._reference(row)).lower()
            except Exception:
                state, error = "failed", "暂时无法读取 Cube 实例状态，请检查执行节点后刷新"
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
            "rebuild_required": rebuild_required,
            "active_runs": [{key: run[key] for key in ("id", "thread_id", "turn_id", "status")} for run in runs],
            "active_operations": active_operations,
            "busy": busy,
            "last_active_at": format_utc_datetime(row["last_active_at"]) if row else None,
            "paused_at": format_utc_datetime(row["paused_at"]) if row and state == row["state"] == "paused" else None,
            "idle_timeout_seconds": idle_seconds,
            "idle_deadline_at": format_utc_datetime(deadline) if deadline is not None else None,
            "server_time": format_utc_datetime(utc_now()),
        }

    def active_workspace_uids(self, uids: list[str]) -> set[str]:
        """按持久环境状态识别尚未确认休眠的 Workspace 写入者。"""
        return self.repository.active_workspace_uids(uids)

    def rebuild(self, uid: str, *, failed_generation: int | None = None) -> dict:
        """空闲时替换 VM，宿主 Workspace 与 Skills 不参与删除。"""
        with self.repository.user_lock(uid) as connection:
            if self.repository.active_operation_count(connection, uid):
                raise StateConflictError("仍有操作正在使用环境，请先停止并等待清理完成", code="sandbox_busy")
            row = self.repository.environment(connection, uid)
            if failed_generation is not None and (
                not row or row["generation"] != failed_generation or row["state"] not in _TRANSITIONAL_STATES | {"failed"}
            ):
                raise StateConflictError("原故障环境已改变，请刷新状态", code="sandbox_changed")
            if row:
                row["state"] = "rebuilding"
                self.repository.save_environment(connection, row)
                try:
                    if row["sandbox_id"]:
                        self.adapter.destroy(self._reference(row))
                    else:
                        # 控制面曾断连，先核对该操作的真实实例，避免重复创建。
                        for instance in self.adapter.find_created(row["operation_id"]):
                            sandbox_id = instance.get("sandboxID") or instance.get("sandboxId") or instance.get("sandbox_id")
                            if not sandbox_id:
                                raise RuntimeError("Cube 实例身份缺失")
                            self.adapter.destroy(Environment(sandbox_id, "", row["envd_token"]))
                except Exception as exc:
                    self._failed(connection, row, exc)
                    raise UpstreamError("旧环境删除未确认，重建未继续") from exc
            self._create(connection, uid, generation=row["generation"] + 1 if row else 1)
        return self.status(uid)

    def _ensure(self, connection, uid: str) -> Environment:
        """在用户锁内核对已登记实例，只对首次使用执行创建。"""
        row = self.repository.environment(connection, uid)
        if row is None:
            return self._create(connection, uid, generation=1)
        if row["state"] not in {"running", "paused"}:
            raise StateConflictError("环境操作未完成或已失败，请核对后在设置中显式重建", code="sandbox_unavailable")
        environment = self._reference(row)
        try:
            state = self.adapter.state(environment).lower()
            self._require_run_owner(connection, uid)
            if state not in {"running", "paused"}:
                raise RuntimeError("Cube 实例未就绪")
            needs_marker = state == "paused" or row["state"] == "paused"
            with workspace_mutation(uid) if needs_marker else nullcontext():
                if state == "paused":
                    row["state"] = "resuming"
                    self.repository.save_environment(connection, row)
                    self.adapter.connect(environment).close()
                    if self.adapter.state(environment).lower() != "running":
                        raise RuntimeError("Cube 未确认原实例已恢复")
                row.update(state="running", last_active_at=utc_now(), paused_at=None, error=None)
                self.repository.save_environment(connection, row)
            return environment
        except StateConflictError:
            raise
        except Exception as exc:
            self._failed(connection, row, exc)
            raise UpstreamError("原运行环境暂时无法恢复，请稍后重试", code="sandbox_resume_unconfirmed") from exc

    def _create(self, connection, uid: str, *, generation: int) -> Environment:
        """先持久化操作身份，再创建并在初始化前保存实例引用。"""
        safe_uid = workspace_uid_dirname(uid)
        ensure_user_workspace(uid)
        get_user_skills_root_dir(uid).mkdir(parents=True, exist_ok=True)
        roots = [os.environ.get(name, "") for name in ("CUBE_NODE_USER_DATA_DIR", "CUBE_NODE_SKILL_PROJECTION_DIR")]
        if not all(root and Path(root).is_absolute() for root in roots):
            raise RuntimeError("Cube 节点的用户文件与 Skill 投影根必须配置为绝对路径")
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
            self._require_run_owner(connection, uid)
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

    def _require_run_owner(self, connection, uid: str) -> None:
        """调用来自 Worker 时复核可信 Run 上下文，独立用户操作沿用其授权入口。"""
        if owner := sandbox_run_owner.get():
            self.repository.require_run_owner(connection, uid, *owner)

    def _browser_view_environment(self, connection, uid: str, expected: tuple[int, str]) -> Environment:
        """查看操作只能使用仍在运行的已授权实例。"""
        row = self.repository.environment(connection, uid)
        if row is None or (row["generation"], row["sandbox_id"]) != expected or row["state"] != "running":
            raise StateConflictError("环境状态已改变，请重试", code="sandbox_changed")
        self._require_run_owner(connection, uid)
        return self._reference(row)

    def _execute_guest_program(self, environment: Environment, **options) -> tuple[int, bytes]:
        """执行来宾命令并隐藏传输层的凭据与内部诊断。"""
        try:
            return self.adapter.run_guest_program(environment, **options)
        except (OSError, RuntimeError, ValueError, httpx.HTTPError):
            raise UpstreamError("Cube 来宾程序执行未确认", code="sandbox_service_unavailable") from None

    def _failed(self, connection, row, exc) -> None:
        """仅保存脱敏诊断，不把 SDK 响应凭据写入业务错误。"""
        state = {"resuming": "paused", "pausing": "running"}.get(row["state"], row["state"])
        if state not in {"running", "paused"}:
            state = "failed"
        row.update(state=state, error=f"{type(exc).__name__}: Cube 操作失败，请核对执行节点")
        self.repository.save_environment(connection, row)

    @staticmethod
    def _reference(row: dict) -> Environment:
        """控制凭据只在执行侧装配。"""
        return Environment(row["sandbox_id"], row["traffic_token"], row["envd_token"])

    def disk_usage(self, uid: str) -> dict:
        """通过可恢复的内部操作读取主目录所在磁盘。"""
        code = (
            "import os; s=os.statvfs('/home/user'); print(s.f_blocks*s.f_frsize, (s.f_blocks-s.f_bfree)*s.f_frsize, s.f_bavail*s.f_frsize)"
        )
        output, exit_code, truncated = self._run_internal_operation(
            uid,
            ["/usr/bin/python3", "-c", code],
            "/home/user",
            timeout=10,
            kind="file",
            load_user_env=False,
            output_budget=256,
        )
        if exit_code != 0 or truncated:
            raise UpstreamError("磁盘用量读取失败，请重试")
        try:
            total, used, available = map(int, output.split())
            if total <= 0 or used < 0 or available < 0 or used + available > total:
                raise ValueError("invalid disk usage")
        except ValueError as exc:
            raise UpstreamError("磁盘用量读取失败，请重试") from exc
        return {"used_bytes": used, "available_bytes": available}

    def verify_env(self, uid: str, expected: dict[str, str]) -> dict[str, bool]:
        """在新登录 Shell 核对环境值，密钥只通过 stdin 传入。"""
        stdin = json.dumps(expected, ensure_ascii=False).encode()
        code = f"""import json
import os
import sys

expected = json.loads(sys.stdin.buffer.read({len(stdin)}))
matches = {{key: os.environ.get(key) == value for key, value in expected.items()}}
print(json.dumps(matches))
"""
        output, exit_code, truncated = self._run_internal_operation(
            uid,
            ["/bin/bash", "-lc", shlex.join(["/usr/bin/python3", "-I", "-c", code])],
            WORKSPACE_PATH,
            30,
            kind="process",
            load_user_env=True,
            stdin_data=stdin,
        )
        if exit_code != 0 or truncated:
            raise RuntimeError("验证命令未正常完成")
        return json.loads(output)

    async def fetch_skills(self, uid: str, home: str, args: list[str], *, timeout: int = 300) -> str:
        """在用户 VM 运行 Skills CLI，取消后等本次进程组清理。"""
        workspace = shlex.quote(f"{home}/workspace")
        command = f"mkdir -p {workspace} && cd {workspace} && HOME={shlex.quote(home)} {shlex.join(args)}"
        cancelled = threading.Event()
        task = asyncio.create_task(
            asyncio.to_thread(
                self._run_internal_operation,
                uid,
                ["/bin/bash", "-lc", command],
                WORKSPACE_PATH,
                timeout,
                cancelled,
                kind="process",
                load_user_env=True,
            )
        )
        try:
            output, exit_code, _ = await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled.set()
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not task.cancelled():
                task.exception()
            raise
        except Exception as exc:
            raise ValueError("skills CLI 执行失败，请检查来源或稍后重试") from exc
        if exit_code != 0:
            raise ValueError("skills CLI 执行失败，请检查来源或稍后重试")
        return output

    async def run_isolated_command(
        self,
        *,
        uid: str,
        argv: list[str],
        timeout: int,
        output_budget: int,
        before_start: Callable[[], None],
    ) -> tuple[str, int, bool]:
        """在 VM 的临时目录原样执行 argv。调用方负责授权，取消时等待回收。"""
        cancelled = threading.Event()

        def require_start() -> None:
            """调用方在准备 VM 前和发送启动请求前复核同一份授权。"""
            if not cancelled.is_set():
                before_start()
            if cancelled.is_set():
                raise StateConflictError("命令在启动前已取消")

        def execute() -> tuple[str, int, bool]:
            """在同一线程调用同步授权和 Cube 传输。"""
            require_start()
            return self._run_internal_operation(
                uid,
                argv,
                "/tmp",
                timeout,
                cancelled,
                kind="process",
                load_user_env=False,
                output_budget=output_budget,
                before_start=require_start,
            )

        execution = asyncio.create_task(asyncio.to_thread(execute))
        try:
            return await asyncio.shield(execution)
        except asyncio.CancelledError:
            cancelled.set()
            with suppress(Exception):
                await await_io(execution)
            raise

    def _run_internal_operation(
        self,
        uid: str,
        argv: list[str],
        cwd: str,
        timeout: int,
        cancelled: threading.Event | None = None,
        *,
        kind: Literal["file", "process"],
        load_user_env: bool,
        stdin_data: bytes | None = None,
        output_budget: int | None = None,
        before_start: Callable[[], None] | None = None,
    ) -> tuple[str, int, bool]:
        """登记并执行平台指定的 argv，保留进程组以便取消和恢复。

        before_start 在环境准备之后、来宾进程之前运行，默认不改变磁盘、环境和 skills。
        """
        cancelled = cancelled or threading.Event()
        command_id = uuid.uuid4().hex
        with self.repository.user_lock(uid) as connection:
            environment = self._ensure(connection, uid)
            generation = self.repository.environment(connection, uid)["generation"]
            self.repository.add_command(
                connection,
                {
                    "id": command_id,
                    "uid": uid,
                    "generation": generation,
                    "kind": kind,
                    "deadline": utc_now() + timedelta(seconds=timeout + 60),
                },
            )
        budget = output_budget if output_budget is not None else get_int_env("SANDBOX_MAX_OUTPUT_BYTES", 262144)
        output = bytearray()
        truncated = False
        cleanup_confirmed = False
        exit_code = None
        pgid = None
        stream_finished = threading.Event()

        def stop():
            """超时或取消只终止本次命令组。"""
            cancelled.set()
            try:
                self.adapter.cancel_internal_command(environment, pgid, command_id)
            except Exception:
                self.repository.mark_cleanup(uid, command_id)

        def watch():
            """同时响应超时和协程取消，命令流阻塞也能发送终止信号。"""
            deadline = time.monotonic() + timeout
            while not stream_finished.wait(0.1):
                if cancelled.is_set() or time.monotonic() >= deadline:
                    stop()
                    return

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            envs = AgentEnvRepository.load_for_sync_runtime(uid) if load_user_env else {}
            if cancelled.is_set():
                raise StateConflictError("命令在启动前已取消")
            for event in self.adapter.stream_internal_command(
                environment, argv, cwd, command_id, envs, timeout=timeout, stdin_data=stdin_data, before_start=before_start
            ):
                if "start" in event:
                    pgid = event["start"]["pid"]
                    self.repository.command_started(command_id, pgid)
                if cancelled.is_set():
                    break
                data = event.get("data", {})
                for channel in ("stdout", "stderr"):
                    if channel in data:
                        raw = data[channel]
                        remaining = max(0, budget - len(output))
                        output.extend(raw[:remaining])
                        truncated |= len(raw) > remaining
                if "end" in event:
                    exit_code = event["end"]["exitCode"]
                    stream_finished.set()
                    watcher.join()
                    self.adapter.cancel_internal_command(environment, pgid, command_id, terminal_confirmed=True)
                    cleanup_confirmed = True
            if exit_code is None and not cancelled.is_set():
                raise RuntimeError("命令未取得可靠终态")
        finally:
            stream_finished.set()
            watcher.join()
            if not cleanup_confirmed:
                try:
                    self.adapter.cancel_internal_command(environment, pgid, command_id)
                    cleanup_confirmed = True
                except Exception:
                    self.repository.mark_cleanup(uid, command_id)
            if cleanup_confirmed:
                self.repository.finish_command(uid, command_id)

        return output.decode("utf-8", errors="replace"), 143 if exit_code is None else exit_code, truncated

    def maintain_environments(self) -> None:
        """清理失联句柄，再暂停所有使用者均空闲的环境。"""
        failures = []
        for command in self.repository.stale_commands():
            try:
                self._cleanup_command(command["uid"], command["id"])
            except Exception as exc:
                failures.append(exc)
        idle_timeout = timedelta(seconds=get_int_env("SANDBOX_IDLE_SECONDS", 300))
        idle_before = utc_now() - idle_timeout
        for candidate in self.repository.environments():
            if candidate["state"] != "running" or candidate["last_active_at"] > idle_before:
                continue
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
                    if self._vm_service_in_use(environment):
                        continue
                except (OSError, RuntimeError, ValueError, httpx.HTTPError) as exc:
                    failures.append(exc)
                    continue
                row["state"] = "pausing"
                self.repository.save_environment(connection, row)
                try:
                    paused = self.adapter.pause(environment)
                    row.update(state="paused", paused_at=utc_now() if paused else None, error=None)
                    self.repository.save_environment(connection, row)
                except Exception as exc:
                    self._failed(connection, row, exc)
                    failures.append(exc)
        if failures:
            raise UpstreamError(f"环境维护未完成：{len(failures)} 项，请核对执行节点")

    def _cleanup_command(self, uid: str, command_id: str) -> None:
        """以持久句柄核对代次；目标环境已更替时移除不再可作用的句柄。"""
        with self.repository.user_lock(uid) as connection:
            current = self.repository.command(connection, uid, command_id)
            if current is None:
                return
            row = self.repository.environment(connection, uid)
            # 重建先销毁旧 VM。代次已更替时，原句柄只需删除。
            if row is not None and row["generation"] == current["generation"]:
                self.adapter.cancel_internal_command(self._reference(row), current["pgid"], command_id)
            self.repository.remove_command(connection, uid, command_id)

    def _vm_service_in_use(self, environment: Environment) -> bool:
        """查询镜像发布的忙闲入口，探针故障时由巡检保留运行状态。"""
        status_path = "/usr/local/libexec/yuxi/vm-service-status"
        try:
            # 已发布但断开的链接仍要视为探针故障。
            code, _ = self.adapter.run_guest_program(
                environment, user="root", command="/usr/bin/test", arguments=["-e", status_path, "-o", "-L", status_path], timeout=5
            )
            if code == 1:
                return False
            if code != 0:
                raise RuntimeError("Cube VM 内服务占用入口检查失败")

            code, output = self.adapter.run_guest_program(
                environment,
                user="root",
                command=status_path,
                arguments=[],
                timeout=5,
            )
        except StateConflictError as exc:
            # 节点已暂停原实例时，继续走现有休眠状态核对。
            if exc.code == "sandbox_changed":
                return False
            raise
        if code != 0 or output not in (b"busy\n", b"idle\n"):
            raise ValueError("Cube VM 内服务占用状态无效")
        return output == b"busy\n"
