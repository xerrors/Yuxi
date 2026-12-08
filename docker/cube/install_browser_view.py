import hashlib
import json
import shutil
import sys
from pathlib import Path

LAUNCHER_SHA256 = "b75f17d21ecf03ed9573c2cdf3828a663b31d46bb2b0a114547c792057d17bed"
WORKER_SHA256 = "7e16815421d9256d2bd3c01aec930d86e2fbea06ff6930e6f23fcb879ba1965f"

# 交接闸门直接改写或调用的发行物边界：分发入口、执行入口、标签回收、拒绝回执与任务表访问器。
EXECUTION_BOUNDARY_MARKERS = (
    "var BrowserDeviceClient = class",
    "var BrowserBridge = class",
    "var TaskTabs = class",
    "  async dispatch(connection, message)",
    "  async dispatch(request)",
    "  removeOwned(tabId)",
    'this.result(connection, id2, "refused", {}, error62)',
    "  get tasks() {",
    "  get ownedTabs() {",
    "  async persistOwnership() {",
)


def verify_execution_boundary(compiled: str) -> None:
    """闸门依赖的每个边界必须唯一存在，升级发行物时不能静默失效。"""
    for marker in EXECUTION_BOUNDARY_MARKERS:
        if compiled.count(marker) != 1:
            raise ValueError("浏览器执行边界与已核验版本不一致")


def replace_once(source: str, old: str, new: str) -> str:
    """只替换已核验且唯一的发行物边界。"""
    if source.count(old) != 1:
        raise ValueError("aBridge 浏览器发行物结构不受支持")
    return source.replace(old, new, 1)


def install(installation: Path, assets: Path) -> None:
    """为固定发行物安装同一 Profile 的窗口显示和执行交接。"""
    launcher = installation / "abridge-client-browser"
    worker = installation / "extension/worker.js"
    if (installation / "window-view-v1").exists():
        raise ValueError("浏览器查看组件已经安装，请从原始发行物重新构建")
    for path, expected in ((launcher, LAUNCHER_SHA256), (worker, WORKER_SHA256)):
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(
                "浏览器查看组件仅支持经过核验的 aBridge 0.5.5 Linux 发行物"
            )
    if (
        json.loads((installation / "extension/manifest.json").read_text())["version"]
        != "0.5.5"
    ):
        raise ValueError("aBridge 扩展版本不受支持")

    code = launcher.read_text()
    code = replace_once(
        code,
        "        headless=True,",
        "        headless=False,\n        no_viewport=True,\n        env=dict(os.environ),",
    )
    code = replace_once(
        code, "        args=[", '        args=[\n            "--start-maximized",'
    )
    code = replace_once(
        code,
        "        context = None\n        try:\n            if foreground:",
        "        context = None\n"
        "        sys.path.insert(0, str(INSTALLATION))\n"
        "        from browser_view import start_display\n"
        "        display = start_display(home)\n"
        "        try:\n            if foreground:",
    )
    code = replace_once(
        code,
        '                                case "status":\n                                    pass',
        '                                case "handoff":\n'
        "                                    if context is None:\n"
        '                                        raise ValueError("browser is not running")\n'
        "                                    worker = next((item for item in context.service_workers\n"
        '                                                   if item.url.startswith("chrome-extension://")), None)\n'
        "                                    if worker is None:\n"
        '                                        raise ValueError("browser extension is not ready")\n'
        "                                    result = worker.evaluate(\n"
        '                                        "command => globalThis.yuxiBrowserControl(command)", message["command"]\n'
        "                                    )\n"
        '                                case "status":\n                                    pass',
    )
    code = replace_once(
        code,
        "                            result = describe(home, context)",
        '                            if message["action"] != "handoff":\n'
        "                                result = describe(home, context)",
    )
    code = replace_once(
        code,
        "        finally:\n            endpoint.unlink(missing_ok=True)",
        "        finally:\n            display.close()\n            endpoint.unlink(missing_ok=True)",
    )
    compiled = worker.read_text()
    verify_execution_boundary(compiled)
    compiled = replace_once(
        compiled,
        "this.chrome.tabs.create({ url: url2, active: false })",
        "this.chrome.tabs.create({ url: url2, active: true })",
    )
    compiled = replace_once(
        compiled,
        "this.chrome.tabs.update(session.tabId, { url: url2 })",
        "this.chrome.tabs.update(session.tabId, { url: url2, active: true })",
    )
    compiled = replace_once(
        compiled,
        "var client = new BrowserDeviceClient({ chrome, WebSocket });",
        "const handoffControl = installBrowserHandoff(BrowserDeviceClient, BrowserBridge, TaskTabs, chrome);\n"
        "var client = new BrowserDeviceClient({ chrome, WebSocket });\n"
        "globalThis.yuxiBrowserControl = (command) => handoffControl(client, command);",
    )
    compiled = (
        'import { installBrowserHandoff } from "./browser_handoff.mjs";\n' + compiled
    )
    compile(code, str(launcher), "exec")
    shutil.copyfile(assets / "browser_view.py", installation / "browser_view.py")
    shutil.copyfile(
        assets / "browser_handoff.mjs", installation / "extension/browser_handoff.mjs"
    )
    launcher.write_text(code)
    worker.write_text(compiled)
    (installation / "window-view-v1").write_text("1\n")


if __name__ == "__main__":
    install(Path(sys.argv[1]), Path(__file__).resolve().parent)
