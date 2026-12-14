"""Cube 模板和旧 VM 使用相同的 aBridge 客户端依赖约束。"""

import runpy

import pytest

from test.unit.config._shared import project_root


@pytest.fixture
def validate():
    """从当前工作树加载与镜像构建相同的校验入口。"""
    return runpy.run_path(str(project_root() / "docker/cube/check_abridge_client.py"))["validate"]


@pytest.fixture
def bundle(tmp_path):
    """准备无可执行代码的客户端目录。"""
    (tmp_path / "extension").mkdir()
    for name in ("abridge-client-browser", "extension/manifest.json", "extension/connection.html"):
        (tmp_path / name).touch()
    (tmp_path / "abridge-client-browser").chmod(0o755)
    return tmp_path


@pytest.mark.parametrize("extra", ["", 'tomli==2.2.1; python_version < "3.11"\n'])
def test_accepts_compatible_client(validate, bundle, extra):
    """旧包与带低版本 Python 回退依赖的新包都可以安装。"""
    (bundle / "requirements.txt").write_text("playwright==1.64.0\n" + extra)
    if extra:
        for name in ("adapter_api", "abridge_browser.py", "abridge_connect.py"):
            (bundle / name).touch()
    validate(bundle, "1.64.0")


def test_rejects_incomplete_adapter(validate, bundle):
    """带适配器版本标记的新版包不能缺少启动时导入的模块。"""
    (bundle / "requirements.txt").write_text("playwright==1.64.0")
    (bundle / "adapter_api").write_text("1")
    (bundle / "abridge_browser.py").touch()
    with pytest.raises(ValueError, match="abridge_connect.py"):
        validate(bundle, "1.64.0")


@pytest.mark.parametrize(
    "requirements",
    ["playwright==1.63.0", "playwright>=1.64.0", "playwright==1.64.0\nplaywright==1.64.0", "playwright==1.64.0\ntomli==2.2.1"],
)
def test_rejects_incompatible_client(validate, bundle, requirements):
    """拒绝版本不符、重复声明和 Cube 未提供的额外依赖。"""
    (bundle / "requirements.txt").write_text(requirements)
    with pytest.raises(ValueError, match="Playwright"):
        validate(bundle, "1.64.0")


def test_rejects_incomplete_extension(validate, bundle):
    """旧 VM 和新模板都不能安装缺少连接页面的扩展。"""
    (bundle / "requirements.txt").write_text("playwright==1.64.0")
    (bundle / "extension/connection.html").unlink()
    with pytest.raises(ValueError, match="extension/connection.html"):
        validate(bundle, "1.64.0")


def test_rejects_non_executable_launcher(validate, bundle):
    """没有执行位的启动器经 chmod a+rX 后仍无法通过 Runner 安装检查。"""
    (bundle / "requirements.txt").write_text("playwright==1.64.0")
    (bundle / "abridge-client-browser").chmod(0o644)
    with pytest.raises(ValueError, match="执行"):
        validate(bundle, "1.64.0")
