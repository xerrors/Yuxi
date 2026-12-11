"""runner 公共健康错误经过真实 TCP HTTP 验证。"""

import hashlib
import os
from datetime import timedelta
from types import SimpleNamespace

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from sqlalchemy.ext.asyncio import async_sessionmaker

from test.integration.support.module_audit import serve_http
from test.integration.support.postgres_schema import create_isolated_manager, drop_isolated_schema
from yuxi.infrastructure.postgres.connection import postgres_conninfo
from yuxi.migrations.sandbox_role import sync_schedule_check_authorization
from yuxi.migrations.schema import create_business_tables
from yuxi.modules.background_jobs.models import BackgroundJobRecord
from yuxi.modules.identity.models import User
from yuxi.modules.sandbox.container.client import SandboxRunnerClient
from yuxi.modules.sandbox.container.engine import EngineError
from yuxi.modules.sandbox.container.provider import ContainerSandboxProvider
from yuxi.modules.schedules import check_transport, script_check_authorization
from yuxi.modules.schedules.models import ScheduledAgentJob, ScheduledAgentRun
from yuxi.sandbox_runner import main as runner
from yuxi.shared.datetime import format_utc_datetime, utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_runner_health_failure_keeps_internal_diagnostics_in_logs(monkeypatch, caplog):
    """不可用正文保持稳定，底层人工诊断只进入日志。"""
    private_detail = "FIXTURE_ONLY /private/example-root internal.example.test"

    def failing_health():
        """注入健康检查的底层失败，不访问实际 Docker。"""
        raise RuntimeError(private_detail)

    monkeypatch.setattr(runner.app.state, "provider", SimpleNamespace(health=failing_health), raising=False)
    async with serve_http(runner.app) as client:
        response = await client.get("/healthz")
    assert response.status_code == 503
    assert private_detail not in response.text
    assert response.json() == {"ok": False, "error": "sandbox_unavailable"}
    assert private_detail in caplog.text


async def test_runner_health_success_preserves_readiness_payload(monkeypatch):
    """健康状态仍来自真正的 manager 结果，不能把不可用伪装成功。"""
    payload = {"ok": True, "backend": "container"}
    monkeypatch.setattr(runner.app.state, "provider", SimpleNamespace(health=lambda: payload), raising=False)
    async with serve_http(runner.app) as client:
        response = await client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == payload


async def test_environment_verification_hides_engine_error_details(monkeypatch, caplog):
    """容器探针故障不得将 daemon 反射的环境值写进响应或日志。"""
    manager = object.__new__(ContainerSandboxProvider)
    manager.settings = SimpleNamespace(token="fixture-internal-token")
    private_detail = "FIXTURE_ONLY reflected environment value"

    def verification_error(*, uid, digests):
        """在 Docker 边界注入可能包含环境数据的错误。"""
        raise EngineError(private_detail, 500)

    monkeypatch.setattr(manager, "verify_env", verification_error)
    monkeypatch.setattr(runner.app.state, "provider", manager, raising=False)
    async with serve_http(runner.app) as client:
        result = await client.post(
            "/v1/environment-verifications",
            json={"uid": "fixture", "digests": {"TEST_VALUE": "0" * 64}},
            headers={"Authorization": "Bearer fixture-internal-token"},
        )
    assert result.status_code == 503
    assert result.json() == {"detail": "容器环境验证不可用"}
    assert private_detail not in caplog.text


