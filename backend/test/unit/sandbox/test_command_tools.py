"""模型可见的命令参数和回执。"""

import json
from types import SimpleNamespace

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage
from langchain_core.utils.function_calling import convert_to_openai_tool
from langgraph.graph import MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from yuxi.modules.agents.runtime.middlewares import command as command_middleware
from yuxi.modules.agents.runtime.middlewares.command import CommandMiddleware
from yuxi.modules.agents.runtime.middlewares.filesystem import create_agent_filesystem_middleware
from yuxi.modules.agents.runtime.workspace_files import create_agent_file_backend
from yuxi.modules.sandbox.command_result import CommandOutput, CommandReceipt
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
    assert params["wait_command"]["cursor"]["default"] == 0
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
        assert f'"command_id": "{command_id}"' in receipt.content
        assert f'"next_cursor": {len(output)}' in receipt.content
        assert receipt.artifact is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_wait_uses_explicit_cursor_without_message_history(monkeypatch):
    """缺省游标读取保留的全文，显式游标重复读取相同片段。"""
    command_id = "a" * 32

    async def wait(_command_id, _wait_seconds, cursor):
        """按输入游标返回固定输出窗口。"""
        return CommandReceipt("running", "ABCDE"[cursor:], 5, False, None, False)

    monkeypatch.setattr(command_middleware, "RunCommands", lambda context: SimpleNamespace(wait=wait))
    _, tool, _ = CommandMiddleware().tools
    runtime = SimpleNamespace(context=None, tool_call_id="read")

    first = await tool.coroutine(runtime, command_id, cursor=2)
    assert json.loads(first.content)["output"] == "CDE"
    replay = await tool.coroutine(runtime, command_id, cursor=2)
    assert json.loads(replay.content) == json.loads(first.content)
    reread = await tool.coroutine(runtime, command_id)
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
