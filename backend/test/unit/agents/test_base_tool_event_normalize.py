from __future__ import annotations

import asyncio
from contextlib import aclosing

import pytest
from langchain_core.messages import AIMessageChunk, ToolMessage
from langgraph.types import Command

from yuxi.modules.agents.runtime.base import BaseAgent, GraphExecutionResult
from yuxi.modules.agents.runtime.context import BaseContext
from yuxi.modules.agents.services.message_recorder import tool_event_output


@pytest.mark.asyncio
async def test_final_checkpoint_belongs_to_each_executed_graph():
    """共享 Agent 的并发执行必须回读各自图，不能重建或共享可变缓存。"""

    class Graph:
        """状态只由本图的执行写入，未执行的新图读不到结果。"""

        state = None

        async def astream_events(self, graph_input, **kwargs):
            """交错执行两个用户，模拟最终持久状态。"""

            async def events():
                await asyncio.sleep(0)
                self.state = (kwargs["config"]["configurable"], graph_input["messages"])
                if False:
                    yield None

            return aclosing(events())

        async def aget_state(self, config):
            """校验读取者没有改用相邻 Thread。"""
            assert self.state is not None, "收尾重新构图，丢失本次执行结果"
            assert self.state[0] == config["configurable"]
            return self.state

    class Agent(BaseAgent):
        """注册表中的同一 Agent 服务不同用户。"""

        async def get_graph(self, **kwargs):
            """每轮返回独立图。"""
            return Graph()

    agent = Agent()

    async def run(uid):
        """耗尽后保留唯一的最终 checkpoint。"""
        return [
            event
            async for event in agent.stream_messages_with_state([uid], context=BaseContext(**{"uid": uid, "thread_id": uid + "-thread"}))
        ]

    results = await asyncio.gather(run("a"), run("b"))
    for uid, events in zip(("a", "b"), results, strict=True):
        assert events == [GraphExecutionResult(checkpoint=({"uid": uid, "thread_id": uid + "-thread"}, [uid]))]


def _command_tool_finished(tool_call_id: str) -> dict:
    """模拟交付物工具返回 Command 的 tool-finished 事件。"""
    tool_message = ToolMessage(
        content="已生成步骤一的交付物 result.txt",
        tool_call_id=tool_call_id,
    )
    command = Command(update={"artifacts": ["result.txt"], "messages": [tool_message]})
    return {"event": "tool-finished", "tool_call_id": tool_call_id, "output": command}


def test_command_tool_finished_extracts_tool_message_for_frontend_association():
    tool_call_id = "call_abc"
    output = tool_event_output(_command_tool_finished(tool_call_id))

    # 前端按 tool_call_id 关联结果，并要求 output 是对象（dict），否则会被丢弃。
    assert isinstance(output, dict)
    assert output["tool_call_id"] == tool_call_id
    assert output["type"] == "tool"
    assert "步骤一" in output["content"]


def test_command_tool_finished_prefers_message_matching_tool_call_id():
    other = ToolMessage(content="别的工具结果", tool_call_id="call_other")
    target = ToolMessage(content="目标结果", tool_call_id="call_target")
    data = {
        "event": "tool-finished",
        "tool_call_id": "call_target",
        "output": Command(update={"messages": [other, target]}),
    }

    output = tool_event_output(data)
    assert output["tool_call_id"] == "call_target"
    assert output["content"] == "目标结果"


def test_command_result_without_matching_call_fails():
    """Command 不能把相邻工具的结果绑定给当前调用。"""
    with pytest.raises(ValueError, match="ToolMessage"):
        tool_event_output(
            {
                "tool_call_id": "target",
                "output": Command(update={"messages": [ToolMessage(content="other", tool_call_id="other")]}),
            }
        )


