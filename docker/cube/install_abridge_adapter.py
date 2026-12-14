"""将固定 aBridge launcher/worker 改造为 Cube 原生 Chromium 的可选适配器。"""

import ast
import hashlib
import json
import sys
from inspect import Parameter, Signature
from pathlib import Path

# 客户端与 worker 取自信文档固定的公开提交 8dcac0e5ed439cd9db139c0d6de0ad55b643b029 构建产物，而非官方 0.5.5 tar。
LAUNCHER_SHA256 = "acc57694eca759c96fdb99eac2c0daa1a8c235728f8e817a15ea2597270c00ec"
WORKER_SHA256 = "6b37e38c2a47adcb4f65cff19d9493d6f4f339b4af2db7edc0fe9d3fc4d3f89c"


def install(installation: Path) -> None:
    """复用发行物的配对逻辑，Chromium 始终由 Cube 原生进程启动。"""
    launcher = installation / "abridge-client-browser"
    worker = installation / "extension/worker.js"
    if (installation / "adapter.py").exists():
        raise ValueError("请从原始发行物重新安装 aBridge 浏览器适配器")
    for path, expected in ((launcher, LAUNCHER_SHA256), (worker, WORKER_SHA256)):
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError("浏览器适配器仅支持经过核验的 aBridge 0.5.5 Linux 发行物")
    if json.loads((installation / "extension/manifest.json").read_text())["version"] != "0.5.5":
        raise ValueError("aBridge 扩展版本不受支持")

    code = build_adapter(launcher.read_text())
    compiled = patch_worker_active_tab(worker.read_text())
    (installation / "adapter.py").write_text(code)
    worker.write_text(compiled)
    launcher.write_text(
        "#!/usr/bin/env python3\n"
        "import os\n"
        "import sys\n"
        "if sys.argv[1:] not in (['start'], ['status'], ['stop']):\n"
        "    sys.exit(2)\n"
        "os.execv(sys.executable, [sys.executable, '-I', '/opt/yuxi-browser/browser_runtime.py', 'bridge_' + sys.argv[1]])\n"
    )


def build_adapter(code: str) -> str:
    """保留配对和设备回读，移除第三方 Chromium 与进程生命周期入口。"""
    start = code.index("def open_browser(")
    end = code.index("\n\ndef extension_request", start)
    prepare = code[start : code.index("    return playwright.chromium.launch_persistent_context", start)]
    prepare = replace_once(
        prepare,
        "def open_browser(playwright, home: Path, origin: str):",
        "def prepare_extension(home: Path, origin: str):",
    )
    code = code[:start] + prepare + "    return extension\n" + code[end:]
    code = replace_once(
        code,
        '    current = context or open_browser(playwright, home, binding["browser_origin"])',
        '    if context is None:\n        raise ValueError("native Chromium context required")\n    current = context',
    )
    # 保留配对和设备回读函数，删除原 launcher 的进程生命周期入口。
    code = code[: code.index("\n\ndef serve(")].rstrip() + "\n"
    validate_adapter(code)
    return code


def validate_adapter(code: str) -> None:
    """仅编译和读取 AST 形参，绝不执行第三方导入、默认值或函数体。"""
    compile(code, "adapter.py", "exec")
    functions = {node.name: node for node in ast.parse(code).body if isinstance(node, ast.FunctionDef)}
    # 与 browser_runtime 的实际同步调用一致；describe 同时支持离线与在线回读。
    calls = [
        ("binding_for", 1, ()),
        ("valid_origin", 1, ("allow_http",)),
        ("prepare_extension", 2, ()),
        ("describe", 1, ()),
        ("describe", 2, ()),
        ("platform_binding", 1, ()),
        ("activate", 3, ("context", "token")),
    ]
    for name, count, keywords in calls:
        function = functions.get(name)
        if function is None or function.decorator_list:
            raise ValueError(f"aBridge adapter 缺少同步接口：{name}")
        args = function.args
        positional = args.posonlyargs + args.args
        defaults = [None] * (len(positional) - len(args.defaults)) + args.defaults
        parameters = []
        for index, (arg, default) in enumerate(zip(positional, defaults)):
            kind = Parameter.POSITIONAL_ONLY if index < len(args.posonlyargs) else Parameter.POSITIONAL_OR_KEYWORD
            parameters.append(Parameter(arg.arg, kind, default=Parameter.empty if default is None else Ellipsis))
        if args.vararg:
            parameters.append(Parameter(args.vararg.arg, Parameter.VAR_POSITIONAL))
        for arg, default in zip(args.kwonlyargs, args.kw_defaults):
            parameters.append(Parameter(arg.arg, Parameter.KEYWORD_ONLY, default=Parameter.empty if default is None else Ellipsis))
        if args.kwarg:
            parameters.append(Parameter(args.kwarg.arg, Parameter.VAR_KEYWORD))
        try:
            Signature(parameters).bind(*([None] * count), **dict.fromkeys(keywords))
        except TypeError as exc:
            raise ValueError(f"aBridge adapter 接口形参不兼容：{name}") from exc


def patch_worker_active_tab(source: str) -> str:
    """让自动化创建或导航的标签成为可见活动页，不改变 worker 的其它行为。"""
    source = replace_once(
        source,
        "this.chrome.tabs.create({ url: url2, active: false })",
        "this.chrome.tabs.create({ url: url2, active: true })",
    )
    return replace_once(
        source,
        "this.chrome.tabs.update(session.tabId, { url: url2 })",
        "this.chrome.tabs.update(session.tabId, { url: url2, active: true })",
    )


def replace_once(source: str, old: str, new: str) -> str:
    """只替换已核验且唯一的发行物边界。"""
    if source.count(old) != 1:
        raise ValueError("aBridge 浏览器发行物结构不受支持")
    return source.replace(old, new, 1)


if __name__ == "__main__":
    install(Path(sys.argv[1]))
