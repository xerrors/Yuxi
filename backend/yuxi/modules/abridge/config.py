"""aBridge 只使用部署提供的服务地址和公开来源。"""

import os
from dataclasses import dataclass

from pydantic import HttpUrl

from yuxi.shared.errors import StateConflictError


def _origin_from_env(key: str) -> str:
    """部署地址只接受 HTTP(S) 根地址，避免把凭据发到其他路径。"""
    raw = os.getenv(key, "").strip()
    if not raw:
        return ""
    url = HttpUrl(raw)
    if (
        url.username is not None
        or url.password is not None
        or url.path not in {None, "/"}
        or url.query is not None
        or url.fragment is not None
    ):
        raise ValueError(f"{key} 必须是不带账号、路径、查询和片段的 HTTP(S) 服务根地址")
    return str(url).rstrip("/")


def service_origin() -> str:
    """API、Worker 和 Runner 共用同一部署地址，Runner 无需加载身份签发配置。"""
    return _origin_from_env("ABRIDGE_URL")


@dataclass(frozen=True)
class AbridgeConfig:
    """内部请求发往服务地址，登录跳转和委托受众使用公开来源。"""

    service_origin: str
    public_origin: str
    provider_enabled: bool
    allow_insecure_http: bool = False

    @property
    def configured(self) -> bool:
        """设备查询和 MCP 共用部署就绪条件。"""
        return self.provider_enabled and bool(self.service_origin and self.public_origin)

    @classmethod
    def from_env(cls) -> "AbridgeConfig":
        """仅接受 HTTP(S) 根地址，缺失时保持集成不可用。"""
        try:
            return cls(
                service_origin=service_origin(),
                public_origin=_origin_from_env("ABRIDGE_PUBLIC_ORIGIN"),
                provider_enabled=os.getenv("YUXI_OIDC_PROVIDER_ENABLED", "false").lower() == "true",
                allow_insecure_http=os.getenv("ABRIDGE_ALLOW_INSECURE_HTTP") == "true",
            )
        except ValueError as exc:
            raise StateConflictError("aBridge 地址配置无效，请检查服务和公开根地址", code="abridge_invalid_configuration") from exc

    @property
    def browser_configured(self) -> bool:
        """来宾使用公开来源，只有部署显式允许时才能通过 HTTP 交接。"""
        return self.configured and (
            self.public_origin.startswith("https://") or (self.allow_insecure_http and self.public_origin.startswith("http://"))
        )

    @classmethod
    def for_browser(cls) -> "AbridgeConfig":
        """浏览器授权和恢复必须使用可用的公开来源。"""
        settings = cls.from_env()
        if not settings.browser_configured:
            raise StateConflictError("aBridge 需要可达的 HTTPS 来源；HTTP 部署需显式开启", code="abridge_managed_browser_invalid_origin")
        return settings
