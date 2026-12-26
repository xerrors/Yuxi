"""Yuxi Schema 版本事实在真实 PostgreSQL 上的集成测试。"""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock

import pytest
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from test.integration.support.postgres_schema import (
    create_isolated_manager as _create_isolated_manager,
)
from test.integration.support.postgres_schema import (
    drop_isolated_schema as _drop_isolated_schema,
)
from test.integration.support.postgres_schema import (
    scoped_manager as _scoped_manager,
)
from yuxi.infrastructure.postgres.connection import postgres_conninfo
from yuxi.infrastructure.postgres.schema import (
    BUSINESS_SCHEMA_VERSION,
    KNOWLEDGE_SCHEMA_VERSION,
    get_schema_versions,
    require_current_schema,
)
from yuxi.migrations import main as schema_bootstrap
from yuxi.migrations.schema import (
    create_business_tables,
    create_schema_version_table,
    record_schema_version,
)
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.assistant.models.binding import Assistant
from yuxi.modules.assistant.models.inbox import AgentInbox
from yuxi.modules.assistant.models.wakeups import SessionWakeup
from yuxi.modules.knowledge.models import KnowledgeBase
from yuxi.modules.sandbox.models import UserSandbox
from yuxi.modules.schedules.models import ScheduledAgentJob
from yuxi.shared.datetime import utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest.mark.parametrize("business,knowledge", [(2, 1), (2, 2), (3, 2), (4, 2), (5, 2), (6, 2), (BUSINESS_SCHEMA_VERSION + 1, 2)])
async def test_incompatible_schema_is_rejected_without_modifying_data(monkeypatch, business, knowledge):
    """初始化器不隐式升级旧库，业务数据与两个域的版本均须保持原值。"""
    schema, admin, engine, manager = await _create_isolated_manager("pytest_old_business")
    try:
        await create_business_tables(manager)
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", business)
        await record_schema_version(manager, "knowledge", knowledge)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO users (username,uid,password_hash,role,login_failed_count,is_deleted) "
                    "VALUES ('existing','existing','original','user',0,0)"
                )
            )
        monkeypatch.setattr(manager, "initialize", lambda: None)
        monkeypatch.setattr(manager, "close", AsyncMock())
        with pytest.raises(RuntimeError, match="incomplete or incompatible"):
            await require_current_schema(manager)
        with pytest.raises(RuntimeError, match="Unsupported Yuxi schema"):
            await schema_bootstrap.initialize_schema(manager)
        assert await get_schema_versions(manager) == {"business": business, "knowledge": knowledge}
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT password_hash FROM users WHERE uid='existing'")) == "original"
            assert await conn.scalar(text("SELECT count(*) FROM oidc_identities")) == 0
    finally:
        await _drop_isolated_schema(schema, admin, engine)


async def test_schema_migration_lock_serializes_real_postgres_sessions() -> None:
    """两个 migrator 竞争同一 advisory lock 时只允许一个进入临界区。"""
    engine = create_async_engine(os.environ["POSTGRES_URL"], pool_pre_ping=True)
    manager = _scoped_manager(engine)
    first_entered = asyncio.Event()
    release_first = asyncio.Event()
    second_entered = asyncio.Event()

    async def first_migrator() -> None:
        async with manager.schema_migration_lock():
            first_entered.set()
            await release_first.wait()

    async def second_migrator() -> None:
        await first_entered.wait()
        async with manager.schema_migration_lock():
            second_entered.set()

    first_task = asyncio.create_task(first_migrator())
    second_task = asyncio.create_task(second_migrator())
    try:
        await asyncio.wait_for(first_entered.wait(), timeout=2)
        await asyncio.sleep(0.1)
        assert second_entered.is_set() is False
        release_first.set()
        await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=2)
        assert second_entered.is_set() is True
    finally:
        release_first.set()
        for task in (first_task, second_task):
            if not task.done():
                task.cancel()
        await asyncio.gather(first_task, second_task, return_exceptions=True)
        await engine.dispose()


