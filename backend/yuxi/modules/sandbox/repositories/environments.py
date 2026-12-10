"""用户环境查询与跨进程生命周期锁。"""

from contextlib import contextmanager
from datetime import datetime
from typing import NamedTuple

from sqlalchemy import select

from yuxi.infrastructure.postgres.connection import connect_postgres
from yuxi.modules.agents.models.session_commands import COMMAND_OBLIGATION
from yuxi.modules.sandbox.locks import user_environment_lock_key
from yuxi.modules.sandbox.models import UserSandbox
from yuxi.shared.errors import StateConflictError


class RegisteredSandbox(NamedTuple):
    """已登记 VM 的身份和持久状态。"""

    generation: int
    sandbox_id: str
    state: str

    @property
    def identity(self) -> tuple[int, str]:
        """休眠和恢复沿用同一实例身份。"""
        return self.generation, self.sandbox_id


async def registered_sandbox(db, uid: str) -> RegisteredSandbox | None:
    """读取已登记 VM，不创建、唤醒或暴露执行凭据。"""
    query = select(UserSandbox.generation, UserSandbox.sandbox_id, UserSandbox.state).where(UserSandbox.uid == uid)
    row = (await db.execute(query)).one_or_none()
    return RegisteredSandbox(*row) if row and row.sandbox_id else None


class SandboxRepository:
    """同步 executor 使用真实 PostgreSQL，不保存进程内业务状态。"""

    connect = staticmethod(connect_postgres)

    @contextmanager
    def user_lock(self, uid: str, *, wait: bool = True):
        """外部调用期间持 session 锁，提交操作记录后仍保持互斥。"""
        with self.connect() as connection:
            key = user_environment_lock_key(uid)
            function = "pg_advisory_lock" if wait else "pg_try_advisory_lock"
            locked = connection.execute(f"SELECT {function}(hashtextextended(%s, 0)) AS locked", (key,)).fetchone()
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
            "last_active_at=CASE WHEN user_sandboxes.generation=EXCLUDED.generation "
            "THEN greatest(user_sandboxes.last_active_at,EXCLUDED.last_active_at) ELSE EXCLUDED.last_active_at END",
            row,
        )

    def touch_running_environment(self, connection, uid: str, expected: tuple[int, str]) -> bool:
        """仅为仍在运行的同一 VM 刷新活动时间，不覆盖生命周期状态。"""
        result = connection.execute(
            "UPDATE user_sandboxes SET last_active_at=GREATEST(last_active_at, now()) "
            "WHERE uid=%s AND generation=%s AND sandbox_id=%s AND state='running'",
            (uid, *expected),
        )
        return result.rowcount == 1

    def active_runs(self, connection, uid: str) -> list[dict]:
        """供设备状态页面展示仍在执行或收尾的 Run。"""
        return connection.execute(
            "SELECT id,thread_id,turn_id,status FROM agent_runs "
            "WHERE uid=%s AND (status IN ('running','cancel_requested') OR runtime_cleanup_pending) ORDER BY created_at",
            (uid,),
        ).fetchall()

    def command(self, connection, uid: str, command_id: str) -> dict | None:
        """在所属 VM 锁内读取待清理的命令句柄。"""
        return connection.execute("SELECT * FROM sandbox_commands WHERE uid=%s AND id=%s", (uid, command_id)).fetchone()

    def active_operation_count(self, connection, uid: str) -> int:
        """统计占用用户 VM 的同步操作、模型命令和待清理资源。"""
        return connection.execute(
            "SELECT (SELECT count(*) FROM sandbox_commands WHERE uid=%s) + "
            f"(SELECT count(*) FROM session_commands WHERE uid=%s AND {COMMAND_OBLIGATION}) AS total",
            (uid, uid),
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
                FROM session_commands
                WHERE thread_id = %(thread_id)s
                   OR (%(thread_id)s IS NULL AND process_ref->>'container_id' = %(container_id)s)
                """,
                {"container_id": container_id, "thread_id": thread_id},
            ).fetchone()
        return row["active"], row["last_active_at"]

    def add_command(self, connection, row: dict) -> None:
        """在独立操作启动前登记 VM 代次与清理期限。"""
        connection.execute(
            "INSERT INTO sandbox_commands(id,uid,generation,kind,phase,deadline) "
            "VALUES (%(id)s,%(uid)s,%(generation)s,%(kind)s,'starting',%(deadline)s)",
            row,
        )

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

    def command_started(self, command_id: str, pgid: int) -> None:
        """保存真实启动事件的进程组。"""
        with self.connect() as connection:
            connection.execute("UPDATE sandbox_commands SET pgid=%s,phase='running' WHERE id=%s", (pgid, command_id))

    def finish_command(self, uid: str, command_id: str) -> None:
        """仅确认完成后移除句柄，并更新时间。"""
        with self.user_lock(uid) as connection:
            self.remove_command(connection, uid, command_id)

    def mark_cleanup(self, uid: str, command_id: str) -> None:
        """断流保留清理责任，不能当成终态。"""
        with self.connect() as connection:
            connection.execute("UPDATE sandbox_commands SET phase='cleanup' WHERE uid=%s AND id=%s", (uid, command_id))

    def remove_command(self, connection, uid: str, command_id: str) -> None:
        """在现有用户锁内完成句柄清理和活动时间更新。"""
        connection.execute("DELETE FROM sandbox_commands WHERE uid=%s AND id=%s", (uid, command_id))
        connection.execute("UPDATE user_sandboxes SET last_active_at=greatest(last_active_at,now()) WHERE uid=%s", (uid,))

    def stale_commands(self) -> list[dict]:
        """只枚举待清理的编号；执行前在对应 VM 锁内读取句柄。"""
        with self.connect() as connection:
            return connection.execute(
                "SELECT uid,id FROM sandbox_commands WHERE phase='cleanup' OR deadline<=now()",
            ).fetchall()

    def environments(self) -> list[dict]:
        """供单节点周期维护遍历持久环境。"""
        with self.connect() as connection:
            return connection.execute("SELECT * FROM user_sandboxes ORDER BY uid").fetchall()
