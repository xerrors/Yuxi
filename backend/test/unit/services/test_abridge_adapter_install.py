"""发行物校验只接受 adapter_api 1、唯一 Playwright 精确版本和完整文件，且全程只读。"""

import hashlib
import os
import runpy
import tarfile
from pathlib import Path

import pytest

PLAYWRIGHT = "1.64.0"
REQUIRED_FILES = ("abridge-client-browser", "abridge_browser.py", "extension/manifest.json", "extension/connection.html")
DEFAULT_REQUIREMENTS = f'playwright=={PLAYWRIGHT}\ntomli==2.2.1; python_version < "3.11"\n'


@pytest.fixture
def validate():
    """读取实际构建入口的校验函数。"""
    return runpy.run_path(str(Path(__file__).resolve().parents[4] / "docker/cube/install_abridge_adapter.py"))["validate"]


def build_installation(root: Path, *, adapter_api: str | None = "1\n", requirements: str = DEFAULT_REQUIREMENTS) -> Path:
    """生成只含校验所需普通文件的最小发行目录，不引入任何发行包代码。"""
    for name in REQUIRED_FILES:
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"placeholder for {name}\n")
    if adapter_api is not None:
        (root / "adapter_api").write_text(adapter_api)
    (root / "requirements.txt").write_text(requirements)
    return root


def snapshot(root: Path) -> dict[str, tuple[str, int]]:
    """记录目录内全部普通文件的内容摘要与修改时间，用于确认校验没有写入。"""
    return {
        str(path.relative_to(root)): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_extra_dependencies_do_not_change_the_release(validate, tmp_path):
    """发行包可以随附条件依赖，校验不得改写启动器和扩展。"""
    installation = build_installation(tmp_path, requirements=DEFAULT_REQUIREMENTS + "playwright-extra==1.0\n")
    before = snapshot(installation)
    validate(installation, PLAYWRIGHT)
    assert snapshot(installation) == before


@pytest.mark.parametrize("requirements", ["playwright==1.63.0", DEFAULT_REQUIREMENTS * 2, "playwright>=1.64.0", "tomli==2.2.1"])
def test_rejects_incompatible_playwright(validate, tmp_path, requirements):
    """镜像必须只有一个兼容的 Playwright 精确版本声明。"""
    with pytest.raises(ValueError, match="Playwright"):
        validate(build_installation(tmp_path, requirements=requirements), PLAYWRIGHT)


@pytest.mark.parametrize("adapter_api", ["2", None])
def test_rejects_unsupported_adapter_api(validate, tmp_path, adapter_api):
    """未知契约和旧版发行包都应在发布前失败。"""
    with pytest.raises(ValueError, match="adapter_api"):
        validate(build_installation(tmp_path, adapter_api=adapter_api), PLAYWRIGHT)


def test_rejects_incomplete_release(validate, tmp_path):
    """只有版本标记，缺少实际适配模块的包不可用。"""
    installation = build_installation(tmp_path)
    (installation / "abridge_browser.py").unlink()
    with pytest.raises(ValueError, match="abridge_browser"):
        validate(installation, PLAYWRIGHT)


def test_real_release_matches_contract(validate, tmp_path):
    """在显式提供的可信发行包上检查真实版本和文件布局。"""
    archive = os.environ.get("ABRIDGE_BROWSER_RELEASE")
    if not archive:
        pytest.skip("未提供本地发行包：ABRIDGE_BROWSER_RELEASE")
    with tarfile.open(archive) as package:
        package.extractall(tmp_path, filter="data")
    release = tmp_path / "abridge-client-browser"
    before = snapshot(release)
    validate(release, PLAYWRIGHT)
    assert snapshot(release) == before