async def test_schedule_check_route_delegates_to_runner(monkeypatch):
    """计划适配器只接受检查输入，并为沙盒准备有界的固定 argv。"""
    seen = {}
    manager = object.__new__(ContainerSandboxProvider)
    manager.settings = SimpleNamespace(token="fixture-internal-token")

    def resolve_uid(job_id, worker_id, script_digest):
        seen.update(job_id=job_id, worker_id=worker_id, script_digest=script_digest)
        return "fixture"

    def run_isolated_command(*, operation_id, argv, timeout, output_budget, before_start):
        seen.update(operation_id=operation_id, argv=argv, timeout=timeout, output_budget=output_budget, uid=before_start())
        return {"output": "", "exit_code": 0, "truncated": False}

    monkeypatch.setattr(check_transport, "resolve_runner_authorized_check_uid", resolve_uid)
    monkeypatch.setattr(manager, "run_isolated_command", run_isolated_command)
    monkeypatch.setattr(runner.app.state, "provider", manager, raising=False)
    monkeypatch.setattr(runner.app.state, "container_request_executor", None, raising=False)
    job_id = "ab" * 16
    script = "printf '%s' \"$YUXI_CHECK_SCHEDULED_FOR\""
    scheduled_for = "2030-01-01T00:00:00Z"
    async with serve_http(runner.app) as client:
        body = {"owner": "worker", "script": script, "scheduled_for": scheduled_for}
        path = f"/v1/schedule-checks/{job_id}"
        headers = {"Authorization": "Bearer fixture-internal-token"}
        denied = await client.post(path, json=body)
        assert denied.status_code == 401
        rejected = await client.post(path, json={**body, "argv": ["/bin/true"]}, headers=headers)
        assert rejected.status_code == 422
        unsupported = await client.post(path, json={**body, "cursor": None}, headers=headers)
        assert unsupported.status_code == 422
        assert not seen
        sandbox_client = SandboxRunnerClient(base_url=str(client.base_url), token="fixture-internal-token")
        with pytest.raises(ValueError, match="内部路由"):
            sandbox_client.request_json("POST", "http://other.test/v1/command", timeout=1)
        accepted = await check_transport.request_schedule_check(
            sandbox_client, check_job_id=job_id, worker_id="worker", script=script, scheduled_for=scheduled_for
        )
    assert accepted == ("", 0, False)
    assert seen["operation_id"] == seen["job_id"] == job_id
    assert seen["worker_id"] == "worker" and seen["uid"] == "fixture"
    assert seen["script_digest"] == hashlib.sha256(script.encode()).hexdigest()
    assert seen["argv"][:3] == ["/usr/bin/python3", "-I", "-c"]
    assert len(seen["argv"]) == 6 and seen["argv"][-2:] == [script, scheduled_for]
    assert seen["timeout"] == 20 and seen["output_budget"] == 24_576


