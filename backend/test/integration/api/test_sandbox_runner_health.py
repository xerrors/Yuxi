"""runner 公共健康错误经过真实 TCP HTTP 验证。"""

import asyncio
import hashlib
import os
import threading
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import psycopg
import pytest
from psycopg import sql
from psycopg.rows import dict_row
from sqlalchemy.ext.asyncio import async_sessionmaker

from test.integration.support.module_audit import serve_http
from test.integration.support.postgres_schema import isolated_schema
from yuxi.infrastructure.postgres.connection import postgres_conninfo
from yuxi.migrations.sandbox_role import sync_schedule_check_authorization
from yuxi.migrations.schema import create_business_tables
from yuxi.modules.background_jobs.models import BackgroundJobRecord
from yuxi.modules.identity.models import User
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.modules.sandbox.container.engine import EngineError
from yuxi.modules.sandbox.managed_process import ProcessProbeResult
from yuxi.modules.sandbox.repositories.executions import ExecutionRepository
from yuxi.modules.schedules import script_check_authorization
from yuxi.modules.schedules.models import ScheduledAgentJob, ScheduledAgentRun
from yuxi.sandbox_runner import commands as consumer
from yuxi.sandbox_runner import main as runner
from yuxi.sandbox_runner.commands import SandboxCommandRunner
from yuxi.shared.datetime import format_utc_datetime, utc_now
from yuxi.shared.errors import StateConflictError, UpstreamError

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest.fixture(autouse=True)
def runner_token(monkeypatch):
    """HTTP 测试仅显式装配内部密钥，不依赖 Compose。"""
    monkeypatch.setattr(runner.app.state, "token", "fixture-internal-token", raising=False)


async def test_ready_requires_auth_and_fresh_database_and_backend_checks(monkeypatch, caplog, tmp_path):
    """真实 HTTP 只反映当前进程的消费和后端状态，探针故障不暴露内部细节。"""
    available = threading.Event()
    polling = asyncio.Event()
    private = "private-node.example.test"

    def probe():
        if not available.is_set():
            raise RuntimeError(private)

    worker = SimpleNamespace(
        repository=SimpleNamespace(pending_candidates=lambda *_, **__: []),
        max_jobs=1,
        maintain=polling.wait,
        close=AsyncMock(),
    )
    monkeypatch.setattr(consumer, "_POLL_SECONDS", 0.02)
    monkeypatch.setattr(consumer, "_PROBE_INTERVAL", 0.05)
    monkeypatch.setattr(consumer, "_MAX_AGE", 0.35)
    async with consumer.sandbox_consumer(worker, readiness_probe=probe) as ready, serve_http(runner.app) as http:
        monkeypatch.setattr(runner.app.state, "is_ready", ready, raising=False)
        client = SandboxClient(base_url=str(http.base_url), token="fixture-internal-token")
        auth = {"Authorization": "Bearer fixture-internal-token"}
        assert (await http.get("/v1/ready")).status_code == 401
        with pytest.raises(UpstreamError):
            await client.require_ready()
        polling.set()
        async with asyncio.timeout(3):
            while "RuntimeError" not in caplog.text:
                await asyncio.sleep(0.02)
        failure = await http.get("/v1/ready", headers=auth)
        assert failure.status_code == 503 and private not in failure.text and private not in caplog.text
        available.set()
        async with asyncio.timeout(3):
            while (await http.get("/v1/ready", headers=auth)).status_code != 200:
                await asyncio.sleep(0.02)
        monkeypatch.setenv("YUXI_SKILL_PROJECTION_DIR", str(tmp_path))
        await client.require_ready()
        assert not list(tmp_path.iterdir())
        await client.prepare_command("owner")
        assert (tmp_path / "owner").is_dir()
        polling.clear()
        async with asyncio.timeout(3):
            while (await http.get("/v1/ready", headers=auth)).status_code != 503:
                await asyncio.sleep(0.02)


