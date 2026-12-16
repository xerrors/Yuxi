"""跨越应用、Runner 两段真实 HTTP 验证身份隔离与请求生命周期。"""

import asyncio
import hashlib
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request

from test.integration.support.module_audit import serve_http
from yuxi.api.dependencies.auth import get_required_user
from yuxi.api.errors import domain_error_handler
from yuxi.api.routers.identity.sandbox import router
from yuxi.modules.sandbox.browser import BrowserRequest, RunOwner
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider
from yuxi.sandbox_runner import main as runner
from yuxi.shared.errors import DomainError, StateConflictError, UpstreamError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]
_TOKEN = "fixture-sandbox-client-test"


async def test_page_disconnect_cancels_only_the_waiting_operation(monkeypatch):
    """页面断开会关闭 API 到 Runner 的连接，并触发清理。"""
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def run(operation):
        assert operation.identity.uid == "owner"
        started.set()
        try:
            await asyncio.sleep(10)
        finally:
            stopped.set()

    api = FastAPI()
    api.include_router(router)
    api.dependency_overrides[get_required_user] = lambda: SimpleNamespace(uid="owner")
    monkeypatch.setattr(runner.app.state, "token", _TOKEN, raising=False)
    registered = {}
    provider = CubeSandboxProvider(repository=SimpleNamespace(registered_sandbox=registered.get))
    monkeypatch.setattr(runner.app.state, "provider", provider, raising=False)
    monkeypatch.setattr(runner.app.state, "runner", SimpleNamespace(run=run), raising=False)
    async with serve_http(runner.app) as service, serve_http(api) as page:
        monkeypatch.setenv("SANDBOX_RUNNER_URL", str(service.base_url))
        monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", _TOKEN)
        with pytest.raises(StateConflictError, match="尚未创建"):
            await SandboxClient().disk_usage("owner")
        assert not started.is_set()
        registered["owner"] = {"state": "running"}
        request = asyncio.create_task(page.post("/user/sandbox/disk-usage"))
        await asyncio.wait_for(started.wait(), 2)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        await asyncio.wait_for(stopped.wait(), 2)


async def test_rebuild_waits_for_runner_before_propagating_cancellation():
    """重建会替换持久资源，调用方取消也要等到 Runner 返回。"""
    service = FastAPI()
    started = asyncio.Event()
    release = asyncio.Event()

    @service.post("/v1/environment/rebuild")
    async def rebuild():
        started.set()
        await release.wait()
        return {"state": "running"}

    async with serve_http(service) as http:
        client = SandboxClient(base_url=str(http.base_url), token=_TOKEN)
        task = asyncio.create_task(client.rebuild("owner", rebuild_token="1" * 64))
        try:
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=0.1)
            assert not done
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)


async def test_browser_transport_rejects_stale_ids_and_untrusted_actions(monkeypatch):
    """独立浏览器入口不接受命令、账号、代次，也禁止 Worker 发票和跨代访问。"""
    row = {"generation": 1, "sandbox_id": "single-installation", "state": "running"}
    seen = []
    node = CubeSandboxProvider(repository=SimpleNamespace(registered_sandbox=lambda uid: row.copy()))

    def run_guest_program(uid, generation, **options):
        if options["command"] == "/usr/bin/test":
            return 1, b""
        seen.append((uid, generation, options["arguments"][-1], options["owner"]))
        return 1, b'{"status":"running"}'

    monkeypatch.setattr(node, "run_guest_program", run_guest_program)
    monkeypatch.setattr(runner.app.state, "token", _TOKEN, raising=False)
    monkeypatch.setattr(runner.app.state, "provider", node, raising=False)
    async with serve_http(runner.app) as service:
        assert (await service.get("/v1/browser", params={"uid": "owner"})).status_code == 401
        auth = {"Authorization": f"Bearer {_TOKEN}"}
        client = SandboxClient(base_url=str(service.base_url), token=_TOKEN)
        instance = await client.inspect_browser("owner")
        assert instance.installation_id == hashlib.sha256(b"single-installation").hexdigest()
        assert row["sandbox_id"] not in instance.model_dump_json()
        owner = RunOwner(run_id="run", worker_id="worker")
        target = BrowserRequest(uid="owner", identity=instance.identity, owner=owner)
        body = target.model_dump()
        for injection in [{"command": "test"}, {"user": "root"}, {"generation": 1}, {"owner": {"run_id": "run"}}]:
            assert (await service.post("/v1/browser/status", json={**body, **injection}, headers=auth)).status_code == 422
        with pytest.raises(StateConflictError):
            await client.start_browser(
                target,
                {"browser_origin": "https://bridge.example", "device_id": "browser", "revision": 1, "bootstrap_token": "fixture"},
            )
        assert (await service.post("/v1/browser/status", json={**body, "identity": None}, headers=auth)).status_code == 422
        assert (await service.post("/v1/browser/prepare", json=body, headers=auth)).status_code == 404
        assert not seen
        with pytest.raises(UpstreamError) as service_failure:
            await client.browser_status(target)
        assert service_failure.value.code == "sandbox_service_unavailable"
        # 来宾输出可能附带额外字段，不能原样转发到 API。
        monkeypatch.setattr(node, "run_guest_program", lambda *args, **kwargs: (0, b'{"status":"unbound","bootstrap_token":"fixture"}'))
        assert await client.browser_status(target) == {"status": "unbound"}
        row["generation"] += 1
        with pytest.raises(StateConflictError) as changed:
            await client.browser_status(target)
        assert changed.value.code == "sandbox_changed"
        assert seen == [("owner", 1, "status", owner)]


