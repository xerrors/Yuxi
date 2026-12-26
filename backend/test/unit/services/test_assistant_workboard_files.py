"""工作台读取的真实文件边界、卡片校验与日期区间。"""

import pytest

from yuxi.modules.assistant.workboard import files as assistant_workboard_files
from yuxi.modules.assistant.workboard.files import (
    read_workboard_file,
    read_workboard_files,
)
from yuxi.modules.assistant.workboard.parser import (
    WORKBOARD_FILE_MAX_BYTES,
    parse_workboard_document,
)
from yuxi.modules.workspace.paths import user_workspace_dir

pytestmark = pytest.mark.unit


@pytest.fixture
def workspace_root(tmp_path, monkeypatch):
    """用独立真实目录隔离工作台写入。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path / "users"))
    return user_workspace_dir("alice") / "agents/assistant"


def test_reads_valid_cards_alongside_damaged_and_oversize_files(workspace_root):
    """每个坏文件显示自己的诊断，其他事项与调用用户仍保持独立。"""
    tasks = workspace_root / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "prepare.md").write_text(
        "---\ntitle: 确认行程\nstatus: waiting\nnext: 等用户选择\ndue: 2027-01-05\n"
        'refs: ["github:Org/Repo#12", "task:trip"]\n---\n## 跟进记录\n',
        encoding="utf-8",
    )
    (tasks / "typo.md").write_text("---\ntitle: 漏掉下一步\nstatus: doing\n---\n", encoding="utf-8")
    (tasks / "oversize.md").write_bytes(b"X" * (WORKBOARD_FILE_MAX_BYTES + 1))

    [item], errors = read_workboard_files("alice")

    assert item["path"] == "agents/assistant/tasks/prepare.md"
    assert item["title"] == "确认行程"
    assert item["refs"] == ["github:org/repo#12", "task:trip"]
    assert item["body"] == "## 跟进记录\n"
    assert [(error["path"].rsplit("/", 1)[1], error["message"]) for error in errors] == [
        ("oversize.md", "文件超过 64 KiB"),
        ("typo.md", "缺少必填字段 next"),
    ]
    assert read_workboard_files("bob") == ([], [])
    [summary], summary_errors = read_workboard_files("alice", include_body=False)
    assert summary == {key: value for key, value in item.items() if key != "body"}
    assert summary_errors == errors


def test_directory_entry_limit_reports_incomplete_snapshot(workspace_root, monkeypatch):
    """超出扫描数量时不能把截断结果显示为完整目录。"""
    monkeypatch.setattr(assistant_workboard_files, "_MAX_DIRECTORY_ENTRIES", 2)
    tasks = workspace_root / "tasks"
    tasks.mkdir(parents=True)
    for item in ("a", "b", "c"):
        (tasks / f"{item}.md").write_text(f"---\ntitle: {item}\nstatus: done\n---\n", encoding="utf-8")

    items, [error] = read_workboard_files("alice")
    assert not items
    assert error == {"path": "agents/assistant/tasks", "message": "目录超过 2 项，无法完整读取"}


def test_directory_byte_limit_keeps_parsed_items_and_reports_truncation(workspace_root, monkeypatch):
    """总字节预算取自实际读取，已解析的卡片与截断一起返回。"""
    room = b"---\ntitle: Reserve room\nstatus: done\n---\n"
    monkeypatch.setattr(assistant_workboard_files, "_MAX_DIRECTORY_BYTES", len(room))
    tasks = workspace_root / "tasks"
    tasks.mkdir(parents=True)
    (tasks / "a.md").write_bytes(room)
    (tasks / "b.md").write_bytes(b"---\ntitle: Review\nstatus: done\n---\n")

    [item], [error] = read_workboard_files("alice")
    assert item["title"] == "Reserve room"
    assert error == {"path": "agents/assistant/tasks", "message": "已达本次目录读取容量，列表不完整"}


def test_parse_duplicate_fields_cannot_hide_an_earlier_value():
    """用户发现重复的状态，界面不会静默选用后写的值。"""
    with pytest.raises(ValueError, match="status.*重复"):
        parse_workboard_document("prepare", b"---\ntitle: Trip\nstatus: doing\nstatus: done\n---\n")


def test_parse_yaml_alias_cannot_expand_document():
    """Front Matter 的别名在展开前被拒绝。"""
    with pytest.raises(ValueError, match="锚点或别名"):
        parse_workboard_document("prepare", b"---\ntitle: &copy Trip\nstatus: doing\nnext: *copy\n---\n")


@pytest.mark.parametrize("ref", ["github:example.org/../secrets#1", "github:org/" + "r" * 180 + "#1"])
def test_invalid_github_ref_is_a_file_error(ref):
    """源文件沿用状态查询的 GitHub 引用合同，格式错误归属单条卡片。"""
    with pytest.raises(ValueError, match="refs GitHub 引用格式无效"):
        parse_workboard_document("prepare", f'---\ntitle: Trip\nstatus: done\nrefs: ["{ref}"]\n---\n'.encode())


@pytest.mark.parametrize("due", ["2027-02-29", "20270130", "2027-01-30T12:00:00Z"])
def test_due_requires_a_valid_date(due):
    """事项截至日期只接受有效的 YYYY-MM-DD。"""
    with pytest.raises(ValueError, match="due"):
        parse_workboard_document("trip", f"---\ntitle: Trip\nstatus: done\ndue: {due}\n---\n".encode())


def test_task_preserves_file_history_and_explicit_sources(workspace_root):
    """合法进展保留来源与行号，误写条目保留在正文中。"""
    tasks = workspace_root / "tasks"
    tasks.mkdir(parents=True)
    task = """---
