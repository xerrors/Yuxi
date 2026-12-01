"""验证模型结局与审计流结束的顺序，以及后续业务失败时的采样归属。"""

import asyncio

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from langgraph.graph import END, START, MessagesState, StateGraph
from sqlalchemy import select

from test.integration.services.agent_input_fixtures import sessions as sessions
from test.integration.services.agent_input_fixtures import start_input_run
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.services.message_recorder import RunMessageRecorder
from yuxi.modules.models.stream_metrics import ObserveModelStream

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources, pytest.mark.timeout(30)]


async def test_only_successful_model_retry_survives_later_graph_failure(sessions):
    """两次流都完成审计，首次调用随后失败，第二次成功后图再失败。"""
    run = await start_input_run(sessions)
    finishes = [asyncio.Event(), asyncio.Event()]
    attempts = []

    class Provider(BaseChatModel):
        """输出两个有效帧的确定性模型。"""

        @property
        def _llm_type(self):
            return "fixture"

        def _generate(self, *args, **kwargs):
            raise AssertionError("需要异步 SDK 流")

        async def _astream(self, *args, **kwargs):
            for value in ("one", "two"):
                yield ChatGenerationChunk(message=AIMessageChunk(content=value))

    class Client(ObserveModelStream, Provider):
        """在协议完成后才返回调用结局。"""

        async def _agenerate_with_cache(self, *args, **kwargs):
            index = len(attempts)
            attempts.append(str(kwargs["run_manager"].run_id))
            result = await super()._agenerate_with_cache(*args, **kwargs)
            await asyncio.wait_for(finishes[index].wait(), timeout=5)
            if index == 0:
                raise ValueError("post-stream failure")
            return result

    client = Client(metadata={"yuxi_session_model": True, "yuxi_provider_id": "fixture"})

    async def node(state):
        """首次客户端调用失败后重新发起独立调用。"""
        with pytest.raises(ValueError, match="post-stream failure"):
            await client.ainvoke(state["messages"])
        return {"messages": [await client.ainvoke(state["messages"])]}

    def fail_after_model(state):
        """模拟模型节点成功后的工具故障。"""
        raise RuntimeError("downstream failure")

    graph = StateGraph(MessagesState).add_node("model", node).add_node("tool", fail_after_model)
    graph.add_edge(START, "model").add_edge("model", "tool").add_edge("tool", END)
    recorder = RunMessageRecorder(run_id=run.id, thread_id=run.thread_id, worker_id="owner")
    with pytest.raises(RuntimeError, match="downstream failure"):
        async with recorder.collect_model_metrics() as metrics:
            async with await graph.compile().astream_events(
                {"messages": [("user", "fixture")]}, config={"callbacks": [metrics]}, version="v3"
            ) as stream:
                async for event in stream:
                    await recorder.consume(event)
                    if event["method"] == "messages":
                        message, metadata = event["params"]["data"]
                        if isinstance(message, dict) and message.get("event") == "message-finish":
                            finishes[attempts.index(metadata["run_id"])].set()

    async with sessions() as db:
        rows = (await db.scalars(select(Message).where(Message.run_id == run.id, Message.role == "assistant"))).all()
        assert {row.extra_metadata["model_run_id"] for row in rows} == set(attempts)
        measured = [row for row in rows if row.extra_metadata.get("model_stream_metrics")]
        assert [row.extra_metadata["model_run_id"] for row in measured] == [attempts[1]]
