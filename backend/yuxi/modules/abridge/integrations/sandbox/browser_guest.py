"""aBridge 客户端的绑定校验与私有交接协议。"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from yuxi.shared.errors import StateConflictError, UpstreamError

if TYPE_CHECKING:
    from yuxi.modules.abridge.client.browser_enrollment import BrowserBinding
    from yuxi.modules.abridge.config import AbridgeConfig
    from yuxi.modules.abridge.services.personal_browser import BrowserOpen
    from yuxi.modules.sandbox.browser import BrowserRequest
    from yuxi.modules.sandbox.client import SandboxClient


class Handoff(BaseModel):
    """只允许浏览器客户端识别的交接字段，票据只进入专用账号的 stdin。"""

    model_config = ConfigDict(extra="forbid")
    browser_origin: str = Field(min_length=1, max_length=2048)
    device_id: str = Field(min_length=1, max_length=256)
    revision: int = Field(strict=True, ge=1)
    bootstrap_token: str | None = Field(default=None, min_length=1, max_length=8192, repr=False)
    http_confirmed_origin: str | None = Field(default=None, max_length=2048)


class BrowserGuestStatus(BaseModel):
    """客户端回读的本地绑定及扩展连接状态。"""

    status: Literal["unbound", "bound", "running"]
    browser_origin: str | None = None
    device_id: str | None = Field(default=None, min_length=1)
    revision: int | None = Field(default=None, strict=True, ge=1)
    connected: bool = Field(default=False, strict=True)

    def matches(self, binding: BrowserBinding | BrowserOpen, settings: AbridgeConfig) -> bool:
        """核对客户端绑定的来源、设备及授权版本。"""
        return self.status != "unbound" and (self.browser_origin, self.device_id, self.revision) == (
            settings.public_origin,
            binding.device_id,
            binding.revision,
        )

    def requires_replacement(self, binding: BrowserBinding | None, settings: AbridgeConfig, installation: str) -> bool:
        """登记时先拒绝来源、设备或版本冲突，再判断原安装是否需要换绑。"""
        if self.status != "unbound" and (
            self.browser_origin != settings.public_origin
            or binding is None
            or self.device_id != binding.device_id
            or self.revision is None
            or self.revision > binding.revision
        ):
            raise StateConflictError("浏览器绑定与 aBridge 登记不一致，请核对设备归属", code="abridge_managed_browser_binding_changed")
        return binding is not None and (
            binding.installation_id != installation or (binding.key_issued and not self.matches(binding, settings))
        )


async def restore_browser(client: SandboxClient, target: BrowserRequest, *, online: bool) -> BrowserGuestStatus | None:
    """在线快路径由 Runner 确认，其余情况核对本地绑定。"""
    payload = await client.restore_browser(target, online=online)
    return verified_status(payload) if payload is not None else None


async def browser_status(client: SandboxClient, target: BrowserRequest) -> BrowserGuestStatus:
    """核对客户端的本地绑定和连接状态。"""
    return verified_status(await client.browser_status(target))


async def start_browser(
    client: SandboxClient, target: BrowserRequest, settings: AbridgeConfig, binding: BrowserBinding | BrowserOpen, *, token: str | None
) -> BrowserGuestStatus:
    """经专用账号的 stdin 启动先前确认过的客户端，不向普通命令暴露票据。"""
    handoff = Handoff(
        browser_origin=settings.public_origin,
        device_id=binding.device_id,
        revision=binding.revision,
        bootstrap_token=token,
        http_confirmed_origin=settings.public_origin if settings.public_origin.startswith("http://") else None,
    )
    return verified_status(await client.start_browser(target, handoff.model_dump(exclude_none=True)))


def verified_status(payload: dict | bytes) -> BrowserGuestStatus:
    """客户端必须明确报告未绑定或返回完整的登记事实。"""
    try:
        status = (
            BrowserGuestStatus.model_validate_json(payload) if isinstance(payload, bytes) else BrowserGuestStatus.model_validate(payload)
        )
        if status.status == "unbound" or (status.browser_origin and status.device_id and status.revision is not None):
            return status
    except ValueError:
        pass
    raise UpstreamError("浏览器客户端未确认操作结果", code="sandbox_service_unavailable")
