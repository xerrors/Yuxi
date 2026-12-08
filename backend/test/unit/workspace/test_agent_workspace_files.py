"""Agent 文件协议使用真实 Workspace 文件并拒绝其他运行时路径。"""

from types import SimpleNamespace

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage

from yuxi.modules.agents.runtime.middlewares.command import CommandMiddleware
from yuxi.modules.agents.runtime.middlewares.filesystem import create_agent_filesystem_middleware
from yuxi.modules.agents.runtime.workspace_files import WorkspaceFileBackend, create_agent_file_backend
from yuxi.modules.workspace import filesystem, runtime_files
from yuxi.modules.workspace.runtime_paths import WORKSPACE_PATH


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

    commands = CommandMiddleware()
    assert [item.name for item in commands.tools] == ["execute"]
    content = "long message " * 20000
    request = ModelRequest(model=FakeListChatModel(responses=["ok"]), tools=commands.tools, messages=[HumanMessage(content=content)])

    async def invoke(view):
        """核对实际发给模型的工具和消息视图。"""
        assert view.tools == commands.tools
        assert len(view.messages[-1].content) < len(content)
        return ModelResponse(result=[AIMessage(content="ok")])

    response = await middleware.awrap_model_call(request, invoke)
    saved = response.command.update["messages"][0].additional_kwargs["lc_evicted_to"]
    assert saved.startswith(backend.artifacts_root + "/")
    assert (workdir / "outputs" / saved.removeprefix(backend.artifacts_root + "/")).read_text() == content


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