async def test_schema_version_is_persisted_and_runtime_validation_fails_closed() -> None:
    """缺失、旧版、未来版本与有效 Schema 都形成精确启动结论。"""
    schema, admin_engine, scoped_engine, manager = await _create_isolated_manager("pytest_schema_version")

    try:
        with pytest.raises(RuntimeError, match="business=missing"):
            await require_current_schema(manager)

        await create_business_tables(manager)
        async with scoped_engine.begin() as connection:
            await connection.execute(
                text(
                    "INSERT INTO users (username,uid,password_hash,role,login_failed_count,is_deleted) "
                    "VALUES ('legacy-user','legacy-user','hash','user',0,0)"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO projects (id,uid,selection_status,workdir_path,directory_mode) "
                    "VALUES ('legacy-project','legacy-user','implicit','projects/legacy','managed')"
                )
            )
            await connection.execute(
                text(
                    "INSERT INTO sessions (thread_id,tree_root_thread_id,uid,agent_id,project_id,status,is_pinned) "
                    "VALUES ('legacy-thread','legacy-thread','legacy-user','main','legacy-project','active',false)"
                )
            )
        await create_schema_version_table(manager)
        previous_version = BUSINESS_SCHEMA_VERSION - 1
        await record_schema_version(manager, "business", previous_version)
        with pytest.raises(RuntimeError, match=f"business={previous_version}"):
            await require_current_schema(manager)
        assert await get_schema_versions(manager) == {"business": previous_version}
        async with scoped_engine.connect() as connection:
            assert await connection.scalar(text("SELECT count(*) FROM sessions WHERE thread_id='legacy-thread'")) == 1

        incompatible_version = BUSINESS_SCHEMA_VERSION + 1
        await record_schema_version(manager, "business", incompatible_version)
        with pytest.raises(RuntimeError, match=f"business={incompatible_version}"):
            await require_current_schema(manager)
        assert (await get_schema_versions(manager))["business"] == incompatible_version

        await record_schema_version(manager, "business", BUSINESS_SCHEMA_VERSION)
        with pytest.raises(RuntimeError, match="knowledge=missing"):
            await require_current_schema(manager)

        await record_schema_version(manager, "knowledge", KNOWLEDGE_SCHEMA_VERSION)
        await require_current_schema(manager)
        assert await get_schema_versions(manager) == {
            "business": BUSINESS_SCHEMA_VERSION,
            "knowledge": KNOWLEDGE_SCHEMA_VERSION,
        }
    finally:
        await _drop_isolated_schema(schema, admin_engine, scoped_engine)


