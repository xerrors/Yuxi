"""Agent 文件协议使用真实 Workspace 文件并拒绝其他运行时路径。"""

import base64
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel, FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from yuxi.infrastructure.file_preview import prepare_file_preview
from yuxi.modules.agents.runtime.middlewares.command import CommandMiddleware
from yuxi.modules.agents.runtime.middlewares.filesystem import create_agent_filesystem_middleware
from yuxi.modules.agents.runtime.middlewares.model_input import ImageInputCompatibilityMiddleware
from yuxi.modules.agents.runtime.middlewares.summary import YuxiSummarizationMiddleware
from yuxi.modules.agents.runtime.middlewares.tool_error_guard import ToolErrorGuardMiddleware
from yuxi.modules.agents.runtime.middlewares.tool_media import ToolMediaPersistMiddleware
from yuxi.modules.agents.runtime.workspace_files import WorkspaceFileBackend, create_agent_file_backend
from yuxi.modules.agents.tool_results import iter_saved_image_records, normalize_tool_result
from yuxi.modules.extensions.tools.builtin.ocr_parse_file import ocr_parse_file
from yuxi.modules.workspace import filesystem, runtime_files
from yuxi.modules.workspace.runtime_paths import WORKSPACE_PATH

_PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYGAAAAAEAAH2FzhVAAAAAElFTkSuQmCC"


@pytest.fixture
def workspace_backend(tmp_path, monkeypatch):
    """使用独立的真实 Workspace 和已存在的 Project Workdir。"""
    workspace = tmp_path / "workspace"
    workdir = workspace / "projects/demo"
    workdir.mkdir(parents=True)
    monkeypatch.setattr(filesystem, "user_workspace_dir", lambda _uid: workspace)
    monkeypatch.setattr(runtime_files, "user_workspace_dir", lambda _uid: workspace)
    backend = WorkspaceFileBackend(uid="test-user", workdir_path="projects/demo")
    return workdir, backend


@pytest.mark.asyncio
async def test_workspace_file_protocol(workspace_backend):
    """写入、编辑、分页、搜索及产物下载保持同一虚拟路径。"""
    workdir, _ = workspace_backend
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/demo")
    path = f"{backend.artifacts_root}/result.md"
    result = await backend.awrite(path, "needle\nneedle\nneedle\n")
    assert result.error is None
    assert (workdir / "outputs/result.md").read_text() == "needle\nneedle\nneedle\n"

    matches = await backend.agrep("needle", path, max_count=2)
    assert matches.error is None and matches.truncated
    assert matches.matches == [{"path": path, "line": i, "text": "needle"} for i in (1, 2)]
    complete = await backend.agrep("needle", path, max_count=3)
    assert complete.error is None and not complete.truncated and len(complete.matches) == 3
    glob = await backend.aglob("*.md")
    assert [entry["path"] for entry in glob.matches] == [path]

    changed = await backend.aedit(path, "needle", "new", replace_all=True)
    assert changed.error is None and changed.occurrences == 3
    page = await backend.aread(path, offset=1, limit=1)
    assert page.file_data == {"content": "new\n", "encoding": "utf-8"}
    assert (page.start_line, page.end_line, page.next_offset) == (2, 2, 2)
    assert (await backend.adownload_files([path]))[0].content == b"new\nnew\nnew\n"


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_tool_image_persistence_and_preview(workspace_backend, asynchronous):
    """嵌套图片落盘后保留原块位置，预览与 OCR 使用同一路径。"""
    workdir, backend = workspace_backend
    middleware = ToolMediaPersistMiddleware(workdir_path="projects/demo", backend=backend)
    request = SimpleNamespace(tool_call={"id": "shot", "name": "capture"})
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "YWJj"}}
    message = ToolMessage(content=[{"type": "text", "text": "ok"}, image], tool_call_id="shot")

    async def handler(_request):
        return message

    if asynchronous:
        result = await middleware.awrap_tool_call(request, handler)
    else:
        result = middleware.wrap_tool_call(request, lambda _: message)

    [(index, record)] = iter_saved_image_records(result)
    assert index == 1 and result.content[index] == image
    assert (workdir / record["path"].removeprefix(f"{WORKSPACE_PATH}/projects/demo/")).read_bytes() == b"abc"
    preview = normalize_tool_result(result.model_dump(), artifact_url_factory=lambda path: f"/preview{path}")
    assert preview.public_content[1] == {"type": "input_image", "image_url": f"/preview{record['path']}"}


