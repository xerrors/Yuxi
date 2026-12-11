"""离线保留旧智能体和会话的协作选择。"""

import argparse
import asyncio
import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from yuxi.infrastructure.postgres.manager import PostgresManager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.infrastructure.postgres.schema import get_schema_versions, require_workspace_schema
from yuxi.migrations.schema import schema_migration_lock
from yuxi.modules.agents.models.runs import AGENT_RUN_TERMINAL_STATUSES
from yuxi.modules.extensions.skills.builtin.sync import require_builtin_skill_slot
from yuxi.modules.extensions.skills.repository import SkillRepository

PLUGIN_ID = "session-cooperation"


async def upgrade_session_cooperation_plugin(manager: PostgresManager) -> None:
    """排空旧执行后，在同一事务更新配置和业务版本。"""
    source = {"business": 12, "knowledge": 2}
    target = {"business": 13, "knowledge": 2}
    async with schema_migration_lock(manager):
        versions = await get_schema_versions(manager)
        if versions == target:
            return
        if versions != source:
            raise RuntimeError(f"会话协作插件迁移需要 business 12 和 knowledge 2，当前为 {versions}")
        await require_workspace_schema(manager)
        load_models()
        async with manager.async_engine.begin() as conn:
            # 版本锁管初始化与迁移，表锁保护排空检查和配置写入之间的窗口。
            await conn.execute(
                text("LOCK TABLE agent_turns, agent_runs, agent_inputs, agents, sessions, skills IN SHARE ROW EXCLUSIVE MODE NOWAIT")
            )
            await _require_drained_execution(conn)
            async with AsyncSession(bind=conn) as db:
                require_builtin_skill_slot(PLUGIN_ID, await SkillRepository(db).get_by_slug(PLUGIN_ID, for_update=True))
            await _enable_existing_cooperation(conn)
            await conn.execute(
                text("UPDATE yuxi_schema_migrations SET version = :version, applied_at = CURRENT_TIMESTAMP WHERE domain = 'business'"),
                {"version": target["business"]},
            )


async def main() -> None:
    """使用目标部署连接执行离线升级。"""
    argparse.ArgumentParser(description=__doc__).parse_args()
    manager = PostgresManager()
    manager.initialize()
    try:
        await upgrade_session_cooperation_plugin(manager)
    finally:
        await manager.close()


async def _require_drained_execution(conn: AsyncConnection) -> None:
    """拒绝仍使用旧工具或旧配置执行的工作。"""
    undrained = await conn.scalar(
        text("""
            SELECT EXISTS (SELECT 1 FROM agent_turns WHERE status IN ('running', 'waiting', 'cancelling'))
                OR EXISTS (SELECT 1 FROM agent_inputs WHERE status = 'pending')
                OR EXISTS (
                    SELECT 1 FROM agent_runs WHERE status <> ALL(:terminal) OR runtime_cleanup_pending
                )
        """),
        {"terminal": list(AGENT_RUN_TERMINAL_STATUSES)},
    )
    if undrained:
        raise RuntimeError("请先排空非终态 Turn、待消费 Input、非终态 Run 和运行时清理，再执行会话协作插件迁移")


async def _enable_existing_cooperation(conn: AsyncConnection) -> None:
    """更新将来使用的配置，保留 Input、Run 和 checkpoint 历史。"""
    for table, column in (("agents", "config_json"), ("sessions", "config_snapshot")):
        changes = []
        rows = await conn.execute(text(f"SELECT id, {column} AS config FROM {table}"))
        for row in rows:
            config = row.config
            if config is None:
                if table == "sessions":
                    continue
                config = {}
            if not isinstance(config, dict):
                raise RuntimeError(f"{table} id={row.id} 的配置必须是对象")
            context = config
            if table == "agents":
                context = config.get("context")
                if context is None:
                    context = {}
            if not isinstance(context, dict):
                raise RuntimeError(f"{table} id={row.id} 的 context 必须是对象")
            plugins = context.get("plugins", [])
            if not isinstance(plugins, list) or any(not isinstance(plugin, str) or not plugin.strip() for plugin in plugins):
                raise RuntimeError(f"{table} id={row.id} 的 plugins 必须是插件 ID 列表")
            if PLUGIN_ID in plugins:
                continue
            context["plugins"] = [*plugins, PLUGIN_ID]
            if table == "agents":
                config["context"] = context
            changes.append({"id": row.id, "config": json.dumps(config, ensure_ascii=True)})
        if changes:
            await conn.execute(text(f"UPDATE {table} SET {column} = CAST(:config AS JSON) WHERE id = :id"), changes)


if __name__ == "__main__":
    asyncio.run(main())
