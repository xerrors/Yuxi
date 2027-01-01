"""模型结束事件与文件工具启动之间，原执行者可能已经失去写入权。"""

import asyncio
import json
import os
import threading
from datetime import timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessageChunk, ToolMessage
from langchain_core.outputs import ChatGenerationChunk
from psycopg_pool import AsyncConnectionPool
from sqlalchemy import select, text

from test.integration.services.agent_input_fixtures import SCOPE, start_input_run
from test.integration.services.test_arq_worker_dispatch import isolated_queue as isolated_queue
from yuxi.infrastructure.postgres.checkpointer import setup_langgraph_checkpointer
from yuxi.infrastructure.postgres.connection import postgres_conninfo
from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.modules.agents.models.cooperation import CooperationRuntime
from yuxi.modules.agents.models.definitions import Agent
from yuxi.modules.agents.models.runs import AgentRun
from yuxi.modules.agents.models.sessions import Session
from yuxi.modules.agents.models.turns import AgentTurn
from yuxi.modules.agents.runtime.agent_backends.chatbot import graph as chatbot_graph
from yuxi.modules.agents.runtime.middlewares import summary
from yuxi.modules.agents.runtime.middlewares.tool_media import ToolMediaPersistMiddleware
from yuxi.modules.agents.runtime.workspace_files import create_agent_file_backend
from yuxi.modules.agents.services import runner, transport, turns
from yuxi.modules.agents.services.message_recorder import RunMessageRecorder
from yuxi.modules.identity.models import User
from yuxi.modules.models.stream_metrics import ObserveModelStream
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.shared.datetime import utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.self_managed_resources, pytest.mark.timeout(40)]
pytest_plugins = ["test.integration.services.agent_input_fixtures"]


class FileModel(ObserveModelStream, BaseChatModel):
    """首轮只发出一个当前项目内的写文件请求，收到工具结果后结束。"""

    @property
    def _llm_type(self):
        return "fixture"

    def _generate(self, *args, **kwargs):
        raise AssertionError("必须使用异步模型流")

    def bind_tools(self, tools, **kwargs):
        return self

    async def _astream(self, messages, **kwargs):
        if any(isinstance(message, ToolMessage) for message in messages):
            yield ChatGenerationChunk(message=AIMessageChunk(content="done"))
            return
        arguments = {"file_path": "/home/user/workspace/projects/input-project/target.txt", "content": "new"}
        call = {"name": "write_file", "args": json.dumps(arguments), "id": "write-once", "index": 0}
        yield ChatGenerationChunk(message=AIMessageChunk(content="", tool_call_chunks=[call]))


