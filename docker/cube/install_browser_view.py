"""为 Cube 原生 Chromium 安装可选的 aBridge 发行物适配。"""

import hashlib
import json
import sys
from pathlib import Path

LAUNCHER_SHA256 = "b75f17d21ecf03ed9573c2cdf3828a663b31d46bb2b0a114547c792057d17bed"
WORKER_SHA256 = "7e16815421d9256d2bd3c01aec930d86e2fbea06ff6930e6f23fcb879ba1965f"


def replace_once(source: str, old: str, new: str) -> str:
    """只替换已核验且唯一的发行物边界。"""
    if source.count(old) != 1:
        raise ValueError("aBridge 浏览器发行物结构不受支持")
    return source.replace(old, new, 1)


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

    code = launcher.read_text()
    start = code.index("def open_browser(")
    end = code.index("\n\ndef extension_request", start)
    prepare = code[start : code.index("    return playwright.chromium.launch_persistent_context", start)]
    prepare = replace_once(prepare, "def open_browser(playwright, home: Path, origin: str):", "def prepare_extension(home: Path, origin: str):")
    code = code[:start] + prepare + "    return extension\n" + code[end:]
    code = replace_once(
        code,
        '    current = context or open_browser(playwright, home, binding["browser_origin"])',
        '    if context is None:\n        raise ValueError("native Chromium context required")\n    current = context',
    )
    # 保留配对和设备回读函数，删除原 launcher 的进程生命周期入口。
    code = code[:code.index("\n\ndef serve(")].rstrip() + "\n"
    compile(code, "adapter.py", "exec")
    compiled = replace_once(
        worker.read_text(),
        "this.chrome.tabs.create({ url: url2, active: false })",
        "this.chrome.tabs.create({ url: url2, active: true })",
    )
    compiled = replace_once(
        compiled,
        "this.chrome.tabs.update(session.tabId, { url: url2 })",
        "this.chrome.tabs.update(session.tabId, { url: url2, active: true })",
    )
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


if __name__ == "__main__":
    install(Path(sys.argv[1]))