async def test_environment_verification_hides_engine_error_details(monkeypatch, caplog):
    """容器探针故障不得将 daemon 反射的环境值写进响应或日志。"""
    private_detail = "FIXTURE_ONLY reflected environment value"

    async def verification_error(operation):
        """在 Docker 边界注入可能包含环境数据的错误。"""
        raise EngineError(private_detail, 500)

    monkeypatch.setattr(runner.operations.AgentEnvRepository, "load_for_sync_runtime", lambda uid: {})
    monkeypatch.setattr(runner.app.state, "runner", SimpleNamespace(run=verification_error), raising=False)
    async with serve_http(runner.app) as client:
        result = await client.post(
            "/v1/environment-verifications",
            json={"uid": "fixture", "digests": {"TEST_VALUE": "0" * 64}},
            headers={"Authorization": "Bearer fixture-internal-token"},
        )
    assert result.status_code == 503
    assert result.json() == {"detail": "容器运行时不可用"}
    assert private_detail not in caplog.text


async def test_schedule_check_route_delegates_to_runner(monkeypatch):
    """计划适配器只接受检查输入，并为沙盒准备有界的固定 argv。"""
    seen = {}

    def resolve_uid(job_id, worker_id, script_digest):
        seen.update(job_id=job_id, worker_id=worker_id, script_digest=script_digest)
        return "fixture"

    async def run_request(operation):
        seen.update(argv=operation.argv, timeout=operation.timeout, output_budget=operation.output_budget, uid=operation.authorize())
        return {"output": "", "exit_code": 0, "truncated": False}

    monkeypatch.setattr(runner, "resolve_runner_authorized_check_uid", resolve_uid)
    monkeypatch.setattr(runner.app.state, "runner", SimpleNamespace(run=run_request), raising=False)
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
        sandbox_client = SandboxClient(base_url=str(client.base_url), token="fixture-internal-token")
        with pytest.raises(ValueError, match="内部路由"):
            await sandbox_client._request("POST", "http://other.test/v1/command", timeout=1)
        accepted = await sandbox_client.schedule_check(
            uid="fixture", check_job_id=job_id, worker_id="worker", script=script, scheduled_for=scheduled_for
        )
    assert accepted == ("", 0, False)
    assert seen["job_id"] == job_id
    assert seen["worker_id"] == "worker" and seen["uid"] == "fixture"
    assert seen["script_digest"] == hashlib.sha256(script.encode()).hexdigest()
    assert seen["argv"][:3] == ["/usr/bin/python3", "-I", "-c"]
    assert len(seen["argv"]) == 6 and seen["argv"][-2:] == [script, scheduled_for]
    assert seen["timeout"] == 20 and seen["output_budget"] == 24_576


async def test_runner_schedule_check_uses_restricted_postgres_role(monkeypatch):
    """受限 Runner 依当前检查状态和作业租约授权已登记的脚本。"""
    role = None
    conninfo = postgres_conninfo(os.environ["POSTGRES_URL"])
    try:
        async with isolated_schema("schedule_check_acl") as (schema, engine, postgres):
            role = f"{schema}_runner"
            session = async_sessionmaker(engine)
            now = utc_now()
            lease_deadline = now + timedelta(minutes=5)
            job_id, uid, owner, script = "ab" * 16, "schedule-owner", "worker", "true"
            digest = hashlib.sha256(script.encode()).hexdigest()

            def connect():
                """真正以受限角色连接，测试 Schema 与公开业务 Schema 隔离。"""
                return psycopg.connect(conninfo, autocommit=True, row_factory=dict_row, options=f"-csearch_path={schema} -crole={role}")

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
                await sync_schedule_check_authorization(admin_conn, runner_role=None)
            monkeypatch.setattr(script_check_authorization, "connect_postgres", connect)
            provider = SimpleNamespace(health=lambda: None)
            # 容器可用且数据库正常时，缺少专用 EXECUTE 依然阻止 Runner 就绪。
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                runner.probe_backend_readiness(provider)
            async with await psycopg.AsyncConnection.connect(conninfo, options=f"-csearch_path={schema}") as admin_conn:
                await sync_schedule_check_authorization(admin_conn, runner_role=role)
            runner.probe_backend_readiness(provider)
            with connect() as restricted:
                assert restricted.execute("SELECT current_user AS role").fetchone()["role"] == role
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    restricted.execute("SELECT payload FROM background_jobs").fetchone()

            async def run_request(operation):
                """只替换 Docker 副作用，实际使用 Runner 注入的数据库许可。"""
                assert operation.authorize() == uid
                return {"output": "", "exit_code": 0, "truncated": False}

            monkeypatch.setattr(runner.app.state, "runner", SimpleNamespace(run=run_request), raising=False)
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
        if role is not None:
            async with await psycopg.AsyncConnection.connect(conninfo) as admin_conn:
                await admin_conn.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