@pytest.mark.parametrize("timing", ["control", "before", "after", "expired", "overwrite", "new_owner", "tree"])
async def test_file_write_requires_owner_after_model_finish(sessions, isolated_queue, monkeypatch, timing):
    """在真实图的事件消费位置提交变更，核对进程返回后的磁盘和 Run，不替换文件工具。"""
    run = await start_input_run(sessions, running=False)
    target = user_workspace_dir(SCOPE.uid) / "projects/input-project/target.txt"
    if timing == "overwrite":
        target.write_text("old")
    initial = target.read_text() if target.exists() else None

    async with sessions() as db:
        schema = await db.scalar(text("SELECT current_schema()"))
        current = await db.get(AgentRun, run.id)
        snapshot = {**current.input_payload["context_snapshot"], "tools": [], "mcps": []}
        current.input_payload = {**current.input_payload, "context_snapshot": snapshot}
        await db.commit()

    redis, namespace, _, _ = isolated_queue
    monkeypatch.setattr(transport, "get_redis_client", AsyncMock(return_value=redis))
    monkeypatch.setattr(transport, "_cancel_key", lambda key: f"{namespace}:cancel:{key}")
    monkeypatch.setattr(transport, "_event_stream_key", lambda key: f"{namespace}:events:{key}")
    monkeypatch.setattr(turns, "publish_cancel_signals", transport.publish_cancel_signals)
    client = FileModel(metadata={"yuxi_session_model": True, "yuxi_provider_id": "test", "yuxi_model_spec": "test:chat"})
    monkeypatch.setattr(chatbot_graph, "load_chat_model", lambda **kwargs: client)
    monkeypatch.setattr(summary, "load_chat_model", lambda **kwargs: client)
    monkeypatch.setattr(runner, "start_session_title", lambda **kwargs: None)
    original = RunMessageRecorder.consume
    observed = []

    async def consume(recorder, event):
        """在第一条模型结束事件前或后提交控制操作，接着才允许消费后续事件。"""
        message = event["params"]["data"][0] if event["method"] == "messages" else None
        if observed or not isinstance(message, dict) or message.get("event") != "message-finish":
            return await original(recorder, event)
        if timing != "before":
            result = await original(recorder, event)
        async with sessions() as db:
            active = await db.get(AgentRun, run.id)
            if timing in {"before", "after", "overwrite"}:
                await turns.cancel_turn(db=db, scope=SCOPE, thread_id=run.thread_id, turn_id=run.turn_id, idempotency_key="cancel-once")
            elif timing == "expired":
                active.lease_expires_at = utc_now() - timedelta(seconds=1)
            elif timing == "new_owner":
                active.worker_id = "replacement"
            elif timing == "tree":
                # 停止标记已提交，但还没有逐个取消执行树中的会话。
                await db.merge(CooperationRuntime(tree_root_thread_id=run.thread_id, stopped=True))
            await db.commit()
        observed.append(target.read_text() if target.exists() else None)
        return await original(recorder, event) if timing == "before" else result

    monkeypatch.setattr(RunMessageRecorder, "consume", consume)
    async with AsyncConnectionPool(
        postgres_conninfo(os.environ["POSTGRES_URL"]), kwargs={"autocommit": True, "options": f"-c search_path={schema}"}, open=False
    ) as pool:
        monkeypatch.setattr(pg_manager, "_initialized", True)
        monkeypatch.setattr(pg_manager, "AsyncSession", sessions)
        monkeypatch.setattr(pg_manager, "async_engine", sessions.kw["bind"])
        monkeypatch.setattr(pg_manager, "langgraph_pool", pool)
        monkeypatch.setattr(pg_manager, "langgraph_checkpointer", None)
        monkeypatch.setattr(pg_manager, "langgraph_checkpointer_setup", False)
        await setup_langgraph_checkpointer(pg_manager)
        await runner.process_agent_run({"job_try": 1}, run.id)

    assert observed == [initial]
    assert (target.read_text() if target.exists() else None) == ("new" if timing == "control" else initial)
    async with sessions() as db:
        persisted = await db.get(AgentRun, run.id)
        if timing == "control":
            assert persisted.status == "completed"
        elif timing in {"expired", "new_owner"}:
            assert persisted.status == "running"
            if timing == "expired":
                assert persisted.lease_expires_at < utc_now()
            else:
                assert persisted.worker_id == "replacement"
        else:
            assert persisted.status == "cancelled"


@pytest.mark.parametrize("condition", ["active", "deleted", "revoked", "end_user", "owner_deleted"])
async def test_tool_image_rechecks_actor_when_remote_call_returns(sessions, condition):
    """远端工具返回前可能撤销账号或 Agent 使用权，终端用户还须核对 Key 所有者。"""
    run = await start_input_run(sessions)
    async with sessions() as db:
        agent = await db.scalar(select(Agent).where(Agent.slug == run.agent_slug))
        agent.visibility = "shared"
        agent.created_by = "author"
        if condition in {"end_user", "owner_deleted"}:
            owner = User(uid="key-owner", username="key-owner", password_hash="hash")
            db.add(owner)
            await db.flush()
            user = await db.scalar(select(User).where(User.uid == run.uid))
            user.user_kind, user.owner_user_id, user.app_id, user.end_user_id = "end_user", owner.id, "app", "person"
            (await db.get(AgentRun, run.id)).app_id = user.app_id
            (await db.get(Session, run.session_record_id)).app_id = user.app_id
            (await db.get(AgentTurn, run.turn_id)).app_id = user.app_id
        await db.commit()

    lease = partial(chatbot_graph._file_write_lease, uid=run.uid, thread_id=run.thread_id, run_id=run.id, worker_id="owner")
    backend = create_agent_file_backend(uid=run.uid, workdir_path="projects/input-project", write_lease=lease)
    media = ToolMediaPersistMiddleware(workdir_path="projects/input-project", backend=backend)

    async def remote_call(request):
        async with sessions() as db:
            if condition in {"deleted", "owner_deleted"}:
                uid = run.uid if condition == "deleted" else "key-owner"
                (await db.scalar(select(User).where(User.uid == uid))).is_deleted = 1
            elif condition == "revoked":
                (await db.scalar(select(Agent).where(Agent.slug == run.agent_slug))).visibility = "private"
            await db.commit()
        image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "YWJj"}}
        return ToolMessage(content=[image], tool_call_id=request.tool_call["id"])

    await media.awrap_tool_call(SimpleNamespace(tool_call={"id": "shot", "name": "capture"}), remote_call)
    images = [f.read_bytes() for f in user_workspace_dir(run.uid).rglob("*.png")]
    assert images == ([b"abc"] if condition in {"active", "end_user"} else [])