async def test_fresh_initializer_creates_complete_baseline_and_restarts_without_changing_data(monkeypatch):
    """真实入口直接建立约束、沙盒与 checkpoint，重跑保留持久事实。"""
    schema, admin, engine, manager = await _create_isolated_manager("pytest_initial_baseline")
    manager.AsyncSession = async_sessionmaker(engine, expire_on_commit=False)
    pool = AsyncConnectionPool(
        conninfo=postgres_conninfo(os.environ["POSTGRES_URL"]),
        kwargs={"autocommit": True, "options": f"-c search_path={schema}"},
        open=False,
    )
    manager.langgraph_pool = pool
    monkeypatch.setattr(manager, "initialize", lambda: None)
    monkeypatch.setattr(manager, "close", AsyncMock())
    try:
        await pool.open()
        await schema_bootstrap.initialize_schema(manager)
        await require_current_schema(manager)
        assert await get_schema_versions(manager) == {"business": BUSINESS_SCHEMA_VERSION, "knowledge": KNOWLEDGE_SCHEMA_VERSION}
        async with engine.connect() as conn:
            tables = set((await conn.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"))).scalars())
            assert {
                "user_sandboxes",
                "session_commands",
                "sandbox_executions",
                "checkpoints",
                "checkpoint_blobs",
                "checkpoint_writes",
            } <= tables
            assert await conn.scalar(text("SELECT count(*) FROM checkpoint_migrations")) > 0
            paused_at = (
                await conn.execute(
                    text(
                        "SELECT data_type, is_nullable FROM information_schema.columns "
                        "WHERE table_schema = current_schema() AND table_name = 'user_sandboxes' AND column_name = 'paused_at'"
                    )
                )
            ).one()
            assert tuple(paused_at) == ("timestamp with time zone", "YES")
        async with engine.connect() as conn:
            mcp_columns = set(
                (
                    await conn.execute(
                        text(
                            "SELECT column_name FROM information_schema.columns "
                            "WHERE table_schema=current_schema() AND table_name='mcp_servers'"
                        )
                    )
                ).scalars()
            )
        assert {"mcp_servers", "mcp_connections", "mcp_oauth_attempts"} <= tables
        assert {"auth_mode", "oauth_config", "oauth_secret", "oauth_registration"} <= mcp_columns
        assert {"icon", "tags"}.isdisjoint(mcp_columns)
        async with manager.AsyncSession.begin() as session:
            session.add(UserSandbox(uid="fixture", envd_token="fixture-token", operation_id="fixture-operation"))
            session.add(KnowledgeBase(kb_id="existing", name="Preserved", kb_type="milvus"))
        async with engine.connect() as conn:
            sandbox_before = dict((await conn.execute(text("SELECT * FROM user_sandboxes WHERE uid='fixture'"))).mappings().one())
            assert sandbox_before["paused_at"] is None
            versions_before = (await conn.execute(text("SELECT * FROM yuxi_schema_migrations ORDER BY domain"))).all()
        await schema_bootstrap.initialize_schema(manager)
        async with engine.connect() as conn:
            assert dict((await conn.execute(text("SELECT * FROM user_sandboxes WHERE uid='fixture'"))).mappings().one()) == sandbox_before
            assert (await conn.execute(text("SELECT * FROM yuxi_schema_migrations ORDER BY domain"))).all() == versions_before
            assert await conn.scalar(text("SELECT name FROM knowledge_bases WHERE kb_id='existing'")) == "Preserved"
        with pytest.raises(IntegrityError, match="uq_knowledge_bases_active_name"):
            async with engine.begin() as conn:
                await conn.execute(text("INSERT INTO knowledge_bases (kb_id, name, kb_type) VALUES ('duplicate', 'PRESERVED', 'milvus')"))
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE knowledge_bases SET deleted_at=CURRENT_TIMESTAMP WHERE kb_id='existing'"))
            await conn.execute(text("INSERT INTO knowledge_bases (kb_id, name, kb_type) VALUES ('replacement', 'preserved', 'milvus')"))
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM knowledge_bases")) == 2
    finally:
        await pool.close()
        await _drop_isolated_schema(schema, admin, engine)


async def test_business_v4_upgrade_preserves_v3_data_and_is_repeatable():
    """正式 v3 离线升级到 v4：既有会话与计划保留，新增结构可由 ORM 写入，重复执行不再改写。"""
    from yuxi.migrations.business_v4 import upgrade
    from yuxi.migrations.business_v5 import upgrade as upgrade_channels
    from yuxi.migrations.business_v6 import upgrade as upgrade_coordination
    from yuxi.migrations.business_v7 import upgrade as upgrade_mail
    from yuxi.migrations.business_v8 import upgrade as upgrade_threads

    schema, admin, engine, manager = await _create_isolated_manager("business_v4_upgrade")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await create_business_tables(manager)
        await create_schema_version_table(manager)
        async with engine.begin() as conn:
            await _downgrade_to_business_v3(conn)
            await conn.execute(
                text(
                    "INSERT INTO users (username,uid,password_hash,role,login_failed_count,is_deleted) "
                    "VALUES ('owner','owner','hash','user',0,0)"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO projects (id,uid,selection_status,workdir_path,directory_mode) "
                    "VALUES ('project','owner','implicit','work','managed')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO agents (slug,backend_id,name,pics,config_json,share_config,visibility,is_builtin,is_default,created_by) "
                    "VALUES ('agent','ChatbotAgent','旧智能体','[]','{}','{}','private',false,false,'owner')"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO sessions (thread_id,tree_root_thread_id,uid,agent_id,project_id,status,is_pinned) "
                    "VALUES ('thread','thread','owner','agent','project','active',false)"
                )
            )
            await conn.execute(
                text("""
                    INSERT INTO scheduled_agent_jobs (
                        id,uid,creation_request_id,creation_intent_hash,project_id,agent_slug,name,prompt,tool_approval_mode,
                        cron_expression,timezone,enabled,next_run_at,created_at,updated_at
                    ) VALUES (
                        'job','owner','request','hash','project','agent','旧计划','开始','default',
                        '0 7 * * *','UTC',true,'2030-06-01T07:00:00Z',now(),now()
                    )
                """)
            )
        await record_schema_version(manager, "business", 3)
        await record_schema_version(manager, "knowledge", 2)

        await upgrade(manager)
        async with engine.connect() as conn:
            v4_applied = await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'"))
        await upgrade(manager)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'")) == v4_applied
        await upgrade_channels(manager)
        async with engine.connect() as conn:
            applied_at = await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'"))
        await upgrade_channels(manager)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'")) == applied_at
        await upgrade_coordination(manager)
        async with engine.connect() as conn:
            applied_at = await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'"))
        await upgrade_coordination(manager)
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'")) == applied_at
            # 还原已部署 v6 的旧表，保留一封未投递原件。
            await conn.execute(text("ALTER TABLE agent_inbox DROP COLUMN IF EXISTS sender_uid, DROP COLUMN IF EXISTS sender_name"))
            await conn.execute(
                text(
                    "INSERT INTO agent_inbox (id,uid,thread_id,source,title,content,created_at) "
                    "VALUES ('before','owner','thread','agent','原件','待投递',now())"
                )
            )
        await upgrade_mail(manager)
        async with engine.connect() as conn:
            applied_at = await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'"))
            old = await conn.execute(text("SELECT content,sender_uid,sender_name,input_id FROM agent_inbox WHERE id='before'"))
            assert old.one() == ("待投递", None, None, None)
        await upgrade_mail(manager)
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'")) == applied_at
            await conn.execute(text("ALTER TABLE agent_inbox DROP COLUMN IF EXISTS reply_to_inbox_id, DROP COLUMN IF EXISTS mail_root_id"))
            await conn.execute(text("DROP INDEX IF EXISTS ix_agent_inbox_sent"))
            await conn.execute(
                text(
                    "INSERT INTO agent_inbox (id,uid,thread_id,source,sender_uid,title,content,created_at) "
                    "VALUES ('old-mail','owner','thread','assistant_mail','sender','同一主题','旧信',now())"
                )
            )
        await upgrade_threads(manager)
        async with engine.connect() as conn:
            applied_at = await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'"))
            old = await conn.execute(text("SELECT content,sender_uid,reply_to_inbox_id,mail_root_id FROM agent_inbox WHERE id='old-mail'"))
            assert old.one() == ("旧信", "sender", None, None)
        await upgrade_threads(manager)
        await require_current_schema(manager)
        assert await get_schema_versions(manager) == {"business": BUSINESS_SCHEMA_VERSION, "knowledge": KNOWLEDGE_SCHEMA_VERSION}
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT applied_at FROM yuxi_schema_migrations WHERE domain='business'")) == applied_at
            job = await conn.execute(text("SELECT name, cron_expression, project_id FROM scheduled_agent_jobs WHERE id='job'"))
            assert job.one() == ("旧计划", "0 7 * * *", "project")
            assert await conn.scalar(text("SELECT count(*) FROM sessions WHERE thread_id='thread'")) == 1

        async with sessions.begin() as db:
            agent_id = await db.scalar(select(Agent.id).where(Agent.slug == "agent"))
            db.add(Assistant(uid="owner", agent_id=agent_id, project_id="project", main_thread_id="thread"))
            db.add(AgentInbox(id="letter", uid="owner", thread_id="thread", source="github", title="来信", content="正文"))
            db.add(
                SessionWakeup(
                    id="wakeup",
                    thread_id="thread",
                    uid="owner",
                    kind="github_watch",
                    due_at=utc_now(),
                    reason="检查",
                    instruction="继续",
                    idempotency_key="wakeup",
                    intent_hash="wakeup",
                )
            )
        async with sessions() as db:
            assert (await db.get(Assistant, "owner")).main_thread_id == "thread"
            assert (await db.get(AgentInbox, "letter")).content == "正文"
            assert (await db.get(SessionWakeup, "wakeup")).condition_data == {}
            assert (await db.get(ScheduledAgentJob, "job")).name == "旧计划"
    finally:
        await _drop_isolated_schema(schema, admin, engine)


async def test_business_v4_upgrade_rejects_retired_development_versions():
    """已退役的开发版本没有升级路径，版本与结构均保持原样。"""
    from yuxi.migrations.business_v4 import upgrade

    schema, admin, engine, manager = await _create_isolated_manager("business_v4_version_guard")
    try:
        await create_business_tables(manager)
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", 19)
        await record_schema_version(manager, "knowledge", 2)
        async with engine.connect() as conn:
            original_table = await conn.scalar(text("SELECT 'assistants'::regclass::oid"))

        with pytest.raises(RuntimeError, match="仅支持正式 business v3"):
            await upgrade(manager)

        assert await get_schema_versions(manager) == {"business": 19, "knowledge": 2}
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT 'assistants'::regclass::oid")) == original_table
    finally:
        await _drop_isolated_schema(schema, admin, engine)


async def test_business_v4_upgrade_rejects_v3_number_with_assistant_structure():
    """版本号同为 v3 但已含助理结构的开发库没有升级路径。"""
    from yuxi.migrations.business_v4 import upgrade

    schema, admin, engine, manager = await _create_isolated_manager("business_v4_structure_guard")
    try:
        await create_business_tables(manager)
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", 3)
        await record_schema_version(manager, "knowledge", 2)

        with pytest.raises(RuntimeError, match="已包含助理结构"):
            await upgrade(manager)

        assert await get_schema_versions(manager) == {"business": 3, "knowledge": 2}
    finally:
        await _drop_isolated_schema(schema, admin, engine)


async def _downgrade_to_business_v3(conn) -> None:
    """用当前 ORM 表构造正式 v3 结构：移除助理、唤醒和渠道表。"""
    await conn.execute(
        text(
            "DROP TABLE channel_deliveries, channel_replies, channel_wakeups, channel_routes, channel_pairings, channel_bindings, "
            "assistants, agent_inbox, session_wakeups"
        )
    )


async def test_business_v4_rejects_incomplete_target_and_rolls_back_partial_upgrade():
    """同号库缺列时不误报完成，旧库最后一步冲突也要回滚前面的建表。"""
    from sqlalchemy.exc import ProgrammingError

    from yuxi.migrations.business_v4 import upgrade

    schema, admin, engine, manager = await _create_isolated_manager("business_v4_partial")
    try:
        await create_business_tables(manager)
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", 4)
        await record_schema_version(manager, "knowledge", 2)
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE session_wakeups DROP COLUMN condition_data"))
        with pytest.raises(ProgrammingError, match="condition_data"):
            await upgrade(manager)
        await record_schema_version(manager, "business", BUSINESS_SCHEMA_VERSION)
        for check in (schema_bootstrap.initialize_schema, require_current_schema):
            with pytest.raises(ProgrammingError, match="condition_data"):
                await check(manager)

        async with engine.begin() as conn:
            await _downgrade_to_business_v3(conn)
            # 在最后一张表建索引时制造冲突，验证前面建立的表也会回滚。
            await conn.execute(text("CREATE INDEX ix_session_wakeups_due ON sessions (thread_id)"))
        await record_schema_version(manager, "business", 3)
        with pytest.raises(ProgrammingError, match="ix_session_wakeups_due"):
            await upgrade(manager)
        assert await get_schema_versions(manager) == {"business": 3, "knowledge": 2}
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT to_regclass('assistants') IS NULL"))
    finally:
        await _drop_isolated_schema(schema, admin, engine)


async def test_channel_migration_checks_registered_schema():
    """同版本缺少租约列时，启动与离线重跑均拒绝。"""
    from sqlalchemy.exc import ProgrammingError

    from yuxi.migrations.business_v8 import upgrade

    schema, admin, engine, manager = await _create_isolated_manager("channel_partial")
    try:
        await create_business_tables(manager)
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", BUSINESS_SCHEMA_VERSION)
        await record_schema_version(manager, "knowledge", KNOWLEDGE_SCHEMA_VERSION)
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE channel_bindings DROP COLUMN lease_until"))
        for check in (upgrade, require_current_schema):
            with pytest.raises(ProgrammingError, match="lease_until"):
                await check(manager)
    finally:
        await _drop_isolated_schema(schema, admin, engine)


async def test_business_v6_migration_preserves_inflight_replies_and_rolls_back_failed_upgrade():
    """真实 v5 约束和排队中的旧回信。注入最后一步冲突，检验同事务回滚和重试。"""
    from sqlalchemy.exc import ProgrammingError

    from yuxi.migrations.business_v6 import upgrade

    schema, admin, engine, manager = await _create_isolated_manager("assistant_upgrade")
    try:
        await create_business_tables(manager)
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", 5)
        await record_schema_version(manager, "knowledge", 2)
        async with engine.begin() as conn:
            for statement in (
                "ALTER TABLE channel_replies DROP COLUMN delivery_message_id, ALTER COLUMN message_id SET NOT NULL",
                "DROP TABLE channel_deliveries",
                """ALTER TABLE session_wakeups
                     DROP CONSTRAINT ck_session_wakeup_condition, DROP CONSTRAINT ck_session_wakeup_status,
                     ADD CONSTRAINT ck_session_wakeup_condition CHECK (
                          (kind='input_terminal' AND target_input_id IS NOT NULL) OR
                          (kind IN ('at','heartbeat','github_watch') AND target_input_id IS NULL)),
                     ADD CONSTRAINT partial_status CHECK (status IN ('pending','submitted','cancelled','failed'))""",
                """INSERT INTO users (username,uid,password_hash,role,login_failed_count,is_deleted)
                     VALUES ('old','old','fixture','user',0,0)""",
                """INSERT INTO channel_bindings (id,uid,provider,account,credential,status)
                     VALUES ('original','old','feishu','test','fixture','connected')""",
                """INSERT INTO channel_replies (binding_id,message_id,dedup_key,body,position,attempts,due_at)
                     VALUES ('original','message','key','pending',2,3,NOW())""",
            ):
                await conn.execute(text(statement))
        with pytest.raises(ProgrammingError, match="ck_session_wakeup_status"):
            await upgrade(manager)
        assert await get_schema_versions(manager) == {"business": 5, "knowledge": 2}
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT to_regclass('channel_deliveries')")) is None
            assert await conn.scalar(
                text("SELECT attnotnull FROM pg_attribute WHERE attrelid='channel_replies'::regclass AND attname='message_id'")
            )
            await conn.execute(text("ALTER TABLE session_wakeups RENAME CONSTRAINT partial_status TO ck_session_wakeup_status"))
        await upgrade(manager)
        assert await get_schema_versions(manager) == {"business": 6, "knowledge": 2}
        await upgrade(manager)
        async with engine.begin() as conn:
            result = await conn.execute(
                text(
                    "SELECT binding_id,message_id,dedup_key,body,position,attempts,due_at IS NOT NULL,delivery_message_id "
                    "FROM channel_replies"
                )
            )
            assert result.one() == ("original", "message", "key", "pending", 2, 3, True, None)
            await conn.execute(text("ALTER TABLE session_wakeups DROP CONSTRAINT ck_session_wakeup_condition"))
        from yuxi.migrations.business_v7 import upgrade as upgrade_mail

        for check in (upgrade, upgrade_mail):
            with pytest.raises(RuntimeError, match="约束不完整"):
                await check(manager)
    finally:
        await _drop_isolated_schema(schema, admin, engine)


async def test_business_v7_rejects_partial_sender_schema_without_advancing_version():
    """半成品列的类型冲突不能发布版本；同事务新增的列也必须回滚。"""
    from yuxi.migrations.business_v7 import upgrade
    from yuxi.migrations.business_v8 import upgrade as upgrade_threads

    schema, admin, engine, manager = await _create_isolated_manager("mail_partial")
    try:
        await create_business_tables(manager)
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", 6)
        await record_schema_version(manager, "knowledge", 2)
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE agent_inbox DROP COLUMN sender_uid, ALTER COLUMN sender_name TYPE text"))
        with pytest.raises(RuntimeError, match="站内信"):
            await upgrade(manager)
        assert await get_schema_versions(manager) == {"business": 6, "knowledge": 2}
        async with engine.begin() as conn:
            assert not await conn.scalar(
                text("""
                SELECT EXISTS (SELECT 1 FROM pg_attribute
                WHERE attrelid='agent_inbox'::regclass AND attname='sender_uid' AND NOT attisdropped)
            """)
            )
            await conn.execute(text("ALTER TABLE agent_inbox DROP COLUMN sender_name"))
        await upgrade(manager)
        await upgrade_threads(manager)
        await require_current_schema(manager)
    finally:
        await _drop_isolated_schema(schema, admin, engine)


async def test_business_v8_rejects_partial_mail_thread_schema():
    """错误列不能发布新版本，失败时新增列回滚，版本登记后仍检查索引。"""
    from yuxi.migrations.business_v8 import upgrade

    schema, admin, engine, manager = await _create_isolated_manager("mail_thread_partial")
    try:
        await create_business_tables(manager)
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", 7)
        await record_schema_version(manager, "knowledge", 2)
        async with engine.begin() as conn:
            await conn.execute(text("ALTER TABLE agent_inbox DROP COLUMN reply_to_inbox_id, ALTER COLUMN mail_root_id TYPE text"))
        with pytest.raises(RuntimeError, match="往来"):
            await upgrade(manager)
        assert await get_schema_versions(manager) == {"business": 7, "knowledge": 2}
        async with engine.begin() as conn:
            assert not await conn.scalar(
                text(
                    "SELECT 1 FROM pg_attribute WHERE attrelid='agent_inbox'::regclass AND attname='reply_to_inbox_id' AND NOT attisdropped"
                )
            )
            await conn.execute(text("ALTER TABLE agent_inbox DROP COLUMN mail_root_id"))
            await conn.execute(text("ALTER TABLE agent_inbox ADD COLUMN mail_root_id varchar(64)"))
            await conn.execute(
                text("CREATE UNIQUE INDEX ix_agent_inbox_mail_root ON agent_inbox(mail_root_id) WHERE mail_root_id IS NOT NULL")
            )
        with pytest.raises(RuntimeError, match="往来"):
            await upgrade(manager)
        assert await get_schema_versions(manager) == {"business": 7, "knowledge": 2}
        async with engine.begin() as conn:
            await conn.execute(text("DROP INDEX ix_agent_inbox_mail_root"))
        await upgrade(manager)
        async with engine.begin() as conn:
            await conn.execute(text("DROP INDEX ix_agent_inbox_sent"))
        for check in (upgrade, require_current_schema):
            with pytest.raises(RuntimeError, match="往来"):
                await check(manager)
    finally:
        await _drop_isolated_schema(schema, admin, engine)
