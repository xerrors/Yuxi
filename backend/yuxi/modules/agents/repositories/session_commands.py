"""对话命令持久化，登记校验 Agent 授权，Runner 独立领取与结算。"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from psycopg.types.json import Json
from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import defer

from yuxi.infrastructure.postgres.connection import connect_postgres
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.session_commands import COMMAND_OBLIGATION, SessionCommand
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.paths import normalize_workdir_path
from yuxi.shared.errors import ResourceNotFoundError

if TYPE_CHECKING:
    from psycopg import Connection

    from yuxi.modules.sandbox.command_result import OutputSnapshot
    from yuxi.modules.sandbox.managed_process import ProcessProbeResult

COMMAND_CLAIM_WINDOW_SECONDS = 30
_COMMAND_EXECUTOR_LEASE_SECONDS = 30
COMMAND_CLAIM_WINDOW = timedelta(seconds=COMMAND_CLAIM_WINDOW_SECONDS)
# 候选发现和领取使用命令自身的启动许可。
_COMMAND_DEADLINE = f"c.started_at + interval '{COMMAND_CLAIM_WINDOW_SECONDS} seconds'"
_COMMAND_CLAIMABLE = f"""
    c.status='starting' AND {_COMMAND_DEADLINE} > clock_timestamp()
    AND c.cancel_requested_at IS NULL
