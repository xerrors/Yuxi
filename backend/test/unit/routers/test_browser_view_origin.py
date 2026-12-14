"""查看握手来源与 HTTP CORS 允许列表共用同一配置归属。"""

import pytest

from yuxi.api.routers.extensions.devices import _browser_view_origin_allowed


class _Headers:
    """只实现来源读取，避免构造真实 WebSocket 连接。"""

    def __init__(self, *origins: str):
        self._origins = list(origins)

    def getlist(self, name: str) -> list[str]:
        assert name == "origin"
        return self._origins


def _websocket(*origins: str):
    return type("WebSocket", (), {"headers": _Headers(*origins)})()


def test_default_development_origin_is_allowed(monkeypatch):
    """默认部署下开发来源必须能握手，否则面板在默认配置中完全不可用。"""
    monkeypatch.delenv("YUXI_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("YUXI_PUBLIC_URL", raising=False)
    monkeypatch.setenv("YUXI_ENV", "development")

    assert _browser_view_origin_allowed(_websocket("http://localhost:5173")) is True


def test_foreign_origin_is_rejected(monkeypatch):
    """未配置的来源不能借握手建立查看通道。"""
    monkeypatch.delenv("YUXI_CORS_ORIGINS", raising=False)
    monkeypatch.delenv("YUXI_PUBLIC_URL", raising=False)
    monkeypatch.setenv("YUXI_ENV", "development")

    assert _browser_view_origin_allowed(_websocket("https://evil.example")) is False


def test_configured_public_origin_is_allowed(monkeypatch):
    """生产部署只信任显式 CORS 来源与公开站点来源。"""
    monkeypatch.setenv("YUXI_CORS_ORIGINS", "https://console.example")
    monkeypatch.setenv("YUXI_PUBLIC_URL", "https://yuxi.example")
    monkeypatch.setenv("YUXI_ENV", "production")

    assert _browser_view_origin_allowed(_websocket("https://yuxi.example")) is True
    assert _browser_view_origin_allowed(_websocket("https://console.example")) is True
    assert _browser_view_origin_allowed(_websocket("http://localhost:5173")) is False


@pytest.mark.parametrize("origins", [(), ("null",), ("*",), ("https://a.example", "https://b.example")])
def test_ambiguous_origins_fail_closed(monkeypatch, origins):
    """缺失、通配与多来源都不构成可信来源。"""
    monkeypatch.setenv("YUXI_CORS_ORIGINS", "*")
    monkeypatch.delenv("YUXI_PUBLIC_URL", raising=False)

    assert _browser_view_origin_allowed(_websocket(*origins)) is False


def test_wildcard_configuration_allows_single_browser_origin(monkeypatch):
    """通配部署下握手与 HTTP CORS 同样放行，否则该配置下面板不可用。"""
    monkeypatch.setenv("YUXI_CORS_ORIGINS", "*")
    monkeypatch.delenv("YUXI_PUBLIC_URL", raising=False)

    assert _browser_view_origin_allowed(_websocket("https://console.example")) is True
