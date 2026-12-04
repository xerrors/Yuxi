"""按对话范围读取后台命令；只有原执行者更新输出和退出事实。"""

from datetime import timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import defer

from yuxi.modules.agents.models.sandbox import SessionCommand
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError

OBSERVER_TIMEOUT = timedelta(seconds=30)
COMMAND_PREVIEW_CHARS = 1024


def live_command():
    """后台执行仍有观察者，可阻止所属项目或会话归档。"""
    return SessionCommand.detached & (SessionCommand.status == "running") & (SessionCommand.observed_at > utc_now() - OBSERVER_TIMEOUT)


def has_session_commands(thread_ids, uid):
    """检查调用方已授权的线程集合中是否有后台执行。"""
    return select(SessionCommand.id).where(SessionCommand.uid == uid, SessionCommand.thread_id.in_(thread_ids), live_command()).exists()


def command_view(row: SessionCommand, *, preview: str | None = None) -> dict:
    """观察者失联时明确显示结果未知；控制请求与进程退出分别表示。"""
    status = row.status
    if status == "running" and row.observed_at + OBSERVER_TIMEOUT <= utc_now():
        status = "unknown"
    return {
        "command_id": row.id,
        "command": row.command,
        "started_at": row.started_at,
        "timeout_seconds": row.timeout_seconds,
        "status": status,
        "stop_requested": row.stop_requested,
        "output": row.output if preview is None else preview[-COMMAND_PREVIEW_CHARS:],
        "truncated": row.truncated or (preview is not None and len(preview) > COMMAND_PREVIEW_CHARS),
        "exit_code": row.exit_code,
    }


class SessionCommandRepository:
    """查询条件包含用户、APP 和对话，命令编号本身不授予访问权。"""

    def __init__(self, db):
        """使用调用方事务。"""
        self.db = db

    def scoped(self, uid, app_id, thread_id):
        """构造同一对话的可见范围。"""
        return select(SessionCommand).where(
            SessionCommand.detached, SessionCommand.uid == uid, SessionCommand.app_id == app_id, SessionCommand.thread_id == thread_id
        )

    async def list(self, uid, app_id, thread_id):
        """显示全部活跃执行和最近的终态，旧结果仍可按编号查阅。"""
        scope = self.scoped(uid, app_id, thread_id)
        fresh = live_command()
        ordered = scope.order_by(SessionCommand.started_at.desc())
        recent = ordered.with_only_columns(SessionCommand.id).where(~fresh).limit(20).correlate(None)
        visible = scope.where(fresh | SessionCommand.id.in_(recent)).order_by(fresh.desc(), SessionCommand.started_at.desc())
        # 多读一个字符以识别预览截断，轮询只从数据库取尾部。
        preview = func.right(SessionCommand.output, COMMAND_PREVIEW_CHARS + 1)
        rows = await self.db.execute(visible.options(defer(SessionCommand.output)).add_columns(preview))
        return [command_view(row, preview=tail) for row, tail in rows]

    async def get(self, uid, app_id, thread_id, command_id, *, stop=False):
        """精确读取或锁定一条记录登记停止意图，终态可重复读取。"""
        stmt = self.scoped(uid, app_id, thread_id).where(SessionCommand.id == command_id)
        row = await self.db.scalar(stmt.with_for_update() if stop else stmt)
        if row is None:
            raise ResourceNotFoundError("当前对话中没有这条后台命令")
        view = command_view(row, preview=row.output if stop else None)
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

    async def has_launch_for_run(self, run_id):
        """重试整轮前核对是否已有可能产生副作用的命令。"""
        return bool(
            await self.db.scalar(
                select(
                    select(SessionCommand.id)
                    .where(SessionCommand.run_id == run_id, SessionCommand.status.notin_(("starting", "not_started")))
                    .exists()
                )
            )
        )

    async def finish_foreground(self, command_id, owner, status):
        """快命令仅保留防重事实，原始结果由工具回复返回。"""
        await self.db.execute(
            update(SessionCommand)
            .where(SessionCommand.id == command_id, SessionCommand.owner == owner, ~SessionCommand.detached)
            .values(status=status, command="")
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
            tail = result.output if result.output_tail is None else result.output_tail
            values.update(
                status=result.status,
                output=tail.replace("\x00", "�"),
                exit_code=result.exit_code,
                truncated=result.truncated if result.output_tail is None else result.tail_truncated,
            )
        return await self.db.scalar(
            update(SessionCommand)
            .where(
                SessionCommand.id == command_id, SessionCommand.owner == owner, SessionCommand.detached, SessionCommand.status == "running"
            )
            .values(**values)
            .returning(SessionCommand.stop_requested)
        )
