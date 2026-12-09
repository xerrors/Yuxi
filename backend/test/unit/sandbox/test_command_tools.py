"""模型可见的命令参数和回执。"""

import json
from types import SimpleNamespace

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.graph import MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from yuxi.modules.agents.runtime.middlewares import command as command_middleware
from yuxi.modules.agents.runtime.middlewares.command import CommandMiddleware
from yuxi.modules.agents.runtime.middlewares.filesystem import create_agent_filesystem_middleware
from yuxi.modules.agents.runtime.sandbox.command_result import CommandOutput, CommandReceipt
from yuxi.modules.agents.runtime.workspace_files import create_agent_file_backend
from yuxi.modules.workspace import filesystem as workspace_filesystem


@pytest.mark.unit
def test_command_tools_expose_independent_wait_defaults():
    """执行时限和两种工具的等待窗口分别传给模型。"""
    tools = CommandMiddleware().tools
    functions = [convert_to_openai_tool(tool)["function"] for tool in tools]
    params = {fn["name"]: fn["parameters"]["properties"] for fn in functions}
    execute = next(fn for fn in functions if fn["name"] == "execute")
    assert "deployment default" in execute["description"]
    assert "Hard execution limit" in params["execute"]["timeout"]["description"]
    for name, default, maximum in (("execute", 10, 30), ("wait_command", 30, 600)):
        wait = params[name]["wait_seconds"]
        assert (wait["minimum"], wait["default"], wait["maximum"]) == (2, default, maximum)
    assert "command_id" in params["stop_command"]
    assert all("runtime" not in properties for properties in params.values())


@pytest.mark.unit
@pytest.mark.asyncio
async def test_workspace_middleware_keeps_registered_command_and_offloads_output(tmp_path, monkeypatch):
    """模型保留独立命令工具，结果正常转存并保留回查元数据。"""
    command_id = "a" * 32
    outputs = iter(("first command output " * 60, "second command output " * 60))

    async def execute(_command_id, _command, timeout, _wait_seconds):
        assert timeout == 75
        output = next(outputs)
        return CommandReceipt("running", output, len(output), False, None, False)

    monkeypatch.setenv("SANDBOX_EXEC_TIMEOUT_SECONDS", "75")
    monkeypatch.setattr(
        command_middleware, "RunCommands", lambda context: SimpleNamespace(command_id=lambda *_: command_id, execute=execute)
    )
    command, *_ = CommandMiddleware().tools
    workspace = tmp_path / "workspace"
    workdir = workspace / "projects" / "current"
    workdir.mkdir(parents=True)
    monkeypatch.setattr(workspace_filesystem, "user_workspace_dir", lambda _uid: workspace)
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/current")
    filesystem = create_agent_filesystem_middleware(1, backend=backend)
    assert command.name not in {tool.name for tool in filesystem.tools}
    model = FakeListChatModel(responses=["ok"])

    async def invoke(request):
        assert command in request.tools
        return ModelResponse(result=[AIMessage(content="ok")])

    await filesystem.awrap_model_call(ModelRequest(model=model, messages=[], tools=[command]), invoke)
    tools = ToolNode([command], awrap_tool_call=filesystem.awrap_tool_call, handle_tool_errors=False)
    graph = StateGraph(MessagesState).add_node("tools", tools).set_entry_point("tools").compile()
    receipts = []
    for message_id in ("first-turn", "second-turn"):
        call = {"name": "execute", "args": {"command": "printf example"}, "id": f"shell-{message_id}"}
        result = await graph.ainvoke({"messages": [AIMessage(id=message_id, content="", tool_calls=[call])]})
        receipt = result["messages"][-1]
        assert receipt.tool_call_id == call["id"]
        receipts.append(receipt)

    paths = [receipt.content.splitlines()[0].split("at this path: ", 1)[1] for receipt in receipts]
    assert paths[0] != paths[1]
    for receipt, path, output in zip(receipts, paths, ("first command output " * 60, "second command output " * 60), strict=True):
        assert path.startswith(f"{backend.artifacts_root}/large_tool_results/")
        assert json.loads((workdir / "outputs" / path.removeprefix(f"{backend.artifacts_root}/")).read_text())["output"] == output
        assert receipt.artifact["command_id"] == command_id
        assert receipt.artifact["next_cursor"] == len(output)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wait_cursor_continues_from_checkpoint_and_replay_reuses_input_position(monkeypatch):
    """续读跳过同批回执，重放和显式重读各自保留起点。"""
    command_id = "a" * 32

    async def wait(_command_id, _wait_seconds, cursor):
        """让输出携带读取起点便于核对调用方交付。"""
        return CommandReceipt("running", "ABCDE"[cursor:], 5, False, None, False)

    monkeypatch.setattr(command_middleware, "RunCommands", lambda context: SimpleNamespace(wait=wait))
    _, tool, _ = CommandMiddleware().tools
    runtime = SimpleNamespace(
        context=None,
        tool_call_id="read",
        state={
            "messages": [
                ToolMessage(
                    name="execute",
                    tool_call_id="start",
                    content="AB",
                    artifact={"command_id": command_id, "next_cursor": 2},
                ),
                AIMessage(
                    id="model",
                    content="",
                    tool_calls=[
                        {"name": "wait_command", "args": {"command_id": command_id}, "id": "read"},
                        {"name": "wait_command", "args": {"command_id": command_id}, "id": "sibling"},
                    ],
                ),
                ToolMessage(
                    name="wait_command",
                    tool_call_id="sibling",
                    content="ABCDE",
                    artifact={"command_id": command_id, "next_cursor": 5, "request_cursor": 0},
                ),
            ],
        },
    )
    first = await tool.coroutine(runtime, command_id)
    assert json.loads(first.content)["output"] == "CDE"
    # 旧回执可能已归档，重放应使用本次回执保存的起点。
    del runtime.state["messages"][0]
    runtime.state["messages"].append(first)
    replay = await tool.coroutine(runtime, command_id)
    assert json.loads(replay.content) == json.loads(first.content)
    reread = await tool.coroutine(runtime, command_id, cursor=0)
    assert json.loads(reread.content)["output"] == "ABCDE"


@pytest.mark.unit
def test_command_output_retains_whole_unicode_and_keeps_independent_cursors():
    """分块解码和字节截断都不切坏字符，游标不会被读取改变。"""
    stream = CommandOutput(8)
    chunk = "A甲乙🙂B".encode()
    stream.append(chunk[:3])
    stream.append(chunk[3:], final=True)
    row = SimpleNamespace(
        status="exited",
        output=stream.snapshot.tail,
        output_position=stream.snapshot.position,
        truncated=stream.snapshot.truncated,
        output_incomplete=False,
        exit_code=0,
        cancel_requested_at=None,
    )
    old = CommandReceipt.read(row, 0)
    assert (old.output, old.next_cursor, old.truncated) == ("乙🙂B", 5, True)
    assert CommandReceipt.read(row, 0) == old
    assert (CommandReceipt.read(row, 2).output, CommandReceipt.read(row, 2).truncated) == ("乙🙂B", False)
    with pytest.raises(ValueError, match="latest output position"):
        CommandReceipt.read(row, 6)