@pytest.mark.asyncio
async def test_stream_with_state_preserves_protocol_sequence_and_timestamp():
    """Model/Tool 生命周期转换不得丢失 StreamMux 顺序与观察时间。"""

    class FakeGraph:
        async def aget_state(self, config):
            """完成流后读取同一图的 checkpoint。"""
            return {"checkpoint": config["configurable"]}

        async def astream_events(self, *_args, **_kwargs):
            async def events():
                yield {
                    "seq": 7,
                    "method": "messages",
                    "params": {
                        "timestamp": 1_777_000_123_456,
                        "namespace": ["model:abc"],
                        "data": (AIMessageChunk(content="hello"), {"node": "model"}),
                    },
                }
                yield {
                    "seq": 8,
                    "method": "tools",
                    "params": {
                        "timestamp": 1_777_000_123_789,
                        "namespace": ["tools:abc"],
                        "data": {"event": "tool-started", "tool_call_id": "call-1"},
                    },
                }
                yield {
                    "seq": 9,
                    "method": "custom",
                    "params": {
                        "timestamp": 1_777_000_123_790,
                        "namespace": ["tools:abc"],
                        "data": {
                            "type": "yuxi.tool_lifecycle",
                            "data": {"event": "tool-finished", "tool_call_id": "call-1", "output": "result"},
                        },
                    },
                }
                yield {
                    "seq": 10,
                    "method": "tools",
                    "params": {
                        "timestamp": 1_777_000_123_791,
                        "namespace": ["tools:abc"],
                        "data": {"event": "tool-error", "tool_call_id": "call-1", "message": "inner error"},
                    },
                }
                yield {
                    "seq": 11,
                    "method": "tools",
                    "params": {
                        "timestamp": 1_777_000_123_792,
                        "namespace": ["tools:abc"],
                        "data": {"event": "tool-output-delta", "tool_call_id": "call-1", "delta": "progress"},
                    },
                }

            return aclosing(events())

    class FakeAgent(BaseAgent):
        async def get_graph(self, *, context=None):
            del context
            return FakeGraph()

    events = [
        event
        async for event in FakeAgent().stream_messages_with_state(
            ["hello"],
            context=BaseContext(**{"thread_id": "thread-1", "uid": "user-1"}),
        )
    ]

    assert events[-1] == GraphExecutionResult(checkpoint={"checkpoint": {"thread_id": "thread-1", "uid": "user-1"}})
    assert events[0]["method"] == "messages"
    assert events[0]["seq"] == 7
    assert events[0]["params"]["namespace"] == ["model:abc"]
    assert events[0]["params"]["timestamp"] == 1_777_000_123_456
    assert isinstance(events[0]["params"]["data"][0], AIMessageChunk)
    assert events[1] == {
        "seq": 8,
        "method": "tools",
        "params": {
            "timestamp": 1_777_000_123_789,
            "namespace": ["tools:abc"],
            "data": {"event": "tool-started", "tool_call_id": "call-1"},
        },
    }
    assert events[2]["params"]["data"] == {"event": "tool-finished", "tool_call_id": "call-1", "output": "result"}
    assert events[2]["seq"] == 9
    assert events[3]["params"]["data"] == {"event": "tool-output-delta", "tool_call_id": "call-1", "delta": "progress"}
    assert events[3]["seq"] == 11
    assert len(events) == 5


@pytest.mark.asyncio
async def test_retry_uses_validated_checkpoint_with_completed_parallel_writes():
    """核验后线程出现新 head，恢复仍使用原快照并复用已完成的并行写入。"""
    from typing import TypedDict

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.graph import END, START, StateGraph

    class State(TypedDict):
        """两个并行节点分别记录各自的输入。"""

        label: str
        saved: str
        answer: str

    committed = asyncio.Event()

    class Saver(InMemorySaver):
        """在兄弟任务的结果已进入 checkpoint 后允许另一个节点失败。"""

        async def aput(self, config, checkpoint, metadata, new_versions):
            """新 attempt 落盘后让旧分支再交一次，验证终态读取同样绑定归属。"""
            result = await super().aput(config, checkpoint, metadata, new_versions)
            if checkpoint["channel_values"].get("answer") == "original":
                ancestor = list(graph.get_state_history(cfg))[-1]
                graph.update_state(ancestor.config, {"label": "late-final"}, as_node="pending")
            return result

        async def aput_writes(self, config, writes, task_id, task_path=""):
            """已完成的并行任务拥有独立的持久写入。"""
            await super().aput_writes(config, writes, task_id, task_path)
            if any(key == "saved" for key, _ in writes):
                committed.set()

    calls = []

    def sibling(state):
        """记录应当恰好完成一次的兄弟任务。"""
        calls.append(state["label"])
        return {"saved": state["label"]}

    interrupted = False

    async def pending(state):
        """第一轮在兄弟任务完成后失败，让图留下可恢复的工作。"""
        nonlocal interrupted
        if not interrupted:
            await asyncio.wait_for(committed.wait(), timeout=3)
            interrupted = True
            raise RuntimeError("injected")
        return {"answer": state["label"]}

    builder = StateGraph(State)
    for name, node in (("sibling", sibling), ("pending", pending)):
        builder.add_node(name, node)
        builder.add_edge(START, name)
        builder.add_edge(name, END)
    graph = builder.compile(checkpointer=Saver())
    cfg = {"configurable": {"thread_id": "thread"}}
    with pytest.raises(RuntimeError, match="injected"):
        await graph.ainvoke({"label": "original"}, cfg)

    class Agent(BaseAgent):
        """使用和 worker 相同的图流恢复入口。"""

        async def get_graph(self, **kwargs):
            return graph

    def validate(snapshot):
        """校验时插入更新的 head，模拟旧 attempt 迟到的写入。"""
        assert snapshot.next == ("pending",)
        ancestor = list(graph.get_state_history(cfg))[-1]
        graph.update_state(ancestor.config, {"label": "late"}, as_node="pending")

    context = BaseContext(uid="uid", thread_id="thread", worker_id="retry-worker")
    events = [item async for item in Agent().stream_messages_with_state([], context=context, validate_retry_checkpoint=validate)]
    assert events[-1].checkpoint.values == {"label": "original", "saved": "original", "answer": "original"}
    assert calls == ["original"]
    assert (await graph.aget_state(cfg)).values["label"] == "late-final"
