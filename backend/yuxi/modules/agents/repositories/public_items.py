"""公开 item 身份和快照复用 Message，索引由 Turn 锁串行分配。"""

from __future__ import annotations

from copy import deepcopy

from sqlalchemy import JSON, String, and_, case, cast, column, func, literal, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.repositories.pagination import order_page
from yuxi.shared.datetime import format_utc_datetime
from yuxi.shared.hashing import hash_id


class PublicItemRepository:
    """在 Thread→Turn→Run 锁内登记已经进入用户输出链路的 item。"""

    def __init__(self, db: AsyncSession):
        """使用调用方的 owning transaction。"""
        self.db = db

    async def prepare(
        self,
        *,
        run: AgentRun,
        turn,
        operation_id: str,
        role: str,
        key: str,
        item: dict,
        content_index: int | None,
        cancelled_partial: bool,
    ) -> tuple[Message, dict]:
        """调用方已锁定执行，按审计来源分配或复用公开身份和输出序号。"""
        message = await self.db.scalar(
            select(Message).where(
                Message.run_id == run.id,
                Message.operation_id == operation_id,
                Message.role == role,
            )
        )
        return message, self.project(
            message=message,
            run=run,
            turn=turn,
            role=role,
            key=key,
            item=item,
            content_index=content_index,
            cancelled_partial=cancelled_partial,
        )

    @staticmethod
    def project(*, message, run, turn, role, key, item, content_index=None, cancelled_partial=False) -> dict:
        """对已锁定的正式消息分配或复用公开身份，直接输出与模型审计共用同一序号。"""
        if message is None or message.turn_id != turn.id or message.session_record_id != run.session_record_id:
            raise ValueError("公开 item 缺少相同 Run 的审计来源")
        metadata = dict(message.extra_metadata or {})
        public = dict(metadata.get("public_items") or {})
        current = public.get(key)
        if cancelled_partial and (
            current is None
            or role != "assistant"
            or key != "message"
            or item.get("type") != "message"
            or item.get("status") != "incomplete"
        ):
            raise ValueError("取消快照只能更新已经公开的 message，不能新增输出或执行工具")
        # 事件流可以从调用声明或 tool-started 重放。已提交的工具结果不能退回处理中或失败。
        if (
            current is not None
            and current.get("type") in {"function_call", "function_call_output"}
            and current["type"] == item.get("type")
            and current.get("status") == "completed"
            and item.get("status") in {"in_progress", "failed"}
        ):
            return deepcopy(current)
        if current is None:
            identity = hash_id("item_", f"{run.id}:{message.id}:{key}", length=64)
            output_index = turn.next_output_index
            turn.next_output_index += 1
        else:
            identity = current["id"]
            output_index = current["yuxi"]["output_index"]
        result = {
            **item,
            "id": identity,
            "turn_id": turn.id,
            "yuxi": {
                **{
                    field: item.get("yuxi", {})[field]
                    for field in (
                        "reasoning",
                        "content_blocks",
                        "source_content_index",
                        "completed_content_indices",
                        "completed_reasoning_indices",
                    )
                    if field in item.get("yuxi", {})
                },
                "run_id": run.id,
                "output_index": output_index,
                "message_id": message.id,
                "created_at": format_utc_datetime(message.created_at),
            },
        }
        if content_index is not None:
            result["yuxi"]["source_content_index"] = content_index
        return result

    async def save(self, message: Message, key: str, result: dict) -> None:
        """关联调用声明，保存此消息已核准的完整公开投影。"""
        metadata = dict(message.extra_metadata or {})
        public = dict(metadata.get("public_items") or {})
        if message.role == "tool":
            declaration = await self.declared_call(message)
            if declaration is None:
                raise ValueError("公开工具结果缺少已公开的调用声明")
            source_message, call = declaration
            result["yuxi"].update(call_item_id=call["id"], call_run_id=source_message.run_id)
            if result["status"] != "in_progress":
                source_metadata = dict(source_message.extra_metadata)
                source_items = dict(source_metadata["public_items"])
                source_items[f"call:{result['call_id']}"] = {**call, "status": result["status"]}
                source_message.extra_metadata = {**source_metadata, "public_items": source_items}
        public[key] = result
        message.extra_metadata = {**metadata, "public_items": public}
        await self.db.flush()

    async def declared_call(self, tool_message: Message) -> tuple[Message, dict] | None:
        """仅使用工具审计已校验的声明身份关联恢复前的公开调用。"""
        source_id = (tool_message.extra_metadata or {}).get("source_model_message_id")
        source = await self.db.get(Message, source_id) if source_id is not None else None
        if source is None or source.session_record_id != tool_message.session_record_id or source.turn_id != tool_message.turn_id:
            return None
        call = (source.extra_metadata or {}).get("public_items", {}).get(f"call:{tool_message.operation_id}")
        return (source, call) if call is not None else None

    async def resumed_call(self, *, run_id: str, call_id: str) -> dict:
        """返回当前工具执行明确绑定的公开调用，不按相邻 Run 猜测。"""
        message = await self.db.scalar(
            select(Message).where(Message.run_id == run_id, Message.role == "tool", Message.operation_id == call_id)
        )
        declaration = await self.declared_call(message) if message is not None else None
        if declaration is None:
            raise ValueError("恢复执行缺少公开调用声明")
        return declaration[1]

    async def list_items(
        self,
        *,
        thread_id: str,
        uid: str,
        app_id: str | None,
        turn_id: str | None = None,
    ) -> list[tuple[Message, AgentRun | None, str | None]]:
        """只读取当前用户和 APP 的 Message 与结果归属，不返回审计 DTO。"""
        from yuxi.modules.agents.models.sessions import Session
        from yuxi.modules.agents.models.turns import AgentTurn

        statement = (
            select(Message, AgentRun, AgentTurn.result_run_id)
            .join(Session, Message.session_record_id == Session.id)
            .outerjoin(AgentRun, Message.run_id == AgentRun.id)
            .outerjoin(AgentTurn, Message.turn_id == AgentTurn.id)
            .where(Session.thread_id == thread_id, Session.uid == uid, Session.app_id == app_id)
            .order_by(Message.id)
        )
        if turn_id is not None:
            statement = statement.where(Message.turn_id == turn_id)
        return list((await self.db.execute(statement)).all())

    async def list_page(
        self,
        *,
        thread_id: str,
        uid: str,
        app_id: str | None,
        turn_id: str | None,
        after: str | None,
        limit: int,
        order: str,
    ) -> list:
        """在数据库内按公开身份分页，同一消息的多个 item 可以跨页。"""
        from yuxi.modules.agents.models.sessions import Session
        from yuxi.modules.agents.models.turns import AgentTurn

        public = (
            func.json_each(func.coalesce(Message.extra_metadata["public_items"], literal({}, type_=JSON)))
            .table_valued(column("key", String), column("value", JSON))
            .lateral()
        )
        index = func.coalesce(public.c.value["yuxi"]["output_index"].as_integer(), -1)
        identity = case(
            (Message.role == "user", literal("input_") + cast(Message.id, String)),
            else_=public.c.value["id"].as_string(),
        )
        source = (
            select(
                Message.id,
                Message.role,
                Message.turn_id,
                Message.run_id,
                case((Message.role == "user", Message.content), else_="").label("content"),
                case((Message.role == "user", Message.extra_metadata), else_=None).label("extra_metadata"),
                Message.created_at,
                Message.source_input_id,
                Message.input_position,
                Message.received_at,
                Message.message_type,
                Message.delivery_status,
                AgentRun,
                AgentTurn.result_run_id,
                public.c.value.label("public_item"),
                index.label("item_index"),
            )
            .select_from(Message)
            .join(Session, Message.session_record_id == Session.id)
            .outerjoin(AgentRun, Message.run_id == AgentRun.id)
            .outerjoin(AgentTurn, Message.turn_id == AgentTurn.id)
            .outerjoin(public, true())
            .where(
                Session.thread_id == thread_id,
                Session.uid == uid,
                Session.app_id == app_id,
                or_(
                    and_(Message.role == "user", public.c.key.is_(None)),
                    and_(Message.role != "user", public.c.key.is_not(None)),
                ),
            )
        )
        if turn_id is not None:
            source = source.where(Message.turn_id == turn_id)
        anchor = None
        if after is not None:
            cursor = (await self.db.execute(source.with_only_columns(Message.id, index).where(identity == after))).one_or_none()
            if cursor is None:
                raise ValueError("after 不是当前 Turn 的公开 item" if turn_id else "after 不是当前 Session 的公开 item")
            anchor = tuple(cursor)
        statement = (
            order_page(source, columns=(Message.id, index), anchor=anchor, order=order)
            .limit(limit + 1)
            .options(
                defer(AgentRun.input_payload, raiseload=True),
                defer(AgentRun.manifest, raiseload=True),
                defer(AgentRun.origin_metadata, raiseload=True),
            )
        )
        return list((await self.db.execute(statement)).all())
