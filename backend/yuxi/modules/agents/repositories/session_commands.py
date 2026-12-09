"""对话命令的持久化。Harness 在 Run 事务内登记与停止，Runner 以独立短连接领取与结算。"""

from __future__ import annotations

import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from psycopg.types.json import Json
from sqlalchemy import case, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import defer

from yuxi.infrastructure.postgres.connection import connect_postgres
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sandbox import SessionCommand
from yuxi.shared.errors import ResourceNotFoundError

if TYPE_CHECKING:
    from yuxi.modules.agents.runtime.sandbox.command_result import OutputSnapshot
    from yuxi.modules.agents.runtime.sandbox.managed_process import CommandExecution

COMMAND_CLAIM_WINDOW_SECONDS = 30
_COMMAND_EXECUTOR_LEASE_SECONDS = 30
COMMAND_CLAIM_WINDOW = timedelta(seconds=COMMAND_CLAIM_WINDOW_SECONDS)
# 补发、预检和最终领取共用一份条件，c 和 r 分别指命令及其原 Run。
_COMMAND_DEADLINE = f"c.started_at + interval '{COMMAND_CLAIM_WINDOW_SECONDS} seconds'"
_COMMAND_CLAIMABLE = f"""
    c.status='starting' AND {_COMMAND_DEADLINE} > clock_timestamp()
    AND c.cancel_requested_at IS NULL
    AND r.uid=c.uid AND r.thread_id=c.thread_id AND r.app_id IS NOT DISTINCT FROM c.app_id
    AND r.worker_id=c.owner AND r.status='running' AND NOT r.runtime_cleanup_pending
    AND r.lease_expires_at>clock_timestamp()
"""
# 预检与领取从同一可信绑定读取 Workdir。
_COMMAND_PROJECT_JOIN = """
    JOIN sessions s ON s.id=r.session_record_id AND s.uid=r.uid AND s.status<>'deleted'
    JOIN projects p ON p.id=s.project_id AND p.uid=s.uid AND p.status='active'
"""
# 失联后仍须保留资源，直至恢复方确认结束或完成隔离。
COMMAND_OBLIGATION = "(session_commands.status IN ('starting','running') OR session_commands.cleanup_pending)"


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
        """锁定有效 Run 后登记；同一调用只拥有一个启动窗口。"""
        scope = (uid, app_id, thread_id)
        run = await self._lock_run(run_id, *scope)
        # 已登记的调用只回读结果；只有新命令才需要当前 Run 的启动授权。
        if await self.registered_run_id(*scope, command_id) is not None:
            return False
        await self._require_live_owner(run, owner)

        statement = (
            insert(SessionCommand)
            .values(
                id=command_id,
                uid=uid,
                app_id=app_id,
                thread_id=thread_id,
                run_id=run_id,
                owner=owner,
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
        if await self.db.scalar(statement) is None:
            raise ResourceNotFoundError("命令不可用")
        return True

    async def registered_run_id(self, uid, app_id, thread_id, command_id) -> str | None:
        """按对话核对登记归属，不加载原命令和输出正文。"""
        return await self.db.scalar(self._scoped(uid, app_id, thread_id, command_id).with_only_columns(SessionCommand.run_id))

    async def get_with_clock(self, uid, app_id, thread_id, command_id) -> tuple[SessionCommand, datetime]:
        """读取命令记录和数据库此刻的时间，计算等待期限。"""
        query = self._scoped(uid, app_id, thread_id, command_id).add_columns(func.clock_timestamp()).options(defer(SessionCommand.command))
        row = (await self.db.execute(query)).one_or_none()
        if row is None:
            raise ResourceNotFoundError("命令不可用")
        return row[0], row[1]

    async def expire_start(self, uid, app_id, thread_id, command_id) -> SessionCommand:
        """等待首个回执时结清单条过期许可，与 Runner 领取保持相同锁序。"""
        row = await self._lock_scoped(uid, app_id, thread_id, command_id)
        if row.status == "starting":
            now = await self.db.scalar(select(func.clock_timestamp()))
            if row.started_at + COMMAND_CLAIM_WINDOW <= now:
                row.status = "not_started"
        return row

    async def stop(self, uid, app_id, thread_id, command_id, *, run_id: str, owner: str) -> SessionCommand:
        """由仍持有租约的已批准调用撤销许可或请求停止。"""
        row = await self._lock_scoped(uid, app_id, thread_id, command_id, caller=(run_id, owner))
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

    async def pending_dispatch_ids(self) -> list[str]:
        """仅补发仍可由原 attempt 领取的短窗口内许可。"""
        query = text(f"""
            SELECT c.id FROM session_commands c
            JOIN agent_runs r ON r.id=c.run_id
            WHERE {_COMMAND_CLAIMABLE}
            ORDER BY c.started_at
        """)
        return list(await self.db.scalars(query))

    async def run_has_claimed_commands(self, run_id: str) -> bool:
        """判断 Runner 是否领取过命令，包含升级前可能已执行的记录。"""
        command = SessionCommand
        claimed = command.claimed_at.is_not(None) | (
            command.executor_id.is_(None) & command.status.notin_(("starting", "not_started")) & command.cancel_requested_at.is_(None)
        )
        query = select(command.id).where(command.run_id == run_id, claimed).exists()
        return bool(await self.db.scalar(select(query)))

    async def close_unclaimed_commands(self, run_id: str) -> None:
        """持有 Run 锁时关闭未领取的许可，已领取的命令继续执行。"""
        command = SessionCommand
        await self.db.execute(update(command).where(command.run_id == run_id, command.status == "starting").values(status="not_started"))

    async def request_run_stop(self, run_id: str, *, owner: str | None = None) -> None:
        """持有 Run 锁时撤销未领取的许可，请求停止已领取且仍未结清的命令。"""
        command = SessionCommand
        unclaimed = command.status == "starting"
        needs_stop = ((command.status == "running") | command.cleanup_pending) & command.cancel_requested_at.is_(None)
        query = update(command).where(command.run_id == run_id, unclaimed | needs_stop)
        if owner is not None:
            query = query.where(command.owner == owner)

        await self.db.execute(
            query.values(
                status=case((unclaimed, "cancelled"), else_=command.status),
                cancel_requested_at=func.now(),
            )
        )

    async def run_has_unsettled_commands(self, run_id: str, *, stop_requested_only: bool = False) -> bool:
        """检查原 Run 是否仍有活动命令或待核实的清理责任。"""
        query = select(SessionCommand.id).where(SessionCommand.run_id == run_id, text(COMMAND_OBLIGATION)).limit(1)
        if stop_requested_only:
            query = query.where(SessionCommand.cancel_requested_at.is_not(None))
        return await self.db.scalar(query) is not None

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

    async def _lock_scoped(self, uid, app_id, thread_id, command_id, *, caller: tuple[str, str] | None = None):
        """先锁 Run 再锁命令；双 Run 的停止请求按 ID 排序以避免死锁。"""
        candidate = await self.registered_run_id(uid, app_id, thread_id, command_id)
        if candidate is None:
            raise ResourceNotFoundError("命令不可用")
        run_ids = {candidate}
        if caller is not None:
            run_ids.add(caller[0])
        locked = {}
        for run_id in sorted(run_ids):
            locked[run_id] = await self._lock_run(run_id, uid, app_id, thread_id)
        if locked[candidate] is None:
            raise ResourceNotFoundError("命令不可用")
        if caller is not None:
            await self._require_live_owner(locked[caller[0]], caller[1])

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

    def __init__(self, connect=connect_postgres):
        """复用部署的沙盒数据库连接，每个 Runner 使用独立身份。"""
        self._connect = connect
        self._executor_id = secrets.token_hex(16)

    def health(self) -> None:
        """确认执行器可以读取命令登记。"""
        with self._connection() as connection:
            connection.execute("SELECT 1 FROM session_commands LIMIT 1")

    def candidate(self, command_id: str) -> dict | None:
        """读取待启动命令、可信 Workdir 与当前用户环境。"""
        with self._connection() as connection:
            return connection.execute(
                f"""
                SELECT c.id, c.uid, c.thread_id, c.run_id, c.owner, c.command, c.timeout_seconds,
                       p.workdir_path AS workdir, coalesce(e.env, '{{}}'::json) AS env
                FROM session_commands c JOIN agent_runs r ON r.id = c.run_id
                {_COMMAND_PROJECT_JOIN}
                LEFT JOIN agent_envs e ON e.uid=r.uid
                WHERE c.id = %(id)s AND {_COMMAND_CLAIMABLE}
                """,
                {"id": command_id},
            ).fetchone()

    def claim(self, candidate: dict, process_ref: dict) -> bool:
        """按 Run → 命令锁序领取许可；事务提交后才允许发送进程启动。"""
        with self._connection() as connection:
            update = connection.execute(
                f"""
                WITH locked_run AS MATERIALIZED (
                    SELECT id, uid, thread_id, app_id, worker_id, status, runtime_cleanup_pending, lease_expires_at, session_record_id
                    FROM agent_runs WHERE id = %(run_id)s FOR NO KEY UPDATE
                )
                UPDATE session_commands c
                SET status = 'running', claimed_at = clock_timestamp(), observed_at = clock_timestamp(),
                    executor_id = %(executor)s, process_ref = %(process)s, cleanup_pending = true
                FROM locked_run r {_COMMAND_PROJECT_JOIN}
                WHERE c.id = %(id)s AND c.run_id = r.id AND c.uid = %(uid)s AND c.owner = %(owner)s
                  AND c.command = %(command)s AND c.timeout_seconds = %(timeout_seconds)s
                  AND p.workdir_path = %(workdir)s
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

    def finish(self, command_id: str, result: CommandExecution, snapshot: OutputSnapshot) -> bool:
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
            if process_ref and process_ref.get("backend") == "cube" and not result.cleanup_pending:
                # 释放占用与推进原 VM 空闲时钟必须一起提交。
                connection.execute(
                    """
                    UPDATE user_sandboxes
                    SET last_active_at = greatest(last_active_at, %(finished_at)s)
                    WHERE uid = %(uid)s AND generation = %(generation)s AND sandbox_id = %(sandbox_id)s
                    """,
                    {
                        "finished_at": finished["observed_at"],
                        "uid": finished["uid"],
                        "generation": process_ref["generation"],
                        "sandbox_id": process_ref["cube_id"],
                    },
                )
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

    def expire_starting(self, *, limit: int) -> list[str]:
        """Runner 巡检批量结清过期许可，按 Run → 命令锁序跳过正在裁决的 Run。"""
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                WITH expired AS MATERIALIZED (
                    SELECT c.id FROM session_commands c JOIN agent_runs r ON r.id=c.run_id
                    WHERE c.status='starting' AND {_COMMAND_DEADLINE} <= clock_timestamp()
                    ORDER BY c.started_at LIMIT %s FOR NO KEY UPDATE OF r SKIP LOCKED
                )
                UPDATE session_commands c SET status='not_started', observed_at=clock_timestamp()
                FROM expired WHERE c.id=expired.id AND c.status='starting'
                RETURNING c.id
                """,
                (limit,),
            ).fetchall()
        return [row["id"] for row in rows]

    def container_activity(self, container_id: str, *, thread_id: str | None = None) -> tuple[bool, datetime | None]:
        """按容器 ID 查询占用和最近活动；指定 Thread 时也计入准备中的命令。"""
        with self._connection() as connection:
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

    @contextmanager
    def _connection(self):
        """命令心跳和通知恢复有时间上限，环境操作仍沿用各自的锁等待。"""
        with self._connect() as connection:
            connection.execute("SET statement_timeout = '5s'; SET lock_timeout = '3s'")
            yield connection