async def test_runner_schedule_check_uses_restricted_postgres_role(monkeypatch):
    """受限 Runner 依当前检查状态和作业租约授权已登记的脚本。"""
    schema, admin, engine, postgres = await create_isolated_manager("schedule_check_acl")
    role = f"{schema}_runner"
    conninfo = postgres_conninfo(os.environ["POSTGRES_URL"])
    session = async_sessionmaker(engine)
    now = utc_now()
    lease_deadline = now + timedelta(minutes=5)
    job_id, uid, owner, script = "ab" * 16, "schedule-owner", "worker", "true"
    digest = hashlib.sha256(script.encode()).hexdigest()

    def connect():
        """真正以受限角色连接，测试 Schema 与公开业务 Schema 隔离。"""
        return psycopg.connect(conninfo, autocommit=True, row_factory=dict_row, options=f"-csearch_path={schema} -crole={role}")

    try:
        await create_business_tables(postgres)
        async with session.begin() as db:
            db.add(User(uid=uid, username=uid, password_hash="fixture"))
            await db.flush()
            db.add(
                ScheduledAgentJob(
                    id="plan",
                    uid=uid,
                    creation_request_id="fixture",
                    creation_intent_hash=digest,
                    agent_slug="agent",
                    name="test",
                    prompt="fixture",
                    timezone="UTC",
                    cron_expression="* * * * *",
                    next_run_at=now,
                    check_script_path="check.sh",
                    check_script_digest=digest,
                )
            )
            await db.flush()
            db.add(
                ScheduledAgentRun(
                    id="occurrence",
                    job_id="plan",
                    thread_id="fixture",
                    occurrence_key="fixture",
                    scheduled_for=now,
                    agent_slug="agent",
                    session_title="test",
                    prompt="fixture",
                    tool_approval_mode="default",
                    status="checking",
                )
            )
            db.add(
                BackgroundJobRecord(
                    id=job_id,
                    name="fixture",
                    type="scheduled_script_check",
                    status="running",
                    worker_id=owner,
                    started_at=now,
                    lease_expires_at=lease_deadline,
                    payload={"uid": uid, "run_id": "occurrence", "path": "check.sh", "digest": digest},
                )
            )

        async with await psycopg.AsyncConnection.connect(conninfo, options=f"-csearch_path={schema}") as admin_conn:
            await admin_conn.execute(sql.SQL("CREATE ROLE {} NOLOGIN").format(sql.Identifier(role)))
            await admin_conn.execute(sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(sql.Identifier(schema), sql.Identifier(role)))
            await sync_schedule_check_authorization(admin_conn, runner_role=None, enabled=True)
        monkeypatch.setattr(script_check_authorization, "connect_postgres", connect)
        provider = object.__new__(ContainerSandboxProvider)
        provider.settings = SimpleNamespace(token="fixture-internal-token")
        monkeypatch.setattr(provider, "health", lambda: {"ok": True})
        # 容器可用且数据库正常时，缺少专用 EXECUTE 依然阻止 Runner 就绪。
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            runner.probe_backend_readiness(provider)
        async with await psycopg.AsyncConnection.connect(conninfo, options=f"-csearch_path={schema}") as admin_conn:
            await sync_schedule_check_authorization(admin_conn, runner_role=role, enabled=True)
        runner.probe_backend_readiness(provider)
        with connect() as restricted:
            assert restricted.execute("SELECT current_user AS role").fetchone()["role"] == role
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                restricted.execute("SELECT payload FROM background_jobs").fetchone()

        def run_isolated_command(*, operation_id, argv, timeout, output_budget, before_start):
            """只替换 Docker 副作用，实际使用 Runner 注入的数据库许可。"""
            assert before_start() == uid
            return {"output": "", "exit_code": 0, "truncated": False}

        monkeypatch.setattr(provider, "run_isolated_command", run_isolated_command)
        monkeypatch.setattr(runner.app.state, "provider", provider, raising=False)
        monkeypatch.setattr(runner.app.state, "container_request_executor", None, raising=False)
        async with serve_http(runner.app) as client:
            path = f"/v1/schedule-checks/{job_id}"
            headers = {"Authorization": "Bearer fixture-internal-token"}
            body = {"owner": owner, "script": script, "scheduled_for": format_utc_datetime(now)}
            accepted = await client.post(path, json=body, headers=headers)
            assert accepted.status_code == 200 and accepted.json() == {"output": "", "exit_code": 0, "truncated": False}
            changed = await client.post(path, json={**body, "script": "false"}, headers=headers)
            assert changed.status_code == 409 and changed.json() == {"detail": "计划检查作业租约已失效"}
            async with session.begin() as db:
                job = await db.get(BackgroundJobRecord, job_id)
                job.lease_expires_at = now - timedelta(seconds=1)
            refused = await client.post(path, json=body, headers=headers)
            assert refused.status_code == 409 and refused.json() == {"detail": "计划检查作业租约已失效"}
            async with session.begin() as db:
                job = await db.get(BackgroundJobRecord, job_id)
                job.lease_expires_at = lease_deadline
                plan = await db.get(ScheduledAgentJob, "plan")
                plan.ends_at = now - timedelta(seconds=1)
                plan.max_trigger_count = plan.trigger_count = 1
            checking = await client.post(path, json=body, headers=headers)
            assert checking.status_code == 200 and checking.json() == accepted.json()

            async with session.begin() as db:
                occurrence = await db.get(ScheduledAgentRun, "occurrence")
                occurrence.status = "check_cancelling"
            revoked = await client.post(path, json=body, headers=headers)
            assert revoked.status_code == 409 and revoked.json() == {"detail": "计划检查作业租约已失效"}
    finally:
        await drop_isolated_schema(schema, admin, engine)
        async with await psycopg.AsyncConnection.connect(conninfo) as admin_conn:
            await admin_conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))
