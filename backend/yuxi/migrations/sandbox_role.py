"""为 Compose 自带 PostgreSQL 准备独立执行器身份。"""

import os

import psycopg
from psycopg import sql

from yuxi.infrastructure.postgres.connection import postgres_conninfo


async def ensure_sandbox_role(backend: str) -> None:
    """外部数据库由部署方授权，内置库只授权 Runner 需要的命令与资源操作。"""
    password = os.getenv("SANDBOX_POSTGRES_PASSWORD")
    if not password or os.getenv("SANDBOX_POSTGRES_URL"):
        return
    async with await psycopg.AsyncConnection.connect(postgres_conninfo(os.environ["POSTGRES_URL"])) as conn:
        role = await conn.execute("SELECT 1 FROM pg_roles WHERE rolname='yuxi_sandbox'")
        if not await role.fetchone():
            await conn.execute(sql.SQL("CREATE ROLE yuxi_sandbox LOGIN PASSWORD {}").format(sql.Literal(password)))
        # 切回 Container 后撤回 Cube 专用的资源权限。
        if backend != "cube":
            await conn.execute("REVOKE ALL ON user_sandboxes FROM yuxi_sandbox")
        # FOR NO KEY UPDATE 需要至少一列的 UPDATE 权限。
        await conn.execute(
            "GRANT SELECT (id, uid, thread_id, app_id, worker_id, status, runtime_cleanup_pending, lease_expires_at, session_record_id), "
            "UPDATE (id) ON agent_runs TO yuxi_sandbox"
        )
        await conn.execute("REVOKE SELECT (run_id, worker_id) ON agent_run_attempts FROM yuxi_sandbox")
        await conn.execute("GRANT SELECT (id, uid, project_id, status) ON sessions TO yuxi_sandbox")
        await conn.execute("GRANT SELECT (id, uid, workdir_path, status) ON projects TO yuxi_sandbox")
        await conn.execute("GRANT SELECT (uid, env) ON agent_envs TO yuxi_sandbox")
        await conn.execute(
            "GRANT SELECT, UPDATE (status, claimed_at, executor_id, observed_at, process_ref, cleanup_pending, "
            "output, output_position, output_incomplete, truncated, exit_code) ON session_commands TO yuxi_sandbox"
        )
        if backend == "cube":
            await conn.execute("GRANT SELECT, INSERT, UPDATE ON user_sandboxes TO yuxi_sandbox")
