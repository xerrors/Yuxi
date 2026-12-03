"""OAuth 信任根、凭据边界与管理员配置回归。"""

from types import SimpleNamespace
import json

import pytest
from cryptography.fernet import Fernet

from yuxi.modules.extensions.mcp.oauth_config import MCPOAuthConfig, configure_mcp_auth, decrypt, encrypt, redirect_uri, validate_url
from yuxi.modules.extensions.mcp.transport_security import validate_mcp_url
from yuxi.shared.errors import InvalidOperationError, StateConflictError


@pytest.fixture(autouse=True)
def isolated_http_policy(monkeypatch):
    """传输策略测试不继承执行机的 HTTP 例外。"""
    for key in ("YUXI_ENV", "MCP_ALLOW_INSECURE_HTTP", "MCP_HTTP_ALLOWED_ORIGINS", "MCP_OAUTH_LAB_HTTP_ORIGINS"):
        monkeypatch.delenv(key, raising=False)


@pytest.mark.parametrize("mode", ["bearer", "api_key", "headers", "oauth"])
@pytest.mark.parametrize(
    "environment,enabled,allowed",
    [("development", "true", True), ("dev", "true", True), ("test", "true", True),
     ("development", "false", False), ("development", "", False),
     ("production", "true", False), ("prod", "true", False), ("", "true", False)],
)
def test_shared_and_personal_http_follow_same_policy(monkeypatch, mode, environment, enabled, allowed):
    """相同 HTTP 地址不因凭证归属不同而绕过策略。"""
    monkeypatch.setenv("YUXI_ENV", environment)
    monkeypatch.setenv("MCP_ALLOW_INSECURE_HTTP", enabled)
    server = SimpleNamespace(
        url="http://mcp.internal:8080/mcp", transport="streamable_http",
        headers={"Authorization": "Bearer shared-fixture"} if mode == "headers" else {},
        api_key_header=None, oauth_config=None, oauth_secret=None, oauth_registration=None,
    )
    oauth = {"issuer_url": "https://sso.example", "client_id": "fixture"} if mode == "oauth" else None
    if allowed:
        configure_mcp_auth(server, mode, oauth, "X-API-Key" if mode == "api_key" else None)
        assert server.auth_mode == mode
    else:
        with pytest.raises(InvalidOperationError) as error:
            configure_mcp_auth(server, mode, oauth, "X-API-Key" if mode == "api_key" else None)
        assert error.value.code == "mcp_https_required"
        assert "shared-fixture" not in error.value.message


@pytest.mark.parametrize("value", ["http://mcp.internal:8081/mcp", "http://other.internal:8080/mcp"])
def test_production_http_exception_is_exact_origin(monkeypatch, value):
    """生产仅接受精确来源例外，不接受开发开关或实验来源。"""
    monkeypatch.setenv("YUXI_ENV", "production")
    monkeypatch.setenv("MCP_ALLOW_INSECURE_HTTP", "true")
    monkeypatch.setenv("MCP_OAUTH_LAB_HTTP_ORIGINS", value.rsplit("/", 1)[0])
    monkeypatch.setenv("MCP_HTTP_ALLOWED_ORIGINS", " http://mcp.internal:8080 , http://second.internal:8080 ")
    assert validate_mcp_url("http://mcp.internal:8080/mcp") == "http://mcp.internal:8080/mcp"
    with pytest.raises(InvalidOperationError, match="HTTPS"):
        validate_mcp_url(value)
    monkeypatch.setenv("MCP_HTTP_ALLOWED_ORIGINS", "http://mcp.internal:8080/mcp")
    with pytest.raises(InvalidOperationError, match="HTTPS"):
        validate_mcp_url("http://mcp.internal:8080/mcp")


