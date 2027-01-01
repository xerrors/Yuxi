"""用真实 Workspace 文件验证远程 Skill 复制及草稿清理。"""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from yuxi.modules.extensions.skills import content, remote
from yuxi.modules.extensions.skills.install_draft import create_remote_skill_draft, load_skill_draft
from yuxi.modules.extensions.skills.personal import confirm_personal_skill_install_draft
from yuxi.modules.sandbox import skills as sandbox_skills
from yuxi.modules.sandbox.client import SandboxClient
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.paths import user_workspace_dir

UID = "remote-skill-test"
SOURCE_DIR = "/outputs/demo"


@pytest.fixture
def workspace_root(tmp_path, monkeypatch):
    """隔离当前用例的 Workspace 和服务端草稿。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("YUXI_RUNTIME_DIR", str(tmp_path / "runtime"))
    root = user_workspace_dir(UID)
    root.mkdir(parents=True)
    return root


@pytest.fixture
def install_draft(monkeypatch, workspace_root):
    """替换 CLI 协议入口，保留真实请求目录、文件复制和草稿写入。"""

    async def allowed_sources():
        """提供本用例使用的来源白名单。"""
        return {"allowed_hosts": ["github.com"]}

    monkeypatch.setattr(remote, "remote_skill_source_policy", SimpleNamespace(get=allowed_sources))

    async def prepare(fetch_skills, skills):
        """通过指定的 CLI 实现准备远程条目。"""

        async def cli(uid, request_id, operation):
            return await fetch_skills(uid, request_id, operation["source"], operation["names"])

        client = SandboxClient()
        monkeypatch.setattr(client, "_skills", cli)
        monkeypatch.setattr(remote, "SandboxClient", lambda: client)
        return await create_remote_skill_draft(source="owner/repo", skills=skills, operator=SimpleNamespace(uid=UID))

    return prepare


@pytest.mark.parametrize("query", ["--help", "a" * 4097], ids=["cli-option", "oversized"])
async def test_invalid_search_is_rejected_before_creating_workspace(workspace_root, query):
    """非法关键字不触发远端请求，也不创建临时目录。"""
    with pytest.raises(ValueError, match="搜索关键字"):
        await remote.search_remote_skills(query, uid=UID)
    assert not (workspace_root / ".remote-skills").exists()


async def test_remote_draft_stages_workspace_files_directly(workspace_root, install_draft, monkeypatch, tmp_path):
    """回读直接暂存的文件，检查重复、缺包、链接隔离和个人发布。"""
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    skill_md = b"---\nname: Demo\ndescription: Test\n---\nBody\n"
    asset = b"\x00\xff"
    copied_paths = []
    copy_file = Workspace.download_authorized_file_to_path

    def record_copy(workspace, path, target_path, max_bytes):
        """记录 demo 文件实际写入的位置。"""
        if "/.agents/skills/demo/" in path:
            copied_paths.append(Path(target_path))
        return copy_file(workspace, path, target_path, max_bytes)

    monkeypatch.setattr(Workspace, "download_authorized_file_to_path", record_copy)

    async def fetch_skills(uid, request_id, source_url, names):
        """交付一个有效包、同标识包和无效包。"""
        assert source_url == "https://github.com/owner/repo" and names == ["demo", "missing", "alias", "invalid"]
        request_dir = user_workspace_dir(uid) / ".remote-skills" / request_id
        source = request_dir / ".agents/skills/demo"
        (source / "assets").mkdir(parents=True)
        (source / "SKILL.md").write_bytes(skill_md)
        (source / "assets/icon.bin").write_bytes(asset)
        (source / "external").symlink_to(outside)
        alias = source.with_name("alias")
        alias.mkdir()
        (alias / "SKILL.md").write_bytes(skill_md)
        invalid = source.with_name("invalid")
        invalid.mkdir()
        (invalid / "asset.txt").write_text("missing metadata", encoding="utf-8")
        return ""

    draft = await install_draft(fetch_skills, ["demo", "missing", "demo", "alias", "invalid", "a" * 256])
    draft_dir, stored = load_skill_draft(draft["draft_id"])
    [item] = stored["items"]
    assert item["slug"] == "demo"
    assert stored["failures"] == [
        {"slug": "missing", "error": "skills CLI 未生成预期的技能目录"},
        {"slug": "demo", "error": "Skill slug 重复: demo"},
        {"slug": "alias", "error": "Skill slug 重复: demo"},
        {"slug": "invalid", "error": "技能目录缺少根级 SKILL.md"},
        {"slug": "a" * 256, "error": "skill 名称不合法"},
    ]
    target = draft_dir / item["source_dir"]
    assert set(copied_paths) == {target / "SKILL.md", target / "assets/icon.bin"}
    assert list((draft_dir / "items").iterdir()) == [target]
    staged_md = (target / "SKILL.md").read_bytes()
    assert b"name: Demo\n" in staged_md
    assert b"slug: demo\n" in staged_md
    assert (target / "assets/icon.bin").read_bytes() == asset
    assert sorted(entry.name for entry in target.iterdir()) == ["SKILL.md", "assets"]
    assert outside.read_text(encoding="utf-8") == "keep"
    assert list((workspace_root / ".remote-skills").iterdir()) == []
    installed_path = workspace_root / "agents/skills/demo"
    operator = SimpleNamespace(uid=UID)
    with pytest.raises(ValueError, match="不可安装"):
        await confirm_personal_skill_install_draft(draft_id=draft["draft_id"], slugs=["demo", "missing"], operator=operator)
    assert not installed_path.exists()
    [installed] = await confirm_personal_skill_install_draft(draft_id=draft["draft_id"], slugs=["demo"], operator=operator)
    assert installed["success"], installed
    assert (installed_path / "SKILL.md").read_bytes() == staged_md
    assert (installed_path / "assets/icon.bin").read_bytes() == asset
    assert not draft_dir.exists()


async def test_cancelled_remote_fetch_removes_request_and_unpublished_draft(workspace_root, install_draft, monkeypatch, tmp_path):
    """文件暂存后取消，确认 Workspace 请求目录和未登记草稿都消失。"""
    loop = asyncio.get_running_loop()
    cleanup_started = asyncio.Event()
    release_cleanup = threading.Event()
    delete_path = Workspace.delete_authorized_path

    def pause_cleanup(workspace, path, **kwargs):
        """在请求目录清理前暂停实际 I/O，等待调用方取消。"""
        loop.call_soon_threadsafe(cleanup_started.set)
        assert release_cleanup.wait(timeout=10)
        return delete_path(workspace, path, **kwargs)

    async def fetch_skills(uid, request_id, source_url, names):
        """写入可暂存的远程包。"""
        request_dir = user_workspace_dir(uid) / ".remote-skills" / request_id
        source = request_dir / ".agents/skills/demo"
        source.mkdir(parents=True)
        (source / "SKILL.md").write_text("---\nname: demo\ndescription: Test\n---\n", encoding="utf-8")
        return ""

    monkeypatch.setattr(Workspace, "delete_authorized_path", pause_cleanup)
    drafts_dir = tmp_path / "runtime/skill_import_drafts"
    task = asyncio.create_task(install_draft(fetch_skills, ["demo"]))
    try:
        await asyncio.wait_for(cleanup_started.wait(), timeout=5)
        [draft_dir] = drafts_dir.iterdir()
        assert len(list(draft_dir.glob("items/*/SKILL.md"))) == 1
        assert not (draft_dir / "metadata.json").exists()
    finally:
        task.cancel()
        release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert list((workspace_root / ".remote-skills").iterdir()) == []
    assert list(drafts_dir.iterdir()) == []


async def test_cancelled_skill_install_waits_for_copy_before_cleanup(tmp_path, monkeypatch):
    """复制尚未创建目标时取消安装，线程退出后不能留下未登记的包。"""
    monkeypatch.setenv("YUXI_SKILL_DATA_DIR", str(tmp_path))
    source = tmp_path / "draft"
    source.mkdir()
    (source / "SKILL.md").write_text("---\nname: demo\ndescription: Test\n---\n", encoding="utf-8")
    started, finished = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    copy_snapshot = content.copy_skill_snapshot

    def delayed_copy(*args, **kwargs):
        """让取消请求发生在复制线程第一次写入之前。"""
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(timeout=5)
            return copy_snapshot(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(content, "copy_skill_snapshot", delayed_copy)
    async with AsyncSession() as db:
        task = asyncio.create_task(
            content.commit_skill_content(
                db,
                item=SimpleNamespace(slug="demo", source_type="remote", dir_path=None),
                operator=SimpleNamespace(uid=UID),
                expected_revision=None,
                source=source,
            )
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            task.cancel()
            await asyncio.wait({task}, timeout=0.1)
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(finished.wait(), timeout=5)
    assert not (tmp_path / "packages" / "demo").exists()


async def test_remote_request_setup_failure_removes_partial_directories(workspace_root, install_draft, monkeypatch, tmp_path):
    """请求目录已创建时，工作目录创建失败也会回收请求和草稿。"""
    create_directory = Workspace.create_authorized_directory

    def fail_workspace_creation(workspace, path, name, *, root):
        """在请求目录内的工作目录创建时注入失败。"""
        if name == "workspace":
            raise PermissionError("request workdir creation failed")
        return create_directory(workspace, path, name, root=root)

    async def fetch_skills(*_args):
        """工作目录创建失败后不进入 CLI。"""
        pytest.fail("CLI started without its request workdir")

    monkeypatch.setattr(Workspace, "create_authorized_directory", fail_workspace_creation)
    with pytest.raises(PermissionError, match="request workdir creation failed"):
        await install_draft(fetch_skills, ["demo"])

    assert list((workspace_root / ".remote-skills").iterdir()) == []
    assert list((tmp_path / "runtime/skill_import_drafts").iterdir()) == []


@pytest.mark.parametrize(
    ("limit", "maximum", "error"),
    [
        ("_MAX_REMOTE_SKILL_FILES", 1, "文件数超过限制"),
        ("_MAX_REMOTE_SKILL_ENTRIES", 1, "条目数超过限制"),
        ("_MAX_REMOTE_SKILL_DEPTH", 0, "嵌套层级超过限制"),
    ],
)
def test_remote_skill_copy_rejects_oversized_trees(workspace_root, monkeypatch, tmp_path, limit, maximum, error):
    """真实目录超出文件数、条目数或深度时不留半成品。"""
    source = workspace_root / SOURCE_DIR.lstrip("/")
    (source / "nested").mkdir(parents=True)
    (source / "SKILL.md").write_bytes(b"one")
    (source / "nested/asset.txt").write_bytes(b"two")
    monkeypatch.setattr(sandbox_skills, limit, maximum)
    target = tmp_path / "skill"

    with pytest.raises(ValueError, match=error):
        sandbox_skills._copy_skill_from_workspace(Workspace(UID), SOURCE_DIR, target)

    assert not target.exists()


def test_remote_skill_copy_limits_bytes_after_listing(workspace_root, monkeypatch, tmp_path):
    """文件列举后增长时，分块复制仍按剩余预算拒绝并清理目标。"""
    source = workspace_root / SOURCE_DIR.lstrip("/")
    source.mkdir(parents=True)
    (source / "SKILL.md").write_bytes(b"abc")
    asset = source / "resource.bin"
    asset.write_bytes(b"d")
    workspace = Workspace(UID)
    original_list = workspace.list_authorized_directory

    def list_then_grow(path, *, root):
        """保留真实清单并在列举后扩大文件。"""
        entries = original_list(path, root=root)
        asset.write_bytes(b"def")
        return entries

    monkeypatch.setattr(workspace, "list_authorized_directory", list_then_grow)
    monkeypatch.setattr(sandbox_skills, "_MAX_REMOTE_SKILL_BYTES", 5)
    target = tmp_path / "skill"

    with pytest.raises(ValueError, match="总大小超过限制"):
        sandbox_skills._copy_skill_from_workspace(workspace, SOURCE_DIR, target)

    assert not target.exists()


def test_remote_skill_copy_preserves_preexisting_target(workspace_root, tmp_path):
    """目标已存在时保留原内容。"""
    target = tmp_path / "skill"
    target.mkdir()
    marker = target / "existing.txt"
    marker.write_text("keep", encoding="utf-8")

    with pytest.raises(FileExistsError):
        sandbox_skills._copy_skill_from_workspace(Workspace(UID), SOURCE_DIR, target)

    assert marker.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("partial", [False, True], ids=["missing", "incomplete"])
async def test_unavailable_remote_file_only_retries_missing_packages(workspace_root, monkeypatch, tmp_path, partial):
    """新版 CLI 可能在落盘前因单包文件不可读而整批退出，已复制的包和单包失败都不重试。"""
    batches = []

    async def run(uid, path, *, payload, timeout):
        names = payload["operation"]["names"]
        batches.append(names)
        if names != ["missing"] or partial:
            folder = workspace_root / ".remote-skills" / path.rsplit("/", 1)[-1] / ".agents/skills" / names[0]
            folder.mkdir(parents=True)
            # 单包重试已写入根文件，但随后有附件下载失败。
            content = "---\nname: missing\ndescription: Incomplete\n---\n" if names == ["missing"] else names[0]
            (folder / "SKILL.md").write_text(content)
        if "missing" in names:
            return {"exit_code": 1, "truncated": False, "output": "[SKILLS_WELLKNOWN_FILE_FETCH_FAILED]"}
        return {"exit_code": 0, "truncated": False, "output": ""}

    client = SandboxClient()
    monkeypatch.setattr(client, "_submit", run)
    targets = {name: tmp_path / name for name in ["ready", "missing", "other"]}
    errors = await client.download_skills(UID, "https://example.com/collection", targets)
    assert list(errors) == ["missing"]
    assert errors["missing"] == "远端 Skill 文件不可用"
    assert not targets["missing"].exists()
    assert batches == [["ready", "missing", "other"], ["missing"], ["other"]]
    for name in ("ready", "other"):
        assert (targets[name] / "SKILL.md").read_text() == name
    assert not list((workspace_root / ".remote-skills").iterdir())
