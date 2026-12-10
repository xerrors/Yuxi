"""业务进程访问 Container Runner 的 HTTP 客户端与环境接口。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path

import httpx

from yuxi.infrastructure.filesystem import await_io
from yuxi.infrastructure.runtime_settings import get_int_env
from yuxi.modules.sandbox.repositories.environments import SandboxRepository
from yuxi.modules.workspace.paths import workspace_uid_dirname
from yuxi.shared.datetime import format_utc_datetime, utc_now
from yuxi.shared.errors import StateConflictError, UpstreamError


class SandboxRunnerClient:
    """通过窄 HTTP 契约访问持有 Docker socket 的独立 runner。"""

    def __init__(self, *, base_url: str | None = None, token: str | None = None):
        """地址与令牌只从部署配置取得，不接受模型输入。"""
        self.base_url = (base_url or os.environ.get("SANDBOX_RUNNER_URL", "http://sandbox-runner:8090")).rstrip("/")
        self.token = token if token is not None else os.environ.get("SANDBOX_RUNNER_TOKEN", "")

    def fetch_skills(self, *, uid: str, request_id: str, args: list[str]) -> dict:
        """专用 CLI 获取请求不创建业务 Run，也不接受任意 shell 命令。"""
        return self._json("POST", f"/v1/skill-fetches/{request_id}", timeout=390, payload={"uid": uid, "args": args})

    def verify_env(self, uid: str, expected: dict[str, str]) -> dict[str, bool]:
        """只发送期望摘要，读取固定探针的匹配结果。"""
        digests = {key: hashlib.sha256(value.encode()).hexdigest() for key, value in expected.items()}
        return self._json("POST", "/v1/environment-verifications", timeout=90, payload={"uid": uid, "digests": digests})

    def check_schedule_script(self, job_id: str, owner: str, payload: dict) -> dict:
        """把计划检查交给 runner 的一次性命令，不在业务进程启动容器。"""
        body = {
            "owner": owner,
            "script": payload["script"],
            "cursor": payload["cursor"],
            "scheduled_for": payload["scheduled_for"],
        }
        return self._json("POST", f"/v1/schedule-checks/{job_id}", timeout=40, payload=body)

    def list(self) -> list[dict]:
        """列出 runner 标记为受管的全部容器。"""
        payload = self._json("GET", "/v1/containers", timeout=15)
        containers = payload.get("containers") if isinstance(payload, dict) else None
        if not isinstance(containers, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("active"), bool) for item in containers
        ):
            raise UpstreamError("容器执行服务返回了无效的容器列表")
        return containers

    def workspace_mount_owners(self) -> set[str]:
        """读取持有挂载的用户目录名，不查询命令占用。"""
        payload = self._json("GET", "/v1/workspace-mount-owners", timeout=15)
        owners = payload.get("owners")
        if not isinstance(owners, list) or any(not isinstance(owner, str) or not owner for owner in owners):
            raise UpstreamError("容器执行服务返回了无效的工作区挂载归属")
        return set(owners)

    def stats(self) -> dict[str, int]:
        """读取受管容器计数。"""
        payload = self._json("GET", "/v1/stats", timeout=15)
        active = payload.get("active_containers")
        total = payload.get("total_containers")
        if not isinstance(active, int) or not isinstance(total, int) or active < 0 or total < active:
            raise UpstreamError("容器执行服务返回了无效的统计结果")
        return {"active_vms": active, "total_vms": total}

    def _json(
        self,
        method: str,
        path: str,
        *,
        timeout: int,
        payload: dict | None = None,
    ) -> dict:
        """只接受 JSON 对象，避免把协议错误当成执行成功。"""
        response = self._request(
            method,
            path,
            timeout=timeout,
            payload=payload,
        )
        if not response.content:
            return {}
        try:
            value = response.json()
        except json.JSONDecodeError as exc:
            raise UpstreamError("容器执行服务返回了无效 JSON") from exc
        if not isinstance(value, dict):
            raise UpstreamError("容器执行服务返回了无效结果")
        return value

    def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: int,
        payload: dict | None = None,
    ) -> httpx.Response:
        """统一认证、超时与错误分类，不把敏感请求体写进错误。"""
        if not self.token.strip():
            raise UpstreamError("SANDBOX_RUNNER_TOKEN 未配置")
        request_timeout = httpx.Timeout(
            connect=min(5, timeout),
            read=timeout,
            write=timeout,
            pool=10,
        )
        try:
            with httpx.Client(
                base_url=self.base_url,
                timeout=request_timeout,
                trust_env=False,
                headers={"Authorization": f"Bearer {self.token}"},
            ) as client:
                request_kwargs = {}
                if payload is not None:
                    request_kwargs["json"] = payload
                response = client.request(method, path, **request_kwargs)
        except httpx.TimeoutException as exc:
            raise UpstreamError("容器执行服务响应超时") from exc
        except httpx.HTTPError as exc:
            raise UpstreamError("容器执行服务不可用") from exc
        if response.status_code == 429:
            raise StateConflictError("容器执行并发已达上限，请稍后重试", code="sandbox_capacity")
        if response.status_code == 409:
            raise StateConflictError(self._error_detail(response, "容器状态冲突"), code="sandbox_conflict")
        if response.status_code in {401, 403}:
            raise UpstreamError("容器执行服务认证失败")
        if response.status_code >= 400:
            raise UpstreamError(self._error_detail(response, f"容器执行服务拒绝请求（HTTP {response.status_code}）"))
        return response

    @staticmethod
    def _error_detail(response: httpx.Response, fallback: str) -> str:
        """只返回 runner 的受控短消息，不回传请求或凭据。"""
        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError):
            return fallback
        detail = payload.get("detail") if isinstance(payload, dict) else None
        if isinstance(detail, str) and detail.strip():
            return detail.strip()[:300]
        return fallback


class ContainerSandboxClient:
    """业务进程通过 Runner 查询容器状态和发起专用请求。"""

    backend = "container"

    def __init__(self, client: SandboxRunnerClient | None = None, repository: SandboxRepository | None = None):
        """runner 持有 Docker socket，本进程只保存无状态 HTTP 客户端。"""
        self.client = client or SandboxRunnerClient()
        self.repository = repository or SandboxRepository()

    def status(self, uid: str) -> dict:
        """状态只读取 runner 与数据库，不创建容器。"""
        with self.repository.connect() as connection:
            runs = self.repository.active_runs(connection, uid)
            active_operations = self.repository.active_operation_count(connection, uid)
        containers: list[dict] = []
        error = None
        try:
            safe_uid = workspace_uid_dirname(uid)
            for item in self.client.list():
                labels = item.get("labels", {})
                if labels.get("yuxi.uid") == safe_uid and labels.get("yuxi.purpose") not in {
                    "skill-fetch",
                    "env-verify",
                    "scheduled-check",
                }:
                    containers.append(item)
            if any(item.get("state") != "running" for item in containers):
                error = "存在已停止的容器，下一次执行会创建新的会话环境"
        except Exception:
            error = "容器执行服务不可用，无法读取任务环境"
        running = [item for item in containers if item.get("state") == "running"]
        busy = bool(active_operations) or any(item["active"] for item in running)
        last_active = [item["last_active_at"] for item in running if item.get("last_active_at")]
        idle_deadlines = [item["idle_deadline_at"] for item in running if item.get("idle_deadline_at")]
        return {
            "backend": "container",
            "state": "running" if running else "not_created",
            "generation": 1,
            "error": error,
            "active_runs": [{key: run[key] for key in ("id", "thread_id", "turn_id", "status")} for run in runs],
            "active_operations": active_operations,
            "busy": busy,
            "last_active_at": max(last_active, default=None),
            "paused_at": None,
            "idle_timeout_seconds": get_int_env("SANDBOX_IDLE_SECONDS", 300),
            "idle_deadline_at": max(idle_deadlines, default=None) if not busy else None,
            "server_time": format_utc_datetime(utc_now()),
        }

    def active_workspace_uids(self, uids: list[str]) -> set[str]:
        """容器仍持有挂载时保留用量标记，包括保温期间。"""
        owners = self.client.workspace_mount_owners()
        return {uid for uid in uids if workspace_uid_dirname(uid) in owners}

    def rebuild(self, uid: str) -> dict:
        """容器按会话创建，没有可重建的用户级环境。"""
        raise StateConflictError("容器沙盒按会话创建，不支持重建", code="sandbox_ephemeral")

    def disk_usage(self, uid: str) -> dict:
        """没有持久 Home，磁盘事实由宿主 Workspace 拥有。"""
        raise UpstreamError("容器沙盒没有持久主目录，磁盘用量由宿主工作区管理")

    def verify_env(self, uid: str, expected: dict[str, str]) -> dict[str, bool]:
        """由独立容器探针验证新 Shell 实际收到的环境。"""
        return self.client.verify_env(uid, expected)

    async def fetch_skills(self, uid: str, home: str, args: list[str]) -> str:
        """等待专用获取容器清理，并返回完整的 CLI 输出。"""
        result = await await_io(asyncio.to_thread(self.client.fetch_skills, uid=uid, request_id=Path(home).name, args=args))
        if result.get("exit_code") != 0 or result.get("truncated") is not False or not isinstance(result.get("output"), str):
            raise ValueError("skills CLI 执行失败，请检查来源或稍后重试")
        return result["output"]

    def vm_stats(self) -> dict[str, int]:
        """把受管容器计数映射到系统概览的现有字段。"""
        return self.client.stats()


__all__ = ["ContainerSandboxClient", "SandboxRunnerClient"]