"""


def has_session_commands(thread_ids, uid):
    """检查已授权线程集合中的活动命令和持久清理责任。"""
    return (
        select(SessionCommand.id)
        .where(SessionCommand.uid == uid, SessionCommand.thread_id.in_(thread_ids), text(COMMAND_OBLIGATION))
        .exists()
    )


class SessionCommandRepository:
    """命令编号须与用户、APP 和对话同时匹配。"""

    def __init__(self, db):
        """使用调用方事务。"""
        self.db = db

    async def register(self, uid, app_id, thread_id, command_id, run_id, owner, command, timeout) -> bool:
        """核验当前 Run 与 Workdir；提交成功即把命令交给 Sandbox。"""
        scope = (uid, app_id, thread_id)
        run = await self._lock_run(run_id, *scope)
        # 已登记的调用只回读结果；只有新命令才需要当前 Run 的启动授权。
        if await self.registered_run_id(*scope, command_id) is not None:
            return False
        await self._require_live_owner(run, owner)
        workdir = await self.db.scalar(
            select(Project.workdir_path)
            .join(Session, Session.project_id == Project.id)
            .where(
                Session.id == run.session_record_id,
                Session.thread_id == thread_id,
                Session.uid == uid,
                Session.app_id == app_id,
                Session.status == "active",
                Project.uid == uid,
                Project.status == "active",
            )
        )
        if workdir is None:
            raise ResourceNotFoundError("命令工作目录不可用")

        statement = (
            insert(SessionCommand)
            .values(
                id=command_id,
                uid=uid,
                app_id=app_id,
                thread_id=thread_id,
                run_id=run_id,
                owner=owner,
                workdir_path=normalize_workdir_path(workdir),
                command=command,
                timeout_seconds=timeout,
                started_at=func.clock_timestamp(),
                observed_at=func.clock_timestamp(),
                status="starting",
                output="",
                truncated=False,
            )
            .on_conflict_do_nothing(index_elements=[SessionCommand.id])
            .returning(SessionCommand.id)
        )
        if await self.db.scalar(statement) is not None:
            return True
        if await self.registered_run_id(*scope, command_id) is not None:
            return False
        raise ResourceNotFoundError("命令不可用")

    async def registered_run_id(self, uid, app_id, thread_id, command_id) -> str | None:
        """按对话核对登记归属，不加载原命令和输出正文。"""
        return await self.db.scalar(self._scoped(uid, app_id, thread_id, command_id).with_only_columns(SessionCommand.run_id))

    async def get_with_clock(self, uid, app_id, thread_id, command_id, *, include_output: bool = True) -> tuple[SessionCommand, datetime]:
        """读取命令和数据库时间；等待中的轮询可以跳过输出正文。"""
        query = self._scoped(uid, app_id, thread_id, command_id).add_columns(func.clock_timestamp()).options(defer(SessionCommand.command))
        if not include_output:
            query = query.options(defer(SessionCommand.output))
        row = (await self.db.execute(query)).one_or_none()
        if row is None:
            raise ResourceNotFoundError("命令不可用")
        return row[0], row[1]

    async def expire_start(self, uid, app_id, thread_id, command_id) -> SessionCommand:
        """等待首个回执时结清单条过期许可，与 Runner 领取争用同一命令行。"""
        row = await self._lock_scoped(uid, app_id, thread_id, command_id)
        if row.status == "starting":
            now = await self.db.scalar(select(func.clock_timestamp()))
            if row.started_at + COMMAND_CLAIM_WINDOW <= now:
                row.status = "not_started"
        return row

    async def stop(self, uid, app_id, thread_id, command_id, *, run_id: str, owner: str) -> SessionCommand:
        """由仍持有租约的已批准调用撤销许可或请求停止。"""
        caller = await self._lock_run(run_id, uid, app_id, thread_id)
        if caller is None:
            raise ResourceNotFoundError("命令不可用")
        await self._require_live_owner(caller, owner)
        row = await self._lock_scoped(uid, app_id, thread_id, command_id)
        if row.status not in {"starting", "running"} or row.cancel_requested_at is not None:
            return row
        row.cancel_requested_at = await self.db.scalar(select(func.clock_timestamp()))
        if row.status == "starting":
            row.status = "cancelled"
        return row

    async def list(self, uid, app_id, thread_id):
        """显示活动执行和最近终态，较早结果仍可按编号查阅。"""
        scope = self._scoped(uid, app_id, thread_id)
        active = SessionCommand.status.in_(("starting", "running"))
        newest = (SessionCommand.started_at.desc(), SessionCommand.id.desc())
        recent = scope.with_only_columns(SessionCommand.id).where(~active).order_by(*newest).limit(20).correlate(None)
        visible = scope.where(active | SessionCommand.id.in_(recent)).order_by(active.desc(), *newest)
        columns = visible.with_only_columns(
            SessionCommand.id.label("command_id"),
            func.left(SessionCommand.command, 512).label("command"),
            SessionCommand.status,
        )
        return [dict(row) for row in (await self.db.execute(columns)).mappings()]

    def _scoped(self, uid, app_id, thread_id, command_id=None):
        """按用户、APP 和会话限定命令范围。"""
        query = select(SessionCommand).where(
            SessionCommand.uid == uid, SessionCommand.app_id == app_id, SessionCommand.thread_id == thread_id
        )
        if command_id is not None:
            query = query.where(SessionCommand.id == command_id)
        return query

    async def _lock_run(self, run_id, uid, app_id, thread_id):
        """按固定顺序先锁定具有完整作用域的 Run。"""
        query = (
            select(AgentRun)
            .where(AgentRun.id == run_id, AgentRun.uid == uid, AgentRun.app_id == app_id, AgentRun.thread_id == thread_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        return await self.db.scalar(query)

    async def _lock_scoped(self, uid, app_id, thread_id, command_id):
        """按授权范围锁定命令，创建它的 Run 可能已经结束。"""
        query = self._scoped(uid, app_id, thread_id, command_id)
        row = await self.db.scalar(query.with_for_update().options(defer(SessionCommand.command)).execution_options(populate_existing=True))
        if row is None:
            raise ResourceNotFoundError("命令不可用")
        return row

    async def _require_live_owner(self, run: AgentRun | None, owner: str) -> None:
        """在 Run 锁内用数据库时钟核验当前租约。"""
        now = await self.db.scalar(select(func.clock_timestamp()))
        if (
            run is None
            or run.status != "running"
            or run.runtime_cleanup_pending
            or run.worker_id != owner
            or run.lease_expires_at is None
            or run.lease_expires_at <= now
        ):
            raise ValueError("沙盒命令需要仍持有租约的原 Run")


class RunnerCommandRepository:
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

    def pending_candidates(self, limit: int, *, exclude: list[str]) -> list[dict]:
        """按登记顺序批量读取可准备命令的可信 Workdir 与当前用户环境。"""
        with self._connection() as connection:
            return connection.execute(
                f"""
                SELECT c.id, c.uid, c.thread_id, c.command, c.timeout_seconds,
                       c.workdir_path AS workdir, coalesce(e.env, '{{}}'::json) AS env
                FROM session_commands c
                LEFT JOIN agent_envs e ON e.uid=c.uid
                WHERE {_COMMAND_CLAIMABLE} AND c.id <> ALL(%s)
                ORDER BY c.started_at, c.id
                LIMIT %s
                """,
                (exclude, limit),
            ).fetchall()

    def reject_start(self, command_id: str) -> None:
        """准备失败时关闭仍未领取的许可，让后续命令继续进入执行槽。"""
        with self._connection() as connection:
            connection.execute(
                "UPDATE session_commands SET status='not_started', observed_at=clock_timestamp() WHERE id=%s AND status='starting'",
                (command_id,),
            )

    def claim(self, candidate: dict, process_ref: dict) -> bool:
        """原子领取沙盒许可；事务提交后才允许发送进程启动。"""
        with self._connection() as connection:
            update = connection.execute(
                f"""
                UPDATE session_commands c
                SET status = 'running', claimed_at = clock_timestamp(), observed_at = clock_timestamp(),
                    executor_id = %(executor)s, process_ref = %(process)s, cleanup_pending = true
                WHERE c.id = %(id)s AND c.uid = %(uid)s AND c.thread_id = %(thread_id)s
                  AND c.command = %(command)s AND c.timeout_seconds = %(timeout_seconds)s
                  AND c.workdir_path = %(workdir)s
                  AND {_COMMAND_CLAIMABLE}
                """,
                {**candidate, "executor": self._executor_id, "process": Json(process_ref)},
            )
            return update.rowcount == 1

    def launch_state(self, command_id: str) -> str:
        """发送启动前复核停止意图与本执行器的有效租约。"""
        with self._connection() as connection:
            row = connection.execute(
                "SELECT cancel_requested_at FROM session_commands WHERE id=%s AND executor_id=%s "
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
                "UPDATE session_commands SET observed_at=clock_timestamp() "
                "WHERE executor_id=%s AND id=ANY(%s) AND status='running' "
                "RETURNING id,cancel_requested_at IS NOT NULL AS stopping",
                (self._executor_id, command_ids),
            ).fetchall()
        return {row["id"]: row["stopping"] for row in rows}

    def record_process(self, command_id: str, process_ref: dict) -> None:
        """记录 Cube envd 已报告的进程组；迟到的启动帧不能覆盖恢复后的句柄。"""
        with self._connection() as connection:
            connection.execute(
                "UPDATE session_commands SET process_ref=%s WHERE id=%s AND executor_id=%s AND status='running'",
                (Json(process_ref), command_id, self._executor_id),
            )

    def publish_output(self, command_id: str, snapshot: OutputSnapshot) -> None:
        """写入合并后进度，过期 owner 和较旧快照不能改写输出。"""
        with self._connection() as connection:
            connection.execute(
                "UPDATE session_commands SET output=%s,output_position=%s,truncated=%s "
                "WHERE id=%s AND executor_id=%s AND status='running' AND output_position<%s",
                (snapshot.tail, snapshot.position, snapshot.truncated, command_id, self._executor_id, snapshot.position),
            )

    def finish(self, command_id: str, result: ProcessProbeResult, snapshot: OutputSnapshot) -> bool:
        """终态和末段输出同事务提交，失联恢复可仅清掉既有 unknown 的清理责任。"""
        with self._connection() as connection, connection.transaction():
            finished = connection.execute(
                """
                UPDATE session_commands
                SET status = CASE WHEN status = 'running' THEN %(status)s ELSE status END,
                    exit_code = CASE WHEN status = 'running' THEN %(exit_code)s ELSE exit_code END,
                    output_incomplete = CASE WHEN status = 'running' THEN %(output_incomplete)s ELSE output_incomplete END,
                    output = CASE WHEN output_position < %(output_position)s THEN %(output)s ELSE output END,
                    truncated = CASE WHEN output_position < %(output_position)s THEN %(truncated)s ELSE truncated END,
                    output_position = greatest(output_position, %(output_position)s),
                    observed_at = clock_timestamp(),
                    cleanup_pending = %(cleanup_pending)s
                WHERE id = %(id)s AND executor_id = %(executor)s
                  AND (status = 'running' OR (status = 'unknown' AND cleanup_pending))
                RETURNING uid, process_ref, observed_at
                """,
                {
                    "id": command_id,
                    "executor": self._executor_id,
                    "status": result.status,
                    "exit_code": result.exit_code,
                    "output_incomplete": snapshot.incomplete,
                    "output": snapshot.tail,
                    "truncated": snapshot.truncated,
                    "output_position": snapshot.position,
                    "cleanup_pending": result.cleanup_pending,
                },
            ).fetchone()
            if finished is None:
                return False

            process_ref = finished["process_ref"]
            if self._on_released is not None and process_ref and not result.cleanup_pending:
                self._on_released(connection, finished["uid"], process_ref, finished["observed_at"])
            return True

    def recover(self, limit: int, *, exclude: list[str] | None = None) -> list[dict]:
        """领取失联或有清理责任的命令，不再领启动许可。"""
        with self._connection() as connection:
            return connection.execute(
                """
                WITH stale AS (
                    SELECT id FROM session_commands
                    WHERE executor_id IS NOT NULL AND id <> ALL(%s) AND (
                        (status = 'running' AND observed_at < clock_timestamp() - make_interval(secs => %s))
                        OR (status = 'unknown' AND cleanup_pending AND observed_at < clock_timestamp() - interval '10 seconds')
                    )
                    ORDER BY observed_at LIMIT %s FOR UPDATE SKIP LOCKED
                )
                UPDATE session_commands c SET executor_id = %s, observed_at = clock_timestamp()
                FROM stale WHERE c.id = stale.id
                RETURNING c.id, c.uid, c.thread_id, c.process_ref, c.cancel_requested_at
                """,
                (exclude or [], _COMMAND_EXECUTOR_LEASE_SECONDS, limit, self._executor_id),
            ).fetchall()

    def expire_starting(self, *, limit: int) -> None:
        """批量结清过期许可，跳过正在处理的命令行。"""
        with self._connection() as connection:
            connection.execute(
                f"""
                WITH expired AS MATERIALIZED (
                    SELECT c.id FROM session_commands c
                    WHERE c.status='starting' AND {_COMMAND_DEADLINE} <= clock_timestamp()
                    ORDER BY c.started_at LIMIT %s FOR UPDATE OF c SKIP LOCKED
                )
                UPDATE session_commands c SET status='not_started', observed_at=clock_timestamp()
                FROM expired WHERE c.id=expired.id AND c.status='starting'
                """,
                (limit,),
            )

    @contextmanager
    def _connection(self):
        """命令心跳和通知恢复有时间上限，环境操作仍沿用各自的锁等待。"""
        with self._connect() as connection:
            connection.execute("SET statement_timeout = '5s'; SET lock_timeout = '3s'")
            yield connection