def test_edit_rejects_empty_search_text(workspace_backend):
    """空查找串不能把替换内容插入每个字符之间。"""
    workdir, backend = workspace_backend
    file = workdir / "note.txt"
    file.write_text("abc")
    result = backend.edit(f"{WORKSPACE_PATH}/projects/demo/note.txt", "", "x", replace_all=True)
    assert result.error
    assert file.read_text() == "abc"


def test_shared_skill_projection_is_read_only(workspace_backend, tmp_path, monkeypatch):
    """读取实际投影并拒绝所有写入口，投影消失后不能回读旧内容。"""
    _, backend = workspace_backend
    projection = tmp_path / "skills"
    monkeypatch.setattr(runtime_files, "get_user_skills_root_dir", lambda _uid: projection)
    skill = projection / "demo/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("instructions")
    root = "/home/user/skills"
    path = f"{root}/demo/SKILL.md"
    assert backend.read(path).file_data["content"] == "instructions"
    assert backend.ls(root).entries[0]["path"] == f"{root}/demo"
    assert backend.glob("*.md", root).matches[0]["path"] == path
    assert backend.grep("instructions", root).matches[0]["path"] == path
    assert backend.write(path, "forbidden").error
    assert backend.edit(path, "absent", "forbidden").error == f"Access denied for '{path}'"
    assert backend.upload_files([(path, b"forbidden")])[0].error
    assert skill.read_text() == "instructions"
    skill.unlink()
    assert backend.read(path).file_data is None
    assert backend.read("/tmp/private").error


def test_workspace_file_backend_does_not_follow_links(workspace_backend, tmp_path):
    """Workspace 内的链接不能读取、搜索或写到宿主目录。"""
    workdir, backend = workspace_backend
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "private.txt").write_text("private")
    (workdir / "linked").symlink_to(outside, target_is_directory=True)
    root = f"{WORKSPACE_PATH}/projects/demo"
    path = f"{root}/linked/private.txt"
    assert backend.read(path).file_data is None
    assert backend.glob("*.txt", root).matches == []
    assert backend.write(path, "replacement").error is not None
    assert (outside / "private.txt").read_text() == "private"


@pytest.mark.asyncio
async def test_file_middleware_preserves_external_tools_when_archiving_messages(workspace_backend):
    """文件中间件转存长消息，不能移除图里独立注册的命令。"""
    workdir, _ = workspace_backend
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/demo")
    middleware = create_agent_filesystem_middleware(backend=backend)
    assert {item.name for item in middleware.tools} == {"ls", "read_file", "write_file", "edit_file", "glob", "grep"}

    command_tools = CommandMiddleware().tools
    content = "long message " * 20000
    request = ModelRequest(model=FakeListChatModel(responses=["ok"]), tools=command_tools, messages=[HumanMessage(content=content)])

    async def invoke(view):
        """核对实际发给模型的工具和消息视图。"""
        assert view.tools == command_tools
        assert len(view.messages[-1].content) < len(content)
        return ModelResponse(result=[AIMessage(content="ok")])

    response = await middleware.awrap_model_call(request, invoke)
    saved = response.command.update["messages"][0].additional_kwargs["lc_evicted_to"]
    assert saved.startswith(backend.artifacts_root + "/")
    assert (workdir / "outputs" / saved.removeprefix(backend.artifacts_root + "/")).read_text() == content


