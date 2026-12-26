"""运行进程的 PostgreSQL schema 版本只读校验。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection

    from yuxi.infrastructure.postgres.manager import PostgresManager

BUSINESS_SCHEMA_VERSION = 8
KNOWLEDGE_SCHEMA_VERSION = 2
SCHEMA_VERSION_TABLE = "yuxi_schema_migrations"


async def get_schema_versions(manager: PostgresManager) -> dict[str, int]:
    """读取当前数据库已完成的 Yuxi Schema 版本。"""
    manager.require_initialized()
    async with manager.async_engine.connect() as conn:
        exists = await conn.scalar(
            text("SELECT to_regclass(:table_name) IS NOT NULL"),
            {"table_name": SCHEMA_VERSION_TABLE},
        )
        if not exists:
            return {}
        rows = await conn.execute(text(f"SELECT domain, version FROM {SCHEMA_VERSION_TABLE}"))
        return {str(row.domain): int(row.version) for row in rows}


async def require_current_schema(manager: PostgresManager) -> None:
    """只读校验运行进程需要的 Schema 域均为精确当前版本。"""
    versions = await get_schema_versions(manager)
    required = {
        "business": BUSINESS_SCHEMA_VERSION,
        "knowledge": KNOWLEDGE_SCHEMA_VERSION,
    }
    mismatches = [
        f"{domain}={versions.get(domain, 'missing')} (required {version})"
        for domain, version in required.items()
        if versions.get(domain) != version
    ]
    if "initializing" in versions:
        mismatches.append("fresh initialization is in progress")
    if mismatches:
        detail = ", ".join(mismatches)
        raise RuntimeError(f"Database schema initialization is incomplete or incompatible: {detail}")
    async with manager.async_engine.connect() as conn:
        await require_business_v8_schema(conn)


async def require_workspace_schema(manager: PostgresManager) -> None:
    """核对 v3 插件迁移所要求的工作区表。"""
    async with manager.async_engine.connect() as conn:
        await _require_workspace_tables(conn)


async def require_business_v4_schema(conn: AsyncConnection) -> None:
    """启动与离线迁移共用 v4 关键表、列和索引检查，避免误认同编号的开发库。"""
    await _require_workspace_tables(conn)
    await require_schema_table(conn, "session_commands")
    await conn.execute(text("SELECT main_thread_id FROM assistants LIMIT 0"))
    await conn.execute(text("SELECT source_url FROM agent_inbox LIMIT 0"))
    await conn.execute(text("SELECT condition_data FROM session_wakeups LIMIT 0"))


async def require_schema_table(conn: AsyncConnection, table_name: str) -> None:
    """核对版本号所代表的实际表已经存在。"""
    exists = await conn.scalar(text("SELECT to_regclass(:table_name) IS NOT NULL"), {"table_name": table_name})
    if not exists:
        raise RuntimeError(f"Database schema initialization is incomplete or incompatible: {table_name} is missing")


async def _require_workspace_tables(conn: AsyncConnection) -> None:
    """核对两个工作区表已经存在。"""
    await require_schema_table(conn, "workspace_recent_files")
    await require_schema_table(conn, "workspace_usage")


async def require_business_v5_schema(conn: AsyncConnection) -> None:
    """核对个人助理渠道及回信队列。"""
    await require_business_v4_schema(conn)
    for table in (
        "channel_bindings",
        "channel_pairings",
        "uq_channel_pairings_active",
        "channel_routes",
        "channel_wakeups",
        "channel_replies",
        "ix_channel_replies_pending",
    ):
        await require_schema_table(conn, table)
    await conn.execute(
        text("SELECT credential, peer, conversation, lease_owner, lease_until, delivery_error FROM channel_bindings LIMIT 0")
    )
    await conn.execute(text("SELECT request_id, binding_id, encrypted_code, expires_at FROM channel_pairings LIMIT 0"))
    await conn.execute(text("SELECT binding_id, message_id, inbox_id FROM channel_routes LIMIT 0"))
    await conn.execute(text("SELECT wakeup_id, inbox_id FROM channel_wakeups LIMIT 0"))
    await conn.execute(text("SELECT dedup_key, position, attempts, due_at FROM channel_replies LIMIT 0"))


async def require_business_v6_schema(conn: AsyncConnection) -> None:
    """校验委派回报约束和渠道交付。"""
    await require_business_v5_schema(conn)
    await conn.execute(text("SELECT message_id, source, target, status, error FROM channel_deliveries LIMIT 0"))
    await conn.execute(text("SELECT delivery_message_id FROM channel_replies LIMIT 0"))
    valid = await conn.scalar(
        text("""
        SELECT
          EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='channel_replies'::regclass
                  AND attname='message_id' AND NOT attnotnull AND NOT attisdropped)
          AND EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='session_wakeups'::regclass
                  AND conname='ck_session_wakeup_condition' AND pg_get_constraintdef(oid) LIKE '%delegation_report%'
                  AND pg_get_constraintdef(oid) LIKE '%delegation_attention%')
          AND EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid='session_wakeups'::regclass
                  AND conname='ck_session_wakeup_status' AND pg_get_constraintdef(oid) LIKE '%skipped%')
    """)
    )
    if not valid:
        raise RuntimeError("business v6 助理交付或委派回报约束不完整")


async def require_business_v7_schema(conn: AsyncConnection) -> None:
    """校验站内信的发件快照，并确认历史来源仍可不填这两列。"""
    await require_business_v6_schema(conn)
    valid = await conn.scalar(
        text("""
        SELECT count(*) = 2 FROM pg_attribute
        WHERE attrelid = 'agent_inbox'::regclass AND NOT attisdropped AND NOT attnotnull
          AND ((attname = 'sender_uid' AND format_type(atttypid, atttypmod) = 'character varying(128)')
            OR (attname = 'sender_name' AND format_type(atttypid, atttypmod) = 'character varying'))
        """)
    )
    if not valid:
        raise RuntimeError("business v7 助理站内信发件字段不完整")


async def require_business_v8_schema(conn: AsyncConnection) -> None:
    """核对显式回信引用、往来首封编号与两种方向的查询索引。"""
    await require_business_v7_schema(conn)
    valid = await conn.scalar(
        text("""
        SELECT (
            SELECT count(*) = 2 FROM pg_attribute
            WHERE attrelid = 'agent_inbox'::regclass AND NOT attisdropped AND NOT attnotnull
              AND attname IN ('reply_to_inbox_id', 'mail_root_id')
              AND format_type(atttypid, atttypmod) = 'character varying(64)'
        ) AND (
            SELECT count(*) = 2 FROM pg_index
            WHERE indrelid = 'agent_inbox'::regclass AND indisvalid AND NOT indisunique
              AND (
                (indexrelid = to_regclass('ix_agent_inbox_sent') AND indnkeyatts = 3
                 AND pg_get_indexdef(indexrelid, 1, true) = 'sender_uid'
                 AND pg_get_indexdef(indexrelid, 2, true) = 'created_at'
                 AND pg_get_indexdef(indexrelid, 3, true) = 'id'
                 -- B-tree 的 DESC 和 NULLS FIRST 两位只在中间的 created_at 键启用。
                 AND indoption = '0 3 0'::int2vector
                 AND pg_get_expr(indpred, indrelid, true) = 'sender_uid IS NOT NULL')
                OR (indexrelid = to_regclass('ix_agent_inbox_mail_root') AND indnkeyatts = 1
                 AND pg_get_indexdef(indexrelid, 1, true) = 'mail_root_id'
                 AND pg_get_expr(indpred, indrelid, true) = 'mail_root_id IS NOT NULL')
              )
        )
        """)
    )
    if not valid:
        raise RuntimeError("business v8 站内信往来字段或索引不完整")
