"""真实 PostgreSQL 上的用户 Memory 并发与执行授权测试。"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from langgraph.prebuilt.tool_node import ToolRuntime
from sqlalchemy import null, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from test.integration.support.postgres_schema import create_isolated_manager, drop_isolated_schema
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.migrations.schema import create_business_tables
from yuxi.modules.agents.models.messages import Message
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.repositories.messages import MessageRepository
from yuxi.modules.agents.runtime.middlewares.memory import create_memory_middleware
from yuxi.modules.agents.services.thread_history import HISTORY_READ_RESPONSE_MAX_BYTES, ThreadHistoryService
from yuxi.modules.extensions.tools.builtin.thread_history import read_thread_messages, search_thread_messages
from yuxi.modules.identity.models import User, UserConfig
from yuxi.modules.workspace import paths as workspace_paths
from yuxi.modules.workspace.models import Project
from yuxi.shared.datetime import utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources]


@pytest_asyncio.fixture()
async def memory_database(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """提供独立连接与临时 UserWorkspace，并在用例后清理数据库事实。"""
    schema, admin, engine, manager = await create_isolated_manager("memory_service")
    await create_business_tables(manager)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def local_session_context():
        async with session_factory() as db:
            try:
                yield db
                await db.commit()
            except BaseException:
                await db.rollback()
                raise

    monkeypatch.setattr(pg_manager, "get_async_session_context", local_session_context)
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path / "user-data"))

    uid = f"pytest-memory-{uuid.uuid4().hex}"
    thread_id = f"thread-{uuid.uuid4().hex}"
    turn_id = f"turn-{uuid.uuid4().hex}"
    run_id = f"run-{uuid.uuid4().hex}"
    project_id = str(uuid.uuid4())
    worker_id = f"worker-{uuid.uuid4().hex}"
    async with session_factory() as db:
        db.add(User(username=uid, uid=uid, password_hash="test", role="user"))
        await db.flush()
        db.add(UserConfig(uid=uid, enable_memory=True))
        db.add(
            Project(
                id=project_id,
                uid=uid,
                selection_status="implicit",
                workdir_path=f"projects/{project_id}",
                directory_mode="managed",
            )
        )
        await db.flush()
        agent_session = Session(
            thread_id=thread_id,
            uid=uid,
            project_id=project_id,
            agent_id="main",
            status="active",
        )
        db.add(agent_session)
        await db.flush()
        db.add(AgentTurn(id=turn_id, thread_id=thread_id, uid=uid, status="running"))
        await db.flush()
        db.add(
            AgentRun(
                id=run_id,
                thread_id=thread_id,
                runtime_scope_id=thread_id,
                agent_slug="main",
                uid=uid,
                status="running",
                turn_id=turn_id,
                session_record_id=agent_session.id,
                run_type="chat",
                input_payload={},
                worker_id=worker_id,
                heartbeat_at=utc_now(),
                lease_expires_at=utc_now() + timedelta(minutes=5),
            )
        )
        await db.commit()
    workspace_paths.ensure_user_workspace(uid)

    identity = {
        "uid": uid,
        "thread_id": thread_id,
        "run_id": run_id,
        "worker_id": worker_id,
    }
    try:
        yield session_factory, identity
    finally:
        await drop_isolated_schema(schema, admin, engine)


async def test_assistant_history_projects_delivered_text_before_search_pagination(memory_database):
    """历史正文使用已交付快照，隐藏内部回答，坏结果和附件属性不能占用搜索分页。"""
    from yuxi.modules.channels.models import ChannelDelivery

    factory, identity = memory_database
    async with factory() as db:
        session, run = await _bind_assistant(db, identity)
        independent = await _session(db, thread_id="independent-assistant", uid=identity["uid"])
        independent.agent_id = session.agent_id
        db.add_all(
            [
                Message(session_record_id=independent.id, role="user", content="独立项目原始问题", message_type="text"),
                Message(session_record_id=independent.id, role="assistant", content="INTERNAL_ONLY 独立项目轨迹", message_type="text"),
            ]
        )
        visible = _delivery(
            run, "visible", {"content": "VISIBLE_ANSWER needle", "parts": [{"type": "text", "text": "VISIBLE_ANSWER needle"}]}, tool="send"
        )
        broken = _delivery(run, "broken", {"parts": [{"type": "text", "text": "BROKEN needle"}, {"type": "file", "name": "needle-file"}]})
        rows = [
            Message(session_record_id=session.id, role="user", content="原始问题", message_type="text"),
            Message(session_record_id=session.id, role="assistant", content="INTERNAL_ONLY needle", message_type="text"),
            visible,
            _delivery(run, "failed", {"content": "FAILED_ONLY needle"}, status="failed"),
            _delivery(run, "other", {"content": "OTHER_TOOL needle"}, tool="web_fetch"),
            broken,
            _delivery(run, "failed-body", {"status": "failed", "content": "业务失败 needle"}),
            _delivery(run, "bad-json", "bad-json"),
            _delivery(run, "overflow", '{"parts":[{"type":"text","text":"BROKEN needle"},{"type":"file","size":' + "9" * 5000 + "}]}"),
            _delivery(run, "bad-text", {"content": {"invalid": "needle"}}),
            _delivery(run, "plain", {"content": "历史纯文字"}),
            _delivery(run, "parts", {"parts": [{"type": "text", "text": "第一段"}, {"type": "text", "text": "第二段"}]}),
            _delivery(run, "wrong-call", {"content": "不可见 needle"}, published_call="other-call"),
            _delivery(run, "unpublished", {"content": "未发布 needle"}, published_status="failed"),
        ]
        started = utc_now()
        for index, row in enumerate(rows):
            row.created_at = started + timedelta(seconds=index)
        db.add_all(rows)
        await db.flush()
        db.add(ChannelDelivery(message_id=visible.id, source="web", target="web", status="sent"))
        await db.commit()
    async with factory() as db:
        history = ThreadHistoryService(db)
        search = await history.search_messages(uid=identity["uid"], query="needle", limit=1)
        assert [row["message_id"] for row in search["items"]] == [visible.id]
        assert search["items"][0]["role"] == "assistant"
        assert "VISIBLE_ANSWER" in search["items"][0]["content"]
        assert (await history.search_messages(uid=identity["uid"], query="BROKEN"))["items"] == []
        with pytest.raises(ValueError, match="历史消息不存在"):
            await history.read_messages(uid=identity["uid"], thread_id=identity["thread_id"], message_id=broken.id)
        dialogue = await history.load_assistant_recent_dialogue(
            uid=identity["uid"], thread_id=identity["thread_id"], exclude_turn_id="next"
        )
        assert [m.content for m in dialogue if m.type == "ai"] == ["VISIBLE_ANSWER needle", "历史纯文字", "第一段\n\n第二段"]
        assert (await history.search_messages(uid=identity["uid"], query="第二段"))["items"][0]["content"] == "第一段 第二段"

        independent_read = await history.read_messages(uid=identity["uid"], thread_id=independent.thread_id)
        assert [row["content"] for row in independent_read["messages"]] == ["独立项目原始问题"]
        assert (await history.search_messages(uid=identity["uid"], query="INTERNAL_ONLY"))["items"] == []
        assert (await history.search_messages(uid=identity["uid"], query="FAILED_ONLY"))["items"] == []
        read = await history.read_messages(uid=identity["uid"], thread_id=identity["thread_id"], message_id=visible.id)
        texts = [row["content"] for row in read["messages"]]
        assert texts.count("VISIBLE_ANSWER needle") == 1
        assert "INTERNAL_ONLY needle" not in texts and "FAILED_ONLY needle" not in texts and "OTHER_TOOL needle" not in texts
        assert read["tool_calls"] == []
        with pytest.raises(ValueError, match="不可见"):
            await history.read_messages(uid="other-user", thread_id=identity["thread_id"])


async def _bind_assistant(db, identity):
    """把现有 Memory 测试会话登记为本人的助理主会话。"""
    from yuxi.modules.agents.models.definitions import Agent
    from yuxi.modules.assistant.models.binding import Assistant

    run = await db.get(AgentRun, identity["run_id"])
    session = await db.get(Session, run.session_record_id)
    agent = Agent(slug="memory-assistant", backend_id="Assistant", name="助理", share_config={}, created_by=run.uid)
    db.add(agent)
    await db.flush()
    session.agent_id = agent.slug
    db.add(Assistant(uid=run.uid, agent_id=agent.id, project_id=session.project_id, main_thread_id=session.thread_id))
    return session, run


def _delivery(run, call_id, body, *, status="completed", tool="send_to_user", published_call=None, published_status="completed"):
    """写入模型工具审计使用的公开交付快照，允许构造失败或身份不匹配的记录。"""
    output = {
        "type": "function_call_output",
        "call_id": published_call or call_id,
        "output": body if isinstance(body, str) else json.dumps(body, ensure_ascii=False),
        "status": published_status,
    }
    return Message(
        session_record_id=run.session_record_id,
        run_id=run.id,
        turn_id=run.turn_id,
        role="tool",
        content="",
        operation_id=call_id,
        message_type="tool_audit",
        execution_status=status,
        extra_metadata={"tool_name": tool, "public_items": {"output": output}},
    )


async def _session(db, *, thread_id: str, uid: str = "user-1", metadata: dict | None = None):
    """为历史查询用例创建拥有真实用户与项目外键的会话。"""
    if await db.scalar(select(User.id).where(User.uid == uid)) is None:
        db.add(User(username=uid, uid=uid, password_hash="test", role="user"))
        await db.flush()
    project_id = f"project-{thread_id}"
    db.add(Project(id=project_id, uid=uid, selection_status="implicit", workdir_path=f"projects/{project_id}", directory_mode="managed"))
    await db.flush()
    agent_session = Session(thread_id=thread_id, project_id=project_id, uid=uid, agent_id="main", status="active", extra_metadata=metadata)
    db.add(agent_session)
    await db.flush()
    return agent_session


async def test_thread_history_uses_running_identity_independently_of_memory(memory_database):
    """历史读取独立于长期记忆，按当前运行身份隔离外用户。"""
    factory, identity = memory_database
    uid, thread_id = identity["uid"], identity["thread_id"]
    async with factory() as db:
        current, run = await _bind_assistant(db, identity)
        turn = await db.get(AgentTurn, run.turn_id)
        turn.current_run_id = run.id
        other = await _session(db, thread_id="same-user-other-thread", uid=uid)
        foreign = await _session(db, thread_id="foreign-user-thread", uid="foreign-history-user")
        delivered = _delivery(run, "self-history-send", {"content": "needle 已发送正文"})
        own_other = Message(
            session_record_id=other.id, role="user", content="needle OWN_OTHER_SECRET", created_at=utc_now() + timedelta(seconds=1)
        )
        foreign_message = Message(session_record_id=foreign.id, role="user", content="needle FOREIGN_SECRET")
        db.add_all(
            [
                Message(session_record_id=current.id, role="user", content="自读问题"),
                Message(session_record_id=current.id, role="assistant", content="needle INTERNAL_ONLY"),
                delivered,
                own_other,
                foreign_message,
            ]
        )
        await db.execute(update(UserConfig).where(UserConfig.uid == uid).values(enable_memory=False))
        await db.commit()

    context = SimpleNamespace(**identity)
    assert await create_memory_middleware(context, read_only=True) is None
    tools = {tool.name: tool for tool in (search_thread_messages, read_thread_messages)}
    runtime = ToolRuntime(state={}, context=context, config={}, stream_writer=lambda _: None, tool_call_id=None, store=None)
    forged_scope = {"current_thread_id": other.thread_id, "source_ref": foreign_message.id, "around_message_id": own_other.id}
    search = await tools["search_thread_messages"].ainvoke({"query": "needle", "runtime": runtime, **forged_scope})
    read = await tools["read_thread_messages"].coroutine(thread_id=thread_id, message_id=delivered.id, limit=3, runtime=runtime)

    assert {(item["message_id"], item["role"], item["content"]) for item in search["items"]} == {
        (delivered.id, "assistant", "needle 已发送正文"),
        (own_other.id, "user", "needle OWN_OTHER_SECRET"),
    }
    assert [item["content"] for item in read["messages"]] == ["自读问题", "needle 已发送正文"]
    assert read["tool_calls"] == []
    other_read = await tools["read_thread_messages"].ainvoke({"thread_id": other.thread_id, "runtime": runtime, **forged_scope})
    assert [item["content"] for item in other_read["messages"]] == ["needle OWN_OTHER_SECRET"]
    for anchor in (own_other.id, foreign_message.id):
        rejected = await tools["read_thread_messages"].coroutine(thread_id=thread_id, message_id=anchor, runtime=runtime)
        assert rejected == {"status": "error", "error": "历史消息不存在或不属于该线程"}

    rejected = await read_thread_messages.coroutine(thread_id=foreign.thread_id, runtime=runtime)
    assert rejected == {"status": "error", "error": "历史线程不存在或不可见"}


async def test_assistant_recent_dialogue_uses_only_prior_human_and_delivered_text(memory_database):
    """近期上下文排除整个当前 Turn、内部事件、轨迹和媒体，只按本人线程投影真实文字。"""
    factory, identity = memory_database
    uid, thread_id = identity["uid"], identity["thread_id"]
    async with factory() as db:
        current, prior = await _bind_assistant(db, identity)
        other = await _session(db, thread_id="recent-other-thread", uid=uid)
        foreign = await _session(db, thread_id="recent-foreign-thread", uid="recent-foreign-user")
        prior.status = "completed"
        (await db.get(AgentTurn, prior.turn_id)).status = "completed"
        await db.flush()
        current_turn = AgentTurn(id="current-turn", uid=uid, thread_id=thread_id, status="running")
        db.add(current_turn)
        await db.flush()
        current_runs = []
        for number in (1, 2):
            run = AgentRun(
                id=f"current-{number}",
                uid=uid,
                thread_id=thread_id,
                runtime_scope_id=thread_id,
                session_record_id=current.id,
                agent_slug=current.agent_id,
                turn_id=current_turn.id,
                status="completed",
                input_payload={},
                run_type="chat",
            )
            db.add(run)
            current_runs.append(run)
        await db.flush()

        rows = [
            Message(session_record_id=current.id, role="user", content="旧版无 Turn 的真实用户文字"),
            Message(session_record_id=current.id, role="user", content="旧版公开入口文字", extra_metadata={"input_source": "public_api"}),
            Message(session_record_id=current.id, role="user", content="旧版内部唤醒", extra_metadata={"input_source": "assistant_wakeup"}),
            Message(
                session_record_id=current.id,
                role="user",
                content="网页用户文字",
                image_content="私有图片",
                extra_metadata={"input_source": {"source": "chat"}, "raw_message": {"attachments": "私有附件"}},
            ),
            Message(
                session_record_id=current.id,
                role="user",
                content="公开入口用户文字",
                extra_metadata={"input_source": {"source": "public_api"}},
            ),
            Message(session_record_id=current.id, role="assistant", content="内部模型轨迹"),
            Message(session_record_id=current.id, role="system", content="内部指令"),
            Message(session_record_id=current.id, role="user", content="", image_content="纯图片"),
            Message(session_record_id=other.id, role="user", content="本人其他会话"),
            Message(session_record_id=foreign.id, role="user", content="其他用户会话"),
            _delivery(
                prior,
                "with-image",
                {
                    "parts": [
                        {"type": "text", "text": "已送达正文与文字 part"},
                        {"type": "image", "name": "图", "url": "https://media.example.org/image.png"},
                    ]
                },
            ),
            _delivery(prior, "only-image", {"parts": [{"type": "image", "name": "图", "url": "https://media.example.org/image.png"}]}),
            _delivery(current_runs[-1], "current-send", {"content": "本轮刚送达的正文"}),
        ]
        for run in current_runs:
            rows.append(Message(session_record_id=current.id, run_id=run.id, turn_id=current_turn.id, role="user", content="本轮消息"))
        for source in ("assistant_inbox", "assistant_wakeup", "cooperation", "scheduler"):
            rows.append(
                Message(session_record_id=current.id, role="user", content=source, extra_metadata={"input_source": {"source": source}})
            )
        started = utc_now() - timedelta(minutes=1)
        for index, row in enumerate(rows):
            row.created_at = started + timedelta(seconds=index)
        db.add_all(list(reversed(rows)))
        await db.execute(update(UserConfig).where(UserConfig.uid == uid).values(enable_memory=False))
        await db.commit()

    async with factory() as db:
        history = await ThreadHistoryService(db).load_assistant_recent_dialogue(
            uid=uid, thread_id=thread_id, exclude_turn_id=current_turn.id
        )
        assert [(message.type, message.content) for message in history] == [
            ("human", "旧版无 Turn 的真实用户文字"),
            ("human", "旧版公开入口文字"),
            ("human", "网页用户文字"),
            ("human", "公开入口用户文字"),
            ("ai", "已送达正文与文字 part"),
        ]
        assert all(not message.additional_kwargs for message in history)
        assert (
            await ThreadHistoryService(db).load_assistant_recent_dialogue(
                uid="recent-foreign-user", thread_id=thread_id, exclude_turn_id=current_turn.id
            )
            == []
        )


async def test_assistant_recent_dialogue_does_not_backfill_past_candidate_window(memory_database):
    """损坏的交付仍占近期候选名额，不用窗口外的旧对话补齐。"""
    factory, identity = memory_database
    async with factory() as db:
        run = await db.get(AgentRun, identity["run_id"])
        started = utc_now() - timedelta(minutes=5)
        db.add(Message(session_record_id=run.session_record_id, role="user", content="窗口外旧消息", created_at=started))
        # SQL 可以投影第一段文字，但缺少路径的附件使整条交付无效。
        broken = json.dumps({"parts": [{"type": "text", "text": "损坏交付中的文字"}, {"type": "file"}]})
        for index in range(101):
            call_id = f"broken-send-{index}"
            row = _delivery(run, call_id, broken)
            row.created_at = started + timedelta(seconds=index + 1)
            db.add(row)
        db.add(Message(session_record_id=run.session_record_id, role="user", content="窗口内新消息", created_at=utc_now()))
        await db.commit()

    async with factory() as db:
        history = await ThreadHistoryService(db).load_assistant_recent_dialogue(
            uid=identity["uid"], thread_id=identity["thread_id"], exclude_turn_id="next-turn"
        )
        assert [message.content for message in history] == ["窗口内新消息"]


async def test_assistant_recent_dialogue_uses_token_window_without_twenty_message_limit(memory_database):
    """短文字不限旧检索的二十条窗口，超预算时保留最新文字尾部。"""
    from langchain_core.messages.utils import count_tokens_approximately

    factory, identity = memory_database
    async with factory() as db:
        current = await db.scalar(select(Session).where(Session.thread_id == identity["thread_id"]))
        run = await db.get(AgentRun, identity["run_id"])
        started = utc_now() - timedelta(minutes=5)
        for index in range(45):
            db.add(
                Message(
                    session_record_id=current.id,
                    role="user",
                    content=f"RECENT_SHORT_{index:02d}",
                    created_at=started + timedelta(seconds=index),
                )
            )
        await db.commit()
    async with factory() as db:
        history = await ThreadHistoryService(db).load_assistant_recent_dialogue(
            uid=identity["uid"], thread_id=identity["thread_id"], exclude_turn_id=run.turn_id
        )
        assert [message.content for message in history] == [f"RECENT_SHORT_{index:02d}" for index in range(45)]
        oldest, newest = "最旧的中文开头", "最新的中文结尾"
        large = oldest + "近期中文对话文字" * 2000 + newest
        db.add(Message(session_record_id=current.id, role="user", content=large, created_at=utc_now()))
        await db.commit()
    async with factory() as db:
        history = await ThreadHistoryService(db).load_assistant_recent_dialogue(
            uid=identity["uid"], thread_id=identity["thread_id"], exclude_turn_id=run.turn_id
        )
        assert 0 < count_tokens_approximately(history) <= 3000
        content = "\n".join(message.content for message in history)
        assert content.endswith(newest)
        assert oldest not in content and "RECENT_SHORT_00" not in content


async def test_assistant_recent_context_survives_postgres_checkpoint_steer_empty_and_human_resume(memory_database, monkeypatch):
    """真实 PostgreSQL checkpoint 保留本批与近期文字，同 Turn 各续跑路径不能重查历史。"""
    import os
    from contextlib import aclosing

    from langchain.agents import create_agent
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.tools import tool
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.types import Command, interrupt
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool
    from pydantic import Field

    from yuxi.modules.agents.runtime.base import GraphExecutionResult
    from yuxi.modules.agents.runtime.middlewares.skills import SkillsMiddleware
    from yuxi.modules.agents.runtime.middlewares.summary import YuxiSummarizationMiddleware
    from yuxi.modules.agents.runtime.state import BaseState
    from yuxi.modules.assistant.runtime.graph import Assistant, AssistantContext
    from yuxi.modules.assistant.runtime.middleware import AssistantMiddleware

    class RecordingModel(BaseChatModel):
        """只替换外部模型，在实际送模边界记录独立断言所需消息。"""

        requests: list[list] = Field(default_factory=list)

        @property
        def _llm_type(self):
            """返回测试模型类型。"""
            return "postgres-recent-context"

        def bind_tools(self, tools, **kwargs):
            """保留真实工具节点。"""
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            """按实际工具结果完成一次人工中断。"""
            self.requests.append(list(messages))
            users = [message.content for message in messages if isinstance(message, HumanMessage)]
            answered = any(isinstance(message, ToolMessage) and message.tool_call_id == "recent-question" for message in messages)
            if users[-1] == "WAIT_FOR_ANSWER" and not answered:
                response = AIMessage(content="", tool_calls=[{"name": "recent_question", "id": "recent-question", "args": {}}])
            else:
                response = AIMessage(content="CHECKPOINT_CURRENT_RESULT")
            return ChatResult(generations=[ChatGeneration(message=response)])

    @tool
    def recent_question() -> str:
        """使用真实 LangGraph 人工等待与 Command 恢复。"""
        return str(interrupt("选择一种格式"))

    factory, identity = memory_database
    async with factory() as db:
        schema = await db.scalar(text("SELECT current_schema()"))
        session_id = await db.scalar(select(Session.id).where(Session.thread_id == identity["thread_id"]))
        turn_id = (await db.get(AgentRun, identity["run_id"])).turn_id
        db.add(Message(session_record_id=session_id, role="user", message_type=null(), content="HISTORY_BEFORE_TURN"))
        await db.commit()
    context = AssistantContext(**{name: identity[name] for name in ("uid", "thread_id", "run_id")})
    dsn = os.environ["POSTGRES_URL"].replace("+asyncpg", "")
    async with AsyncConnectionPool(
        dsn, min_size=1, max_size=3, open=False, kwargs={"autocommit": True, "row_factory": dict_row, "options": f"-c search_path={schema}"}
    ) as pool:
        saver = AsyncPostgresSaver(pool)
        await saver.setup()
        model = RecordingModel()
        graph = create_agent(
            model=model,
            tools=[recent_question],
            middleware=[
                SkillsMiddleware(),
                AssistantMiddleware(context),
                YuxiSummarizationMiddleware(model=model, backend=None, trigger=("tokens", 1000000)),
            ],
            state_schema=BaseState,
            context_schema=AssistantContext,
            checkpointer=saver,
        )
        agent = Assistant()

        async def graph_for_context(**kwargs):
            """保留真实 Assistant 输入适配，仅替换外部模型的构图。"""
            return graph

        monkeypatch.setattr(agent, "get_graph", graph_for_context)

        async def run(messages):
            """消费真实输入入口，并独立从 PostgreSQL 回读 checkpoint。"""
            context.run_id = "context-run-" + uuid.uuid4().hex
            stream = agent.stream_messages_with_state(messages, context=context, metadata={"turn_id": turn_id, "run_id": context.run_id})
            async with aclosing(stream):
                async for _ in stream:
                    pass
            saved = await AsyncPostgresSaver(pool).aget_tuple({"configurable": {"thread_id": context.thread_id}})
            assert saved is not None
            return saved.checkpoint["channel_values"]

        # 旧 checkpoint 可能已有历史，但没有助理 Turn 标记。
        await graph.aupdate_state(
            {"configurable": {"thread_id": context.thread_id}}, {"messages": [HumanMessage("LEGACY_CHECKPOINT_HISTORY")]}, as_node="model"
        )
        full_batch = [HumanMessage("BATCH_FIRST"), HumanMessage("BATCH_SECOND_" + "完整本批" * 4000)]
        values = await run(full_batch)
        assert [message.content for message in model.requests[-1] if isinstance(message, HumanMessage)] == [
            "HISTORY_BEFORE_TURN",
            *[message.content for message in full_batch],
        ], "近期历史和完整本批的内容或顺序不符"
        assert values["assistant_active_turn_id"] == turn_id

        async with factory() as db:
            db.add(Message(session_record_id=session_id, role="user", content="HISTORY_INSERTED_DURING_TURN"))
            # 恢复协议记录与真实旧版发言都没有 input_source，下一轮只能加载发言。
            for response in (
                {"type": "approval", "decisions": [{"call_id": "previous-call", "decision": "approve"}]},
                {"type": "answer", "answers": [{"question_id": "previous-question", "answer": "第二项"}]},
            ):
                db.add(
                    Message(
                        session_record_id=session_id,
                        turn_id=turn_id,
                        run_id=identity["run_id"],
                        role="user",
                        message_type="resume",
                        content=json.dumps(response, ensure_ascii=False),
                    )
                )
            await db.commit()
        original_loader = ThreadHistoryService.load_assistant_recent_dialogue

        async def forbidden_reload(self, **kwargs):
            """把同 Turn 的历史重查恢复为可观察失败。"""
            raise AssertionError("同 Turn 不得重查近期历史")

        monkeypatch.setattr(ThreadHistoryService, "load_assistant_recent_dialogue", forbidden_reload)
        await run([HumanMessage("STEER_SAME_TURN")])
        await run([])
        waiting = await run([HumanMessage("WAIT_FOR_ANSWER")])
        assert waiting["assistant_active_turn_id"] == turn_id
        stream = agent.stream_resume_with_state(
            Command(resume="第二项"), context=context, metadata={"turn_id": turn_id, "run_id": "human-resume-run"}
        )
        resumed = None
        async with aclosing(stream):
            async for event in stream:
                if isinstance(event, GraphExecutionResult):
                    resumed = event.checkpoint
        assert resumed is not None and not resumed.interrupts and not resumed.next
        assert [message.content for message in model.requests[-1] if isinstance(message, HumanMessage)] == [
            "HISTORY_BEFORE_TURN",
            *[message.content for message in full_batch],
            "STEER_SAME_TURN",
            "WAIT_FOR_ANSWER",
        ]
        assert any(isinstance(message, ToolMessage) and message.content == "第二项" for message in model.requests[-1])
        monkeypatch.setattr(ThreadHistoryService, "load_assistant_recent_dialogue", original_loader)
        turn_id = "next-context-turn"
        values = await run([HumanMessage("NEXT_TURN_INPUT")])
        assert [message.content for message in model.requests[-1] if isinstance(message, HumanMessage)] == [
            "HISTORY_BEFORE_TURN",
            "HISTORY_INSERTED_DURING_TURN",
            "NEXT_TURN_INPUT",
        ]
        assert values["assistant_active_turn_id"] == turn_id
        async with pool.connection() as connection:
            row = await (await connection.execute("SELECT count(*) AS total FROM checkpoints")).fetchone()
            assert row["total"] > 0


async def test_memory_read_enforces_utf8_and_final_response_budget(memory_database):
    """大段中文历史同时遵守单条、总正文与最终响应字节预算。"""
    session_factory, _identity = memory_database
    async with session_factory() as session:
        agent_session = await _session(session, thread_id="large")
        session.add_all(
            [
                Message(
                    session_record_id=agent_session.id,
                    role="user" if index % 2 == 0 else "assistant",
                    content="记" * 20_000,
                    message_type="text",
                )
                for index in range(20)
            ]
        )
        await session.commit()

        result = await ThreadHistoryService(session).read_messages(uid="user-1", thread_id="large", limit=20)
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

        assert len(encoded) <= HISTORY_READ_RESPONSE_MAX_BYTES
        assert result["truncated"] is True
        assert all(len(item["content"].encode("utf-8")) <= 8 * 1024 for item in result["messages"])
        assert len(b"".join(item["content"].encode("utf-8") for item in result["messages"])) <= 32 * 1024


async def test_memory_tools_exclude_unproven_or_active_model_audits(memory_database):
    """历史与 Memory 两种读取入口都只公开终态 State 已证明的 Model 工具调用。"""
    session_factory, _identity = memory_database
    async with session_factory() as session:
        agent_session = await _session(session, thread_id="audits")
        session.add_all(
            [
                AgentTurn(id="turn-active", thread_id="audits", uid="user-1", status="running"),
                AgentTurn(id="turn-unproven", thread_id="audits", uid="user-1", status="completed"),
                AgentTurn(id="turn-proven", thread_id="audits", uid="user-1", status="cancelled"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                AgentRun(
                    id="run-active",
                    thread_id="audits",
                    runtime_scope_id="audits",
                    agent_slug="main",
                    uid="user-1",
                    status="running",
                    turn_id="turn-active",
                    session_record_id=agent_session.id,
                    input_payload={},
                ),
                AgentRun(
                    id="run-unproven",
                    thread_id="audits",
                    runtime_scope_id="audits",
                    agent_slug="main",
                    uid="user-1",
                    status="completed",
                    turn_id="turn-unproven",
                    session_record_id=agent_session.id,
                    input_payload={},
                ),
                AgentRun(
                    id="run-proven",
                    thread_id="audits",
                    runtime_scope_id="audits",
                    agent_slug="main",
                    uid="user-1",
                    status="interrupted",
                    turn_id="turn-proven",
                    session_record_id=agent_session.id,
                    input_payload={},
                ),
            ]
        )
        await session.flush()
        messages = [
            Message(
                session_record_id=agent_session.id,
                role="assistant",
                content=label,
                message_type="model_audit",
                extra_metadata={"state_reconciled": proven, "tool_calls": [{"id": f"call-{label}", "name": "search", "args": {}}]},
                run_id=run_id,
                turn_id=turn_id,
                operation_id=f"model-{label}",
                execution_status="completed",
            )
            for label, run_id, turn_id, proven in [
                ("active", "run-active", "turn-active", True),
                ("unproven", "run-unproven", "turn-unproven", False),
                ("proven", "run-proven", "turn-proven", True),
            ]
        ]
        session.add_all(messages)
        await session.flush()
        session.add_all(
            [
                Message(
                    session_record_id=message.session_record_id,
                    turn_id=message.turn_id,
                    run_id=message.run_id,
                    role="tool",
                    message_type="tool_audit",
                    operation_id=f"call-{message.content}",
                    content="",
                    execution_status="completed",
                    started_at=message.created_at,
                    extra_metadata={
                        "output": f"output-{message.content}",
                        "source_model_message_id": message.id,
                        "tool_name": "search",
                        "input": {},
                    },
                )
                for message in messages
            ]
        )
        await session.commit()

        history = await MessageRepository(session).get_messages(agent_session.id)

        assert [message.content for message in history] == ["proven"]
        executions = await MessageRepository(session).list_tool_executions([history[0].id])
        assert executions[0].operation_id == "call-proven"

        result = await ThreadHistoryService(session).read_messages(
            uid="user-1",
            thread_id="audits",
            include_tools=True,
        )

        assert [message["content"] for message in result["messages"]] == ["proven"]
        assert [tool_call["tool_call_id"] for tool_call in result["tool_calls"]] == ["call-proven"]