@pytest.mark.parametrize("asynchronous", [False, True])
async def test_wait_result_files_survive_reused_tool_call_id(workspace_backend, asynchronous):
    """两轮 wait 复用调用 ID 后，从各自的预览路径仍能读回原轮的完整答复。"""
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/demo")
    files = create_agent_filesystem_middleware(backend=backend, tool_token_limit_before_evict=3072)
    request = SimpleNamespace(tool_call={"id": "wait-0", "name": "wait", "args": {}})
    paths = []
    outputs = ["正向情绪" * 4000, "帖子修订" * 4000]
    for index, output in enumerate(outputs):
        content = json.dumps({"reason": "results_ready", "results": [{"output": output}]}, ensure_ascii=False)
        message = ToolMessage(content=content, name="wait", tool_call_id="wait-0")
        reported = {"turn_id": f"parent-{index}", "result_keys": [f"turn:child-{index}"]}
        result = Command(update={"messages": [message], "reported_cooperation_results": reported})
        if asynchronous:
            response = await files.awrap_tool_call(request, AsyncMock(return_value=result))
        else:
            response = files.wrap_tool_call(request, lambda _: result)
        assert response.update["reported_cooperation_results"] == reported
        [preview] = response.update["messages"]
        assert preview.tool_call_id == "wait-0"
        paths.append(preview.content.splitlines()[0].split("at this path: ", 1)[1])

    saved = await backend.adownload_files(paths)
    assert [json.loads(item.content)["results"][0]["output"] for item in saved] == outputs


@pytest.mark.asyncio
async def test_read_file_rejects_text_with_media_suffix(workspace_backend):
    """SDK 按后缀生成媒体块，普通文本不能作为音频的 Base64 内容。"""
    workdir, backend = workspace_backend
    (workdir / "unusable.mp3").write_text("plain text")
    middleware = create_agent_filesystem_middleware(backend=backend)
    read_file = next(tool for tool in middleware.tools if tool.name == "read_file")
    result = await read_file.coroutine(
        file_path=f"{WORKSPACE_PATH}/projects/demo/unusable.mp3", runtime=SimpleNamespace(tool_call_id="read")
    )
    assert result.status == "error"
    assert "only supports UTF-8 text and image files" in result.content


