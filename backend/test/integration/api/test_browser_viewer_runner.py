"""真实 Runner HTTP/WS、PostgreSQL 锁与实例代次保护。"""

import asyncio
import json

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from test.integration.support.browser_viewer import viewer_runner as viewer_runner
from yuxi.modules.sandbox.viewer import connect_viewer
from yuxi.sandbox_runner import browser_viewer, main

pytestmark = [pytest.mark.integration, pytest.mark.asyncio, pytest.mark.self_managed_resources]
_PATH = "/v1/browser-viewer"


async def test_runner_requires_auth_and_status_does_not_wake_or_extend_idle(viewer_runner, monkeypatch):
    """认证边界覆盖 HTTP 与 WS；未启动和容器后端均不触发来宾操作。"""
    env = viewer_runner
    with pytest.raises(InvalidStatus) as rejected:
        async with connect(env.url, proxy=None):
            pytest.fail("Runner 未验证内部身份")
    assert rejected.value.response.status_code in {401, 403}
    assert (await env.http.get(_PATH, params={"uid": "owner"})).status_code == 401
    for uid, expected in (("missing", "stopped"), ("owner", "ready")):
        with env.repository.connect() as db:
            before = env.repository.environment(db, uid)
            response = await env.http.get(_PATH, params={"uid": uid}, headers=env.auth)
            assert response.json() == {"status": expected}
            assert env.repository.environment(db, uid) == before
    assert env.calls == [{"action": "status"}]
    monkeypatch.setattr(main.app.state, "provider", object())
    assert (await env.http.get(_PATH, params={"uid": "owner"}, headers=env.auth)).json() == {"status": "unsupported"}
    assert (await env.http.post(_PATH + "/start", json={"uid": "owner"}, headers=env.auth)).status_code == 409
    assert env.calls == [{"action": "status"}]


async def test_active_view_survives_lifecycle_lock_but_ends_on_rebuild(viewer_runner, monkeypatch):
    """持锁期间仍可观看并刷新活动时间，重建后的新实例拒绝旧连接请求。"""
    env = viewer_runner
    monkeypatch.setattr(browser_viewer, "_HEARTBEAT_SECONDS", 0.15)
    with env.repository.user_lock("owner") as db:
        async with connect(env.url, additional_headers=env.auth, proxy=None) as ws:
            ready = json.loads(await ws.recv())
            assert not ready["input_enabled"] and await ws.recv() == b"RFB 003.008\n"
            before = env.repository.environment(db, "owner")["last_active_at"]
            async with asyncio.timeout(4):
                while env.repository.environment(db, "owner")["last_active_at"] == before:
                    await asyncio.sleep(0.05)
            await ws.send(b"probe")
            assert await ws.recv() == b"probe"
            changed = db.execute("UPDATE user_sandboxes SET generation=generation+1 WHERE uid='owner' RETURNING last_active_at").fetchone()
            body = {"uid": "owner", "connection_id": ready["connection_id"], "input_enabled": True}
            response = await env.http.post(_PATH + "/control", headers=env.auth, json=body)
            assert response.status_code == 409 and response.json()["code"] == "browser_view_changed"
            assert not any(call["action"] == "takeover" for call in env.calls)
            with pytest.raises(ConnectionClosed):
                await asyncio.wait_for(ws.recv(), 4)
            assert env.repository.environment(db, "owner")["last_active_at"] == changed["last_active_at"]


@pytest.mark.parametrize("change", ["state='paused'", "generation=generation+1"])
async def test_guest_response_cannot_publish_or_refresh_a_changed_vm(viewer_runner, monkeypatch, change):
    """来宾执行与回执之间发生休眠或代次更换，条件更新必须失败。"""
    env = viewer_runner
    guest = env.provider.adapter.run_guest_program

    def race(environment, **options):
        result = guest(environment, **options)
        with env.repository.connect() as db:
            db.execute(f"UPDATE user_sandboxes SET {change} WHERE uid='owner'")
        return result

    monkeypatch.setattr(env.provider.adapter, "run_guest_program", race)
    with env.repository.connect() as db:
        before = env.repository.environment(db, "owner")["last_active_at"]
        async with connect(env.url, additional_headers=env.auth, proxy=None) as ws:
            assert json.loads(await ws.recv())["error"]["code"] == "sandbox_changed"
        assert env.repository.environment(db, "owner")["last_active_at"] == before
        assert not env.state.wire_headers


