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


async def test_runner_requires_auth_and_view_does_not_wake_or_extend_idle(viewer_runner, monkeypatch):
    """认证边界覆盖 HTTP 与 WS；未启动和容器后端均不触发来宾操作。"""
    env = viewer_runner
    with pytest.raises(InvalidStatus) as rejected:
        async with connect(env.url, proxy=None):
            pytest.fail("Runner 未验证内部身份")
    assert rejected.value.response.status_code in {401, 403}
    assert (await env.http.post(_PATH + "/start", json={"uid": "owner"})).status_code == 401
    assert (await env.http.get(_PATH, params={"uid": "owner"}, headers=env.auth)).status_code == 404
    with env.repository.connect() as db:
        db.execute("UPDATE user_sandboxes SET state='paused' WHERE uid='owner'")
        for uid in ("missing", "owner"):
            before = env.repository.environment(db, uid)
            async with connect(env.url.replace("owner", uid), additional_headers=env.auth, proxy=None) as ws:
                assert json.loads(await ws.recv())["error"]["code"] == "browser_view_not_ready"
            assert env.repository.environment(db, uid) == before
    assert not env.state.wire_headers
    monkeypatch.setattr(main.app.state, "provider", object())
    assert (await env.http.post(_PATH + "/start", json={"uid": "owner"}, headers=env.auth)).status_code == 409
    assert not env.calls


async def test_start_rejects_replaced_vm_even_if_generation_matches(viewer_runner, monkeypatch):
    """读取观看密钥后、执行命令前替换实例，不能把旧密钥交付给新 VM。"""
    env = viewer_runner
    running = env.provider.running_environment

    def replace(uid):
        original = running(uid)
        with env.repository.connect() as db:
            db.execute("UPDATE user_sandboxes SET sandbox_id='replacement' WHERE uid=%s", (uid,))
        return original

    monkeypatch.setattr(env.provider, "running_environment", replace)
    with env.repository.connect() as db:
        before = env.repository.environment(db, "owner")["last_active_at"]
        response = await env.http.post(_PATH + "/start", json={"uid": "owner"}, headers=env.auth)
        assert response.status_code == 409
        assert env.repository.environment(db, "owner")["last_active_at"] == before
    assert not env.calls


async def test_active_view_survives_lifecycle_lock_but_ends_on_rebuild(viewer_runner, monkeypatch):
    """持锁期间仍可观看并刷新活动时间，重建后的新实例拒绝旧连接请求。"""
    env = viewer_runner
    monkeypatch.setattr(browser_viewer, "_ACTIVITY_SECONDS", 0.15)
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
            async with connect(env.url + "&takeover=" + ready["identity"], additional_headers=env.auth, proxy=None) as stale:
                assert json.loads(await stale.recv())["error"]["code"] == "browser_view_changed"
            assert not env.calls and len(env.state.wire_headers) == 1
            with pytest.raises(ConnectionClosed):
                await asyncio.wait_for(ws.recv(), 4)
            assert env.repository.environment(db, "owner")["last_active_at"] == changed["last_active_at"]


@pytest.mark.parametrize("change", ["state='paused'", "generation=generation+1"])
async def test_guest_response_cannot_publish_or_refresh_a_changed_vm(viewer_runner, monkeypatch, change):
    """来宾执行与回执之间发生休眠或代次更换，条件更新必须失败。"""
    env = viewer_runner

    def race():
        with env.repository.connect() as db:
            db.execute(f"UPDATE user_sandboxes SET {change} WHERE uid='owner'")

    env.state.on_connect = race
    with env.repository.connect() as db:
        before = env.repository.environment(db, "owner")["last_active_at"]
        async with connect(env.url, additional_headers=env.auth, proxy=None) as ws:
            assert json.loads(await ws.recv())["error"]["code"] == "browser_view_changed"
        assert env.repository.environment(db, "owner")["last_active_at"] == before
        assert not env.calls


async def test_activity_failure_disconnects_stream_without_guest_cli(viewer_runner, monkeypatch):
    """不能确认原 VM 时立即断流，不再运行远程清理命令。"""
    env = viewer_runner
    monkeypatch.setattr(browser_viewer, "_ACTIVITY_SECONDS", 0.1)
    async with connect(env.url, additional_headers=env.auth, proxy=None) as ws:
        await ws.recv()
        assert await ws.recv() == b"RFB 003.008\n"
        monkeypatch.setattr(env.repository, "touch_running_environment", lambda *_: False)
        with pytest.raises(ConnectionClosed):
            await asyncio.wait_for(ws.recv(), 3)
    await asyncio.wait_for(env.state.disconnected.wait(), 2)
    assert not env.calls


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
