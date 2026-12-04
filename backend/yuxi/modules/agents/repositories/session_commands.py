"""按对话范围读取后台命令；只有原执行者更新输出和退出事实。"""

from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from yuxi.modules.agents.models.sandbox import SessionCommand
from yuxi.modules.agents.runtime.sandbox.command_result import COMMAND_PREVIEW_CHARS, CommandResult
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError

OBSERVER_TIMEOUT = timedelta(seconds=30)


def live_command():
    """后台执行仍有观察者，可阻止所属项目或会话归档。"""
    return SessionCommand.detached & (SessionCommand.status == "running") & (SessionCommand.observed_at > utc_now() - OBSERVER_TIMEOUT)


def has_session_commands(thread_ids, uid):
    """检查调用方已授权的线程集合中是否有后台执行。"""
    return select(SessionCommand.id).where(SessionCommand.uid == uid, SessionCommand.thread_id.in_(thread_ids), live_command()).exists()


def command_view(row: SessionCommand) -> dict:
    """观察者失联时明确显示结果未知；控制请求与进程退出分别表示。"""
    status = row.status
    if not row.detached and status in {"starting", "running"}:
        status = "unknown"
    elif status == "running" and row.observed_at + OBSERVER_TIMEOUT <= utc_now():
        status = "unknown"
    return {
        "command_id": row.id,
        "command": row.command,
        "started_at": row.started_at,
        "timeout_seconds": row.timeout_seconds,
        "status": status,
        "stop_requested": row.stop_requested,
        "output": row.output[-COMMAND_PREVIEW_CHARS:],
        "truncated": row.truncated or len(row.output) > COMMAND_PREVIEW_CHARS,
        "exit_code": row.exit_code,
    }


def _terminal_values(result: CommandResult) -> dict:
    """前台或后台退出都保存同一份可重读的有限回执。"""
    tail = result.output if result.output_tail is None else result.output_tail
    truncated = result.truncated if result.output_tail is None else result.tail_truncated
    return {
        "status": result.status,
        "exit_code": result.exit_code,
        "output": tail[-COMMAND_PREVIEW_CHARS:].replace("\x00", "�"),
        "truncated": truncated or len(tail) > COMMAND_PREVIEW_CHARS,
    }


class SessionCommandRepository:
    """查询条件包含用户、APP 和对话，命令编号本身不授予访问权。"""

    def __init__(self, db):
        """使用调用方事务。"""
        self.db = db

    def scoped(self, uid, app_id, thread_id):
        """构造同一对话的可见范围。"""
        return select(SessionCommand).where(
            SessionCommand.uid == uid, SessionCommand.app_id == app_id, SessionCommand.thread_id == thread_id
        )

    async def list(self, uid, app_id, thread_id):
        """显示全部活跃执行和最近的终态，旧结果仍可按编号查阅。"""
        scope = self.scoped(uid, app_id, thread_id).where(SessionCommand.detached)
        fresh = live_command()
        ordered = scope.order_by(SessionCommand.started_at.desc())
        recent = ordered.with_only_columns(SessionCommand.id).where(~fresh).limit(20).correlate(None)
        visible = scope.where(fresh | SessionCommand.id.in_(recent)).order_by(fresh.desc(), SessionCommand.started_at.desc())
        return [command_view(row) for row in await self.db.scalars(visible)]

    async def get(self, uid, app_id, thread_id, command_id, *, stop=False):
        """精确读取或锁定一条记录登记停止意图，终态可重复读取。"""
        stmt = self.scoped(uid, app_id, thread_id).where(SessionCommand.id == command_id)
        if stop:
            stmt = stmt.where(SessionCommand.detached).with_for_update()
        row = await self.db.scalar(stmt)
        if row is None:
            raise ResourceNotFoundError("当前对话中没有这条后台命令")
        view = command_view(row)
        if stop and view["status"] == "running":
            row.stop_requested = view["stop_requested"] = True
        return view

    async def register(self, uid, app_id, thread_id, command_id, run_id, owner, command, timeout):
        """在已验证的 Run 下登记逻辑调用；重放不改变原记录。"""
        now = utc_now()
        return await self.db.scalar(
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
                started_at=now,
                observed_at=now,
                status="starting",
                output="",
                truncated=False,
            )
            .on_conflict_do_nothing(index_elements=[SessionCommand.id])
            .returning(SessionCommand.id)
        )

    async def launched_ids(self, run_id):
        """读取上一次 attempt 已领取的命令，用于核对图恢复点。"""
        stmt = select(SessionCommand.id).where(SessionCommand.run_id == run_id, SessionCommand.status.notin_(("starting", "not_started")))
        return set(await self.db.scalars(stmt))

    async def finish_foreground(self, command_id, owner, result):
        """首次执行直接返回完整结果；重放保留已确认的退出事实。"""
        await self.db.execute(
            update(SessionCommand)
            .where(SessionCommand.id == command_id, SessionCommand.owner == owner, ~SessionCommand.detached)
            .values(command="", **_terminal_values(result))
        )

    async def detach_or_revoke(self, command_id, owner):
        """与执行器争用同一行。已领取的交给对话，其他的关闭启动许可。"""
        row = await self.db.scalar(
            select(SessionCommand).where(SessionCommand.id == command_id, SessionCommand.owner == owner).with_for_update()
        )
        if row is None:
            raise RuntimeError("命令启动许可记录不存在")
        if row.status == "running":
            row.detached = True
            row.observed_at = utc_now()
            return True
        row.status = "not_started"
        row.command = ""
        return False

    async def observe(self, command_id, owner, result):
        """更新心跳或终态，并返回原执行者可见的单条停止意图。"""
        values = {"observed_at": utc_now()}
        if result is not None:
            values.update(_terminal_values(result))
        return await self.db.scalar(
            update(SessionCommand)
            .where(
                SessionCommand.id == command_id, SessionCommand.owner == owner, SessionCommand.detached, SessionCommand.status == "running"
            )
            .values(**values)
            .returning(SessionCommand.stop_requested)
        )