async def test_tool_blob_checkpoint_preview_and_ocr(workspace_backend):
    """工具截图只存一份，重载 checkpoint 后模型可见图片，OCR 与预览共用文件。"""
    workdir, _ = workspace_backend
    png = _PNG

    @tool
    def screenshot() -> list[dict]:
        """获取截图。"""
        return [{"type": "image", "base64": png, "mime_type": "image/png"}]

    class Model(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    model = Model(responses=[AIMessage(content="", tool_calls=[{"name": "screenshot", "id": "shot", "args": {}}]), AIMessage(content="ok")])
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/demo")
    files = create_agent_filesystem_middleware(backend=backend)
    agent = create_agent(
        model,
        tools=[screenshot],
        middleware=[ToolMediaPersistMiddleware(workdir_path="projects/demo", backend=backend), files, ImageInputCompatibilityMiddleware()],
        checkpointer=InMemorySaver(),
    )
    config = {"configurable": {"thread_id": "screenshots"}}
    await agent.ainvoke({"messages": [HumanMessage(content="截图")]}, config)
    state = (await agent.aget_state(config)).values
    assert png not in str(state)
    message = next(item for item in state["messages"] if isinstance(item, ToolMessage))
    [(_, record)] = iter_saved_image_records(message)
    [blob] = [path for path in workdir.rglob("*") if path.is_file()]
    assert record["path"] == f"{backend.artifacts_root}/blobs/{blob.name}"
    assert blob.read_bytes() == base64.b64decode(png)
    assert prepare_file_preview(record["path"], blob.read_bytes()).media_type == "image/png"

    async def reject(request):
        assert request.messages[0].content[0]["base64"] == png
        raise ValueError("model does not support image input")

    request = ModelRequest(model=model, messages=[message], tools=[ocr_parse_file], state={"messages": [message]})
    response = await files.awrap_model_call(request, lambda view: ImageInputCompatibilityMiddleware().awrap_model_call(view, reject))
    assert response.model_response.result[0].tool_calls[0]["args"] == {"file_path": record["path"]}

    # 大结果文件只保存路径，模型仍能看到图片。
    summary = YuxiSummarizationMiddleware(
        model=model, backend=backend, trigger=("tokens", 1), keep=("messages", 2), tool_result_offload_token_limit=0
    )

    async def compact(view):
        [automatic] = await summary._compact_messages(view.messages, history=view.state["messages"])
        assert png in str(automatic.content)
        return ModelResponse(result=[AIMessage(content="ok")])

    await files.awrap_model_call(request, compact)
    await summary._compact_messages([message])
    [saved] = [path for path in (workdir / "outputs/large_tool_results").rglob("*") if path.is_file()]
    assert record["path"] in saved.read_text() and png not in saved.read_text()

    blob.unlink()

    async def missing(view):
        assert view.messages[0].content[0]["type"] == "text"
        return ModelResponse(result=[AIMessage(content="ok")])

    await files.awrap_model_call(request, missing)


async def test_failed_blob_upload_keeps_image(workspace_backend, monkeypatch):
    """转存失败时模型仍可读取原图，消息不能引用不存在的文件。"""
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/demo")
    files = create_agent_filesystem_middleware(backend=backend)
    message = ToolMessage(content=[{"type": "image", "base64": "YWJj", "mime_type": "image/png"}], tool_call_id="shot")

    async def fail_upload(files):
        raise OSError("disk full")

    async def screenshot(request):
        return message

    monkeypatch.setattr(backend, "aupload_files", fail_upload)
    request = SimpleNamespace(tool_call={"id": "shot", "name": "screenshot", "args": {}})
    result = await files.awrap_tool_call(request, screenshot)
    assert result.content == [{"type": "image", "base64": "YWJj", "mime_type": "image/png"}]


async def test_blob_reread_and_ocr_input(workspace_backend, monkeypatch):
    """无后缀的截图可被模型重读，OCR 解析器收到带正确后缀的副本。"""
    from yuxi.modules.documents import service
    from yuxi.modules.system.options import system_options

    workdir, _ = workspace_backend
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/demo")
    files = create_agent_filesystem_middleware(backend=backend)
    read = next(tool for tool in files.tools if tool.name == "read_file")
    raw = base64.b64decode(_PNG)
    blob = workdir / "outputs/blobs" / hashlib.sha256(raw).hexdigest()
    blob.parent.mkdir(parents=True)
    blob.write_bytes(raw)
    path = f"{backend.artifacts_root}/blobs/{blob.name}"
    runtime = SimpleNamespace(tool_call_id="read", context={"uid": "test-user", "workdir_relative_path": "projects/demo"})
    request = SimpleNamespace(tool_call={"id": "read", "name": "read_file", "args": {"file_path": path}})

    async def handler(_):
        return await read.coroutine(file_path=path, runtime=runtime)

    message = await files.awrap_tool_call(request, handler)
    assert message.status == "success"
    assert message.content[0]["type"] == "image" and message.content[0]["mime_type"] == "image/png"

    async def parse(source, *args, **kwargs):
        assert Path(source).suffix == ".png" and Path(source).read_bytes() == raw
        raise RuntimeError("parser reached")

    monkeypatch.setattr(service, "parse", parse)
    monkeypatch.setattr(type(system_options), "get", AsyncMock(return_value={"default_ocr_engine": "disable"}))
    with pytest.raises(RuntimeError, match="parser reached"):
        await ocr_parse_file.coroutine(path, runtime)


@pytest.mark.parametrize("manual", [True, False])
async def test_summary_reuses_blob_and_skips_archived_image(workspace_backend, monkeypatch, manual):
    """两种压缩都应记录已有图片路径，下一轮不再下载已归档图片。"""
    workdir, _ = workspace_backend
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/demo")
    files = create_agent_filesystem_middleware(backend=backend)
    model = FakeListChatModel(responses=["summary"], profile={"max_input_tokens": 128000})
    summary = YuxiSummarizationMiddleware(model=model, backend=backend, trigger=("tokens", 1), keep=("messages", 2))
    summarize = AsyncMock(wraps=summary._acreate_summary)
    monkeypatch.setattr(summary, "_acreate_summary", summarize)
    human = HumanMessage(id="1", content=[{"type": "image", "base64": _PNG, "mime_type": "image/png"}])

    async def answer(_):
        return ModelResponse(result=[AIMessage(content="ok")])

    first = await files.awrap_model_call(ModelRequest(model=model, messages=[human], state={"messages": [human]}), answer)
    [stub] = first.command.update["messages"]
    messages = [stub, AIMessage(id="2", content="answer"), HumanMessage(id="3", content="next"), AIMessage(id="4", content="reply")]
    state = {"messages": messages}
    if manual:
        update, _ = await summary.aforce_summarize(state)
    else:
        response = await files.awrap_model_call(
            ModelRequest(model=model, messages=messages, state=state), lambda req: summary.awrap_model_call(req, answer)
        )
        update = response.model_response.command.update
    [blob] = (workdir / "outputs/blobs").iterdir()
    [history] = (workdir / "outputs/conversation_history").glob("*.md")
    assert f"{backend.artifacts_root}/blobs/{blob.name}" in history.read_text()
    assert blob.name in summarize.await_args.args[0][0].text
    assert not list(history.parent.rglob("*.png"))
    download = AsyncMock(wraps=backend.adownload_files)
    monkeypatch.setattr(backend, "adownload_files", download)
    await files.awrap_model_call(ModelRequest(model=model, messages=messages, state={**state, **update}), answer)
    download.assert_not_called()
    # 旧 checkpoint 可能仍含已归档的内嵌图片。
    legacy = [human, *messages[1:]]
    response = await files.awrap_model_call(ModelRequest(model=model, messages=legacy, state={**update, "messages": legacy}), answer)
    assert isinstance(response, ModelResponse)


@pytest.mark.parametrize("limit", [None, 10])
async def test_mixed_tool_images_keep_valid_preview(workspace_backend, limit):
    """有效截图、空图和不支持的图片混排时，保留有效预览，空图不写盘。"""
    workdir, _ = workspace_backend
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/demo")
    files = create_agent_filesystem_middleware(backend=backend, tool_token_limit_before_evict=limit)
    media = ToolMediaPersistMiddleware(workdir_path="projects/demo", backend=backend)
    request = SimpleNamespace(tool_call={"id": "mix", "name": "capture", "args": {}})
    message = ToolMessage(
        tool_call_id="mix",
        content=[
            {"type": "image", "mime_type": "image/png", "base64": _PNG},
            {"type": "image", "mime_type": "image/png", "base64": ""},
            {"type": "image", "mime_type": "image/bmp", "base64": "Qk0="},
            {"type": "text", "text": "long text" * 200},
        ],
    )
    result = await media.awrap_tool_call(request, lambda req: files.awrap_tool_call(req, AsyncMock(return_value=message)))
    [(index, record)] = iter_saved_image_records(result)
    assert index == (0 if limit is None else 1)
    assert all(path.stat().st_size > 0 for path in (workdir / "outputs/blobs").iterdir())
    events = []
    request.runtime = SimpleNamespace(stream_writer=events.append)
    ToolErrorGuardMiddleware()._publish_tool_result(request, result, SimpleNamespace(started=True, output=message))
    published = events[0]["data"]["output"]
    preview = normalize_tool_result(published.model_dump(), artifact_url_factory=lambda path: path)
    assert preview.public_content[index] == {"type": "input_image", "image_url": record["path"]}
    assert preview.public_content[index + 2] == {"type": "input_image", "image_url": "data:image/bmp;base64,Qk0="}


async def test_bound_file_mutations_check_each_lease_and_reject_sync_calls(workspace_backend, monkeypatch):
    """批量上传逐个领取写入权，失租后同步工具和备用媒体路径也不能继续写。"""
    from contextlib import asynccontextmanager
    from datetime import timedelta

    from yuxi.modules.agents.runtime import workspace_files
    from yuxi.shared.datetime import utc_now

    workdir, _ = workspace_backend
    now = utc_now()
    grants = []

    @asynccontextmanager
    async def lease():
        grants.append(True)
        if len(grants) > 2:
            raise PermissionError("已失去执行权")
        yield now + timedelta(minutes=1)

    monkeypatch.setattr(workspace_files, "utc_now", lambda: now)
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/demo", write_lease=lease)
    root = f"{WORKSPACE_PATH}/projects/demo"
    first, second = f"{root}/one.txt", f"{root}/two.txt"
    (workdir / "one.txt").write_text("old")
    assert not (await backend.aedit(first, "old", "edited")).error
    assert (workdir / "one.txt").read_text() == "edited"
    with pytest.raises(PermissionError, match="失去执行权"):
        await backend.aupload_files([(first, b"committed"), (second, b"late")])

    assert backend.write(first, "lost").error
    assert backend.edit(first, "committed", "lost").error
    assert backend.upload_files([(second, b"late")])[0].error
    with pytest.raises(PermissionError, match="失去执行权"):
        await backend.aedit(first, "committed", "lost")

    media = ToolMediaPersistMiddleware(workdir_path="projects/demo", backend=backend)
    request = SimpleNamespace(tool_call={"id": "shot", "name": "capture"})
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "YWJj"}}
    message = ToolMessage(content=[image], tool_call_id="shot")
    assert await media.awrap_tool_call(request, AsyncMock(return_value=message)) is message
    assert media.wrap_tool_call(request, lambda _: message) is message
    assert not list(iter_saved_image_records(message))
    assert (workdir / "one.txt").read_bytes() == b"committed"
    assert list(workdir.iterdir()) == [workdir / "one.txt"]