async def test_http_disconnect_keeps_occupancy_until_cleanup_and_never_stores_request_text(monkeypatch):
    """真实断连到达执行器。无法确认清理时持有占用，接管仅停止原进程。"""
    async with isolated_schema("runner_disconnect") as (schema, _, postgres):
        conninfo = postgres_conninfo(os.environ["POSTGRES_URL"])
        started = threading.Event()
        stopped = threading.Event()
        cleaned = threading.Event()
        released = threading.Event()
        launches = []

        def connect():
            return psycopg.connect(conninfo, autocommit=True, row_factory=dict_row, options=f"-csearch_path={schema}")

        def execute(operation, resource, observe, claim, process_started):
            assert claim()
            launches.append(operation.identity.command_id)
            observe(b"private-output")
            started.set()
            assert stopped.wait(8)
            return 0

        def probe(identity, resource, mode):
            assert mode in {"cancelled", "unknown"}
            stopped.set()
            return ProcessProbeResult("unknown", cleanup_pending=not cleaned.is_set())

        provider = SimpleNamespace(
            prepare_managed=lambda operation, ref: {"ref": ref},
            execute_managed=execute,
            probe_managed=probe,
            release_managed=lambda *_: released.set(),
        )
        repository = ExecutionRepository(connect)
        consumer = SandboxCommandRunner(provider, repository, max_jobs=1)
        try:
            await create_business_tables(postgres)
            monkeypatch.setattr(runner.app.state, "runner", consumer, raising=False)
            monkeypatch.setattr(runner, "resolve_runner_authorized_check_uid", lambda *_: "owner")
            async with serve_http(runner.app) as client:
                sandbox = SandboxClient(base_url=str(client.base_url), token="fixture-internal-token")
                task = asyncio.create_task(
                    sandbox.schedule_check(
                        uid="owner", check_job_id="a" * 32, worker_id="worker", script="private-script", scheduled_for="now"
                    )
                )
                assert await asyncio.to_thread(started.wait, 5)
                await consumer.maintain()
                with pytest.raises(StateConflictError, match="仍在执行"):
                    await sandbox.schedule_check(
                        uid="owner", check_job_id="a" * 32, worker_id="worker", script="private-script", scheduled_for="now"
                    )
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert await asyncio.to_thread(stopped.wait, 5)
            with connect() as connection:
                row = connection.execute("SELECT * FROM sandbox_executions").fetchone()
                assert row["status"] == "unknown" and row["cleanup_pending"] and not released.is_set()
                assert "private-script" not in str(row) and "private-output" not in str(row)
                assert not connection.execute("SELECT * FROM session_commands").fetchall()
                connection.execute("UPDATE sandbox_executions SET observed_at=now()-interval '1 minute'")
            with pytest.raises(StateConflictError, match="清理"):
                ExecutionRepository(connect).register_request("duplicate", "owner", 20, row["request_key"])
            cleaned.set()
            (recovered,) = repository.recover(1)
            await consumer._recover(recovered)
            assert released.is_set() and launches == [row["id"]]
            with connect() as connection:
                assert not connection.execute("SELECT * FROM sandbox_executions").fetchall()
        finally:
            stopped.set()
            await consumer.close()
