"""助理工作文件引用的本人资源查询。"""

from sqlalchemy import select

from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.wakeups import SessionWakeup


async def visible_workboard_threads(db, *, uid: str, thread_ids: set[str]) -> list[Session]:
    """只读取个人作用域内可以打开的会话引用。"""
    if not thread_ids:
        return []
    return list(
        await db.scalars(
            select(Session).where(
                Session.uid == uid,
                Session.app_id.is_(None),
                Session.status != "deleted",
                Session.thread_id.in_(thread_ids),
            )
        )
    )


async def visible_workboard_wakeups(db, *, caller: Session, ids: set[str], task_ids: set[str]) -> list[SessionWakeup]:
    """只读取当前助理主会话拥有的预约。"""
    if not ids and not task_ids:
        return []
    return list(
        await db.scalars(
            select(SessionWakeup).where(
                SessionWakeup.thread_id == caller.thread_id,
                SessionWakeup.uid == caller.uid,
                SessionWakeup.app_id.is_(None),
                SessionWakeup.id.in_(ids)
                | (
                    (SessionWakeup.kind == "github_watch")
                    & SessionWakeup.condition_data["task_id"].as_string().in_(task_ids)
                    & (SessionWakeup.status == "pending")
                ),
            )
        )
    )