@pytest.mark.parametrize("value", [
    "http://user:secret@mcp.internal/mcp", "http://mcp.internal:bad/mcp",
    "http://mcp.internal:65536/mcp", "http://mcp.internal/mcp#fragment",
    "http://mcp.internal/with space", "file:///tmp/mcp", "http:///mcp",
])
def test_development_http_does_not_disable_url_validation(monkeypatch, value):
    """开发放宽只针对 HTTP，不允许凭据、非法端口或无效 URL。"""
    monkeypatch.setenv("YUXI_ENV", "development")
    monkeypatch.setenv("MCP_ALLOW_INSECURE_HTTP", "true")
    with pytest.raises(InvalidOperationError) as error:
        validate_mcp_url(value)
    assert error.value.code == "mcp_invalid_url"
    assert value not in error.value.message


def test_development_http_preserves_oauth_origin_and_callback_boundaries(monkeypatch):
    """允许 HTTP 不放宽 OAuth 来源绑定与回调形状。"""
    monkeypatch.setenv("YUXI_ENV", "development")
    monkeypatch.setenv("MCP_ALLOW_INSECURE_HTTP", "true")
    validate_url("http://sso.example/issuer", origins={"http://sso.example"})
    with pytest.raises(ValueError, match="来源"):
        validate_url("http://other.example/token", origins={"http://sso.example"})
    monkeypatch.setenv("YUXI_PUBLIC_URL", "http://platform.example/evil")
    with pytest.raises(InvalidOperationError, match="YUXI_PUBLIC_URL"):
        redirect_uri()
    with pytest.raises(ValueError):
        MCPOAuthConfig(issuer_url="http://sso.example/issuer?unexpected=1", client_id="fixture")


@pytest.mark.parametrize("mode", ["none", "headers"])
@pytest.mark.parametrize("headers", [None, {}])
def test_http_without_authentication_and_headers_is_allowed(monkeypatch, mode, headers):
    """旧默认 headers 模式无凭据时无需迁移；新增任何请求头后仍须 HTTPS。"""
    monkeypatch.setenv("YUXI_ENV", "production")
    server = SimpleNamespace(url="http://mcp.internal/mcp", headers=headers, api_key_header=None)
    configure_mcp_auth(server, mode, None)
    assert server.auth_mode == mode
    server.headers = {"X-Custom-Secret": "private-fixture"}
    with pytest.raises(InvalidOperationError, match="HTTPS"):
        configure_mcp_auth(server, mode, None)


@pytest.mark.parametrize("setting", ["MCP_HTTP_ALLOWED_ORIGINS", "MCP_OAUTH_LAB_HTTP_ORIGINS"])
@pytest.mark.parametrize("url", ["http://MCP.internal:80/mcp", "http://[::1]:80/mcp", "http://例子.example:80/mcp"])
def test_http_allowlist_matches_client_normalization(monkeypatch, setting, url):
    """保存地址和客户端规范化后的实际请求必须命中同一来源。"""
    import httpx

    monkeypatch.setenv(setting, url.rsplit("/", 1)[0])
    assert validate_mcp_url(url) == url
    request_url = str(httpx.URL(url))
    assert validate_mcp_url(request_url) == request_url
    with pytest.raises(InvalidOperationError):
        validate_mcp_url(str(httpx.URL(url).copy_with(port=8080)))


@pytest.mark.parametrize("entry", [
    "http://mcp.internal/mcp", "http://mcp.internal?key=value", "http://mcp.internal#fragment",
    "http://user@mcp.internal", "http://[invalid", "http://mcp.internal:bad", "http://*.internal",
])
def test_invalid_allowlist_entries_do_not_grant_http(monkeypatch, entry):
    monkeypatch.setenv("MCP_HTTP_ALLOWED_ORIGINS", entry)
    with pytest.raises(InvalidOperationError, match="HTTPS"):
        validate_mcp_url("http://mcp.internal/mcp")


def test_https_remains_available_without_http_exceptions():
    """默认部署无需开关即可使用 HTTPS。"""
    assert validate_mcp_url("https://mcp.example/mcp") == "https://mcp.example/mcp"


