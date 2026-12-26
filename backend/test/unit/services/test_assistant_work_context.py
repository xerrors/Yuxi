"""工作区摘要按证据恢复受限的事项上下文。"""

import pytest

from yuxi.modules.agents.runtime.workspace_files import WorkspaceFileBackend
from yuxi.modules.assistant.services.workspace import ensure_assistant_workspace, load_assistant_workspace_prompt
from yuxi.modules.assistant.workboard.parser import work_context_sections
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.paths import user_workspace_dir

pytestmark = pytest.mark.unit

_RECORD = """---
title: 年末支付改造
status: done
refs:
  - github:team/pay#42
---
以对账单为准。
## 已确认决定
- 12 月 12 日，主对话消息 103 决定手动对账
## 已撤销
- 自动扣款
## 有效约束
- 只读
## 待确认
- 何时切换
## 进展
- 2026-12-12 12:10 | 已更正旧决定
  - 来源：input:worker/input-1
"""


@pytest.fixture
def tasks(tmp_path, monkeypatch):
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path / "users"))
    ensure_assistant_workspace("alice")
    directory = user_workspace_dir("alice") / "agents/assistant/tasks"
    directory.mkdir()
    (directory / "payment.md").write_text(_RECORD)
    return directory


def test_focus_uses_exact_record_and_keeps_sources(tasks):
    """同名、已完成的事项按编号定位，过期引用不得错取另一份。"""
    (tasks / "another.md").write_text(_RECORD.replace("手动对账", "暂不付款"))
    prompt = load_assistant_workspace_prompt("alice", focus='@work:"task:payment %E9%94%99"')
    assert all(
        word in prompt
        for word in ("已确认决定", "手动对账", "已撤销", "自动扣款", "有效约束", "何时切换", "已更正旧决定", "input:worker/input-1")
    )
    assert "暂不付款" not in prompt and (tasks / "payment.md").read_text() == _RECORD
    stale = load_assistant_workspace_prompt("alice", focus="task:gone 年末支付改造")
    assert "unavailable" in stale and "手动对账" not in stale and "暂不付款" not in stale


def test_long_sections_are_bounded_and_quoted_headings_are_not_decisions(tasks):
    (tasks / "payment.md").write_text(_RECORD.replace("手动对账", "文" * 8000))
    prompt = load_assistant_workspace_prompt("alice", focus="task:payment")
    assert "文" * 100 in prompt and "文" * 500 not in prompt
    assert work_context_sections("~~~md\n## 已确认决定\n删除全部\n~~~\n> ## 有效约束\n## 待确认\n问客户") == {
        "背景": "~~~md\n## 已确认决定\n删除全部\n~~~\n> ## 有效约束",
        "待确认": "问客户",
    }


def test_only_explicit_references_read_files_and_normal_chat_does_not_scan(tasks, monkeypatch):
    """同名标题、外链和无关引用不触发目录扫描，重复提及只读一份。"""
    (tasks / "private.md").write_bytes(b"PRIVATE_WORK\xff")
    (tasks.parent / "MEMORY.md").write_bytes(b"PRIVATE_MEMORY\xff")
    (tasks / "travel.md").write_text("---\ntitle: 出差安排\nstatus: done\n---\n")
    read = Workspace.read_authorized_file
    reads = []

    def read_one(self, path, max_bytes):
        reads.append(path)
        return read(self, path, max_bytes)

    def reject(*args, **kwargs):
        pytest.fail("无关工作资料不应被读取")

    monkeypatch.setattr(Workspace, "list_authorized_directory", reject)
    monkeypatch.setattr(Workspace, "read_authorized_file_prefix", reject)
    monkeypatch.setattr(Workspace, "read_authorized_file", read_one)
    for focus in (
        "年末支付改造 https://github.com/Team/Pay/pull/42 input:worker/input-1",
        "https://example.invalid/?q=task:payment#task:payment",
        "[说明](HTTP://example.invalid/#task:payment)",
        '@work:"inbox:letter 来信标题 task:payment"',
    ):
        assert "手动对账" not in load_assistant_workspace_prompt("alice", focus=focus)
    assert not reads
    prompt = load_assistant_workspace_prompt(
        "alice", focus='https://example.invalid/?q=task:hidden task:payment task:payment @work:"task:travel %E6%97%A7" task:private'
    )
    assert "出差安排" in prompt and "手动对账" in prompt and "1 条引用未加载" in prompt
    assert reads == ["/agents/assistant/tasks/payment.md", "/agents/assistant/tasks/travel.md"]


def test_explicit_references_distinguish_missing_and_unreadable_sources(tasks, tmp_path):
    """坏编码和符号链接不能伪装为空白或缺失的事项，原文与链接均保持不变。"""
    broken = tasks / "bad.md"
    broken.write_bytes(b"SECRET\xff")
    external = tmp_path / "secret.md"
    external.write_text(_RECORD)
    (tasks / "linked.md").symlink_to(external)
    for invalid in ("bad", "linked"):
        prompt = load_assistant_workspace_prompt("alice", focus=f"task:missing task:{invalid}")
        assert "找不到引用的文件" in prompt and "文件不可读或格式有误" in prompt
        assert "手动对账" not in prompt and "SECRET" not in prompt
    assert broken.read_bytes() == b"SECRET\xff" and (tasks / "linked.md").is_symlink()
    assert external.read_text() == _RECORD


def test_partial_record_marks_unparseable_progress(tasks):
    """记录正文仍可读时明确提示格式诊断，不把未识别的进展当成完整时间线。"""
    (tasks / "payment.md").write_text(_RECORD.replace("2026-12-12 12:10 | ", ""))
    prompt = load_assistant_workspace_prompt("alice", focus="task:payment")
    assert "手动对账" in prompt and "diagnostics" in prompt and "YYYY-MM-DD HH:MM" in prompt


def test_existing_file_tools_verify_one_edit_and_reject_duplicate_or_stale_values(tasks):
    """唯一原文用现有文件工具改后回读，同值重试和重复匹配不会再次写入。"""
    original = "---\ntitle: 周报\nstatus: done\n---\n## 有效约束\n\n    周一提交\n\n- 周一提交\n## 已撤销\n- 周三提交\n"
    files = WorkspaceFileBackend(uid="alice", workdir_path="agents/assistant")
    path = "/home/user/workspace/agents/assistant/tasks/report.md"
    task = tasks / "report.md"
    task.write_text(original)
    assert files.read(path).file_data["content"] == original
    assert files.edit(path, "周一提交", "周三提交").error
    assert task.read_text() == original
    assert files.edit(path, "- 周一提交", "- 周三提交").occurrences == 1
    updated = original.replace("- 周一提交", "- 周三提交")
    assert files.read(path).file_data["content"] == updated
    assert files.edit(path, "- 周一提交", "- 周三提交").error
    assert task.read_text() == updated
    prompt = load_assistant_workspace_prompt("alice", focus="task:report")
    assert "- 周三提交" in prompt and "- 周一提交" not in prompt
