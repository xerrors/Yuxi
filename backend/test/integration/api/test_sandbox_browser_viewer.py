"""在真实 PostgreSQL 和两级 WebSocket 上验证个人浏览器边界。"""

import asyncio
import hashlib
import json
import secrets
from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import FastAPI
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from test.integration.support.browser_viewer import viewer_runner as viewer_runner
from test.integration.support.module_audit import serve_http
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.identity import sandbox_browser
from yuxi.modules.identity.models import APIKey, User
from yuxi.modules.identity.repositories.login_sessions import LoginSessionRepository
from yuxi.modules.identity.security import AuthUtils
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import DomainError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.self_managed_resources]
ORIGIN = "https://yuxi.example"
BASE = "/api/user/sandbox/browser"


@pytest_asyncio.fixture
async def viewer(monkeypatch, viewer_runner):
    """产品 JWT、用户查询、API、Runner 和数据代理均经过实际协议。"""
    monkeypatch.setenv("YUXI_PUBLIC_URL", ORIGIN)
    monkeypatch.setenv("YUXI_CORS_ORIGINS", "")
    monkeypatch.setenv("JWT_SECRET_KEY", secrets.token_urlsafe(32))
    monkeypatch.setenv("YUXI_INSTANCE_ID", "viewer-fixture")
    monkeypatch.setattr(sandbox_browser, "RECHECK_SECONDS", 0.2)
    app = FastAPI()
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(sandbox_browser.router, prefix="/api")
    owner = viewer_runner.owner
    async with viewer_runner.sessions() as db:
        other = User(uid="other", username="view-other", department_id=owner.department_id, password_hash="!disabled")
        db.add(other)
        await db.commit()

    def token(user):
        return AuthUtils.create_access_token({"sub": str(user.id), "auth_method": "password"})

    login = token(owner)
    async with serve_http(app) as http:
        yield SimpleNamespace(
            http=http,
            url=str(http.base_url).replace("http://", "ws://").rstrip("/") + BASE + "/view",
            token=login,
            headers={"Authorization": "Bearer " + login},
            other={"Authorization": "Bearer " + token(other)},
            runner=viewer_runner,
        )


async def test_view_and_control_own_window(viewer):
    """画面与输入走同一连接，停止操作仍可观看，其他用户不能复用连接。"""
    http = viewer.http
    viewer.runner.state.started = False
    assert (await http.get(BASE, headers=viewer.headers)).json() == {"status": "stopped"}
    async with connect(viewer.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": viewer.token}))
        assert json.loads(await ws.recv())["error"]["code"] == "browser_view_not_ready"
    assert not viewer.runner.state.started
    assert (await http.post(BASE + "/start", headers=viewer.headers)).json() == {"status": "ready"}
    async with connect(viewer.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": viewer.token}))
        ready = json.loads(await ws.recv())
        assert set(ready) == {"connection_id", "input_enabled"} and ready["input_enabled"] is False
        assert await ws.recv() == b"RFB 003.008\n"
        body = {**ready, "input_enabled": True}
        assert (await http.post(BASE + "/control", headers=viewer.other, json=body)).status_code == 409
        assert (await http.post(BASE + "/control", headers=viewer.headers, json={**body, "uid": "other"})).status_code == 422
        assert not viewer.runner.state.input_enabled
        for expected in (body, ready):
            response = await http.post(BASE + "/control", headers=viewer.headers, json=expected)
            assert response.json() == expected
            assert viewer.runner.state.input_enabled is expected["input_enabled"]
            await ws.send(b"frame")
            assert await ws.recv() == b"frame"
    await asyncio.wait_for(viewer.runner.state.disconnected.wait(), 3)


async def test_revoke_during_stream(viewer):
    """登录撤销会终止已建立的连接，并收回当前输入。"""
    async with connect(viewer.url, origin=ORIGIN, proxy=None) as ws:
        await ws.send(json.dumps({"token": viewer.token}))
        ready = json.loads(await ws.recv())
        assert await ws.recv() == b"RFB 003.008\n"
        body = {**ready, "input_enabled": True}
        assert (await viewer.http.post(BASE + "/control", headers=viewer.headers, json=body)).status_code == 200
        async with viewer.runner.sessions() as db:
            await LoginSessionRepository(db).revoke_token(viewer.token, utc_now() + timedelta(minutes=10))
            await db.commit()
        with pytest.raises(ConnectionClosed) as closed:
            await asyncio.wait_for(ws.recv(), 3)
        assert closed.value.rcvd.code == 1008
        await asyncio.wait_for(viewer.runner.state.disconnected.wait(), 3)
        assert not viewer.runner.state.input_enabled


async def test_denied_before_accessing_browser(viewer):
    """不信任伪造来源、URL 凭据、非法首帧或外部目标。"""
    assert (await viewer.http.get(BASE)).status_code == 401
    for url, origin in [(viewer.url + "?token=unused", ORIGIN), (viewer.url, "https://untrusted.example")]:
        with pytest.raises(InvalidStatus):
            async with connect(url, origin=origin, proxy=None):
                pytest.fail("invalid handshake accepted")
    key = "yxkey_" + secrets.token_urlsafe(30)
    async with viewer.runner.sessions() as db:
        db.add(
            APIKey(
                key_hash=hashlib.sha256(key.encode()).hexdigest(),
                key_prefix="yxkey_",
                name="viewer",
                user_id=viewer.runner.owner.id,
                access_level="full",
                app_id="fixture",
                created_by=viewer.runner.owner.uid,
            )
        )
        await db.commit()
    assert (await viewer.http.post(BASE + "/start", headers={"Authorization": "Bearer " + key})).status_code == 403
    for frame in [{"token": "invalid"}, {"token": key}, {"token": viewer.token, "uid": "other"}]:
        async with connect(viewer.url, origin=ORIGIN, proxy=None) as ws:
            await ws.send(json.dumps(frame))
            with pytest.raises(ConnectionClosed):
                await ws.recv()
    assert not viewer.runner.calls