title: 筹备分享会
status: done
progress: 旧摘要
refs: ["inbox:ordinary"]
---

## 资料

```markdown
## 进展
- 2026-12-12 20:10 | 此处只是写法示例。
```

## 进展

- 2026-12-12 09:10 | 原会场检修，已等用户决定。
  - 来源：inbox:room
  - 来源：input:sharing/confirmed
  - 来源：inbox:room
- 2026-13-12 12:00 | 日期误写待确认。
- 2026-12-12 09:10 | 更正：已收到用户决定。

## 验收

讲师与会场都已核实。
"""
    (tasks / "prepare.md").write_bytes(b"\xef\xbb\xbf" + task.replace("\n", "\r\n").encode())
    [item], [error] = read_workboard_files("alice")
    [latest, earlier] = item["timeline"]
    assert latest["line"] == task.splitlines().index("- 2026-12-12 09:10 | 更正：已收到用户决定。") + 1
    assert (item["progress"], item["progress_at"]) == ("更正：已收到用户决定。", "2026-12-12T09:10:00+08:00")
    assert earlier["sources"] == ["inbox:room", "input:sharing/confirmed"]
    assert "此处只是写法示例。" in item["body"] and "讲师与会场都已核实。" in item["body"]
    assert "日期误写待确认。" in item["body"] and earlier["text"] not in item["body"] and latest["text"] not in item["body"]
    assert error["path"] == item["path"] and error["readable"]
    assert error["line"] == task.splitlines().index("- 2026-13-12 12:00 | 日期误写待确认。") + 1


def test_invalid_timeline_source_preserves_content_and_legacy_summary():
    """无法校验的来源会阻止该条投影，旧摘要保留真实的时间未知状态。"""
    source = (
        "---\ntitle: 查车次\nstatus: done\nprogress: 正在复核\n---\n## 进展\n\n- 2026-12-12 09:10 | 待核查来源。\n  - 来源：inbox:../room\n"
    )
    item = parse_workboard_document("ticket", source.encode())
    assert not item["timeline"]
    assert item["progress"] == "正在复核" and item["progress_at"] is None
    assert item["body"] == source[source.index("## 进展") :]
    assert item["diagnostics"] == [{"line": 9, "message": "来源 关联格式无效：'inbox:../room'"}]


def test_task_directory_symlink_never_exposes_another_users_files(workspace_root):
    """通过合法卡片标识也无法读取链接目标。"""
    other_tasks = user_workspace_dir("bob") / "agents/assistant/tasks"
    other_tasks.mkdir(parents=True)
    (other_tasks / "trip.md").write_text("---\ntitle: Private\nstatus: done\n---\n", encoding="utf-8")
    workspace_root.mkdir(parents=True)
    (workspace_root / "tasks").symlink_to(other_tasks)

    items, [error] = read_workboard_files("alice")
    assert not items
    assert error["path"] == "agents/assistant/tasks"
    with pytest.raises(ValueError, match="无法读取"):
        read_workboard_file("alice", "trip")
    assert sorted(file.name for file in other_tasks.iterdir()) == ["trip.md"]
