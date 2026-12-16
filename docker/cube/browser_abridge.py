"""将 aBridge 的平台交接交给已有 Chromium，只有专用账号可访问此通道。"""

import json
import os
import sys
from pathlib import Path

BUNDLE = Path("/opt/yuxi-managed-browser")
MAX_MESSAGE = 8192


def adapter():
    """只从模板的只读发行目录加载官方适配器。"""
    sys.path.insert(0, str(BUNDLE))
    try:
        import abridge_browser

        return abridge_browser
    finally:
        sys.path.pop(0)


def extension_args(home, origin=None):
    """未登记时启动普通 Chromium，首次授权和恢复统一在启动时加载扩展。"""
    client = adapter()
    if not origin:
        binding = client.binding_for(home)
        if not binding:
            return []
        origin = binding["browser_origin"]
    extension = client.prepare(home, origin, foreground_tabs=True, allow_http=True)
    return [f"--disable-extensions-except={extension}", f"--load-extension={extension}"]


def request(home, action):
    """只在授权或恢复时启动共享浏览器，查询离线状态不启动进程。"""
    from browser_runtime import browser_ready, call, start

    message = {"action": "binding" if action == "status" else action}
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
    return call(home, message, 65 if action == "start" else 6)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from browser_runtime import browser_home

    os.umask(0o077)
    if sys.argv[1:] not in (["status"], ["start"]):
        sys.exit(1)
    try:
        print(json.dumps(request(browser_home(), sys.argv[1])))
    except Exception:
        sys.exit(1)
