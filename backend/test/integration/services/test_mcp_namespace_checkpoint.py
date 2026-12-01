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
from yuxi.modules.agents.runtime.state import BaseState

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
async def test_legacy_checkpoint_history_continues_and_pending_call_cannot_rebind(open_saver, waiting):
    """旧格式已完成结果可续聊，同名待执行调用不能恢复到新目录中的本地工具。"""
    ctx = BaseContext(uid="test", thread_id="legacy")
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
        graph = create_agent(
            RecordingModel(responses=[model_call(alias, "new-call"), AIMessage(content="new-done")]),
            state_schema=BaseState,
            checkpointer=saver,
            tools=[local, remote],
        )
        agent = CheckpointAgent(graph)
        if waiting:
            with pytest.raises(ValueError, match="命名版本不兼容"):
                _ = [event async for event in agent.stream_resume_with_state(Command(resume=True), context=ctx, turn_id="old-turn")]
            assert effects == [] and (await graph.aget_state(config)).next
        else:
            assert effects == ["legacy"]
        _ = [event async for event in agent.stream_messages_with_state([("user", "continue")], context=ctx, turn_id="new-turn")]
        saved = await graph.aget_state(config)
        assert saved.values["mcp_namespace_turn_id"] == "new-turn" and not saved.next
        results = {message.tool_call_id: message for message in saved.values["messages"] if isinstance(message, ToolMessage)}
        if not waiting:
            assert (results["old-call"].name, results["old-call"].content) == ("edit_file", "old-remote-result")
        assert (results["new-call"].name, results["new-call"].content) == (alias, "new-result")
        assert "local" not in effects


async def test_current_waitpoint_requires_its_own_turn_and_resumes(open_saver):
    """新命名下普通等待可恢复，相邻 Turn 的标记不能授权这次恢复。"""
    ctx = BaseContext(uid="test", thread_id="current")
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
            checkpointer=saver,
        )
        _ = [event async for event in CheckpointAgent(graph).stream_messages_with_state(["hi"], context=ctx, turn_id="current-turn")]
    async with open_saver() as saver:
        graph = create_agent(
            RecordingModel(responses=[AIMessage(content="answered")]),
            state_schema=BaseState,
            tools=[StructuredTool.from_function(prompt, name="ask")],
            checkpointer=saver,
        )
        agent = CheckpointAgent(graph)
        with pytest.raises(ValueError, match="命名版本不兼容"):
            _ = [event async for event in agent.stream_resume_with_state(Command(resume="wrong"), context=ctx, turn_id="other-turn")]
        _ = [event async for event in agent.stream_resume_with_state(Command(resume="right"), context=ctx, turn_id="current-turn")]
        assert effects == ["right"]


async def test_cutover_blocks_any_open_turn_including_waiting_without_running_workers():
    """执行发布脚本本身，检查旧版回滚依赖的停写门槛。"""
    from pathlib import Path

    from psycopg.errors import RaiseException

    script = Path(__file__).resolve().parents[4] / "scripts/check-mcp-namespace-cutover.sql"
    if not script.exists() and not (script.parents[1] / "AGENTS.md").exists():
        pytest.skip("仅挂载后端的容器没有仓库根目录，发布脚本在宿主集成测试执行")
    check = script.read_text()
    async with await AsyncConnection.connect(postgres_dsn(), autocommit=True) as db:
        await db.execute("CREATE TEMP TABLE agent_turns (status text NOT NULL)")
        await db.execute("INSERT INTO agent_turns VALUES ('completed'), ('failed'), ('cancelled')")
        await db.execute(check)
        for status in ("running", "waiting", "cancelling"):
            await db.execute("INSERT INTO agent_turns VALUES (%s)", (status,))
            with pytest.raises(RaiseException, match="仍有未结束的 Turn"):
                await db.execute(check)
            await db.execute("DELETE FROM agent_turns WHERE status=%s", (status,))
        await db.execute(check)
