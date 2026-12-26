"""只向个人助理装配站内通信工具。"""

from contextlib import asynccontextmanager
from typing import Annotated

from langchain_core.tools import StructuredTool, ToolException
from langgraph.prebuilt.tool_node import ToolRuntime
from pydantic import Field

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.extensions.tools.builtin.send_to_inbox import InboxDeliveryInput
from yuxi.shared.errors import DomainError


class AssistantMailInput(InboxDeliveryInput):
    """模型只能给出目标账号与信件，发件身份由运行时注入。"""

    recipient_uid: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[^\x00]+$", description="新信填写收件用户的准确 uid"
    )
    reply_to_inbox_id: str | None = Field(
        default=None, pattern=r"^[a-zA-Z0-9_-]{1,64}$", description="回复时只填本人本次引用的原件 inbox_id，收件人由系统确定"
    )


@asynccontextmanager
async def _mail(runtime: ToolRuntime):
    from yuxi.modules.assistant.services.mail import AssistantMailService

    context = runtime.context
    try:
        async with pg_manager.get_async_session_context() as db:
            yield AssistantMailService(db, context.uid, context.thread_id, context.run_id, context.worker_id)
    except DomainError as exc:
        raise ToolException(exc.message) from None


def create_assistant_mail_tools() -> list[StructuredTool]:
    """直接使用运行时注入的身份，普通智能体不能选装。"""

    async def list_users(
        runtime: ToolRuntime,
        query: Annotated[str, Field(max_length=128, pattern=r"^[^\x00]*$")] = "",
        offset: Annotated[int, Field(ge=0, le=2147483647)] = 0,
    ) -> dict:
        """按姓名或账号查找系统用户。留空列出所有用户，每页 20 人。按 next_offset 继续，can_receive 表示已启用助理。"""
        async with _mail(runtime) as service:
            return await service.list_users(query=query, offset=offset)

    async def send_to_assistant(
        title: str, content: str, runtime: ToolRuntime, recipient_uid: str | None = None, reply_to_inbox_id: str | None = None
    ) -> dict:
        """按本人要求发站内信。新信用 list_users 的 uid，回复只填原件 reply_to_inbox_id。二选一。received 仅表示入箱。"""
        async with _mail(runtime) as service:
            return await service.send(
                recipient_uid=recipient_uid, reply_to_inbox_id=reply_to_inbox_id, title=title, content=content, call_id=runtime.tool_call_id
            )

    return [
        StructuredTool.from_function(coroutine=list_users),
        StructuredTool.from_function(coroutine=send_to_assistant, args_schema=AssistantMailInput),
    ]