async def test_old_template_without_viewer_account_reports_upgrade(viewer_runner, monkeypatch):
    """缺少专用账号可能在执行 Python 前报错，只有确认组件文件也不存在才提示升级。"""
    env = viewer_runner

    def legacy_guest(environment, **options):
        options["before_start"]()
        if options["user"] == "yuxi-browser":
            raise RuntimeError("no such user")
        assert options["user"] == "user" and options["command"] == "/usr/bin/test"
        assert options["arguments"] in (["-f", "/opt/yuxi-browser/browser_runtime.py"], ["-f", "/opt/yuxi-browser/browser_view.py"])
        return 1, b""

    monkeypatch.setattr(env.provider.adapter, "run_guest_program", legacy_guest)
    assert (await env.http.get(_PATH, params={"uid": "owner"}, headers=env.auth)).json() == {"status": "unsupported"}
    response = await env.http.post(_PATH + "/start", json={"uid": "owner"}, headers=env.auth)
    assert response.status_code == 409 and response.json()["code"] == "browser_view_upgrade_required"
    async with connect(env.url, additional_headers=env.auth, proxy=None) as ws:
        assert json.loads(await ws.recv())["error"]["code"] == "browser_view_upgrade_required"
    assert not env.state.wire_headers


async def test_heartbeat_loss_disconnects_stream_and_releases_input(viewer_runner, monkeypatch):
    """转发中的连接连续无法续租时，清理输入并关闭画面。"""
    env = viewer_runner
    guest = env.provider.adapter.run_guest_program
    failures = []

    def unreliable_guest(environment, **options):
        if env.state.input_enabled and json.loads(options["stdin_data"])["action"] == "heartbeat":
            failures.append("heartbeat")
            raise TimeoutError
        return guest(environment, **options)

    monkeypatch.setattr(browser_viewer, "_HEARTBEAT_SECONDS", 0.1)
    monkeypatch.setattr(env.provider.adapter, "run_guest_program", unreliable_guest)
    async with connect(env.url, additional_headers=env.auth, proxy=None) as ws:
        ready = json.loads(await ws.recv())
        assert await ws.recv() == b"RFB 003.008\n"
        response = await env.http.post(_PATH + "/control", headers=env.auth, json={**ready, "uid": "owner", "input_enabled": True})
        assert response.status_code == 200 and env.state.input_enabled
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(ws.recv(), 4)
    await asyncio.wait_for(env.state.disconnected.wait(), 2)
    assert len(failures) == 2 and not env.state.input_enabled


async def test_new_view_prevents_pause_during_idle_check(viewer_runner, monkeypatch):
    """巡检筛选空闲实例后才连上的窗口，仍须阻止本轮休眠。"""
    env = viewer_runner
    monkeypatch.setenv("SANDBOX_IDLE_SECONDS", "300")
    with env.repository.connect() as db:
        db.execute("UPDATE user_sandboxes SET last_active_at=now()-interval '1 hour',pause_check_required=true WHERE uid='owner'")

    def connect_during_check(_installation):
        with env.repository.connect() as db:
            assert env.repository.touch_running_environment(db, "owner", (7, "cube-owner"))
        return True

    env.provider.pause_checks = (connect_during_check,)
    paused = []
    monkeypatch.setattr(env.provider.adapter, "pause", lambda vm: paused.append(vm.sandbox_id))
    await asyncio.to_thread(env.provider.maintain_environments)
    assert not paused
    with env.repository.connect() as db:
        row = db.execute("SELECT state, last_active_at>now()-interval '1 minute' AS fresh FROM user_sandboxes WHERE uid='owner'").fetchone()
        assert row == {"state": "running", "fresh": True}


async def test_viewer_rejects_cross_origin_redirect_before_forwarding_headers():
    """代理返回跨来源跳转时，不得把实例路由和流量凭据带到第二个服务。"""
    reached = asyncio.Event()

    async def destination(reader, writer):
        reached.set()
        writer.close()

    async def redirect(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(f"HTTP/1.1 302 Found\r\nLocation: {target}\r\nContent-Length: 0\r\n\r\n".encode())
        await writer.drain()
        writer.close()

    async with await asyncio.start_server(destination, "127.0.0.1", 0) as listener:
        target = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}/view"
        async with await asyncio.start_server(redirect, "127.0.0.1", 0) as proxy:
            uri = f"ws://127.0.0.1:{proxy.sockets[0].getsockname()[1]}/view"
            with pytest.raises(ValueError, match="cross-origin"):
                await connect_viewer(uri, "fixture", {"E2b-Traffic-Access-Token": "fixture"})
    assert not reached.is_set()
