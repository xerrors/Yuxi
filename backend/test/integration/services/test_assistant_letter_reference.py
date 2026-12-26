"""助理对话明确引用收件时只装入当前用户有权引用的原件。"""

from types import SimpleNamespace

import pytest
from langchain.messages import HumanMessage
from sqlalchemy import select

from test.integration.services.agent_input_fixtures import SCOPE, sessions  # noqa: F401
from test.integration.support.assistant_inbox import inbox_runtime as inbox_runtime
from yuxi.modules.agents.input_messages import build_chat_input_message
from yuxi.modules.agents.models.inputs import AgentInput
from yuxi.modules.agents.services import inputs
from yuxi.modules.assistant.models.inbox import AgentInbox
from yuxi.modules.assistant.services.conversation import with_referenced_letters

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


async def test_reference_follows_consumed_user_input_only(inbox_runtime):
    """同会话中的另一封信只有出现在实际消费的用户输入中才能加入模型上下文。"""
    thread_id = "input-thread"
    text = '@work:"inbox:chosen letter" 比较一下这份报价'
    async with inbox_runtime() as db:
        for key in ("chosen", "other"):
            db.add(AgentInbox(id=key, uid=SCOPE.uid, thread_id=thread_id, source="agent", title="报价", content=f"报价单-{key}"))
        await db.commit()
        receipt = await inputs.accept_message(
            db=db,
            scope=SCOPE,
            thread_id=thread_id,
            idempotency_key="choose-letter",
            mode="steer",
            messages=[build_chat_input_message(text)],
        )
    async with inbox_runtime() as db:
        submitted = await db.scalar(select(AgentInput).where(AgentInput.id == receipt["input_id"]))
        assert submitted.consumed_run_id
        context = SimpleNamespace(uid=SCOPE.uid, thread_id=thread_id, run_id=submitted.consumed_run_id)
    batch = [HumanMessage(content=text), HumanMessage(content='附加材料 @work:"inbox:other letter"')]
    result = await with_referenced_letters(batch, context=context)
    assert "报价单-chosen" in result[0].text
    assert "报价单-other" not in result[0].text
    assert result[1:] == batch
