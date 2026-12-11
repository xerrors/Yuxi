"""计划脚本检查的 PostgreSQL 执行许可。"""

from psycopg import sql

from yuxi.infrastructure.postgres.connection import connect_postgres

SCHEDULE_CHECK_OWNER_FUNCTION = "yuxi_schedule_check_owner"


def scheduled_check_owner_query(*, schema: str | None = None) -> sql.Composed:
    """核对作业租约、登记的脚本摘要和检查记录的撤销状态。"""
    namespace = (schema,) if schema is not None else ()
    check_job_id, worker_id, digest = (
        (sql.Placeholder(), sql.Placeholder(), sql.Placeholder()) if schema is None else (sql.SQL("$1"), sql.SQL("$2"), sql.SQL("$3"))
    )
    return sql.SQL(
        """
        SELECT job.payload->>'uid' AS uid
        FROM {background_jobs} AS job
        JOIN {occurrences} AS occurrence ON occurrence.id = job.payload->>'run_id'
        WHERE job.id = {check_job_id} AND job.worker_id = {worker_id} AND job.type = 'scheduled_script_check'
          AND job.status = 'running' AND job.cancel_requested = 0
          AND job.lease_expires_at > CURRENT_TIMESTAMP
          AND job.started_at + job.timeout_seconds * INTERVAL '1 second' > CURRENT_TIMESTAMP
          AND occurrence.status = 'checking'
          AND job.payload->>'digest' = {digest}
        """
    ).format(
        background_jobs=sql.Identifier(*namespace, "background_jobs"),
        occurrences=sql.Identifier(*namespace, "scheduled_agent_runs"),
        check_job_id=check_job_id,
        worker_id=worker_id,
        digest=digest,
    )


def resolve_authorized_check_uid(check_job_id: str, worker_id: str, script_digest: str) -> str | None:
    """Cube 业务进程用自身数据库身份查当前执行许可。"""
    with connect_postgres() as connection:
        row = connection.execute(scheduled_check_owner_query(), (check_job_id, worker_id, script_digest)).fetchone()
    return row["uid"] if row else None


def resolve_runner_authorized_check_uid(check_job_id: str | None, worker_id: str | None, script_digest: str | None) -> str | None:
    """使用 Runner 专用角色查当前执行许可；空参数可探测函数的可执行性。"""
    with connect_postgres() as connection:
        row = connection.execute(
            sql.SQL("SELECT {}(%s, %s, %s) AS uid").format(sql.Identifier(SCHEDULE_CHECK_OWNER_FUNCTION)),
            (check_job_id, worker_id, script_digest),
        ).fetchone()
    return row["uid"]
