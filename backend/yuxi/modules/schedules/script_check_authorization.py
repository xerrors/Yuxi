"""计划脚本检查的 PostgreSQL 执行许可。"""

from psycopg import sql

from yuxi.infrastructure.postgres.connection import connect_postgres

SCHEDULE_CHECK_OWNER_FUNCTION = "yuxi_schedule_check_owner"


def scheduled_check_owner_query(*, schema: str) -> sql.Composed:
    """核对作业租约、登记的脚本摘要和检查记录的撤销状态。"""
    return sql.SQL(
        """
        SELECT job.payload->>'uid' AS uid
        FROM {background_jobs} AS job
        JOIN {occurrences} AS occurrence ON occurrence.id = job.payload->>'run_id'
        WHERE job.id = $1 AND job.worker_id = $2 AND job.type = 'scheduled_script_check'
          AND job.status = 'running' AND job.cancel_requested = 0
          AND job.lease_expires_at > CURRENT_TIMESTAMP
          AND job.started_at + job.timeout_seconds * INTERVAL '1 second' > CURRENT_TIMESTAMP
          AND occurrence.status = 'checking'
          AND job.payload->>'digest' = $3
        """
    ).format(
        background_jobs=sql.Identifier(schema, "background_jobs"),
        occurrences=sql.Identifier(schema, "scheduled_agent_runs"),
    )


def resolve_runner_authorized_check_uid(check_job_id: str | None, worker_id: str | None, script_digest: str | None) -> str | None:
    """使用 Runner 专用角色查当前执行许可；空参数可探测函数的可执行性。"""
    with connect_postgres() as connection:
        row = connection.execute(
            sql.SQL("SELECT {}(%s, %s, %s) AS uid").format(sql.Identifier(SCHEDULE_CHECK_OWNER_FUNCTION)),
            (check_job_id, worker_id, script_digest),
        ).fetchone()
    return row["uid"]
