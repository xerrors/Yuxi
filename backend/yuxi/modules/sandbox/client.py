"""API 和 Worker 使用的沙盒业务接口，连接与凭据只来自部署配置。"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from collections import deque
from itertools import batched
from pathlib import Path
from urllib.parse import urlencode

import httpx
from pydantic import ValidationError
from websockets.asyncio.client import connect

from yuxi.infrastructure.filesystem import await_io
from yuxi.modules.sandbox import skills
from yuxi.modules.sandbox.browser import BrowserInstance, BrowserRequest
from yuxi.modules.sandbox.timeouts import BROWSER_START, BROWSER_STATUS, DISK_USAGE, SCHEDULE_CHECK, SKILL_FETCH, VERIFY_ENV, VIEWER_START
from yuxi.modules.sandbox.viewer import BrowserStatus, ConnectionState, connect_viewer
from yuxi.modules.schedules.check_transport import SCHEDULE_CHECK_ROUTE
from yuxi.modules.workspace.paths import get_user_skills_root_dir
from yuxi.shared.errors import StateConflictError, UpstreamError

_VIEWER = "/v1/browser-viewer"

# Runner 的 503 可能来自代理、节点或进程，只有以下业务码允许穿过 API。
_SERVICE_ERRORS = {
    "sandbox_create_failed": "运行环境创建失败，请联系管理员检查执行节点后重建环境",
    "sandbox_service_unavailable": "无法确认运行环境内的服务状态，请稍后重试",
}


class SandboxClient:
    """所有操作通过 Runner 执行，除启动和重建外，取消时关闭正在等待的 HTTP 请求。"""

    def __init__(self, *, base_url: str | None = None, token: str | None = None):
        """内部令牌与服务地址不可来自用户输入或模型参数。"""
        self._url = base_url or os.environ.get("SANDBOX_RUNNER_URL", "http://sandbox-runner:8090")
        self._token = (token if token is not None else os.environ.get("SANDBOX_RUNNER_TOKEN", "")).strip()

    @staticmethod
    async def _prepare_mount(uid: str) -> None:
        """首次执行前提供空挂载点。Runner 只读，技能内容仍由授权投影流程更新。"""
        root = get_user_skills_root_dir(uid)
        try:
            await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
        except OSError:
            raise UpstreamError("技能投影目录不可用，请核对共享挂载") from None

    async def prepare_command(self, uid: str) -> None:
        """登记对话命令前，确认 Runner 可以接手并准备用户目录。"""
        await self.require_ready()
        await self._prepare_mount(uid)

    async def require_ready(self) -> None:
        """新命令登记前核实同一 Runner 地址、令牌与消费能力。"""
        if (await self._request("GET", "/v1/ready", timeout=2)).get("ok") is not True:
            raise UpstreamError("沙盒命令执行器未就绪")

    async def status(self, uid: str) -> dict:
        """只读取本人环境状态，不唤醒。"""
        return await self._request("GET", "/v1/environment", params={"uid": uid})

    async def start(self, uid: str) -> dict:
        """在创建或恢复持久环境前准备用户挂载目录。"""
        return await await_io(self._submit(uid, "/v1/environment/start", payload={"uid": uid}, timeout=180))

    async def rebuild(self, uid: str, *, rebuild_token: str) -> dict:
        """重建会替换持久资源，调用方取消时也要等待请求结束。"""
        payload = {"uid": uid, "rebuild_token": rebuild_token}
        return await await_io(self._submit(uid, "/v1/environment/rebuild", payload=payload, timeout=180))

    async def disk_usage(self, uid: str) -> dict:
        """显式查询主目录磁盘用量，允许唤醒。"""
        result = await self._submit(uid, "/v1/environment/disk-usage", payload={"uid": uid}, timeout=DISK_USAGE.http)
        return _counts(result, "used_bytes", "available_bytes")

    async def vm_stats(self) -> dict[str, int | str]:
        """读取实例计数，不把连接或协议故障当成零台。"""
        try:
            data = await self._request("GET", "/v1/stats")
            stats = _counts(data, "active_vms", "total_vms")
            if stats["active_vms"] > stats["total_vms"] or data.get("scope") not in ("node", "deployment"):
                raise UpstreamError("沙盒服务返回的统计结果无效")
        except UpstreamError as exc:
            raise UpstreamError("运行环境统计暂不可用，请重试") from exc
        return {**stats, "scope": data["scope"]}

    async def active_workspace_uids(self, uids: list[str]) -> set[str]:
        """挂载尚未释放时必须继续扫描相应的 Workspace。"""
        owners = (await self._request("POST", "/v1/workspace-mount-owners", payload={"uids": uids})).get("uids")
        if not isinstance(owners, list) or any(not isinstance(uid, str) for uid in owners) or not set(owners).issubset(uids):
            raise UpstreamError("沙盒服务返回的挂载归属无效")
        return set(owners)

    async def verify_env(self, uid: str, expected: dict[str, str]) -> dict[str, bool]:
        """期望值只发送摘要，Runner 自行读取已保存的环境。"""
        digests = {key: hashlib.sha256(value.encode()).hexdigest() for key, value in expected.items()}
        matches = await self._submit(
            uid, "/v1/environment-verifications", payload={"uid": uid, "digests": digests}, timeout=VERIFY_ENV.http
        )
        if matches.keys() != expected.keys() or any(type(value) is not bool for value in matches.values()):
            raise UpstreamError("沙盒服务返回的环境验证结果无效")
        return matches

    async def search_skills(self, uid: str, query: str) -> list[dict[str, str]]:
        """搜索只接收一个关键字，返回已解析的来源和名称。"""
        async with skills.request_workspace(uid) as request_id:
            output = await self._skills(uid, request_id, {"action": "search", "query": query})
        return skills.parse_search_skills(output)

    async def list_skills(self, uid: str, source: str) -> list[dict[str, str]]:
        """列举已获准的来源中的技能。"""
        async with skills.request_workspace(uid) as request_id:
            output = await self._skills(uid, request_id, {"action": "list", "source": source})
        available = skills.parse_available_skills(output)
        if not available:
            raise ValueError("未发现可安装的 skills")
        return available

    async def download_skills(self, uid: str, source: str, targets: dict[str, Path]) -> dict[str, str]:
        """按名称下载到调用方分配的草稿目录，逐项返回失败，保留成功包。"""
        errors = {}
        batches = deque(dict(batch) for batch in batched(targets.items(), skills.BATCH_SIZE))
        while batches:
            batch = batches.popleft()
            async with skills.request_workspace(uid) as request_id:
                failure = None
                try:
                    await self._skills(uid, request_id, {"action": "download", "source": source, "names": list(batch)})
                except ValueError as exc:
                    failure = exc
                missing = await skills.copy_packages(uid, request_id, batch)

            # 单个远端文件缺失会中止整批，尚未生成的包单独取一次。
            if len(batch) > 1 and isinstance(failure, skills.SkillFileUnavailable):
                batches.extend({name: batch[name]} for name in missing)
            elif failure:
                errors.update(dict.fromkeys(missing, "CLI 安装失败"))
            else:
                errors.update(missing)
        return errors

    async def _skills(self, uid: str, request_id: str, operation: dict) -> str:
        result = await self._submit(
            uid, f"/v1/skill-fetches/{request_id}", payload={"uid": uid, "operation": operation}, timeout=SKILL_FETCH.http
        )
        return skills.cli_output(result)

    async def schedule_check(
        self, *, uid: str, check_job_id: str, worker_id: str, script: str, scheduled_for: str
    ) -> tuple[str, int, bool]:
        """提交已登记的脚本，Runner 按作业租约确认用户与脚本摘要。"""
        if re.fullmatch(r"[0-9a-f]{32}", check_job_id) is None:
            raise ValueError("计划检查编号非法")
        result = await self._submit(
            uid,
            SCHEDULE_CHECK_ROUTE.format(job_id=check_job_id),
            payload={"owner": worker_id, "script": script, "scheduled_for": scheduled_for},
            timeout=SCHEDULE_CHECK.http,
        )
        output, exit_code, truncated = result.get("output"), result.get("exit_code"), result.get("truncated")
        if not isinstance(output, str) or type(exit_code) is not int or type(truncated) is not bool:
            raise UpstreamError("沙盒返回了无效检查结果")
        return output, exit_code, truncated

    async def viewer_status(self, uid: str) -> BrowserStatus:
        """只读查询，不创建或恢复用户环境。"""
        data = await self._request("GET", _VIEWER, params={"uid": uid})
        try:
            return BrowserStatus.model_validate(data)
        except ValidationError:
            raise UpstreamError("沙盒浏览器状态无效") from None

    async def start_viewer_browser(self, uid: str) -> BrowserStatus:
        """只有显式启动可创建或唤醒沙盒，已有浏览器复用原窗口。"""
        await self.start(uid)
        data = await self._request("POST", _VIEWER + "/start", payload={"uid": uid}, timeout=VIEWER_START.http)
        if data != {"status": "ready"}:
            raise UpstreamError("沙盒浏览器尚未就绪")
        return BrowserStatus(status="ready")

    async def set_viewer_input(self, uid: str, state: ConnectionState) -> ConnectionState:
        """必须由 Runner 确认原连接已切换到目标状态。"""
        data = await self._request("POST", _VIEWER + "/control", payload={"uid": uid, **state.model_dump()})
        try:
            if ConnectionState.model_validate(data) == state:
                return state
        except ValidationError:
            pass
        raise UpstreamError("未能确认浏览器输入状态")

    def open_viewer(self, uid: str) -> connect:
        """只连接部署指定的 Runner，私有地址和凭据始终留在 Runner。"""
        self._check_token()
        url = httpx.URL(self._url)
        scheme = {"http": "ws", "https": "wss"}[url.scheme]
        base = str(url.copy_with(scheme=scheme)).rstrip("/")
        return connect_viewer(f"{base}{_VIEWER}/view?{urlencode({'uid': uid})}", self._token)

    async def inspect_browser(self, uid: str) -> BrowserInstance | None:
        """后端不支持时返回业务冲突，尚无实例时返回空。查询不访问来宾。"""
        result = await self._request("GET", "/v1/browser", params={"uid": uid})
        if "instance" in result and result["instance"] is None:
            return None
        return _instance(result)

    async def restore_browser(self, target: BrowserRequest, *, online: bool) -> dict | None:
        """只恢复已核对的安装。Runner 在锁内确认仍在线时不读取来宾。"""
        result = await self._request("POST", "/v1/browser/restore", payload={**target.model_dump(), "online": online}, timeout=180)
        if online and "guest" in result and result["guest"] is None:
            return None
        if not isinstance(result.get("guest"), dict):
            raise UpstreamError("浏览器客户端未确认操作结果", code="sandbox_service_unavailable")
        return result["guest"]

    async def browser_status(self, target: BrowserRequest) -> dict:
        """核验客户端安装与当前绑定，不刷新环境空闲时间。"""
        return await self._request("POST", "/v1/browser/status", payload=target.model_dump(), timeout=BROWSER_STATUS.http)

    async def start_browser(self, target: BrowserRequest, handoff: dict) -> dict:
        """委托 Runner 通过来宾专用标准输入传递启动票据。"""
        return await self._request(
            "POST", "/v1/browser/start", payload={**target.model_dump(), "handoff": handoff}, timeout=BROWSER_START.http
        )

    async def _submit(self, uid: str, path: str, *, payload: dict, timeout: int) -> dict:
        """统一准备执行环境。只读查询和已绑定来宾的探测不经过这里。"""
        await self._prepare_mount(uid)
        return await self._request("POST", path, payload=payload, timeout=timeout)

    def _check_token(self) -> None:
        if len(self._token) < 16 or not self._token.isascii():
            raise UpstreamError("沙盒服务认证未配置")

    async def _request(self, method: str, path: str, *, payload: dict | None = None, params: dict | None = None, timeout: int = 15) -> dict:
        """统一鉴权和受控错误，不记录参数或回显故障响应体。"""
        if not path.startswith("/v1/"):
            raise ValueError("Runner 请求必须使用内部路由")
        self._check_token()
        try:
            async with httpx.AsyncClient(
                base_url=self._url,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=httpx.Timeout(timeout, connect=5),
                trust_env=False,
            ) as client:
                response = await client.request(method, path, json=payload, params=params)
        except httpx.HTTPError:
            raise UpstreamError("沙盒服务暂不可用，请稍后重试") from None
        if response.status_code == 429:
            raise StateConflictError("沙盒执行并发已达上限，请稍后重试", code="sandbox_capacity")
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code == 503 and isinstance(data, dict):
            code = data.get("code")
            if isinstance(code, str) and code in _SERVICE_ERRORS:
                raise UpstreamError(_SERVICE_ERRORS[code], code=code)
        if not response.is_success and response.status_code != 409:
            raise UpstreamError("沙盒服务暂不可用，请稍后重试")
        if not isinstance(data, dict):
            raise UpstreamError("沙盒服务返回了无效结果")
        if response.status_code == 409:
            detail = data.get("detail")
            code = data.get("code")
            raise StateConflictError(
                detail[:300] if isinstance(detail, str) else "沙盒状态冲突", code=code if isinstance(code, str) else "sandbox_conflict"
            )
        return data


def _counts(result: dict, *keys: str) -> dict[str, int]:
    """拒绝缺失、负数或使用布尔值代替计数的故障响应。"""
    if any(type(result.get(key)) is not int or result[key] < 0 for key in keys):
        raise UpstreamError("沙盒服务返回的统计结果无效")
    return {key: result[key] for key in keys}


def _instance(result: dict) -> BrowserInstance:
    """只接受 Runner 签发的浏览器实例标识。"""
    try:
        return BrowserInstance.model_validate(result.get("instance"))
    except ValidationError:
        raise UpstreamError("沙盒服务返回的浏览器身份无效") from None