@pytest.mark.parametrize("timing", ["staging", "final_stat"])
async def test_lease_expiring_before_publish_preserves_original_and_cleans_temporary_file(workspace_backend, monkeypatch, timing):
    """写临时文件或复查原件期间租约到期，都不能替换原件。"""
    from contextlib import asynccontextmanager
    from datetime import timedelta

    from yuxi.modules.agents.runtime import workspace_files
    from yuxi.shared.datetime import utc_now

    workdir, _ = workspace_backend
    now = utc_now()
    deadline = now + timedelta(seconds=10)
    stage = filesystem.write_all_fd
    original_stat = filesystem.os.stat
    staged = False

    @asynccontextmanager
    async def lease():
        yield deadline

    def expire(fd, content):
        nonlocal now, staged
        stage(fd, content)
        staged = True
        if timing == "staging":
            now = deadline

    def expire_on_stat(path, *args, **kwargs):
        nonlocal now
        result = original_stat(path, *args, **kwargs)
        if staged and path == "old.txt" and timing == "final_stat":
            now = deadline
        return result

    monkeypatch.setattr(workspace_files, "utc_now", lambda: now)
    monkeypatch.setattr(filesystem, "write_all_fd", expire)
    monkeypatch.setattr(filesystem.os, "stat", expire_on_stat)
    backend = create_agent_file_backend(uid="test-user", workdir_path="projects/demo", write_lease=lease)
    (workdir / "old.txt").write_text("old")
    path = f"{WORKSPACE_PATH}/projects/demo/old.txt"
    result = await backend.awrite(path, "late") if timing == "staging" else await backend.aedit(path, "old", "late")
    assert now == deadline
    assert result.error
    assert (workdir / "old.txt").read_text() == "old"
    assert list(workdir.iterdir()) == [workdir / "old.txt"]


async def test_edit_does_not_replace_an_intervening_workspace_save(workspace_backend, monkeypatch):
    """智能体读取后，网页编辑已发布，智能体不能用旧内容覆盖网页编辑。"""
    workdir, backend = workspace_backend
    target = workdir / "note.txt"
    target.write_text("old")
    stage = filesystem.write_all_fd

    def web_save(fd, content):
        stage(fd, content)
        target.write_text("web")

    monkeypatch.setattr(filesystem, "write_all_fd", web_save)
    result = await backend.aedit(f"{WORKSPACE_PATH}/projects/demo/note.txt", "old", "agent")
    assert result.error
    assert target.read_text() == "web"
