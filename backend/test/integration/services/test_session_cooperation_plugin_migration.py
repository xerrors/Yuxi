"""在真实 PostgreSQL 核对协作插件升级前后的快照。"""

import pytest
from agent_run_test_helpers import create_agent_run
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from test.integration.support.postgres_schema import create_isolated_manager, drop_isolated_schema
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_current_schema
from yuxi.migrations.schema import create_business_tables, create_schema_version_table, record_schema_version
from yuxi.migrations.session_cooperation_plugin import upgrade_session_cooperation_plugin
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.definitions import DEFAULT_SHARE_CONFIG
from yuxi.shared.datetime import utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_existing_cooperation_is_preserved_after_draining_waitpoint():
    """旧等待点阻止切换，结清后升级现行配置并保留执行历史。"""
    schema, admin, engine, manager = await create_isolated_manager("pytest_coop_upgrade")
    try:
        await create_business_tables(manager)
        await create_schema_version_table(manager)
        await record_schema_version(manager, "business", 12)
        await record_schema_version(manager, "knowledge", 2)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        frozen = {"model": "test:chat", "tool_approval_mode": "default", "plugins": []}
        original = {"context": {**frozen, "plugins": ["knowledge-base"]}}
        run_id, thread_id, _ = await create_agent_run(
            factory,
            prefix="coop_upgrade",
            message_content="历史消息",
            input_payload={"context_snapshot": frozen},
            status="interrupted",
        )
        async with factory.begin() as db:
            run = await db.get(AgentRun, run_id)
            turn_id = run.turn_id
            turn = await db.get(AgentTurn, turn_id)
            turn.status = "waiting"
            turn.waitpoint = {"kind": "cooperation", "run_id": run_id}
            session = await db.get(Session, run.session_record_id)
            session.config_snapshot = frozen
            session_id = session.id
            db.add(
                Agent(
                    slug=session.agent_id,
                    name="旧智能体",
                    backend_id="ChatbotAgent",
                    visibility="private",
                    created_by=session.uid,
                    config_json=original,
                    share_config=DEFAULT_SHARE_CONFIG,
                )
            )

        async with engine.begin() as writer:
            await writer.execute(text("LOCK TABLE agent_inputs IN ROW EXCLUSIVE MODE"))
            with pytest.raises(DBAPIError, match="could not obtain lock"):
                await upgrade_session_cooperation_plugin(manager)
        with pytest.raises(RuntimeError, match="请先排空"):
            await upgrade_session_cooperation_plugin(manager)
        assert await get_schema_versions(manager) == {"business": 12, "knowledge": 2}
        async with factory.begin() as db:
            assert await db.scalar(select(Agent.config_json)) == original
            assert (await db.get(Session, session_id)).config_snapshot == frozen
            turn = await db.get(AgentTurn, turn_id)
            turn.status = "cancelled"
            turn.waitpoint = None
            turn.finished_at = utc_now()

        await upgrade_session_cooperation_plugin(manager)
        await require_current_schema(manager)
        async with factory.begin() as db:
            agent = await db.scalar(select(Agent))
            assert agent.config_json == {"context": {**frozen, "plugins": ["knowledge-base", "session-cooperation"]}}
            assert (await db.get(Session, session_id)).config_snapshot == {**frozen, "plugins": ["session-cooperation"]}
            assert (await db.get(AgentRun, run_id)).input_payload == {"context_snapshot": frozen}
            saved_input = await db.scalar(select(AgentInput).where(AgentInput.thread_id == thread_id))
            assert saved_input.input_payload == {"context_snapshot": frozen}
            agent.config_json = original

        await upgrade_session_cooperation_plugin(manager)
        async with factory() as db:
            assert await db.scalar(select(Agent.config_json)) == original
            assert (await db.get(Session, session_id)).config_snapshot["plugins"] == ["session-cooperation"]
    finally:
        await drop_isolated_schema(schema, admin, engine)
