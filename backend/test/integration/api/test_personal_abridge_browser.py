"""真实 HTTP 与数据库验证个人浏览器入口的登录边界。"""

import hashlib

import pytest
from fastapi import FastAPI

from test.integration.support.module_audit import isolated_audit_store, serve_http
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.extensions.devices import devices
from yuxi.modules.abridge.services.personal_browser import PersonalBrowserStatus
from yuxi.modules.identity.models import APIKey, Department, User
from yuxi.modules.identity.security import AuthUtils
from yuxi.shared.errors import DomainError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.self_managed_resources]


async def test_personal_browser_requires_login_and_cannot_target_another_user(monkeypatch):
    """带完整权限的 Key 也无法走个人入口，查询和授权只接收当前主体。"""
    calls = []

    async def devices_for_user(uid):
        calls.append(("list", uid))
        return {"devices": []}

    async def status(uid):
        calls.append(("status", uid))
        return PersonalBrowserStatus(status="not_authorized")

    async def authorize(uid, *, browser_token):
        assert browser_token == "a" * 64
        calls.append(("authorize", uid))
        return PersonalBrowserStatus(status="authorized")

    monkeypatch.setattr("yuxi.api.routers.extensions.devices.personal_devices", devices_for_user)
    monkeypatch.setattr("yuxi.api.routers.extensions.devices.personal_browser_status", status)
    monkeypatch.setattr("yuxi.api.routers.extensions.devices.authorize_personal_browser", authorize)
    app = FastAPI()
    app.add_exception_handler(DomainError, domain_error_handler)
    app.include_router(devices, prefix="/api")
    async with isolated_audit_store(monkeypatch) as (_, sessions):
        async with sessions() as db:
            department = Department(name="Personal browser test")
            db.add(department)
            await db.flush()
            owner = User(uid="browser-owner", username="browser-owner", department_id=department.id, password_hash="!disabled")
            db.add(owner)
            await db.flush()
            for token, app_id in [(b"yxkey_browser_full", "browser-app"), (b"yxkey_personal_full", None)]:
                db.add(
                    APIKey(
                        key_hash=hashlib.sha256(token).hexdigest(),
                        key_prefix="yxkey_",
                        name=app_id or "personal",
                        user_id=owner.id,
                        access_level="full",
                        app_id=app_id,
                        created_by=owner.uid,
                    )
                )
            await db.commit()
        header = {"Authorization": "Bearer " + AuthUtils.create_access_token({"sub": str(owner.id), "auth_method": "password"})}
        api_key = {"Authorization": "Bearer yxkey_browser_full"}
        endpoint = "/api/devices/sandbox-browser"
        async with serve_http(app) as client:
            assert (await client.get(endpoint)).status_code == 401
            assert (await client.get(endpoint, headers=api_key)).status_code == 403
            assert (await client.post(endpoint + "/authorize", headers=api_key)).status_code == 403
            assert calls == []
            personal_key = {"Authorization": "Bearer yxkey_personal_full"}
            assert (await client.get("/api/devices", headers=personal_key)).status_code == 200
            assert (await client.post(endpoint + "/authorize", headers=personal_key)).status_code == 403
            assert calls == [("list", owner.uid)]
            calls.clear()

            result = await client.get(endpoint + "?uid=somebody-else", headers=header)
            assert result.status_code == 200 and result.json() == {"status": "not_authorized"}
            body = {"uid": "somebody-else", "browser_token": "a" * 64}
            assert (await client.post(endpoint, json=body, headers=header)).status_code == 405
            assert (await client.post(endpoint + "/authorize", json={}, headers=header)).status_code == 422
            result = await client.post(endpoint + "/authorize", json=body, headers=header)
            assert result.status_code == 200 and result.json() == {"status": "authorized"}
            assert calls == [("status", owner.uid), ("authorize", owner.uid)]
