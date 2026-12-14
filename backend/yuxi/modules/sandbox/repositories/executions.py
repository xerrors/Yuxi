"""Runner 的执行许可、租约和清理结算，所有权变化后旧写入失效。"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING

from psycopg.types.json import Json

from yuxi.infrastructure.postgres.connection import connect_postgres
from yuxi.modules.sandbox.managed_process import CommandIdentity, CommandRequest
from yuxi.modules.sandbox.models import COMMAND_CLAIM_WINDOW_SECONDS
from yuxi.modules.workspace.paths import normalize_workdir_path
from yuxi.shared.errors import StateConflictError

if TYPE_CHECKING:
    from psycopg import Connection

    from yuxi.modules.sandbox.command_result import OutputSnapshot
    from yuxi.modules.sandbox.managed_process import ProcessProbeResult

_COMMAND_EXECUTOR_LEASE_SECONDS = 30
# 候选发现和领取使用命令自身的启动许可。
_COMMAND_DEADLINE = f"c.started_at + interval '{COMMAND_CLAIM_WINDOW_SECONDS} seconds'"
_COMMAND_CLAIMABLE = f"""
    c.kind='session' AND c.status='starting' AND {_COMMAND_DEADLINE} > clock_timestamp()
    AND c.cancel_requested_at IS NULL
