"""按对话范围读取后台命令；只有原执行者更新输出和退出事实。"""

from datetime import timedelta

from sqlalchemy import select, update

from yuxi.modules.agents.models.sandbox import SessionCommand
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError

ACTIVE = ("starting", "running")
OBSERVER_TIMEOUT = timedelta(seconds=30)


def live_command():
    """后台执行仍有观察者，可阻止所属项目或会话归档。"""
    return SessionCommand.detached & SessionCommand.status.in_(ACTIVE) & (SessionCommand.observed_at > utc_now() - OBSERVER_TIMEOUT)


def has_session_commands(thread_ids, uid):
    """检查调用方已授权的线程集合中是否有后台执行。"""
    return select(SessionCommand.id).where(SessionCommand.uid == uid, SessionCommand.thread_id.in_(thread_ids), live_command()).exists()


def command_view(row: SessionCommand) -> dict:
    """观察者失联时明确显示结果未知；控制请求与进程退出分别表示。"""
    status = row.status
    if status in ACTIVE and row.observed_at + OBSERVER_TIMEOUT <= utc_now():
        status = "unknown"
    return {
        "command_id": row.id,
        "command": row.command,
        "started_at": row.started_at,
        "timeout_seconds": row.timeout_seconds,
        "status": status,
        "stop_requested": row.stop_requested,
        "output": row.output,
        "truncated": row.truncated,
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
        return [command_view(row) for row in await self.db.scalars(visible)]

    async def get(self, uid, app_id, thread_id, command_id, *, stop=False):
        """精确读取或锁定一条记录登记停止意图，终态可重复读取。"""
        stmt = self.scoped(uid, app_id, thread_id).where(SessionCommand.id == command_id)
        row = await self.db.scalar(stmt.with_for_update() if stop else stmt)
        if row is None:
            raise ResourceNotFoundError("当前对话中没有这条后台命令")
        if stop and command_view(row)["status"] in ACTIVE:
            row.stop_requested = True
        return command_view(row)

    async def observe(self, command_id, owner, result):
        """只更新原执行拥有的活跃记录，返回同一事务中可见的停止意图。"""
        tail = result.output if result.output_tail is None else result.output_tail
        return await self.db.scalar(
            update(SessionCommand)
            .where(SessionCommand.id == command_id, SessionCommand.owner == owner, SessionCommand.status.in_(ACTIVE))
            .values(
                status=result.status,
                output=tail.replace("\x00", "�"),
                exit_code=result.exit_code,
                truncated=result.truncated if result.output_tail is None else result.tail_truncated,
                observed_at=utc_now(),
            )
            .returning(SessionCommand.stop_requested)
        )
