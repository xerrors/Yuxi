"""运行进程的 PostgreSQL schema 版本只读校验。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncConnection

    from yuxi.infrastructure.postgres.manager import PostgresManager

BUSINESS_SCHEMA_VERSION = 4
KNOWLEDGE_SCHEMA_VERSION = 3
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
        await require_current_layout(conn)


async def require_current_layout(conn: AsyncConnection) -> None:
    """核对启动必需的表和列。迁移须传入执行 DDL 的连接，才能检查尚未提交的结构。"""
    required = {
        "workspace_recent_files": set(),
        "workspace_usage": set(),
        "agent_run_dispatches": {"run_id", "attempt", "next_check_at", "last_error_type"},
        "knowledge_bases": {"graph_status"},
        "knowledge_files": {"image_attempt"},
        "knowledge_projection_outbox": {"retired_parse"},
    }
    rows = await conn.execute(
        text("""
            SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema=current_schema() AND table_name=ANY(:tables)
        """),
        {"tables": list(required)},
    )
    columns: dict[str, set[str]] = {}
    for table, column in rows:
        columns.setdefault(table, set()).add(column)
    for table, fields in required.items():
        if table not in columns or fields - columns[table]:
            raise RuntimeError(f"Database schema initialization is incomplete or incompatible: {table} is missing or incomplete")