def test_missing_or_wrong_encryption_key_rejects_credentials(monkeypatch):
    """缺密钥不能保存明文，换密钥后也不能伪装为已连接。"""
    monkeypatch.delenv("YUXI_ENCRYPTION_KEY", raising=False)
    with pytest.raises(StateConflictError, match="加密密钥"):
        encrypt({"access_token": "secret"})
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", Fernet.generate_key().decode())
    encoded = encrypt({"access_token": "secret"})
    assert "secret" not in encoded
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", Fernet.generate_key().decode())
    with pytest.raises(StateConflictError, match="重新连接"):
        decrypt(encoded)


def test_credentials_use_common_encryption_key(monkeypatch):
    """凭据使用通用部署密钥加密，独立解密结果包含完整载荷。"""
    key = Fernet.generate_key()
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", key.decode())
    credentials = {"access_token": "token", "refresh_token": "refresh"}
    encoded = encrypt(credentials)
    assert json.loads(Fernet(key).decrypt(encoded.encode())) == credentials
    assert decrypt(encoded) == credentials


@pytest.mark.parametrize("value", ["", "invalid", "非密钥"])
def test_invalid_common_encryption_key_does_not_fall_back_to_jwt(monkeypatch, value):
    """通用凭据密钥缺失或非法时，不使用可用的 JWT 密钥代替。"""
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", value)
    monkeypatch.setenv("JWT_SECRET_KEY", Fernet.generate_key().decode())
    with pytest.raises(StateConflictError) as error:
        encrypt({"access_token": "secret"})
    assert error.value.code == "mcp_oauth_unconfigured"


@pytest.mark.parametrize(
    "url",
    [
        "http://sso.example/issuer",
        "https://user:secret@sso.example/issuer",
        "https://sso.example/#fragment",
        "https://sso.example/with space",
        "https://sso.example:abc/issuer",
        "https://sso.example:65536/issuer",
    ],
)
def test_oauth_url_boundary_rejects_untrusted_urls(monkeypatch, url):
    """来源、协议和 URL 结构在配置及出站消费处都校验。"""
    monkeypatch.delenv("MCP_OAUTH_LAB_HTTP_ORIGINS", raising=False)
    with pytest.raises(ValueError):
        validate_url(url)
    with pytest.raises(InvalidOperationError, match="OAuth Issuer"):
        MCPOAuthConfig(issuer_url=url, client_id="fixture")


def test_lab_http_allowance_is_exact_origin_and_callback_is_fixed(monkeypatch):
    """实验 HTTP 不能放开另一个来源或任意回调路径。"""
    monkeypatch.setenv("MCP_OAUTH_LAB_HTTP_ORIGINS", "http://sso.example:39091")
    validate_url("http://sso.example:39091/issuer")
    with pytest.raises(ValueError):
        validate_url("http://sso.example:39092/issuer")
    monkeypatch.setenv("YUXI_PUBLIC_URL", "https://platform.example/evil")
    with pytest.raises(InvalidOperationError, match="YUXI_PUBLIC_URL"):
        redirect_uri()
    monkeypatch.setenv("YUXI_PUBLIC_URL", "https://platform.example/")
    assert redirect_uri() == "https://platform.example/api/system/mcp-servers/oauth/callback"
    with pytest.raises(ValueError):
        validate_url("https://evil.example/token", origins={"https://sso.example"})


def test_removed_enterprise_policy_is_rejected():
    """配置边界拒绝已移除的企业策略，避免产生无效安全承诺。"""
    with pytest.raises(ValueError, match="Extra inputs"):
        MCPOAuthConfig(issuer_url="https://sso.example", client_id="fixture", require_same_identity=True)


