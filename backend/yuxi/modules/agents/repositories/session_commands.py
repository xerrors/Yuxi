"""对话侧核验 Agent 授权、登记命令并回读输出。"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import defer

from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.session_commands import SessionCommand
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.sandbox.models import COMMAND_CLAIM_WINDOW_SECONDS, COMMAND_OBLIGATION, SandboxExecution
from yuxi.modules.workspace.models import Project
from yuxi.modules.workspace.paths import normalize_workdir_path
from yuxi.shared.errors import ResourceNotFoundError

COMMAND_CLAIM_WINDOW = timedelta(seconds=COMMAND_CLAIM_WINDOW_SECONDS)


def has_session_commands(thread_ids, uid):
    """检查已授权线程集合中的活动命令和持久清理责任。"""
    return (
        select(SessionCommand.id)
        .select_from(SessionCommand)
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
            insert(SandboxExecution)
            .values(
                id=command_id,
                uid=uid,
                timeout_seconds=timeout,
                started_at=func.clock_timestamp(),
                observed_at=func.clock_timestamp(),
                status="starting",
            )
            .on_conflict_do_nothing(index_elements=[SandboxExecution.id])
            .returning(SandboxExecution.id)
        )
        if await self.db.scalar(statement) is not None:
            await self.db.execute(
                insert(SessionCommand.__table__).values(
                    id=command_id,
                    app_id=app_id,
                    thread_id=thread_id,
                    run_id=run_id,
                    owner=owner,
                    workdir_path=normalize_workdir_path(workdir),
                    command=command,
                    output="",
                    truncated=False,
                )
            )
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
        query = (
            select(SessionCommand)
            .select_from(SessionCommand)
            .where(SessionCommand.uid == uid, SessionCommand.app_id == app_id, SessionCommand.thread_id == thread_id)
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
        row = await self.db.scalar(
            query.with_for_update(of=SandboxExecution).options(defer(SessionCommand.command)).execution_options(populate_existing=True)
        )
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
