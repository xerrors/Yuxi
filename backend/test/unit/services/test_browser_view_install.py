"""发行物覆盖层拒绝未知代码和歧义执行边界。"""

import runpy
from pathlib import Path

import pytest


@pytest.fixture
def installer():
    """读取实际构建入口。"""
    return runpy.run_path(str(Path(__file__).resolve().parents[4] / "docker/cube/install_browser_view.py"))


def test_reject_unknown_release_before_writing(installer, tmp_path):
    """未知发行物不产生半安装产物。"""
    launcher = tmp_path / "abridge-client-browser"
    launcher.write_text("unverified executable\n")
    with pytest.raises(ValueError, match="经过核验"):
        installer["install"](tmp_path)
    assert launcher.read_text() == "unverified executable\n"
    assert not (tmp_path / "adapter.py").exists()
    assert not (tmp_path / "browser_view.py").exists()


def test_reject_repeated_overlay(installer, tmp_path):
    """不允许在已修改发行物上累计覆盖。"""
    (tmp_path / "adapter.py").write_text("1\n")
    with pytest.raises(ValueError, match="原始发行物"):
        installer["install"](tmp_path)


@pytest.mark.parametrize("source", ["absent", "gate gate"])
def test_patch_requires_exactly_one_boundary(installer, source):
    """缺失或重复的执行边界均阻止构建。"""
    with pytest.raises(ValueError, match="结构不受支持"):
        installer["replace_once"](source, "gate", "guard")
