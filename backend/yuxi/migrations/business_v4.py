"""排空后将旧命令状态迁入统一执行表。"""

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from yuxi.modules.sandbox.models import SandboxExecution


async def upgrade_sandbox_executions(conn: AsyncConnection) -> None:
    """旧版服务须先停写。锁内再次核对占用，历史与版本在同一事务切换。"""
    await conn.execute(text("LOCK TABLE session_commands, sandbox_commands IN ACCESS EXCLUSIVE MODE"))
    if await conn.scalar(
        text("""
            SELECT EXISTS (SELECT 1 FROM sandbox_commands) OR EXISTS (
                SELECT 1 FROM session_commands WHERE status IN ('starting', 'running') OR cleanup_pending
            )
        """)
    ):
        raise RuntimeError("仍有沙盒命令或待清理进程，请先用旧版完成执行和清理，再停机升级")

    await conn.run_sync(SandboxExecution.__table__.create)
    await conn.execute(
        text("""
            INSERT INTO sandbox_executions (
                id, uid, started_at, timeout_seconds, observed_at, status, claimed_at, executor_id,
                cancel_requested_at, cleanup_pending, process_ref, exit_code
            )
            SELECT id, uid, started_at, timeout_seconds, observed_at, status, claimed_at, executor_id,
                   cancel_requested_at, cleanup_pending, process_ref, exit_code
            FROM session_commands
        """)
    )
    await conn.execute(
        text("""
            ALTER TABLE session_commands
                ALTER COLUMN id TYPE VARCHAR(64),
                ADD FOREIGN KEY (id) REFERENCES sandbox_executions (id),
                DROP COLUMN uid, DROP COLUMN started_at, DROP COLUMN timeout_seconds,
                DROP COLUMN observed_at, DROP COLUMN status, DROP COLUMN claimed_at,
                DROP COLUMN executor_id, DROP COLUMN cancel_requested_at, DROP COLUMN cleanup_pending,
                DROP COLUMN process_ref, DROP COLUMN exit_code
        """)
    )
    await conn.execute(text("DROP TABLE sandbox_commands"))
    await conn.execute(text("UPDATE yuxi_schema_migrations SET version=4, applied_at=CURRENT_TIMESTAMP WHERE domain='business'"))