def test_oauth_configuration_rejects_shared_authorization_and_does_not_reuse_other_provider_secret(monkeypatch):
    """切换提供商不能把旧客户端 secret 发往新授权服务器。"""
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", Fernet.generate_key().decode())
    server = SimpleNamespace(
        url="https://mcp.example/mcp",
        transport="streamable_http",
        headers={"Authorization": "Bearer admin"},
        auth_mode="headers",
        oauth_config=None,
        oauth_secret=None,
        oauth_registration=None,
    )
    config = {"issuer_url": "https://sso.example", "client_id": "first", "client_secret": "private-secret"}
    with pytest.raises(ValueError, match="公共请求头不能包含所选方式的认证头"):
        configure_mcp_auth(server, "oauth", config)
    server.headers = {}
    configure_mcp_auth(server, "oauth", config)
    assert server.oauth_config.get("client_secret") is None
    assert decrypt(server.oauth_secret) == {"client_secret": "private-secret"}
    configure_mcp_auth(server, "oauth", {"issuer_url": "https://other.example", "client_id": "second"})
    assert server.oauth_secret is None and server.oauth_registration is None


@pytest.mark.parametrize(
    "changes",
    [
        {"token_type": "mac"},
        {"access_token": "bad\r\nheader"},
        {"expires_in": -1},
        {"expires_in": "3600"},
    ],
)
def test_invalid_token_response_cannot_be_saved_as_connected(changes):
    """远端 token 响应不能注入 HTTP header 或伪造有效授权。"""
    from yuxi.modules.extensions.mcp.oauth_service import MCPOAuthService
    from yuxi.shared.errors import UpstreamError

    connection = SimpleNamespace(status="disconnected", credentials=None)
    with pytest.raises(UpstreamError):
        MCPOAuthService.store_tokens(connection, {"access_token": "valid", "token_type": "Bearer", "expires_in": 3600} | changes, {}, {})
    assert connection.status == "disconnected" and connection.credentials is None


@pytest.mark.parametrize("environment", ["prod", "production"])
def test_production_rejects_http_even_when_lab_origins_are_present(monkeypatch, environment):
    """实验来源列表不能放开生产环境明文授权。"""
    monkeypatch.setenv("YUXI_ENV", environment)
    monkeypatch.setenv("MCP_OAUTH_LAB_HTTP_ORIGINS", "http://sso.example")
    with pytest.raises(ValueError):
        validate_url("http://sso.example/issuer")


def test_oauth_http_callback_requires_explicit_lab_origin(monkeypatch):
    """开发出站开关只作用于连接器，回调仍要求明确登记站点。"""
    public_url = "http://platform.example"
    monkeypatch.setenv("YUXI_ENV", "development")
    monkeypatch.setenv("YUXI_PUBLIC_URL", public_url)
    monkeypatch.setenv("MCP_ALLOW_INSECURE_HTTP", "true")
    monkeypatch.setenv("MCP_HTTP_ALLOWED_ORIGINS", public_url)
    with pytest.raises(InvalidOperationError) as error:
        redirect_uri()
    assert error.value.code == "mcp_oauth_callback_https_required"

    monkeypatch.setenv("MCP_OAUTH_LAB_HTTP_ORIGINS", public_url + ":8080")
    with pytest.raises(InvalidOperationError, match="OAuth 回调要求"):
        redirect_uri()

    monkeypatch.setenv("MCP_OAUTH_LAB_HTTP_ORIGINS", public_url)
    assert redirect_uri() == public_url + "/api/system/mcp-servers/oauth/callback"


def test_nullable_api_key_header_preserves_existing_oauth_revision():
    """新增空字段不能使业务库 v1 保存的 OAuth 修订失效。"""
    from yuxi.modules.extensions.mcp.models import MCPServer
    from yuxi.modules.extensions.mcp.oauth_config import config_revision

    server = MCPServer(
        url="https://example.com/mcp",
        transport="streamable_http",
        headers={},
        auth_mode="oauth",
        oauth_config={"issuer_url": "https://sso.example", "client_id": "fixture"},
        oauth_secret=None,
    )
    assert config_revision(server) == "1d3730d3b3fe9ede84c0c02f29ea197489f1bb8c143fec1065f5cb2c445e28f7"
