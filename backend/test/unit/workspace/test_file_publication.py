"""网页、记忆和宿主文件入口应共享同一条发布边界。"""

import os

import pytest

from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.paths import user_workspace_dir
from yuxi.shared.errors import StateConflictError


@pytest.mark.parametrize("other", ["inplace", "delete", "replace"])
def test_versioned_save_excludes_conflicting_host_mutations(tmp_path, monkeypatch, other):
    """在版本核对与发布之间插入另一项宿主操作，不允许两边都报告成功。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    root = user_workspace_dir("editor")
    root.mkdir(parents=True)
    target = root / "note.txt"
    target.write_bytes(b"old")
    editor, peer = Workspace("editor"), Workspace("editor")

    def concurrent_write():
        with pytest.raises(StateConflictError):
            if other == "inplace":
                peer.write_authorized_file("/note.txt", b"other")
            elif other == "delete":
                peer.delete_authorized_path("/note.txt", root="/")
            else:
                peer.replace_authorized_file("/note.txt", b"other")

    editor.replace_authorized_file("/note.txt", b"new", expected_content=b"old", before_publish=concurrent_write)
    assert target.read_bytes() == b"new"
    assert list(root.iterdir()) == [target]


@pytest.mark.parametrize("replace", [False, True])
def test_versioned_save_rechecks_external_change(tmp_path, monkeypatch, replace):
    """未参与宿主锁的外部编辑若已被观察到，也要放弃旧保存。"""
    monkeypatch.setenv("YUXI_USER_DATA_DIR", str(tmp_path))
    root = user_workspace_dir("editor")
    root.mkdir(parents=True)
    target = root / "note.txt"
    target.write_bytes(b"old")

    def external_write():
        if replace:
            updated = root / "updated.txt"
            updated.write_bytes(b"new")
            os.replace(updated, target)
        else:
            target.write_bytes(b"external")

    with pytest.raises(StateConflictError):
        Workspace("editor").replace_authorized_file("/note.txt", b"stale", expected_content=b"old", before_publish=external_write)
    assert target.read_bytes() == (b"new" if replace else b"external")
    assert list(root.iterdir()) == [target]
