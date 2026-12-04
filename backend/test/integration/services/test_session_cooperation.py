"""真实 PostgreSQL 验证统一 Session 的队列、树范围和并发领取。"""

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from agent_run_test_helpers import cleanup_agent_run_threads, create_agent_run
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from yuxi.modules.agents.services.run_lifecycle import complete_run_runtime_cleanup
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.models.cooperation import CooperationEvent
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.cooperation import CooperationRepository
from yuxi.modules.agents.repositories.definitions import DEFAULT_SHARE_CONFIG
from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.scope import ActorScope
from yuxi.modules.agents.services.cooperation import SessionCooperationService
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.shared.datetime import utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture()
async def tree(monkeypatch, tmp_path):
    """每个用例建立独立用户和树，沙盒清理为替身，输出与范围从数据库回读。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    load_models()
    engine = create_async_engine(os.environ["POSTGRES_URL"])
    factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def transaction():
        async with factory() as db:
            async with db.begin():
                yield db

    monkeypatch.setattr(pg_manager, "get_async_session_context", transaction)
    monkeypatch.setattr(
        "yuxi.modules.agents.services.run_lifecycle.get_sandbox_provider",
        lambda: SimpleNamespace(cleanup_run=lambda *_: None),
    )

    monkeypatch.setattr(
        "yuxi.modules.agents.services.input_config.model_cache.get_model_info",
        lambda spec: SimpleNamespace(model_type="chat"),
    )
    monkeypatch.setattr(
        "yuxi.modules.agents.services.input_config.system_options",
        SimpleNamespace(get=AsyncMock(return_value={"default_model": "test:mock"})),
    )
    monkeypatch.setattr("yuxi.modules.agents.services.cooperation.deliver", AsyncMock())
    monkeypatch.setattr("yuxi.modules.agents.services.scheduler.deliver", AsyncMock())
    run_id, thread_id, _message_id = await create_agent_run(
        factory,
        prefix="cooperation",
        message_content="PRIVATE_ROOT_HISTORY",
        input_payload={
            "context_snapshot": {
                "model": "test:mock",
                "tool_approval_mode": "always_trust",
                "tools": [],
                "system_prompt": "CONFIG",
            },
        },
        status="pending",
    )
    async with transaction() as db:
        root = await db.scalar(select(Session).where(Session.thread_id == thread_id))
        run = await db.get(AgentRun, run_id)
        root.config_snapshot = dict(run.input_payload["context_snapshot"])
        agent_slug = f"cooperation-{thread_id[-12:]}"
        root.agent_id = run.agent_slug = agent_slug
        db.add(
            Agent(
                slug=agent_slug,
                name="统一测试配置",
                backend_id="ChatbotAgent",
                visibility="private",
                created_by=root.uid,
                share_config=DEFAULT_SHARE_CONFIG,
                config_json={"context": {"tools": []}},
            )
        )
        _, acquired = await AgentRunRepository(db).mark_running(run_id, worker_id="root-worker", lease_seconds=120)
        assert acquired
        uid = root.uid
        project = await db.get(Project, root.project_id)
        (user_workspace_dir(uid) / project.workdir_path).mkdir(parents=True)
    try:
        yield factory, run_id, thread_id, uid
    finally:
        async with factory() as db:
            thread_ids = list((await db.scalars(select(Session.thread_id).where(Session.uid == uid))).all())
        try:
            await cleanup_agent_run_threads(factory, thread_ids)
            async with factory() as db:
                await db.execute(delete(Agent).where(Agent.slug.like(f"{agent_slug}-%")))
                await db.commit()
        finally:
            await engine.dispose()


async def child(tree, name="reviewer", call_id="create-reviewer"):
    """通过真实输入主链路创建成员。"""
    factory, run_id, _, uid = tree
    async with factory() as db:
        return await SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker").create_session(
            name=name, description=f"EXPLICIT_{name}", call_id=call_id
        )


@pytest.fixture
def cooperation_depth_two(monkeypatch):
    """递归场景显式允许第二层，避免依赖系统默认值或共享配置。"""
    monkeypatch.setattr(
        "yuxi.modules.agents.services.cooperation.system_options",
        SimpleNamespace(get=AsyncMock(return_value={"max_cooperation_depth": 2})),
    )


async def test_creation_is_idempotent_and_context_is_independent(tree):
    factory, _, root_id, _ = tree
    created = await child(tree)
    replay = await child(tree)
    assert created == replay
    async with factory() as db:
        member = await db.scalar(select(Session).where(Session.thread_id == created["session_id"]))
        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        assert member.tree_root_thread_id == root_id and member.parent_thread_id == root_id
        assert member.project_id == root.project_id and member.agent_id == root.agent_id
        run = await db.get(AgentRun, created["run_id"])
        assert run.run_type == "chat" and run.runtime_scope_id == root_id
        assert run.input_payload["context_snapshot"]["model"] == "test:mock"
        messages = list((await db.scalars(select(Message).where(Message.session_record_id == member.id))).all())
        assert [message.content for message in messages] == ["EXPLICIT_reviewer"]
        assert "PRIVATE_ROOT_HISTORY" not in str(run.input_payload)
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.thread_id == member.thread_id)) == 1
    with pytest.raises(ValueError, match="名称"):
        await child(tree, name="other", call_id="create-reviewer")


@pytest.mark.parametrize("name", ["../bbb"])
async def test_creation_rejects_paths_without_persisting_children(tree, name):
    """直接调用服务也不能用路径名称生成子会话或输入。"""
    factory, _, root_id, _ = tree
    async with factory() as db:
        before_inputs = await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.thread_id == root_id))
    with pytest.raises(ValueError, match="name"):
        await child(tree, name=name)
    async with factory() as db:
        members = list((await db.scalars(select(Session).where(Session.tree_root_thread_id == root_id))).all())
        assert [member.thread_id for member in members] == [root_id]
        assert await db.scalar(select(func.count()).select_from(AgentInput).where(AgentInput.thread_id == root_id)) == before_inputs


async def test_lost_worker_publishes_failure_to_waiting_member(tree, monkeypatch):
    """失联子 Run 的终态必须进入持久 mailbox，使协作等待可恢复。"""

    from yuxi.modules.agents.services.leases import reconcile_expired_run_leases

    factory, run_id, root_id, uid = tree
    member = await child(tree)
    monkeypatch.setattr("yuxi.modules.agents.services.leases.reconcile_pending_runtime_cleanups", AsyncMock())
    async with factory() as db:
        _, acquired = await AgentRunRepository(db).mark_running(member["run_id"], worker_id="lost-worker", lease_seconds=120)
        assert acquired
        run = await db.get(AgentRun, member["run_id"])
        run.lease_expires_at = utc_now() - timedelta(seconds=1)
        await db.commit()
    assert member["run_id"] in await reconcile_expired_run_leases()
    async with factory() as db:
        updates = await SessionCooperationService(db, run_id=run_id, uid=uid, worker_id="root-worker").wait_updates(
            targets=[member["session_id"]], after_cursor=0, timeout_seconds=300
        )
        assert any(update.get("status") == "failed" for update in updates["updates"]), updates
        assert (await db.get(AgentTurn, member["turn_id"])).status == "failed"


async def test_durable_tree_and_run_binding_reject_wrong_owner(tree):
    """绕过服务直接写入错误树归属和 runtime，数据库必须拒绝。"""
    from sqlalchemy import text
    from sqlalchemy.exc import IntegrityError

    factory, run_id, root_id, _ = tree
    member = await child(tree)
    async with factory() as db:
        with pytest.raises(IntegrityError, match="fk_agent_runs_session_runtime_scope"):
            async with db.begin_nested():
                await db.execute(
                    text("UPDATE agent_runs SET runtime_scope_id=:child WHERE id=:run"),
                    {"child": member["session_id"], "run": run_id},
                )
        with pytest.raises(IntegrityError, match="fk_sessions_tree_owner|fk_sessions_project_uid"):
            async with db.begin_nested():
                await db.execute(
                    text("UPDATE sessions SET uid='other-owner' WHERE thread_id=:thread"),
                    {"thread": member["session_id"]},
                )
        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        assert root.thread_id == root.tree_root_thread_id


async def complete_member(factory, member, content):
    """持久化精确输出，供跨轮任务观察断言使用。"""
    from yuxi.modules.agents.repositories.turn import AgentTurnRepository

    async with factory() as db:
        repo = AgentRunRepository(db)
        run, acquired = await repo.mark_running(member["run_id"], worker_id="result-worker", lease_seconds=120)
        assert acquired
        output = Message(
            session_record_id=run.session_record_id,
            role="assistant",
            content=content,
            message_type="text",
            turn_id=run.turn_id,
            run_id=run.id,
        )
        db.add(output)
        await db.flush()
        run.output_message_id = output.id
        await repo.set_terminal_status(run.id, status="completed", worker_id="result-worker")
        run.runtime_cleanup_pending = False
        await AgentTurnRepository(db).set_terminal(await db.get(AgentTurn, run.turn_id), status="completed", result_run_id=run.id)
        await db.commit()


@pytest.mark.parametrize("lock_owner", ["dispatch", "configuration", "continue", "run_owner", "run_terminal", "turn"])
async def test_message_foreign_keys_do_not_deadlock_session_writers(tree, monkeypatch, lock_owner):
    """树通知与会话写入并发时，外键键共享锁不得形成反向等待。"""
    from sqlalchemy import text

    from yuxi.modules.agents.repositories.turn import AgentTurnRepository
    from yuxi.modules.agents.services.cooperation import control_tree

    factory, run_id, root_id, uid = tree
    async with factory() as db:
        run = await db.get(AgentRun, run_id)
        await AgentRunRepository(db).set_terminal_status(run_id, status="failed", worker_id="root-worker")
        await AgentTurnRepository(db).set_terminal(await db.get(AgentTurn, run.turn_id), status="failed")
        await db.commit()
    await complete_run_runtime_cleanup(run)
    monkeypatch.setattr("yuxi.modules.agents.services.scheduler.dispatch_next_input", AsyncMock())
    locked = asyncio.Event()
    tree_lock = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))")
    key = {"key": f"cooperation:{root_id}"}

    async def writer():
        """在真实行锁已领取后申请树锁，固定竞争顺序。"""
        async with factory() as db:
            repo = SessionRepository(db)
            if lock_owner == "continue":
                original = db.scalars

                async def scalars(statement, *args, **kwargs):
                    """只观察整树控制实际完成的行锁查询。"""
                    result = await original(statement, *args, **kwargs)
                    if statement._for_update_arg is not None:
                        locked.set()
                    return result

                monkeypatch.setattr(db, "scalars", scalars)
                await control_tree(
                    db=db,
                    scope=ActorScope(uid=uid, app_id=None),
                    thread_id=root_id,
                    idempotency_key=str(uuid.uuid4()),
                    stopped=False,
                )
            else:
                if lock_owner == "dispatch":
                    await repo.lock_session_by_thread_id(root_id)
                elif lock_owner == "configuration":
                    root = await repo.lock_session_by_thread_id(root_id)
                    root.config_snapshot = {**root.config_snapshot, "system_prompt": "UPDATED"}
                    await db.flush()
                elif lock_owner == "run_owner":
                    await AgentRunRepository(db).lock_run_for_user(run_id, uid)
                elif lock_owner == "run_terminal":
                    await AgentRunRepository(db)._lock_run(run_id)
                else:
                    run = await db.get(AgentRun, run_id)
                    await AgentTurnRepository(db).get_for_scope(
                        turn_id=run.turn_id, thread_id=root_id, uid=uid, app_id=None, for_update=True
                    )
                locked.set()
                await db.execute(tree_lock, key)
                await db.commit()

    async with factory() as db:
        root = await db.scalar(select(Session).where(Session.thread_id == root_id))
        await db.execute(tree_lock, key)
        task = asyncio.create_task(writer())
        try:
            await asyncio.wait_for(locked.wait(), 3)
            await CooperationRepository(db).append(
                sender=root,
                recipient=root,
                key=f"lock-{lock_owner}",
                kind="message",
                content="available",
                run_id=run_id,
                turn_id=run.turn_id,
            )
            await db.commit()
            await asyncio.wait_for(task, 3)
        finally:
            await db.rollback()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    async with factory() as db:
        assert await db.scalar(select(CooperationEvent.id).where(CooperationEvent.idempotency_key == f"lock-{lock_owner}"))


async def test_expired_lease_failure_does_not_block_other_runs(tree, monkeypatch):
    """单条失联收敛失败后，另一条 Run 的失败终态仍持久化。"""

    from yuxi.modules.agents.services.leases import reconcile_expired_run_leases

    factory, _, _, _ = tree
    bad = await child(tree, name="bad-lease", call_id="bad-lease")
    good = await child(tree, name="good-lease", call_id="good-lease")
    async with factory() as db:
        for member in (bad, good):
            run, acquired = await AgentRunRepository(db).mark_running(member["run_id"], worker_id="expired", lease_seconds=120)
            assert acquired
            run.lease_expires_at = utc_now() - timedelta(seconds=2)
        await db.commit()
    original = AgentRunRepository.reconcile_expired_lease

    async def reconcile(repo, run_id, **kwargs):
        """只注入一个记录的恢复故障。"""
        if run_id == bad["run_id"]:
            raise RuntimeError("single record failure")
        return await original(repo, run_id, **kwargs)

    monkeypatch.setattr(AgentRunRepository, "reconcile_expired_lease", reconcile)
    with pytest.raises(RuntimeError, match="失联执行恢复失败：1"):
        await reconcile_expired_run_leases()
    async with factory() as db:
        assert (await db.get(AgentRun, bad["run_id"])).status == "running"
        assert (await db.get(AgentRun, good["run_id"])).status == "failed"
        assert (await db.get(AgentTurn, good["turn_id"])).status == "failed"


async def _define_target_agent(tree, *, suffix="target", visibility="private", owner=None, shared_uid=None):
    """建立提示词、工具与模型均不同的独立配置，由树 fixture 清理。"""
    factory, run_id, _, uid = tree
    async with factory() as db:
        run = await db.get(AgentRun, run_id)
        slug = f"{run.agent_slug}-{suffix}"
        db.add(
            Agent(
                slug=slug,
                name="独立核验角色",
                description="核验并交付证据",
                backend_id="ChatbotAgent",
                visibility=visibility,
                created_by=owner or uid,
                share_config={
                    "version": 2,
                    "read_scope": {"access_level": "user", "department_ids": [], "user_uids": [shared_uid or uid]},
                    "manage_scope": None,
                },
                config_json={
                    "context": {
                        "system_prompt": "TARGET_CONFIG",
                        "tools": ["ask_user_question"],
                        "model": "test:target",
                    }
                },
            )
        )
        await db.commit()
    return slug


async def _retry_root_with_new_owner(tree):
    """通过真实 retry 释放、运行时清理和重新领取切换执行身份。"""
    factory, run_id, _, _ = tree
    async with factory() as db:
        run = await db.get(AgentRun, run_id)
        assert await AgentRunRepository(db).release_lease_for_retry(run_id, worker_id="root-worker")
        await db.commit()
        await complete_run_runtime_cleanup(run)
    async with factory() as db:
        _, acquired = await AgentRunRepository(db).mark_running(run_id, worker_id="retry-worker", lease_seconds=120)
        assert acquired
        await db.commit()


async def _wait_for_database_blocker(factory, waiting_pid, blocking_pid):
    """从独立连接确认 PostgreSQL 的真实阻塞边，而非凭协程时序推断。"""
    from sqlalchemy import text

    try:
        async with asyncio.timeout(3):
            async with factory() as db:
                while not await db.scalar(
                    text("SELECT :blocking_pid = ANY(pg_blocking_pids(:waiting_pid))"),
                    {"waiting_pid": waiting_pid, "blocking_pid": blocking_pid},
                ):
                    await asyncio.sleep(0.01)
    except TimeoutError as error:
        raise AssertionError(f"PostgreSQL 连接 {waiting_pid} 未被持锁连接 {blocking_pid} 阻塞") from error


async def _read_run(factory, run_id):
    """清理入口使用独立回读的已提交 Run。"""
    async with factory() as db:
        return await db.get(AgentRun, run_id)


async def _cancel_pending_tasks(*tasks):
    """失败时释放本例后台协程，避免遗留事务阻塞后续清理。"""
    for task in tasks:
        if task is not None and not task.done():
            task.cancel()
    await asyncio.gather(*(task for task in tasks if task is not None), return_exceptions=True)
