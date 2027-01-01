"""Yuxi Schema 版本事实在真实 PostgreSQL 上的集成测试。"""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock

import pytest
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from test.integration.support.postgres_schema import isolated_schema
from test.integration.support.postgres_schema import scoped_manager as _scoped_manager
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
    create_knowledge_tables,
    create_schema_version_table,
    record_schema_version,
)
from yuxi.modules.knowledge.models import KnowledgeBase
from yuxi.modules.sandbox.models import UserSandbox

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest.mark.parametrize("business,knowledge", [(2, 1), (2, 2), (3, 2), (4, 2), (3, 3)])
async def test_incompatible_schema_is_rejected_without_modifying_data(monkeypatch, business, knowledge):
    """初始化器不隐式升级旧库，业务数据与两个域的版本均须保持原值。"""
    async with isolated_schema("pytest_old_business") as (schema, engine, manager):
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
    async with isolated_schema("pytest_schema_version") as (_, scoped_engine, manager):
        with pytest.raises(RuntimeError, match="business=missing"):
            await require_current_schema(manager)

        await create_business_tables(manager)
        await create_knowledge_tables(manager)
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


async def test_fresh_initializer_creates_complete_baseline_and_restarts_without_changing_data(monkeypatch):
    """真实入口直接建立约束、沙盒与 checkpoint，重跑保留持久事实。"""
    async with isolated_schema("pytest_initial_baseline") as (schema, engine, manager):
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
                assert (
                    dict((await conn.execute(text("SELECT * FROM user_sandboxes WHERE uid='fixture'"))).mappings().one()) == sandbox_before
                )
                assert (await conn.execute(text("SELECT * FROM yuxi_schema_migrations ORDER BY domain"))).all() == versions_before
                assert await conn.scalar(text("SELECT name FROM knowledge_bases WHERE kb_id='existing'")) == "Preserved"
            with pytest.raises(IntegrityError, match="uq_knowledge_bases_active_name"):
                async with engine.begin() as conn:
                    await conn.execute(
                        text("INSERT INTO knowledge_bases (kb_id, name, kb_type) VALUES ('duplicate', 'PRESERVED', 'milvus')")
                    )
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE knowledge_bases SET deleted_at=CURRENT_TIMESTAMP WHERE kb_id='existing'"))
                await conn.execute(text("INSERT INTO knowledge_bases (kb_id, name, kb_type) VALUES ('replacement', 'preserved', 'milvus')"))
            async with engine.connect() as conn:
                assert await conn.scalar(text("SELECT count(*) FROM knowledge_bases")) == 2
        finally:
            await pool.close()


async def test_dispatch_upgrade_preserves_pending_cleanup_and_rolls_back_on_failure():
    """业务 3、知识 2 各升一版。升级失败保留原版本，重跑不重复登记图谱清理。"""
    from yuxi.migrations.dispatch_and_cleanup import upgrade
    from yuxi.modules.background_jobs.models import BackgroundJobRecord

    async with isolated_schema("pytest_dispatch_upgrade") as (_, engine, manager):
        await create_business_tables(manager)
        await create_knowledge_tables(manager)
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", 3)
        await record_schema_version(manager, "knowledge", 2)
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE agent_run_dispatches"))
            await conn.execute(text("ALTER TABLE knowledge_bases DROP COLUMN graph_status"))
            await conn.execute(text("ALTER TABLE knowledge_files DROP COLUMN image_attempt"))
            # 保留 retired_parse，模拟升级中途遇到同名列。
            await conn.execute(
                text("""
                    INSERT INTO knowledge_projection_outbox(event_key,kb_id,aggregate_id,generation,operation,status)
                    VALUES ('file:f:g1:deleted','kb','f',1,'file_deleted','pending')
                """)
            )
            await conn.execute(
                text("""
                    INSERT INTO knowledge_bases(kb_id,name,kb_type,additional_params)
                    VALUES ('kb','待清理','milvus','{"graph_build_config":{}}'),
                           ('keep','已有图谱','milvus','{"graph_build_config":{}}'),
                           ('empty','未建图','milvus','{}')
                """)
            )
        with pytest.raises(RuntimeError, match="Unsupported Yuxi schema"):
            await schema_bootstrap.initialize_schema(manager)
        with pytest.raises(DBAPIError, match="retired_parse"):
            await upgrade(manager)
        assert await get_schema_versions(manager) == {"business": 3, "knowledge": 2}
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT to_regclass('agent_run_dispatches')")) is None
            await conn.execute(text("ALTER TABLE knowledge_projection_outbox DROP COLUMN retired_parse"))
            await conn.execute(text("ALTER TABLE workspace_usage RENAME TO missing_usage"))
        with pytest.raises(RuntimeError, match="workspace_usage"):
            await upgrade(manager)
        assert await get_schema_versions(manager) == {"business": 3, "knowledge": 2}
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT to_regclass('agent_run_dispatches')")) is None
            await conn.execute(text("ALTER TABLE missing_usage RENAME TO workspace_usage"))
        async with manager.AsyncSession.begin() as session:
            for action in ("parse", "index"):
                session.add(BackgroundJobRecord(id=action, name=action, type=f"knowledge_{action}", payload={"kb_id": "kb"}))
        with pytest.raises(RuntimeError, match="多个未完成"):
            await upgrade(manager)
        assert await get_schema_versions(manager) == {"business": 3, "knowledge": 2}
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT to_regclass('agent_run_dispatches')")) is None
            await conn.execute(text("UPDATE background_jobs SET status='cancelled' WHERE id='index'"))
        await upgrade(manager)
        assert await get_schema_versions(manager) == {"business": 4, "knowledge": 3}
        await upgrade(manager)
        await require_current_schema(manager)
        await schema_bootstrap.initialize_schema(manager)
        async with engine.begin() as conn:
            assert (
                await conn.execute(
                    text("SELECT aggregate_id, status, retired_parse FROM knowledge_projection_outbox WHERE operation='file_deleted'")
                )
            ).one() == (
                "f",
                "pending",
                None,
            )
            statuses = dict((await conn.execute(text("SELECT kb_id, graph_status FROM knowledge_bases"))).all())
            assert statuses == {"empty": "empty", "keep": "ready", "kb": "stale"}
            assert await conn.scalar(text("SELECT count(*) FROM knowledge_projection_outbox WHERE operation='graph_cleanup'")) == 1
            assert await conn.scalar(text("SELECT count(*) FROM agent_run_dispatches")) == 0
            await conn.execute(text("DROP TABLE agent_run_dispatches"))
        for check in (require_current_schema, schema_bootstrap.initialize_schema, upgrade):
            with pytest.raises(RuntimeError, match="agent_run_dispatches"):
                await check(manager)