async def test_browser_status_reports_legacy_template_without_service_account(monkeypatch):
    """旧模板缺少专用账号时，允许用普通账号只读探测客户端是否存在。"""
    row = {"generation": 1, "sandbox_id": "old-template", "state": "running"}
    node = CubeSandboxProvider(repository=SimpleNamespace(registered_sandbox=lambda uid: row.copy()))

    def run_guest_program(uid, generation, *, user, command, arguments, **options):
        if user == "managed-browser":
            raise UpstreamError("来宾程序未启动", code="sandbox_service_unavailable")
        assert user == "user" and command == "/usr/bin/test" and arguments[0] in ("-f", "-x")
        return 1, b""

    monkeypatch.setattr(node, "run_guest_program", run_guest_program)
    monkeypatch.setattr(runner.app.state, "token", _TOKEN, raising=False)
    monkeypatch.setattr(runner.app.state, "provider", node, raising=False)
    async with serve_http(runner.app) as service:
        client = SandboxClient(base_url=str(service.base_url), token=_TOKEN)
        instance = await client.inspect_browser("owner")
        with pytest.raises(StateConflictError) as unsupported:
            await client.browser_status(BrowserRequest(uid="owner", identity=instance.identity, owner=None))
        assert unsupported.value.code == "sandbox_service_unsupported"


async def test_read_only_browser_lookup_distinguishes_unsupported_and_uncreated(monkeypatch):
    """查询只读取登记数据。支持连接但未创建，与后端没有浏览器能力可区分。"""
    monkeypatch.setattr(runner.app.state, "token", _TOKEN, raising=False)
    monkeypatch.setattr(runner.app.state, "provider", object(), raising=False)
    async with serve_http(runner.app) as service:
        client = SandboxClient(base_url=str(service.base_url), token=_TOKEN)
        with pytest.raises(StateConflictError) as unsupported:
            await client.inspect_browser("owner")
        assert unsupported.value.code == "abridge_managed_browser_requires_cube"

        row = None
        node = CubeSandboxProvider(repository=SimpleNamespace(registered_sandbox=lambda uid: row))
        monkeypatch.setattr(runner.app.state, "provider", node)
        assert await client.inspect_browser("owner") is None
        row = {"generation": 1, "sandbox_id": "ordinary-vm", "state": "paused"}
        assert (await client.inspect_browser("owner")).state == "paused"


async def test_runner_is_the_only_client_target(monkeypatch):
    """只向 Runner 发送摘要，故障时拒绝未知统计和挂载归属，不使用其他连接。"""
    service = FastAPI()
    observed = []

    @service.post("/v1/environment-verifications")
    async def verify(request: Request):
        observed.append((request.headers["authorization"], await request.json()))
        return {"K": True}

    @service.get("/v1/stats")
    def stats():
        return {"active_vms": 1, "total_vms": 0, "scope": "node"}

    @service.post("/v1/workspace-mount-owners")
    def owners():
        return {"uids": ["other"]}

    monkeypatch.setenv("SANDBOX_BACKEND", "unsupported")
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", _TOKEN)
    async with serve_http(service) as http:
        monkeypatch.setenv("SANDBOX_RUNNER_URL", str(http.base_url))
        client = SandboxClient()
        assert await client.verify_env("owner", {"K": "fixture"}) == {"K": True}
        assert observed == [(f"Bearer {_TOKEN}", {"uid": "owner", "digests": {"K": hashlib.sha256(b"fixture").hexdigest()}})]
        with pytest.raises(UpstreamError):
            await client.vm_stats()
        with pytest.raises(UpstreamError):
            await client.active_workspace_uids(["owner"])
    with pytest.raises(UpstreamError, match="沙盒服务暂不可用"):
        await client.status("owner")