@pytest.mark.parametrize("condition", ["ordinary", "deleted", "concurrent", "concurrent_create", "tree"])
async def test_remember_respects_file_change_and_tree_stop(sessions, monkeypatch, condition):
    """记忆工具读完原件后，网页保存的版本或新建的同名文件不能被旧副本覆盖。"""
    from yuxi.modules.agents.services import memory
    from yuxi.modules.identity.models import UserConfig

    run = await start_input_run(sessions)
    async with sessions() as db:
        db.add(UserConfig(uid=run.uid, enable_memory=True))
        if condition == "tree":
            db.add(CooperationRuntime(tree_root_thread_id=run.thread_id, stopped=True))
        await db.commit()
    target = user_workspace_dir(run.uid) / "agents/MEMORY.md"
    target.parent.mkdir(exist_ok=True)
    if condition not in {"deleted", "concurrent_create"}:
        target.write_text("old\n")
    read = memory._read_memory_file

    def read_then_save(uid):
        current = read(uid)
        target.write_text("user edit\n")
        return current

    params = {"uid": run.uid, "thread_id": run.thread_id, "run_id": run.id, "worker_id": "owner", "content": "new"}
    if condition == "tree":
        with pytest.raises(asyncio.CancelledError):
            await memory.remember_memory(**params)
        assert target.read_text() == "old\n"
    elif condition.startswith("concurrent"):
        monkeypatch.setattr(memory, "_read_memory_file", read_then_save)
        with pytest.raises(ValueError, match="memory_conflict"):
            await memory.remember_memory(**params)
        assert target.read_text() == "user edit\n"
    else:
        assert (await memory.remember_memory(**params))["status"] == "updated"
        assert target.read_text() == ("new\n" if condition == "deleted" else "old\n\nnew\n")


async def test_disabling_memory_serializes_with_inflight_publication(sessions, monkeypatch):
    """已获准的记忆写完才能关闭开关，关闭后新写入必须拒绝。"""
    from yuxi.modules.agents.services import memory
    from yuxi.modules.identity.models import UserConfig
    from yuxi.modules.identity.repositories.preferences import upsert_user_config

    run = await start_input_run(sessions)
    (user_workspace_dir(run.uid) / "agents").mkdir(exist_ok=True)
    async with sessions() as db:
        await upsert_user_config(db, uid=run.uid, enable_memory=True)
        await db.commit()
    started, finish = threading.Event(), threading.Event()
    publish = memory._replace_memory_file

    def blocked(*args):
        started.set()
        assert finish.wait(10)
        return publish(*args)

    monkeypatch.setattr(memory, "_replace_memory_file", blocked)
    params = {"uid": run.uid, "thread_id": run.thread_id, "run_id": run.id, "worker_id": "owner", "content": "first"}
    writing = asyncio.create_task(memory.remember_memory(**params))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        async with sessions() as db:
            row = select(UserConfig.uid).where(UserConfig.uid == run.uid)
            assert await db.scalar(row) == run.uid
            assert await db.scalar(row.with_for_update(skip_locked=True)) is None
    finally:
        finish.set()
        await writing
    async with sessions() as db:
        await upsert_user_config(db, uid=run.uid, enable_memory=False)
        await db.commit()
    with pytest.raises(ValueError, match="Memory 已关闭"):
        await memory.remember_memory(**{**params, "content": "second"})
    assert (user_workspace_dir(run.uid) / "agents/MEMORY.md").read_text() == "first\n"
