"""按对话范围读取后台命令；只有原执行者更新输出和退出事实。"""

from dataclasses import asdict
from datetime import timedelta

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert

from yuxi.modules.agents.models.sandbox import SessionCommand
from yuxi.modules.agents.runtime.sandbox.command_result import COMMAND_PREVIEW_CHARS, COMMAND_RESULT_TAIL_CHARS, CommandResult
from yuxi.shared.datetime import utc_now
from yuxi.shared.errors import ResourceNotFoundError

OBSERVER_TIMEOUT = timedelta(seconds=30)
COMMAND_CLAIM_WINDOW_SECONDS = 30
COMMAND_FOREGROUND_WAIT_SECONDS = 10


def live_command():
    """后台执行仍有观察者，可阻止所属项目或会话归档。"""
    return SessionCommand.detached & (SessionCommand.status == "running") & (SessionCommand.observed_at > utc_now() - OBSERVER_TIMEOUT)


def has_session_commands(thread_ids, uid):
    """检查调用方已授权的线程集合中是否有后台执行。"""
    return select(SessionCommand.id).where(SessionCommand.uid == uid, SessionCommand.thread_id.in_(thread_ids), live_command()).exists()


def _stored_result(row: SessionCommand) -> CommandResult:
    """从持久记录读取短尾，观察者失联时显示结果未知。"""
    status = row.status
    if not row.detached and status in {"starting", "running"}:
        status = "unknown"
    elif status == "running" and row.observed_at + OBSERVER_TIMEOUT <= utc_now():
        status = "unknown"
    return CommandResult(
        status=status,
        output=row.output[-COMMAND_PREVIEW_CHARS:],
        exit_code=row.exit_code,
        truncated=row.truncated or len(row.output) > COMMAND_PREVIEW_CHARS,
    )


def _read_new_output(row, receipt_key):
    """行锁内分配本次新增片段，保存最近一次交付供同一调用重试。"""
    snapshot = _stored_result(row)
    unread = row.output_position - row.read_position
    delta = snapshot.output[-unread:] if unread else ""
    result = CommandResult(
        status=snapshot.status,
        output=delta,
        exit_code=snapshot.exit_code,
        truncated=unread > len(delta) or (row.read_position == 0 and snapshot.truncated),
        result_tail=snapshot.output[-COMMAND_RESULT_TAIL_CHARS:] if snapshot.status != "running" else None,
    )
    row.read_position = row.output_position
    if receipt_key:
        group, call_id = receipt_key
        current = row.last_receipt or {}
        reads = current.get("reads", {}) if current.get("group") == group else {}
        row.last_receipt = {"group": group, "reads": {**reads, call_id: asdict(result)}}
    return result


def command_view(row: SessionCommand) -> dict:
    """为 State 列表提供命令与执行结果。"""
    result = _stored_result(row)
    return {
        "command_id": row.id,
        "command": row.command,
        "started_at": row.started_at,
        "timeout_seconds": row.timeout_seconds,
        "status": result.status,
        "output": result.output,
        "truncated": result.truncated,
        "exit_code": result.exit_code,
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

    async def get_result(self, uid, app_id, thread_id, command_id) -> CommandResult:
        """按原编号读取执行结果。"""
        stmt = self.scoped(uid, app_id, thread_id).where(SessionCommand.id == command_id)
        row = await self.db.scalar(stmt)
        if row is None:
            raise ResourceNotFoundError("当前对话中没有这条后台命令")
        return _stored_result(row)

    async def read_new_output(self, uid, app_id, thread_id, command_id, receipt_key, *, deliver_running=True, replay_execute=False):
        """同一对话的读取共享游标，State 与列表读取不消耗输出。"""
        row = await self.db.scalar(self.scoped(uid, app_id, thread_id).where(SessionCommand.id == command_id).with_for_update())
        if row is None:
            raise ResourceNotFoundError("当前对话中没有这条后台命令")
        if receipt_key and row.last_receipt and row.last_receipt["group"] == receipt_key[0]:
            saved = row.last_receipt["reads"].get(receipt_key[1])
            if saved and (not replay_execute or saved["status"] == _stored_result(row).status):
                return CommandResult(**saved)
        if not deliver_running and _stored_result(row).status == "running":
            return None
        return _read_new_output(row, receipt_key)

    async def register(self, uid, app_id, thread_id, command_id, run_id, owner, command, timeout):
        """在已验证的 Run 下登记逻辑调用；重放不改变原记录。"""
        now = func.statement_timestamp()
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

    async def foreground_wait(self, command_id, owner, wait_seconds) -> tuple[bool, float]:
        """按数据库时钟返回接手状态和当前窗口的剩余秒数。"""
        stmt = select(SessionCommand.status, SessionCommand.started_at, SessionCommand.observed_at, func.clock_timestamp()).where(
            SessionCommand.id == command_id,
            SessionCommand.owner == owner,
            ~SessionCommand.detached,
            SessionCommand.status.in_(("starting", "running")),
        )
        status, registered_at, observed_at, now = (await self.db.execute(stmt)).one()
        if status == "starting":
            return False, COMMAND_CLAIM_WINDOW_SECONDS - (now - registered_at).total_seconds()
        return True, wait_seconds - (now - observed_at).total_seconds()

    async def settle_foreground(self, command_id, owner, result: CommandResult | None, call_id=None) -> CommandResult:
        """与执行器争用许可行，保存结果、交接后台或关闭未领取的许可。"""
        row = await self.db.scalar(
            select(SessionCommand)
            .where(
                SessionCommand.id == command_id,
                SessionCommand.owner == owner,
                ~SessionCommand.detached,
                SessionCommand.status.in_(("starting", "running")),
            )
            .with_for_update()
        )
        if row is None:
            raise RuntimeError("前台命令许可记录不存在")
        if row.status == "starting":
            result = CommandResult("not_started")
        elif result is None:
            row.detached = True
            row.observed_at = utc_now()
            return _read_new_output(row, (command_id, call_id) if call_id else None)

        row.command = ""
        values = _terminal_values(result)
        if row.output_position:
            values.pop("output")
            values.pop("truncated")
        else:
            row.output_position = len(values["output"])
        for field, value in values.items():
            setattr(row, field, value)
        if result.status == "exited":
            return result
        return _read_new_output(row, (command_id, call_id) if call_id else None)

    async def observe(self, command_id, owner, result) -> None:
        """保存后台执行的心跳或终态。"""
        values = {"observed_at": utc_now()}
        if result is not None:
            values.update(_terminal_values(result))
            # 已发布的输出可能比断流后的终态回执完整；只给未发布过的命令补写终态输出。
            streamed = SessionCommand.output_position > 0
            values["output_position"] = case((streamed, SessionCommand.output_position), else_=len(values["output"]))
            values["output"] = case((streamed, SessionCommand.output), else_=values["output"])
            values["truncated"] = case((streamed, SessionCommand.truncated), else_=values["truncated"])
        await self.db.execute(
            update(SessionCommand)
            .where(
                SessionCommand.id == command_id, SessionCommand.owner == owner, SessionCommand.detached, SessionCommand.status == "running"
            )
            .values(**values)
        )