async def test_runner_service_errors_keep_only_known_public_codes(monkeypatch):
    """重建失败经 Runner 与 API 两段 HTTP 后只公开稳定错误码和本地文案。"""
    api = FastAPI()
    api.add_exception_handler(DomainError, domain_error_handler)
    api.include_router(router)
    api.dependency_overrides[get_required_user] = lambda: SimpleNamespace(uid="owner")
    node = CubeSandboxProvider()

    def failure(uid, *, rebuild_token):
        assert uid == "owner" and rebuild_token == "1" * 64
        raise UpstreamError("fixture-private-detail", code=code)

    monkeypatch.setattr(node, "rebuild", failure)
    monkeypatch.setattr(runner.app.state, "provider", node, raising=False)
    monkeypatch.setattr(runner.app.state, "token", _TOKEN, raising=False)
    monkeypatch.setenv("SANDBOX_RUNNER_TOKEN", _TOKEN)
    async with serve_http(runner.app) as service, serve_http(api) as page:
        monkeypatch.setenv("SANDBOX_RUNNER_URL", str(service.base_url))
        denied = await service.post("/v1/environment/rebuild", json={"uid": "owner", "rebuild_token": "1" * 64})
        assert denied.status_code == 401
        for code in ("sandbox_create_failed", "sandbox_service_unavailable", "fixture-private-code", None):
            result = await page.post("/user/sandbox/rebuild", json={"rebuild_token": "1" * 64})
            assert result.status_code == 502
            assert "fixture-private" not in result.text
            detail = result.json()["detail"]
            if code in {"sandbox_create_failed", "sandbox_service_unavailable"}:
                assert detail["code"] == code and detail["message"]
            else:
                assert detail == "沙盒服务暂不可用，请稍后重试"


async def test_skill_actions_use_fixed_arguments_and_keep_partial_batches(monkeypatch, tmp_path):
    """跨真实 HTTP 解析搜索与列举，下载一批失败后保留下一批和已获取的包。"""
    from yuxi.modules.workspace.paths import user_workspace_dir

    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("YUXI_SKILL_PROJECTION_DIR", str(tmp_path / "skills"))
    source = "https://github.com/example/demo"
    root = user_workspace_dir("owner")
    calls = []

    async def run(operation):
        assert operation.identity.uid == "owner"
        assert (root / operation.mount / "workspace").is_dir()
        assert operation.envs["HOME"].endswith("/" + operation.mount)
        calls.append(operation.argv)
        if len(calls) == 1:
            output = "example/demo@two-words 2K installs\n"
        elif len(calls) == 2:
            output = "◇  Available Skills\n│    demo\n│      package\n│      Files: 2\n└  Run without --list to install\n"
        else:
            selected = operation.argv[operation.argv.index("--skill") + 1]
            item = root / operation.mount / ".agents" / "skills" / selected
            item.mkdir(parents=True)
            (item / "SKILL.md").write_text(selected)
            output = ""
        return {"output": output, "exit_code": 0, "truncated": len(calls) == 3}

    monkeypatch.setattr(runner.app.state, "token", _TOKEN, raising=False)
    monkeypatch.setattr(runner.app.state, "runner", SimpleNamespace(run=run), raising=False)
    async with serve_http(runner.app) as service:
        client = SandboxClient(base_url=str(service.base_url), token=_TOKEN)
        assert await client.search_skills("owner", "two words") == [
            {"name": "two-words", "source": "example/demo", "installs": "2K installs"}
        ]
        assert await client.list_skills("owner", source) == [{"name": "demo", "description": "package"}]
        targets = {f"s{i}": tmp_path / f"draft{i}" for i in range(101)}
        failures = await client.download_skills("owner", source, targets)
        assert set(failures) == {f"s{i}" for i in range(1, 100)}
        for name in ("s0", "s100"):
            assert (targets[name] / "SKILL.md").read_text() == name
        assert not list((root / ".remote-skills").iterdir())
        invalid = await service.post(
            "/v1/skill-fetches/remote-skill-" + "b" * 32,
            headers={"Authorization": f"Bearer {_TOKEN}"},
            json={"uid": "owner", "args": ["sh", "-c", "untrusted"]},
        )
        assert invalid.status_code == 422
    executable = "/usr/local/bin/skills"
    assert calls[:2] == [[executable, "find", "two words"], [executable, "add", source, "--list"]]
    assert len(calls) == 4 and calls[2].count("--skill") == 100
    assert calls[-1] == [executable, "add", source, "--skill", "s100", "-g", "-y", "--copy", "-a", "universal"]
