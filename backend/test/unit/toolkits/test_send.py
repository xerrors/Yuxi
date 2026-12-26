"""通用发送工具通过真实 Workspace 文件边界生成交付描述。"""

import asyncio
import base64
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from yuxi.modules.agents.repositories.runs import AgentRunRepository
from yuxi.modules.agents.repositories.sessions import SessionRepository
from yuxi.modules.agents.services import artifacts
from yuxi.modules.agents.services.artifacts import resolve_thread_artifact_view
from yuxi.modules.assistant.runtime.graph import AssistantContext
from yuxi.modules.extensions.skills.projection import get_user_skills_root_dir
from yuxi.modules.extensions.tools.builtin import send as svc
from yuxi.modules.workspace.paths import ensure_user_workspace, user_workspace_dir
from yuxi.modules.workspace.repositories.projects import ProjectRepository
from yuxi.modules.workspace.runtime_files import RuntimeFiles
from yuxi.shared.errors import ContentTooLargeError, PermissionDeniedError, ResourceNotFoundError

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a1XcAAAAASUVORK5CYII=")
ROOT = "/home/user/workspace/projects/ordinary"


@pytest.fixture
def media_context(monkeypatch, tmp_path):
    """替换授权查询数据，在普通项目中验证发送，不依赖助理身份。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path / "users"))
    context = AssistantContext(uid="media-owner", thread_id="thread", run_id="run")
    run = SimpleNamespace(uid=context.uid, thread_id=context.thread_id, app_id=None)
    monkeypatch.setattr(AgentRunRepository, "get_run", AsyncMock(return_value=run))
    session = SimpleNamespace(id=1, uid=context.uid, thread_id=context.thread_id, app_id=None, project_id="project", status="active")
    project = SimpleNamespace(id="project", uid=context.uid, workdir_path="projects/ordinary", directory_mode="managed")
    monkeypatch.setattr(SessionRepository, "get_session_by_thread_id", AsyncMock(return_value=session))
    monkeypatch.setattr(ProjectRepository, "get_for_user", AsyncMock(return_value=project))

    @asynccontextmanager
    async def database():
        """文件服务只借用当前事务中的授权查询。"""
        yield object()

    monkeypatch.setattr(svc.pg_manager, "get_async_session_context", database)
    ensure_user_workspace(context.uid)
    directory = user_workspace_dir(context.uid) / "projects/ordinary"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "photo.png").write_bytes(PNG)
    (directory / "report.txt").write_bytes(b"durable report\n")
    return context, session, directory


async def test_send_media_preserves_order_and_can_be_read_after_projection(media_context):
    """附件成功描述来自已读文件，混合段与纯附件都保持原顺序。"""
    context, _, directory = media_context
    result = await svc.send.coroutine(
        runtime=SimpleNamespace(context=context),
        content="开始",
        parts=[
            svc.FilePart(type="image", path=ROOT + "/photo.png"),
            svc.TextPart(type="text", text="报告如下"),
            svc.FilePart(type="file", path=ROOT + "/report.txt"),
        ],
    )
    assert [part["type"] for part in result["parts"]] == ["text", "image", "text", "file"]
    assert result["content"] == "开始\n\n报告如下"
    image = result["parts"][1]
    assert image == {"type": "image", "path": ROOT + "/photo.png", "name": "photo.png", "mime_type": "image/png", "size": len(PNG)}
    response = await resolve_thread_artifact_view(thread_id=context.thread_id, current_uid=context.uid, db=object(), path=image["path"])
    try:
        assert Path(response.path).read_bytes() == PNG
    finally:
        Path(response.path).unlink()
    result = await svc.send.coroutine(
        runtime=SimpleNamespace(context=context), content="", parts=[svc.FilePart(type="file", path=ROOT + "/report.txt")]
    )
    assert result["content"] == ""
    assert result["parts"][0]["size"] == len((directory / "report.txt").read_bytes())


@pytest.mark.parametrize(("field", "value"), [("uid", "other"), ("app_id", "other"), ("status", "deleted")])
async def test_send_media_rechecks_session_scope(media_context, field, value):
    """文件读取还须通过当前 Session 用户与 APP 的真实授权规则。"""
    context, session, _ = media_context
    setattr(session, field, value)
    with pytest.raises(ResourceNotFoundError, match="Thread 不存在"):
        await svc.send.coroutine(
            runtime=SimpleNamespace(context=context), content="", parts=[svc.FilePart(type="file", path=ROOT + "/report.txt")]
        )


@pytest.mark.parametrize("path", ["/etc/passwd", "https://example.com/photo.png", ROOT + "/../photo.png", ROOT + "/missing.png"])
async def test_send_media_rejects_host_url_traversal_and_missing_file(media_context, path):
    """非法路径或不存在的源文件均不能生成成功附件。"""
    context, _, _ = media_context
    with pytest.raises((ValueError, PermissionDeniedError, ResourceNotFoundError)):
        await svc.send.coroutine(
            runtime=SimpleNamespace(context=context), content="不能部分发送", parts=[svc.FilePart(type="image", path=path)]
        )


async def test_send_media_does_not_follow_other_users_file(media_context):
    """指向其他用户文件的符号链接必须在 owning filesystem boundary 拒绝。"""
    context, _, directory = media_context
    ensure_user_workspace("other-user")
    secret = user_workspace_dir("other-user") / "secret.txt"
    secret.write_bytes(b"private")
    (directory / "outside.txt").symlink_to(secret)
    with pytest.raises(PermissionDeniedError, match="access denied"):
        await svc.send.coroutine(
            runtime=SimpleNamespace(context=context), content="", parts=[svc.FilePart(type="file", path=ROOT + "/outside.txt")]
        )
    assert secret.read_bytes() == b"private"


async def test_send_media_budget_applies_across_files_without_copy(media_context):
    """以稀疏文件触发总预算，单个均可描述的文件不能合计超过 100 MiB。"""
    context, _, directory = media_context
    with (directory / "report.txt").open("wb") as file:
        file.truncate(100 * 1024 * 1024 - len(PNG) + 1)
    with pytest.raises(ContentTooLargeError, match="transfer limit"):
        await svc.send.coroutine(
            runtime=SimpleNamespace(context=context),
            content="",
            parts=[
                svc.FilePart(type="image", path=ROOT + "/photo.png"),
                svc.FilePart(type="file", path=ROOT + "/report.txt"),
            ],
        )


async def test_cancelled_inspection_finishes_before_releasing_authorization(media_context, monkeypatch):
    """取消须等待有权限锁保护的文件检查完成，不创建附件副本。"""
    context, _, directory = media_context
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = RuntimeFiles.describe
    finished = threading.Event()

    def blocking_inspection(self, *args, **kwargs):
        """在真实文件边界建立取消窗口。"""
        loop.call_soon_threadsafe(started.set)
        if not release.wait(timeout=5):
            raise AssertionError("未释放文件检查")
        try:
            return original(self, *args, **kwargs)
        finally:
            finished.set()

    @asynccontextmanager
    async def database():
        """事务退出前必须已完成文件读取。"""
        try:
            yield object()
        finally:
            assert finished.is_set()

    def reject_copy(*args, **kwargs):
        """描述文件不能借用完整下载或临时文件。"""
        pytest.fail("metadata lookup copied the whole file")

    monkeypatch.setattr(svc.pg_manager, "get_async_session_context", database)
    monkeypatch.setattr(RuntimeFiles, "describe", blocking_inspection)
    monkeypatch.setattr(RuntimeFiles, "download_to_path", reject_copy)
    monkeypatch.setattr(artifacts.tempfile, "mkstemp", reject_copy)
    task = asyncio.create_task(
        svc.send.coroutine(runtime=SimpleNamespace(context=context), parts=[svc.FilePart(type="image", path=ROOT + "/photo.png")])
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (directory / "photo.png").read_bytes() == PNG


async def test_send_media_rejects_false_mime_and_missing_identity(media_context):
    """扩展名、空文件和伪造媒体类型均不能冒充可内嵌媒体。"""
    context, _, directory = media_context
    for data in (b"not an image", b""):
        (directory / "fake.png").write_bytes(data)
        with pytest.raises(ValueError, match="不是支持的 image"):
            await svc.send.coroutine(
                runtime=SimpleNamespace(context=context), content="", parts=[svc.FilePart(type="image", path=ROOT + "/fake.png")]
            )
    with pytest.raises(ValueError, match="可信运行身份"):
        await svc.send.coroutine(runtime=None, content="", parts=[svc.FilePart(type="image", path=ROOT + "/photo.png")])
    with pytest.raises(ValueError, match="文本不能为空"):
        await svc.send.coroutine(runtime=SimpleNamespace(context=context), content="", parts=[svc.TextPart(type="text", text=" ")])


async def test_tool_schema_rejects_unknown_types_urls_and_excess_parts():
    """模型参数边界只允许受支持的显式段，身份不出现在可填写 schema。"""
    tool = svc.send
    assert set(tool.tool_call_schema.model_json_schema()["properties"]) == {"content", "parts", "channel"}
    for parts in (
        [{"type": "poll", "path": "/x"}],
        [{"type": "image", "path": "/x", "url": "https://example.com"}],
        [{"type": "text", "text": "x"}] * 17,
    ):
        with pytest.raises(ValidationError):
            await tool.ainvoke({"parts": parts})
    result = await tool.ainvoke({"parts": [{"type": "text", "text": "有序文本"}]})
    assert result == {"content": "有序文本", "parts": [{"type": "text", "text": "有序文本"}]}


@pytest.mark.parametrize("field", ["uid", "thread_id"])
async def test_send_file_rejects_run_from_another_scope(media_context, monkeypatch, field):
    """Run 的用户或线程不匹配时不能借其 APP 身份读取文件。"""
    context, _, _ = media_context
    run = SimpleNamespace(uid=context.uid, thread_id=context.thread_id, app_id=None)
    setattr(run, field, "other")
    monkeypatch.setattr(AgentRunRepository, "get_run", AsyncMock(return_value=run))
    with pytest.raises(ResourceNotFoundError, match="Run 不属于"):
        await svc.send.coroutine(runtime=SimpleNamespace(context=context), parts=[svc.FilePart(type="file", path=ROOT + "/report.txt")])


async def test_send_file_uses_persisted_app_scope_with_real_context(media_context, monkeypatch):
    """真实 Context 没有 APP 字段，当前 Run 才拥有调用来源。"""
    context, session, _ = media_context
    assert not hasattr(context, "app_id")
    session.app_id = "private-app"
    run = SimpleNamespace(uid=context.uid, thread_id=context.thread_id, app_id="private-app")
    monkeypatch.setattr(AgentRunRepository, "get_run", AsyncMock(return_value=run))
    result = await svc.send.coroutine(
        runtime=SimpleNamespace(context=context), parts=[svc.FilePart(type="file", path=ROOT + "/report.txt")]
    )
    assert result["parts"][0]["name"] == "report.txt"
    run.app_id = "another-app"
    with pytest.raises(ResourceNotFoundError, match="Thread 不存在"):
        await svc.send.coroutine(runtime=SimpleNamespace(context=context), parts=[svc.FilePart(type="file", path=ROOT + "/report.txt")])


@pytest.mark.parametrize(
    ("kind", "url", "name"),
    [
        ("image", "https://media.example.com/风景.jpg?width=800", "风景.jpg"),
        ("audio", "https://media.example.com/listen", "listen"),
        ("image", "https://例子.测试/风景.jpg?signature=a%2Fb", "风景.jpg"),
        ("video", "http://media.example.com/", "视频"),
    ],
)
async def test_send_remote_media_preserves_url_without_reading_workspace(monkeypatch, kind, url, name):
    """远程媒体直接保存 URL 描述，无须工作区文件、伪造 MIME 或大小。"""

    def reject_file_access(*args, **kwargs):
        """公网引用不能进入文件授权或下载流程。"""
        pytest.fail("remote media entered workspace access")

    monkeypatch.setattr(svc.pg_manager, "get_async_session_context", reject_file_access)
    monkeypatch.setattr(svc, "describe_run_artifact", reject_file_access)
    result = await svc.send.ainvoke({"content": "公开媒体", "parts": [{"type": kind, "url": url}]})
    assert result == {
        "content": "公开媒体",
        "parts": [
            {"type": "text", "text": "公开媒体"},
            {"type": kind, "url": url, "name": name},
        ],
    }


@pytest.mark.parametrize(
    "part",
    [
        {"type": "image", "url": "javascript:alert(1)"},
        {"type": "audio", "url": "data:audio/wav;base64,AAAA"},
        {"type": "video", "url": "file:///etc/passwd"},
        {"type": "image", "url": "//media.example.com/photo.png"},
        {"type": "image", "url": "https://user:password@media.example.com/photo.png"},
        {"type": "image", "url": "https://media.example.com/a b.png"},
        {"type": "image", "url": "https://media.example.com/a\u0001b.png"},
        {"type": "image", "url": "https://media.example.com:invalid/photo.png"},
        {"type": "image", "url": "https://assets%20cdn.example/logo.png"},
        {"type": "image", "url": "https://charts.2026/chart.png"},
        {"type": "image", "url": "https://media.example.com/photo.png", "path": ROOT + "/photo.png"},
        {"type": "file", "url": "https://media.example.com/report.pdf"},
    ],
)
async def test_remote_media_schema_rejects_unsafe_urls_and_ambiguous_sources(part):
    """模型参数必须明确选择文件路径或无凭据的 HTTP/HTTPS 媒体地址。"""
    with pytest.raises(ValidationError):
        await svc.send.ainvoke({"parts": [part]})


async def test_send_media_rejects_revoked_skill_even_when_projection_exists(media_context, monkeypatch):
    """发送描述必须复核当前 Skill 授权，不能凭仍存在的投影文件交付。"""
    context, _, directory = media_context
    monkeypatch.setenv("YUXI_SKILL_PROJECTION_DIR", str(directory.parent / "skill-projections"))
    skill = get_user_skills_root_dir(context.uid) / "reporter"
    skill.mkdir(parents=True)
    (skill / "photo.png").write_bytes(PNG)
    assert RuntimeFiles(context.uid).read("/home/user/skills/reporter/photo.png") == PNG
    monkeypatch.setattr(artifacts.UserRepository, "get_by_uid", AsyncMock(return_value=SimpleNamespace(uid=context.uid, is_deleted=0)))
    monkeypatch.setattr(artifacts, "lock_accessible_shared_skill_for_file", AsyncMock(return_value=None))
    with pytest.raises(PermissionDeniedError):
        await svc.send.coroutine(
            runtime=SimpleNamespace(context=context), parts=[svc.FilePart(type="image", path="/home/user/skills/reporter/photo.png")]
        )
