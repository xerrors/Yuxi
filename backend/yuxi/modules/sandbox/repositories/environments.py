"""用户环境查询与跨进程生命周期锁。"""

from contextlib import contextmanager
from datetime import datetime

from psycopg.errors import LockNotAvailable

from yuxi.infrastructure.postgres.connection import connect_postgres
from yuxi.modules.sandbox.locks import user_environment_lock_key
from yuxi.modules.sandbox.models import COMMAND_OBLIGATION
from yuxi.shared.errors import StateConflictError


class SandboxRepository:
    """同步 executor 使用真实 PostgreSQL，不保存进程内业务状态。"""

    connect = staticmethod(connect_postgres)

    @contextmanager
    def user_lock(self, uid: str, *, wait: bool = True, timeout: int | None = None):
        """外部调用期间持 session 锁，提交操作记录后仍保持互斥。"""
        with self.connect() as connection:
            key = user_environment_lock_key(uid)
            function = "pg_advisory_lock" if wait else "pg_try_advisory_lock"
            if wait and timeout is not None:
                connection.execute("SELECT set_config('lock_timeout', %s, false)", (f"{timeout}s",))
            try:
                locked = connection.execute(f"SELECT {function}(hashtextextended(%s, 0)) AS locked", (key,)).fetchone()
            except LockNotAvailable as exc:
                raise StateConflictError("环境正在操作，请重试", code="sandbox_busy") from exc
            if not wait and not locked["locked"]:
                yield None
                return
            try:
                yield connection
            finally:
                connection.execute("SELECT pg_advisory_unlock(hashtextextended(%s, 0))", (key,))

    def environment(self, connection, uid: str):
        """读取该用户唯一环境。"""
        return connection.execute("SELECT * FROM user_sandboxes WHERE uid=%s", (uid,)).fetchone()

    def registered_sandbox(self, uid: str) -> dict | None:
        """只返回已登记实例的身份和状态，不唤醒 VM 或读取执行凭据。"""
        with self.connect() as connection:
            return connection.execute(
                "SELECT generation,sandbox_id,state FROM user_sandboxes WHERE uid=%s AND sandbox_id IS NOT NULL",
                (uid,),
            ).fetchone()

    def active_workspace_uids(self, uids: list[str]) -> set[str]:
        """只查标记用户，仍可能挂载可写目录的环境继续参与统计。"""
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT uid FROM user_sandboxes WHERE uid=ANY(%s) AND (state <> 'paused' OR error IS NOT NULL)",
                (uids,),
            )
            return {row["uid"] for row in rows}

    def save_environment(self, connection, row: dict) -> None:
        """保存环境状态，同一代次保留 Runner 已提交的较新活动时间。"""
        connection.execute(
            "INSERT INTO user_sandboxes (uid,generation,sandbox_id,traffic_token,envd_token,state,operation_id,"
            "last_active_at,paused_at,error) "
            "VALUES (%(uid)s,%(generation)s,%(sandbox_id)s,%(traffic_token)s,%(envd_token)s,"
            "%(state)s,%(operation_id)s,%(last_active_at)s,%(paused_at)s,%(error)s) "
            "ON CONFLICT (uid) DO UPDATE SET generation=EXCLUDED.generation,sandbox_id=EXCLUDED.sandbox_id,"
            "traffic_token=EXCLUDED.traffic_token,envd_token=EXCLUDED.envd_token,state=EXCLUDED.state,"
            "operation_id=EXCLUDED.operation_id,paused_at=EXCLUDED.paused_at,error=EXCLUDED.error,"
            "pause_check_required=user_sandboxes.pause_check_required AND user_sandboxes.generation=EXCLUDED.generation "
            "AND EXCLUDED.state <> 'paused',"
            "last_active_at=CASE WHEN user_sandboxes.generation=EXCLUDED.generation "
            "THEN greatest(user_sandboxes.last_active_at,EXCLUDED.last_active_at) ELSE EXCLUDED.last_active_at END",
            row,
        )

    def require_pause_check(self, connection, uid: str) -> None:
        """调用者持有用户锁并已核对原实例。只在本轮首次出现外部占用时写入。"""
        connection.execute(
            "UPDATE user_sandboxes SET pause_check_required=TRUE WHERE uid=%s AND NOT pause_check_required",
            (uid,),
        )

    def touch_running_environment(self, connection, uid: str, expected: tuple[int, str]) -> bool:
        """仅为仍在运行的同一 VM 刷新活动时间，不覆盖生命周期状态。"""
        result = connection.execute(
            "UPDATE user_sandboxes SET last_active_at=GREATEST(last_active_at, now()) "
            "WHERE uid=%s AND generation=%s AND sandbox_id=%s AND state='running'",
            (uid, *expected),
        )
        return result.rowcount == 1

    def begin_idle_pause(self, connection, row: dict, idle_before: datetime) -> bool:
        """观看续期不占用户锁，切换状态时必须原子复核最后活动时间。"""
        result = connection.execute(
            "UPDATE user_sandboxes SET state='pausing' "
            "WHERE uid=%s AND generation=%s AND sandbox_id=%s AND state='running' AND last_active_at<=%s",
            (row["uid"], row["generation"], row["sandbox_id"], idle_before),
        )
        return result.rowcount == 1

    def active_operation_count(self, connection, uid: str) -> int:
        """统计占用用户 VM 的同步操作、模型命令和待清理资源。"""
        return connection.execute(
            f"SELECT count(*) AS total FROM sandbox_executions WHERE uid=%s AND {COMMAND_OBLIGATION}",
            (uid,),
        ).fetchone()["total"]

    def update_activity(self, connection, uid: str, generation: int, sandbox_id: str, observed_at: datetime) -> None:
        """与命令结算同时推进同一 VM 代次的活动时间。"""
        connection.execute(
            "UPDATE user_sandboxes SET last_active_at=greatest(last_active_at, %s) WHERE uid=%s AND generation=%s AND sandbox_id=%s",
            (observed_at, uid, generation, sandbox_id),
        )

    def container_activity(self, container_id: str, *, thread_id: str | None = None) -> tuple[bool, datetime | None]:
        """按原容器核对占用和最近活动，准备中的许可通过会话预留环境。"""
        with self.connect() as connection:
            connection.execute("SET statement_timeout = '5s'; SET lock_timeout = '3s'")
            row = connection.execute(
                """
                SELECT coalesce(bool_or(
                    (thread_id = %(thread_id)s AND status = 'starting') OR
                    (process_ref->>'container_id' = %(container_id)s AND (status = 'running' OR cleanup_pending))
                ), false) AS active,
                max(observed_at) FILTER (WHERE process_ref->>'container_id' = %(container_id)s) AS last_active_at
                FROM sandbox_executions LEFT JOIN session_commands USING (id)
                WHERE thread_id = %(thread_id)s
                   OR (%(thread_id)s IS NULL AND process_ref->>'container_id' = %(container_id)s)
                """,
                {"container_id": container_id, "thread_id": thread_id},
            ).fetchone()
        return row["active"], row["last_active_at"]

    def require_run_owner(self, connection, uid: str, run_id: str, worker_id: str) -> None:
        """在有副作用的来宾操作前校验当前 Run、执行者和租约。"""
        run = connection.execute(
            "SELECT uid,status,worker_id,runtime_cleanup_pending,"
            "lease_expires_at > clock_timestamp() AS lease_valid FROM agent_runs WHERE id=%s",
            (run_id,),
        ).fetchone()
        if not run or run["uid"] != uid or run["status"] != "running" or run["worker_id"] != worker_id or run["runtime_cleanup_pending"]:
            raise StateConflictError("Run 已取消或执行 owner 已改变", code="lease_lost")
        if not run["lease_valid"]:
            raise StateConflictError("Run 执行租约已过期", code="lease_lost")

    def idle_candidates(self, idle_before: datetime) -> list[dict]:
        """只返回可能已空闲的运行实例，取得用户锁后再核对活动与代次。"""
        with self.connect() as connection:
            return connection.execute(
                "SELECT uid,generation FROM user_sandboxes WHERE state='running' AND last_active_at<=%s ORDER BY pause_check_required,uid",
                (idle_before,),
            ).fetchall()
