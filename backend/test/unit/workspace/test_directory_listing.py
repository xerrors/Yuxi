"""授权目录枚举保持有界，并容忍快照期间的并发删除。"""

import os
from pathlib import Path

import pytest

from yuxi.modules.workspace import filesystem
from yuxi.modules.workspace.errors import FileTransferLimitError


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """创建隔离的真实 Workspace 目录。"""
    root = tmp_path / "workspace"
    directory = root / "projects/demo"
    directory.mkdir(parents=True)
    monkeypatch.setattr(filesystem, "user_workspace_dir", lambda _uid: root)
    return filesystem.Workspace("user-1"), directory


def test_list_authorized_directory_returns_sorted_regular_entries(workspace):
    instance, directory = workspace
    (directory / "Beta").mkdir()
    (directory / "alpha.txt").write_text("alpha", encoding="utf-8")
    (directory / "link.txt").symlink_to(directory / "alpha.txt")

    entries = instance.list_authorized_directory("/projects/demo", root="/projects/demo")

    assert [entry["name"] for entry in entries] == ["alpha.txt", "Beta"]
    assert entries[0]["is_dir"] is False
    assert entries[1]["is_dir"] is True


def test_list_authorized_directory_allows_limit_and_rejects_extra_entries(workspace):
    instance, directory = workspace
    for name in ("a.txt", "b.txt", "c.txt"):
        (directory / name).write_text(name, encoding="utf-8")

    assert len(instance.list_authorized_directory("/projects/demo", root="/projects/demo", max_entries=3)) == 3
    with pytest.raises(FileTransferLimitError, match="directory exceeds entry limit"):
        instance.list_authorized_directory("/projects/demo", root="/projects/demo", max_entries=2)


def test_list_authorized_directory_skips_entry_removed_during_snapshot(workspace, monkeypatch):
    instance, directory = workspace
    kept = directory / "kept.txt"
    kept.write_text("kept", encoding="utf-8")

    class Entry:
        def __init__(self, name: str, item_stat=None):
            self.name = name
            self.item_stat = item_stat

        def stat(self, *, follow_symlinks: bool):
            assert follow_symlinks is False
            if self.item_stat is None:
                raise FileNotFoundError(self.name)
            return self.item_stat

    class Snapshot:
        def __enter__(self):
            return iter((Entry("removed.txt"), Entry("kept.txt", os.stat(kept))))

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(filesystem.os, "scandir", lambda _fd: Snapshot())

    entries = instance.list_authorized_directory("/projects/demo", root="/projects/demo")

    assert [entry["name"] for entry in entries] == ["kept.txt"]
