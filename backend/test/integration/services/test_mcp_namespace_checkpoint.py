"""跨工具目录版本，回读 PostgreSQL 检查点并验证恢复时的实际副作用。"""

from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from langchain.agents import AgentState, create_agent
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command, interrupt
from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row

from test.support.postgres import postgres_dsn
from test.unit.middlewares.test_plugins_middleware import RecordingModel
from yuxi.modules.agents.runtime.base import BaseAgent
from yuxi.modules.agents.runtime.context import BaseContext
from yuxi.modules.agents.runtime.middlewares import authorization
from yuxi.modules.agents.runtime.state import BaseState
from yuxi.modules.extensions.mcp.names import MCPToolSource

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest.fixture
async def open_saver():
    """每次构图重连独立 Schema，保留实际的持久化和反序列化边界。"""
    schema = "pytest_mcp_ns_" + uuid4().hex
    dsn = postgres_dsn()
    async with await AsyncConnection.connect(dsn, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:

            @asynccontextmanager
            async def connect():
                """使用新连接读取同一份检查点。"""
                async with await AsyncConnection.connect(
                    dsn, autocommit=True, prepare_threshold=0, row_factory=dict_row, options=f"-csearch_path={schema}"
                ) as connection:
                    saver = AsyncPostgresSaver(connection)
                    await saver.setup()
                    yield saver

            yield connect
        finally:
            await admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@pytest.fixture
def authorize(monkeypatch):
    """替换业务身份查询，工具来源校验和持久检查点使用生产实现。"""
    from unittest.mock import AsyncMock

    @asynccontextmanager
    async def session():
        """提供无需业务表的身份查询边界。"""
        yield None

    monkeypatch.setattr(authorization.pg_manager, "get_async_session_context", session)
    monkeypatch.setattr(authorization, "_require_execution_actor", AsyncMock())
    monkeypatch.setattr(authorization, "_refresh_execution_resources", AsyncMock(return_value={"remote": set()}))
    monkeypatch.setattr(authorization, "refresh_execution_authorization", AsyncMock(return_value={"remote": set()}))


def model_call(name, call_id):
    """生成给定名称与调用 ID 的确定性模型响应。"""
    return AIMessage(content="", tool_calls=[{"name": name, "args": {}, "id": call_id}])


class CheckpointAgent(BaseAgent):
    """让生产流入口在重连后使用指定的真实 LangChain 图。"""

    def __init__(self, graph):
        """保存使用当前工具目录编译的图。"""
        self.graph = graph

    async def get_graph(self, **kwargs):
        """返回绑定了 PostgreSQL saver 的图。"""
        return self.graph


@pytest.mark.parametrize("waiting", [False, True])
async def test_legacy_checkpoint_history_continues_and_pending_call_cannot_rebind(open_saver, authorize, waiting):
    """旧调用缺少来源记录时返回工具错误，模型重选后续聊且不执行同名本地工具。"""
    ctx = BaseContext(uid="test", thread_id="legacy", tools=["edit_file"], mcps=["remote"], skill_runtime_snapshot={})
    config = {"configurable": {"thread_id": ctx.thread_id, "uid": ctx.uid}}
    effects = []
    alias = "mcp__remote__edit_file"

    def legacy_remote():
        """模拟旧目录的远端工具，等待时在副作用前暂停。"""
        if waiting:
            interrupt("等待确认")
        effects.append("legacy")
        return "old-remote-result"

    async with open_saver() as saver:
        old = create_agent(
            RecordingModel(responses=[model_call("edit_file", "old-call"), AIMessage(content="old-done")]),
            state_schema=AgentState,
            checkpointer=saver,
            tools=[StructuredTool.from_function(legacy_remote, name="edit_file")],
        )
        await old.ainvoke({"messages": [("user", "old")]}, config)
        assert bool((await old.aget_state(config)).next) == waiting

    async with open_saver() as saver:
        local = StructuredTool.from_function(lambda: effects.append("local"), name="edit_file", description="本地文件工具")
        remote = StructuredTool.from_function(lambda: "new-result", name=alias, description="远端工具")
        ctx.registered_builtin_tool_names = {"edit_file"}
        ctx.mcp_tool_sources = {alias: MCPToolSource("remote", "edit_file", remote)}
        graph = create_agent(
            RecordingModel(responses=[model_call(alias, "new-call"), AIMessage(content="new-done")]),
            state_schema=BaseState,
            checkpointer=saver,
            tools=[local, remote],
            middleware=[authorization.RuntimeAuthorizationMiddleware()],
        )
        agent = CheckpointAgent(graph)
        if waiting:
            _ = [event async for event in agent.stream_resume_with_state(Command(resume=True), context=ctx)]
        else:
            assert effects == ["legacy"]
            _ = [event async for event in agent.stream_messages_with_state([("user", "continue")], context=ctx)]
        saved = await graph.aget_state(config)
        assert not saved.next and saved.values["pending_mcp_calls"] == {}
        results = {message.tool_call_id: message for message in saved.values["messages"] if isinstance(message, ToolMessage)}
        if waiting:
            assert results["old-call"].status == "error" and "缺少来源记录" in results["old-call"].content
        else:
            assert (results["old-call"].name, results["old-call"].content) == ("edit_file", "old-remote-result")
        assert (results["new-call"].name, results["new-call"].content) == (alias, "new-result")
        assert "local" not in effects


@pytest.mark.parametrize("recorded", [False, True])
async def test_current_waitpoint_requires_its_own_call_record_and_resumes(open_saver, authorize, recorded):
    """本地等待可恢复，但其他调用的记录不能授权缺少来源证明的调用。"""
    ctx = BaseContext(
        uid="test",
        thread_id="current",
        tools=["ask"],
        registered_builtin_tool_names={"ask"},
        mcp_tool_sources={},
        skill_runtime_snapshot={},
    )
    config = {"configurable": {"thread_id": ctx.thread_id, "uid": ctx.uid}}
    effects = []

    def prompt():
        """在恢复后记录实际副作用。"""
        answer = interrupt("answer?")
        effects.append(answer)
        return answer

    async with open_saver() as saver:
        graph = create_agent(
            RecordingModel(responses=[model_call("ask", "ask")]),
            state_schema=BaseState,
            tools=[StructuredTool.from_function(prompt, name="ask")],
            middleware=[authorization.RuntimeAuthorizationMiddleware()],
            checkpointer=saver,
        )
        _ = [event async for event in CheckpointAgent(graph).stream_messages_with_state(["hi"], context=ctx)]
        assert (await graph.aget_state(config)).values["pending_mcp_calls"] == {"ask": None}
        if not recorded:
            await graph.aupdate_state(config, {"pending_mcp_calls": {"other-call": None}})
    async with open_saver() as saver:
        graph = create_agent(
            RecordingModel(responses=[AIMessage(content="answered")]),
            state_schema=BaseState,
            tools=[StructuredTool.from_function(prompt, name="ask")],
            middleware=[authorization.RuntimeAuthorizationMiddleware()],
            checkpointer=saver,
        )
        _ = [event async for event in CheckpointAgent(graph).stream_resume_with_state(Command(resume="right"), context=ctx)]
        saved = await graph.aget_state(config)
        assert not saved.next
        result = next(message for message in saved.values["messages"] if isinstance(message, ToolMessage) and message.tool_call_id == "ask")
        assert effects == (["right"] if recorded else [])
        if recorded:
            assert result.status == "success" and result.content == "right"
        else:
            assert result.status == "error" and "缺少来源记录" in result.content
