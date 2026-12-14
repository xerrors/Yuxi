"""为 Compose 自带 PostgreSQL 准备独立执行器身份。"""

import os

import psycopg
from psycopg import sql

from yuxi.infrastructure.postgres.connection import postgres_conninfo
from yuxi.modules.schedules.script_check_authorization import SCHEDULE_CHECK_OWNER_FUNCTION, scheduled_check_owner_query


async def ensure_sandbox_role(backend: str) -> None:
    """安装 Runner 授权入口。内置库自动授权，外部库由部署方管理角色。"""
    password = os.getenv("SANDBOX_POSTGRES_PASSWORD")
    builtin_role = bool(password) and not os.getenv("SANDBOX_POSTGRES_URL")
    async with await psycopg.AsyncConnection.connect(postgres_conninfo(os.environ["POSTGRES_URL"])) as conn:
        if not builtin_role:
            await sync_schedule_check_authorization(conn, runner_role=None)
            return
        role = await conn.execute("SELECT 1 FROM pg_roles WHERE rolname='yuxi_sandbox'")
        if not await role.fetchone():
            await conn.execute(sql.SQL("CREATE ROLE yuxi_sandbox LOGIN PASSWORD {}").format(sql.Literal(password)))
        await sync_schedule_check_authorization(conn, runner_role="yuxi_sandbox")
        # 切回 Container 后撤回 Cube 专用的资源权限。
        if backend != "cube":
            await conn.execute("REVOKE ALL ON user_sandboxes FROM yuxi_sandbox")
        await conn.execute("GRANT SELECT (uid, env) ON agent_envs TO yuxi_sandbox")
        await conn.execute(
            "GRANT SELECT (id, uid, thread_id, turn_id, status, runtime_cleanup_pending, created_at) ON agent_runs TO yuxi_sandbox"
        )
        await conn.execute(
            "GRANT SELECT, INSERT (id, uid, kind, request_key, status, timeout_seconds, started_at, observed_at, executor_id), DELETE, "
            "UPDATE (status, claimed_at, executor_id, observed_at, process_ref, cleanup_pending, "
            "exit_code) ON sandbox_executions TO yuxi_sandbox"
        )
        # 撤回旧版的整表读取权限，Runner 无需读取对话归属和审批记录。
        await conn.execute("REVOKE SELECT ON session_commands FROM yuxi_sandbox")
        await conn.execute(
            "GRANT SELECT (id, thread_id, command, workdir_path, output, output_position, truncated), "
            "UPDATE (output, output_position, output_incomplete, truncated) ON session_commands TO yuxi_sandbox"
        )
        if backend == "cube":
            await conn.execute("GRANT SELECT, INSERT, UPDATE ON user_sandboxes TO yuxi_sandbox")
            await conn.execute("GRANT SELECT (worker_id, lease_expires_at) ON agent_runs TO yuxi_sandbox")
        else:
            await conn.execute("REVOKE SELECT (worker_id, lease_expires_at) ON agent_runs FROM yuxi_sandbox")


async def sync_schedule_check_authorization(conn: psycopg.AsyncConnection, *, runner_role: str | None) -> None:
    """限定 Runner 只能复核检查归属，函数使用安装时的业务 Schema。"""
    (schema,) = await (await conn.execute("SELECT current_schema()")).fetchone()
    function = sql.SQL("{}(text, text, text)").format(sql.Identifier(schema, SCHEDULE_CHECK_OWNER_FUNCTION))
    body = sql.Literal(scheduled_check_owner_query(schema=schema).as_string(conn))
    await conn.execute(
        sql.SQL(
            "CREATE OR REPLACE FUNCTION {} RETURNS text LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO pg_catalog, pg_temp AS {}"
        ).format(function, body)
    )
    await conn.execute(sql.SQL("REVOKE ALL ON FUNCTION {} FROM PUBLIC").format(function))
    if runner_role is not None:
        await conn.execute(sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}").format(function, sql.Identifier(runner_role)))
