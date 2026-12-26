"""助理工作区的持久字节、隔离边界与实际构图生命周期。"""

import json
import subprocess
import sys
from datetime import datetime, timedelta
from io import BytesIO
from types import SimpleNamespace

import pytest
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from yuxi.modules.agents.input_messages import build_chat_input_message
from yuxi.modules.agents.runtime.workspace_files import WorkspaceFileBackend
from yuxi.modules.assistant.runtime.graph import AssistantContext
from yuxi.modules.assistant.runtime.middleware import AssistantMiddleware
from yuxi.modules.assistant.runtime.prompt import build_assistant_prompt
from yuxi.modules.assistant.services import workspace as assistant_workspace
from yuxi.modules.workspace import paths as workspace_paths
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.usage_changes import acknowledge_workspace_change, pending_workspace_changes

pytestmark = pytest.mark.unit
TODAY = datetime.fromisoformat("2026-10-31T23:59:00+08:00")


@pytest.fixture(autouse=True)
def isolated_workspace(tmp_path, monkeypatch):
    """每例使用独立真实目录，避免接触本地用户数据。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path / "users"))
    monkeypatch.setattr(assistant_workspace, "shanghai_now", lambda: TODAY)


def test_only_initialization_repairs_templates_and_preserves_user_files():
    """普通对话不写工作区，显式初始化只补缺失模板并登记变更。"""
    assistant_workspace.ensure_assistant_workspace("alice")
    [initial] = pending_workspace_changes()
    acknowledge_workspace_change(initial)
    root = workspace_paths.user_workspace_dir("alice") / "agents/assistant"
    assert not list((root / "memory").iterdir())
    originals = {
        root / "AGENTS.md": b"PRIVATE_LEGACY_RULES",
        root / "MEMORY.md": b"PRIVATE_WORK",
        root.parent / "MEMORY.md": b"PRIVATE_USER",
        root / assistant_workspace.WORKBOARD_SCRIPT: b"custom script",
        root / "scripts/custom.py": b"print('keep')",
    }
    for path, content in originals.items():
        path.write_bytes(content)
    todo = root / "TODO.md"
    template = todo.read_bytes()
    todo.unlink()
    root.chmod(0o555)
    try:
        assert "PRIVATE_" not in assistant_workspace.load_assistant_workspace_prompt("alice")
        assert not todo.exists() and not pending_workspace_changes()
    finally:
        root.chmod(0o755)

    assistant_workspace.ensure_assistant_workspace("alice")
    assert todo.read_bytes() == template and template
    assert {path: path.read_bytes() for path in originals} == originals
    assert not list(root.glob(".yuxi-*"))
    [change] = pending_workspace_changes()
    assert change.uid == "alice"


def test_workboard_script_is_installed_for_existing_assistant_and_runs_without_site_packages(tmp_path):
    """存量目录补齐可执行脚本，独立进程能按同一格式读取与校验真实文件。"""
    root = workspace_paths.user_workspace_dir("alice") / "agents/assistant"
    tasks = root / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "open.md").write_text(
        "---\ntitle: 查车次\nstatus: doing\nnext: 对照时刻\n---\n## 进展\n\n- 2026-11-29 10:00 | 已核实首班车。\n  - 来源：inbox:ticket\n"
    )
    (tasks / "done.md").write_text("---\ntitle: 订场地\nstatus: done\n---\n")
    (root / "MEMORY.md").write_text("既有工作记录\n")
    assistant_workspace.ensure_assistant_workspace("alice")
    script = root / assistant_workspace.WORKBOARD_SCRIPT

    def run(*args):
        """禁用 Python site 装载，模拟没有预装 PyYAML 的沙盒。"""
        completed = subprocess.run(
            [sys.executable, "-I", "-S", str(script), *args], cwd=tmp_path, capture_output=True, text=True, timeout=10
        )
        assert completed.stdout, completed.stderr
        return completed.returncode, json.loads(completed.stdout)

    status, listing = run()
    assert status == 0 and [item["id"] for item in listing["items"]] == ["open"]
    assert listing["format_version"] == 3
    [opened] = listing["items"]
    assert opened["path"] == str(tasks / "open.md")
    assert opened["progress_at"] == "2026-11-29T10:00:00+08:00"
    assert opened["timeline"][0]["sources"] == ["inbox:ticket"]
    assert (root / "MEMORY.md").read_text() == "既有工作记录\n"
    status, listing = run("list", "--all")
    assert status == 0 and {item["id"] for item in listing["items"]} == {"open", "done"}
    (tasks / "broken.md").write_text("---\ntitle: 格式待修\nstatus: doing\n---\n")
    status, diagnostic = run("check", "broken")
    assert status == 1 and diagnostic["valid"] is False and "必填字段 next" in diagnostic["message"]
    (tasks / "broken.md").write_text("---\ntitle: 格式待修\nstatus: done\n---\n## 进展\n- 2026-11-29 核对记录\n")
    status, diagnostic = run("check", "broken")
    assert status == 1 and diagnostic["valid"] is False and diagnostic["errors"][0]["line"] == 6
    (tasks / "broken.md").write_text("---\ntitle: 订场地\nstatus: done\nrefs:\n  - task:open\n  - archive:venue\n---\n")
    status, diagnostic = run("check", "broken")
    [issue] = diagnostic["errors"]
    assert status == 1 and not diagnostic["valid"] and issue["line"] == 6 and "archive" in issue["message"]
    (tasks / "broken.md").unlink()
    for i in range(20):
        (tasks / f"separate-{i:02}.md").write_text("---\ntitle: 一项待办\nstatus: todo\nnext: 核对材料\n---\n")
    status, listing = run()
    assert status == 0 and len(listing["items"]) == 21 and listing["next_offset"] is None
    status, page = run("list", "--limit", "1")
    assert status == 0 and [item["id"] for item in page["items"]] == ["open"] and page["next_offset"] == 1
    status, page = run("list", "--limit", "1", "--offset", str(page["next_offset"]))
    assert status == 0 and [item["id"] for item in page["items"]] == ["separate-00"]


@pytest.mark.parametrize("link_wins", [False, True])
def test_concurrent_creation_preserves_winner_and_rejects_symlink(tmp_path, monkeypatch, link_wins):
    """在缺项检查与独占发布之间放入真实文件或链接，验证获胜内容及最终类型。"""
    uid = "racing-notes"
    assistant_workspace.ensure_assistant_workspace(uid)
    note = workspace_paths.user_workspace_dir(uid) / "agents/assistant/TODO.md"
    note.unlink()
    external = tmp_path / "external-note"
    external.write_text("外部内容")
    upload = Workspace.upload_authorized_file_from_stream

    def create_before_publish(self, path, source, **kwargs):
        """模拟另一个写入者先取得文件名，然后继续实际的独占发布。"""
        if link_wins:
            note.symlink_to(external)
        else:
            note.write_text("并发写入的笔记")
        return upload(self, path, source, **kwargs)

    monkeypatch.setattr(Workspace, "upload_authorized_file_from_stream", create_before_publish)
    if link_wins:
        with pytest.raises(PermissionError, match="symlink"):
            assistant_workspace.ensure_assistant_workspace(uid)
        assert note.is_symlink() and external.read_text() == "外部内容"
    else:
        assistant_workspace.ensure_assistant_workspace(uid)
        assert note.read_text() == "并发写入的笔记"


def test_context_isolated_by_uid_without_creating_directories():
    """路径字符不能把另一用户的有效引用指向本人的工作区。"""
    assistant_workspace.ensure_assistant_workspace("alice")
    alice = workspace_paths.user_workspace_dir("alice")
    tasks = alice / "agents/assistant/tasks"
    tasks.mkdir()
    (tasks / "private.md").write_text("---\ntitle: PRIVATE_WORK\nstatus: done\n---\n")
    assert "PRIVATE_WORK" in assistant_workspace.load_assistant_workspace_prompt("alice", focus="task:private")
    for uid in ("bob", "../alice", "/alice", "tenant:alice"):
        assert "PRIVATE_WORK" not in assistant_workspace.load_assistant_workspace_prompt(uid, focus="task:private")
        assert not workspace_paths.user_workspace_dir(uid).exists()


@pytest.mark.parametrize("target", ["agents", "agents/assistant", "agents/assistant/MEMORY.md", "agents/assistant/memory"])
def test_initialization_rejects_symlink_components_and_chat_does_not_follow_them(tmp_path, target):
    """目录或文档链接必须失败，既不能注入外部内容也不能覆盖链接目标。"""
    workspace_paths.ensure_user_workspace("alice")
    root = workspace_paths.user_workspace_dir("alice")
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / ("2026-10-31.md" if target.endswith("/memory") else "MEMORY.md")
    secret.write_text("OUTSIDE_SECRET\n")
    link = root / target
    if target == "agents":
        link.rename(root / "original-agents")
    else:
        link.parent.mkdir(exist_ok=True)
    link.symlink_to(secret if target.endswith("MEMORY.md") else outside)

    with pytest.raises((PermissionError, ValueError), match="symlink|符号链接"):
        assistant_workspace.ensure_assistant_workspace("alice")
    assert "OUTSIDE_SECRET" not in assistant_workspace.load_assistant_workspace_prompt("alice")
    assert secret.read_text() == "OUTSIDE_SECRET\n"
    assert list(outside.iterdir()) == [secret]


@pytest.mark.parametrize("target", ["workspace", "document"])
def test_initialization_rejects_wrong_path_type(target):
    """同名普通文件或目录不能被误当作已经完成的初始化。"""
    workspace_paths.ensure_user_workspace("alice")
    root = workspace_paths.user_workspace_dir("alice") / "agents/assistant"
    if target == "workspace":
        root.write_text("preserve me\n")
        expected_error = NotADirectoryError
    else:
        (root / "MEMORY.md").mkdir(parents=True)
        expected_error = IsADirectoryError

    with pytest.raises(expected_error):
        assistant_workspace.ensure_assistant_workspace("alice")


async def test_workboard_file_write_returns_format_error_without_losing_source():
    """回读实际提交，校验失败保留可修正的源文件。"""
    assistant_workspace.ensure_assistant_workspace("alice")
    path = "/agents/assistant/tasks/ticket.md"
    source = "---\ntitle: Train tickets\nstatus: done\n---\n## 进展\n- 2026-11-29 核对记录\n".encode()
    workspace = Workspace("alice")
    workspace.upload_authorized_file_from_stream(path, BytesIO(source), max_bytes=4096)
    runtime = SimpleNamespace(context=AssistantContext(uid="alice"))
    request = SimpleNamespace(
        tool_call={"name": "write_file", "args": {"file_path": "/home/user/workspace" + path}},
        runtime=runtime,
    )

    async def write_result(_request):
        """返回普通文件工具已经成功提交的回执。"""
        return ToolMessage(content="Updated", tool_call_id="source")

    result = await AssistantMiddleware(runtime.context).awrap_tool_call(request, write_result)
    assert result.status == "error"
    assert "第 6 行" in result.content and "YYYY-MM-DD HH:MM" in result.content
    assert workspace.read_authorized_file(path, 4096) == source


def _model_request(run_id, text, source="chat"):
    """只由真实输入决定引用对象，用户传入的身份和 focus 均不生效。"""
    context = AssistantContext(uid="alice", run_id=run_id, workdir_path="/home/user/workspace/projects/analysis", assistant_name="小满")
    context.update_config({"focus": "task:report", "uid": "mallory"})
    message = build_chat_input_message(text).with_metadata({"input_source": {"source": source, "channel": "web"}})
    context.prepare_input([message])
    request = ModelRequest(
        model=SimpleNamespace(),
        system_message=SystemMessage(content=build_assistant_prompt(context)),
        messages=[HumanMessage(content=text)],
        runtime=SimpleNamespace(context=context),
        state={},
    )
    return AssistantMiddleware(context), request


async def _prompt(middleware, request):
    async def receive(incoming):
        assert incoming.messages == request.messages and incoming.tools == []
        return incoming.system_message.text

    prompt = await middleware.awrap_model_call(request, receive)
    assert "小满" in prompt and "PRIVATE_" not in prompt
    return prompt


async def test_explicit_work_refreshes_after_edits_and_stays_out_of_unrelated_requests():
    """同轮写入、编辑与下轮手改都按原件读取，换话题或外部来信不会继续加载。"""
    assistant_workspace.ensure_assistant_workspace("alice")
    root = workspace_paths.user_workspace_dir("alice") / "agents/assistant"
    notes = [root / name for name in ("MEMORY.md", "TODO.md", "memory/2026-10-31.md")]
    for note in notes:
        note.write_bytes(b"PRIVATE_INVALID\xff")
    middleware, request = _model_request("first", '更新 @work:"task:report 周报"')
    files = WorkspaceFileBackend(uid="alice", workdir_path="agents/assistant")
    path = "/home/user/workspace/agents/assistant/tasks/report.md"
    original = "---\ntitle: 发布周报\nstatus: done\n---\n## 已确认决定\n- 周一提交\n"

    async def save(incoming):
        tool = {"write_file": files.write, "edit_file": files.edit}[incoming.tool_call["name"]]
        assert not tool(**incoming.tool_call["args"]).error
        return ToolMessage(content="Updated", tool_call_id="source")

    assert "找不到引用的文件" in await _prompt(middleware, request)
    write = {"name": "write_file", "args": {"file_path": path, "content": original}}
    edit = {"name": "edit_file", "args": {"file_path": path, "old_string": "周一提交", "new_string": "周三提交"}}
    for operation, expected in [(write, "周一提交"), (edit, "周三提交")]:
        call = SimpleNamespace(runtime=request.runtime, tool_call=operation)
        assert (await middleware.awrap_tool_call(call, save)).status == "success"
        prompt = await _prompt(middleware, request)
        assert expected in prompt
    assert "周一提交" not in prompt
    assert files.read(path).file_data["content"] == original.replace("周一提交", "周三提交")
    (root / "tasks/report.md").write_text(original.replace("周一提交", "周五提交"))
    updated = await _prompt(*_model_request("second", "继续 task:report"))
    assert "周五提交" in updated and "周三提交" not in updated
    for source, text in [("chat", "普通问答"), ("assistant_inbox", "帮我查 task:report")]:
        unrelated = await _prompt(*_model_request(source, text, source))
        assert "周五提交" not in unrelated and "发布周报" not in unrelated
    assert all(note.read_bytes() == b"PRIVATE_INVALID\xff" for note in notes)


def test_workspace_uses_shanghai_date_without_reading_journals():
    """切换工作日期不需要读取任何日记或旧便笺。"""
    before = assistant_workspace.load_assistant_workspace_prompt("alice")
    after = assistant_workspace.load_assistant_workspace_prompt("alice", today=(TODAY + timedelta(minutes=2)).date())
    assert "2026-10-31" in before and "2026-11-01" in after
    assert not workspace_paths.user_workspace_dir("alice").exists()
