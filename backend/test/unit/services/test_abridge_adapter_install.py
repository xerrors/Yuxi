"""发行物覆盖层拒绝未知代码和歧义执行边界。"""

import ast
import hashlib
import os
import runpy
import tarfile
from pathlib import Path

import pytest


@pytest.fixture
def installer():
    """读取实际构建入口。"""
    return runpy.run_path(str(Path(__file__).resolve().parents[4] / "docker/cube/install_abridge_adapter.py"))


@pytest.fixture
def release(tmp_path):
    """只读显式提供的固定发行包，校验后仅复制安装所需的普通文件到临时目录。"""
    archive = os.environ.get("ABRIDGE_BROWSER_RELEASE")
    if not archive:
        pytest.skip("未提供本地 0.5.5 发行包：ABRIDGE_BROWSER_RELEASE")
    path = Path(archive)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == "295cace9b0facf9b7a169e90e543ea6fbab5507dfbb4268ddb756c733da84f38"
    with tarfile.open(path) as package:
        for name in ("abridge-client-browser", "extension/worker.js", "extension/manifest.json"):
            member = package.getmember("abridge-client-browser/" + name)
            assert member.isfile()
            target = tmp_path / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(package.extractfile(member).read())
    return tmp_path


def test_verified_release_installs_and_reads_back_runtime_interfaces(installer, release):
    """真实发行物成功生成可调用接口与 worker 改造；不导入或执行第三方代码。"""
    installer["install"](release)
    code = (release / "adapter.py").read_text()
    installer["validate_adapter"](code)
    functions = {node.name: node for node in ast.parse(code).body if isinstance(node, ast.FunctionDef)}
    assert {"binding_for", "valid_origin", "prepare_extension", "describe", "platform_binding", "activate"} <= functions.keys()
    assert not {"open_browser", "serve", "main", "request_service"} & functions.keys()
    assert [arg.arg for arg in functions["prepare_extension"].args.args] == ["home", "origin"]
    assert [arg.arg for arg in functions["activate"].args.kwonlyargs] == ["context", "token", "key"]
    assert (release / "abridge-client-browser").read_text() == (
        "#!/usr/bin/env python3\n"
        "import os\n"
        "import sys\n"
        "if sys.argv[1:] not in (['start'], ['status'], ['stop']):\n"
        "    sys.exit(2)\n"
        "os.execv(sys.executable, [sys.executable, '-I', '/opt/yuxi-browser/browser_runtime.py', 'bridge_' + sys.argv[1]])\n"
    )
    worker = (release / "extension/worker.js").read_text()
    assert worker.count("this.chrome.tabs.create({ url: url2, active: true })") == 1
    assert worker.count("this.chrome.tabs.update(session.tabId, { url: url2, active: true })") == 1


@pytest.mark.parametrize("defect", ["missing", "signature"])
def test_runtime_interface_guard_rejects_compilable_broken_adapter(installer, release, defect):
    """可编译仍不代表接口可用：缺失函数或关键字不兼容均必须拒绝。"""
    code = installer["build_adapter"]((release / "abridge-client-browser").read_text())
    tree = ast.parse(code)
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "activate")
    if defect == "missing":
        function.name = "renamed_activate"
    else:
        function.args.kwonlyargs[0].arg = "renamed_context"
    broken = ast.unparse(tree)
    compile(broken, "adapter.py", "exec")
    with pytest.raises(ValueError, match="activate"):
        installer["validate_adapter"](broken)


def test_validation_never_executes_third_party_code(installer, release):
    """顶层语句、注解和默认值均不会在静态验证时求值。"""
    code = installer["build_adapter"]((release / "abridge-client-browser").read_text())
    tree = ast.parse(code)
    tree.body.insert(0, ast.parse("raise RuntimeError('must not execute')").body[0])
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "describe")
    function.args.defaults[0] = ast.parse("forbidden_default()", mode="eval").body
    function.returns = ast.parse("forbidden_annotation()", mode="eval").body
    installer["validate_adapter"](ast.unparse(tree))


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
