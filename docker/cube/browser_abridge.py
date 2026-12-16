"""将 aBridge 的平台交接交给已有 Chromium，只有专用账号可访问此通道。"""

import json
import os
import sys
from pathlib import Path

BUNDLE = Path("/opt/yuxi-managed-browser")
MAX_MESSAGE = 8192


def adapter():
    """只从模板的只读发行目录加载官方适配器。"""
    if (BUNDLE / "adapter_api").read_text().strip() != "1":
        raise ValueError("unsupported browser adapter")
    sys.path.insert(0, str(BUNDLE))
    try:
        import abridge_browser

        return abridge_browser
    finally:
        sys.path.pop(0)


def extension_args(home):
    """已绑定时随浏览器恢复扩展。首次授权前无需服务地址或网络。"""
    client = adapter()
    binding = client.binding_for(home)
    if not binding:
        # 仅 Playwright 的进程内私有管道可加载扩展，不开放 CDP 端口。
        return ["--enable-unsafe-extension-debugging"]
    extension = client.prepare(home, binding["browser_origin"], foreground_tabs=True, allow_http=True)
    return [f"--disable-extensions-except={extension}", f"--load-extension={extension}"]


def handle(message, context, home):
    """先校验交接，再将模板中的扩展加载到当前窗口，不重启浏览器。"""
    client = adapter()
    binding = client.binding_for(home)
    if message == {"action": "status"}:
        return client.describe(home, context if binding else None)
    if message.get("action") != "start":
        raise ValueError("invalid action")
    handoff = message["handoff"]
    target = client.validate_handoff(home, handoff)
    if not binding:
        path = client.prepare(home, target["browser_origin"], foreground_tabs=True, allow_http=True)
        session = context.browser.new_browser_cdp_session()
        try:
            session.send("Extensions.loadUnpacked", {"path": str(path)})
        finally:
            session.detach()
    return client.activate(context, home, handoff)


def request(home, action):
    """只在授权或恢复时启动共享浏览器，查询离线状态不启动进程。"""
    from browser_runtime import call, start
    from browser_view import browser_ready

    message = {"action": action}
    client = adapter()
    if action == "start":
        raw = sys.stdin.buffer.readline(MAX_MESSAGE + 1)
        if len(raw) > MAX_MESSAGE:
            raise ValueError("handoff too large")
        handoff = json.loads(raw)
        client.validate_handoff(home, handoff)
        message["handoff"] = handoff
        start(home)
    elif action == "status" and not browser_ready(home):
        return client.describe(home)
    return call(home, message, 40 if action == "start" else 6)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from browser_view import browser_home

    os.umask(0o077)
    if sys.argv[1:] not in (["status"], ["start"]):
        sys.exit(1)
    try:
        print(json.dumps(request(browser_home(), sys.argv[1])))
    except Exception:
        sys.exit(1)