"""


class ExecutionRepository:
    """绑定当前执行器身份，接管后旧执行器的心跳、输出与终态写入都会失效。"""

    def __init__(
        self,
        connect=connect_postgres,
        *,
        on_released: Callable[[Connection, str, dict, datetime], None] | None = None,
    ):
        """绑定执行器身份及与命令终态同事务提交的环境活动更新。"""
        self._connect = connect
        self._on_released = on_released
        self._executor_id = secrets.token_hex(16)

    def pending_candidates(self, limit: int, *, exclude: list[str]) -> list[CommandRequest]:
        """按登记顺序批量读取可准备命令的可信 Workdir 与当前用户环境。"""
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT c.id, c.uid, s.thread_id, s.command, c.timeout_seconds,
                       s.workdir_path AS workdir, coalesce(e.env, '{{}}'::json) AS env
                FROM sandbox_executions c JOIN session_commands s ON s.id=c.id
                LEFT JOIN agent_envs e ON e.uid=c.uid
                WHERE {_COMMAND_CLAIMABLE} AND c.id <> ALL(%s)
                ORDER BY c.started_at, c.id
                LIMIT %s
                """,
                (exclude, limit),
            ).fetchall()

        commands = []
        for row in rows:
            try:
                identity = CommandIdentity(row["id"], row["uid"], row["thread_id"])
                commands.append(
                    CommandRequest(identity, normalize_workdir_path(row["workdir"]), row["timeout_seconds"], row["command"], row["env"])
                )
            except (TypeError, ValueError):
                # 单条损坏的历史记录不应阻塞后续合法命令。
                self.reject_start(row["id"])
        return commands

    def reject_start(self, command_id: str) -> None:
        """准备失败时关闭仍未领取的许可，让后续命令继续进入执行槽。"""
        with self._connection() as connection:
            connection.execute(
                "UPDATE sandbox_executions SET status='not_started', observed_at=clock_timestamp() "
                "WHERE id=%s AND kind='session' AND status='starting'",
                (command_id,),
            )

    def register_request(self, command_id: str, uid: str, timeout: int, request_key: str | None = None) -> None:
        """只登记同步占用。同一在途请求即使跨 Runner 也不能并发启动。"""
        with self._connection() as connection:
            created = connection.execute(
                "INSERT INTO sandbox_executions(id,uid,kind,request_key,status,timeout_seconds,started_at,observed_at,executor_id) "
                "VALUES (%s,%s,'request',%s,'starting',%s,clock_timestamp(),clock_timestamp(),%s) ON CONFLICT DO NOTHING",
                (command_id, uid, request_key, timeout, self._executor_id),
            )
            if not created.rowcount:
                raise StateConflictError("同一操作仍在执行或清理中", code="sandbox_busy")

    def claim_request(self, command_id: str, process_ref: dict) -> bool:
        """同步操作也必须先提交句柄才能启动。"""
        with self._connection() as connection:
            return (
                connection.execute(
                    "UPDATE sandbox_executions SET status='running',process_ref=%s,cleanup_pending=true, "
                    "claimed_at=clock_timestamp(),observed_at=clock_timestamp() "
                    "WHERE id=%s AND kind='request' AND executor_id=%s AND status='starting' "
                    "AND observed_at > clock_timestamp() - make_interval(secs => %s)",
                    (Json(process_ref), command_id, self._executor_id, _COMMAND_EXECUTOR_LEASE_SECONDS),
                ).rowcount
                == 1
            )

    def discard_request(self, command_id: str) -> None:
        """仅释放尚未交给来宾的同步请求。"""
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM sandbox_executions WHERE id=%s AND kind='request' AND status='starting' AND executor_id=%s",
                (command_id, self._executor_id),
            )

    def claim(self, request: CommandRequest, process_ref: dict) -> bool:
        """原子领取沙盒许可；事务提交后才允许发送进程启动。"""
        with self._connection() as connection:
            update = connection.execute(
                f"""
                UPDATE sandbox_executions c
                SET status = 'running', claimed_at = clock_timestamp(), observed_at = clock_timestamp(),
                    executor_id = %(executor)s, process_ref = %(process)s, cleanup_pending = true
                FROM session_commands s WHERE s.id=c.id AND c.id = %(id)s AND c.uid = %(uid)s AND s.thread_id = %(thread_id)s
                  AND s.command = %(command)s AND c.timeout_seconds = %(timeout_seconds)s
                  AND s.workdir_path = %(workdir)s
                  AND {_COMMAND_CLAIMABLE}
                """,
                {
                    "id": request.identity.command_id,
                    "uid": request.identity.uid,
                    "thread_id": request.identity.environment_key,
                    "command": request.command,
                    "workdir": request.workdir,
                    "timeout_seconds": request.timeout,
                    "executor": self._executor_id,
                    "process": Json(process_ref),
                },
            )
            return update.rowcount == 1

    def launch_state(self, command_id: str) -> str:
        """发送启动前复核停止意图与本执行器的有效租约。"""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT cancel_requested_at FROM sandbox_executions WHERE id=%s AND executor_id=%s "
                "AND status='running' AND observed_at>clock_timestamp()-make_interval(secs => %s)",
                (command_id, self._executor_id, _COMMAND_EXECUTOR_LEASE_SECONDS),
            ).fetchone()
        if row is None:
            return "stale"
        return "cancelled" if row["cancel_requested_at"] is not None else "allowed"

    def heartbeat(self, command_ids: list[str]) -> dict[str, bool]:
        """只续租本执行器仍在处理的命令，并返回已提交的停止意图。"""
        with self._connection() as connection:
            rows = connection.execute(
                "UPDATE sandbox_executions SET observed_at=clock_timestamp() "
                "WHERE executor_id=%s AND id=ANY(%s) AND status IN ('starting','running') "
                "RETURNING id,cancel_requested_at IS NOT NULL AS stopping",
                (self._executor_id, command_ids),
            ).fetchall()
        return {row["id"]: row["stopping"] for row in rows}

    def record_process(self, command_id: str, process_ref: dict) -> None:
        """记录 Cube envd 已报告的进程组；迟到的启动帧不能覆盖恢复后的句柄。"""
        with self._connection() as connection:
            connection.execute(
                "UPDATE sandbox_executions SET process_ref=%s WHERE id=%s AND executor_id=%s AND status='running'",
                (Json(process_ref), command_id, self._executor_id),
            )

    def publish_output(self, command_id: str, snapshot: OutputSnapshot) -> None:
        """写入合并后进度，过期 owner 和较旧快照不能改写输出。"""
        with self._connection() as connection:
            connection.execute(
                "WITH owned AS (SELECT id FROM sandbox_executions WHERE id=%s AND executor_id=%s AND status='running' FOR UPDATE) "
                "UPDATE session_commands SET output=%s,output_position=%s,truncated=%s "
                "FROM owned WHERE session_commands.id=owned.id AND output_position<%s",
                (command_id, self._executor_id, snapshot.tail, snapshot.position, snapshot.truncated, snapshot.position),
            )

    def finish(self, command_id: str, result: ProcessProbeResult, snapshot: OutputSnapshot) -> bool:
        """在同一事务结算执行、对话输出和环境活动，旧执行器不能写入。"""
        with self._connection() as connection, connection.transaction():
            row = connection.execute(
                "SELECT uid,kind,process_ref,status FROM sandbox_executions WHERE id=%s AND executor_id=%s "
                "AND (status='running' OR (status='unknown' AND cleanup_pending)) FOR UPDATE",
                (command_id, self._executor_id),
            ).fetchone()
            if row is None:
                return False
            if row["kind"] == "session" and row["status"] == "running":
                connection.execute(
                    """UPDATE session_commands SET output_incomplete=%s,
                    output=CASE WHEN output_position < %s THEN %s ELSE output END,
                    truncated=CASE WHEN output_position < %s THEN %s ELSE truncated END,
                    output_position=greatest(output_position,%s) WHERE id=%s""",
                    (
                        snapshot.incomplete,
                        snapshot.position,
                        snapshot.tail,
                        snapshot.position,
                        snapshot.truncated,
                        snapshot.position,
                        command_id,
                    ),
                )
            if row["kind"] != "session" and not result.cleanup_pending:
                query = "DELETE FROM sandbox_executions WHERE id=%s RETURNING clock_timestamp() AS observed_at"
                params = (command_id,)
            else:
                query = """UPDATE sandbox_executions SET status=CASE WHEN status='running' THEN %s ELSE status END,
                    exit_code=CASE WHEN status='running' THEN %s ELSE exit_code END,
                    cleanup_pending=%s, observed_at=clock_timestamp() WHERE id=%s RETURNING observed_at"""
                params = (result.status, result.exit_code, result.cleanup_pending, command_id)
            released = connection.execute(query, params).fetchone()
            if self._on_released is not None and row["process_ref"] and not result.cleanup_pending:
                self._on_released(connection, row["uid"], row["process_ref"], released["observed_at"])
            return True

    def recover(self, limit: int, *, exclude: list[str] | None = None) -> list[dict]:
        """领取失联或有清理责任的命令，不再领启动许可。"""
        with self._connection() as connection:
            return connection.execute(
                """
                WITH stale AS (
                    SELECT id FROM sandbox_executions
                    WHERE executor_id IS NOT NULL AND id <> ALL(%s) AND (
                        (status = 'running' AND observed_at < clock_timestamp() - make_interval(secs => %s))
                        OR (status = 'unknown' AND cleanup_pending AND observed_at < clock_timestamp() - interval '10 seconds')
                    )
                    ORDER BY observed_at LIMIT %s FOR UPDATE SKIP LOCKED
                )
                UPDATE sandbox_executions c SET executor_id = %s, observed_at = clock_timestamp()
                FROM stale LEFT JOIN session_commands s ON s.id=stale.id WHERE c.id = stale.id
                RETURNING c.id, c.uid, c.kind, s.thread_id, c.process_ref, c.cancel_requested_at, c.request_key
                """,
                (exclude or [], _COMMAND_EXECUTOR_LEASE_SECONDS, limit, self._executor_id),
            ).fetchall()

    def expire_starting(self, *, limit: int) -> None:
        """批量结清过期许可，跳过正在处理的命令行。"""
        with self._connection() as connection:
            connection.execute(
                f"""
                WITH expired AS MATERIALIZED (
                    SELECT c.id FROM sandbox_executions c
                    WHERE c.status='starting' AND (
                        (c.kind='session' AND {_COMMAND_DEADLINE} <= clock_timestamp()) OR
                        (c.kind='request' AND c.observed_at <= clock_timestamp() - interval '{_COMMAND_EXECUTOR_LEASE_SECONDS} seconds')
                    )
                    ORDER BY c.started_at LIMIT %s FOR UPDATE OF c SKIP LOCKED
                ), discarded AS (
                    DELETE FROM sandbox_executions c USING expired WHERE c.id=expired.id AND c.kind='request'
                )
                UPDATE sandbox_executions c SET status='not_started', observed_at=clock_timestamp()
                FROM expired WHERE c.id=expired.id AND c.kind='session'
                """,
                (limit,),
            )

    @contextmanager
    def _connection(self):
        """命令心跳和通知恢复有时间上限，环境操作仍沿用各自的锁等待。"""
        with self._connect() as connection:
            connection.execute("SET statement_timeout = '5s'; SET lock_timeout = '3s'")
            yield connection
