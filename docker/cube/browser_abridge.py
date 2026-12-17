"""aBridge 的持久绑定、授权交接校验和扩展准备。"""

import sys
from pathlib import Path

BUNDLE = Path("/opt/yuxi-managed-browser")


def adapter():
    """只从模板的只读发行目录加载官方适配器。"""
    sys.path.insert(0, str(BUNDLE))
    try:
        import abridge_browser

        return abridge_browser
    finally:
        sys.path.pop(0)


def validate_handoff(home, handoff):
    """授权和恢复都核对本机归属，未登记的设备必须收到新票据。"""
    client = adapter()
    target = client.validate_handoff(home, handoff)
    if not client.binding_for(home) and not handoff.get("bootstrap_token"):
        raise ValueError("missing bootstrap token")
    return target["browser_origin"]


def bound_origin(home):
    """只从本机持久绑定恢复扩展来源。"""
    binding = adapter().binding_for(home)
    return binding["browser_origin"] if binding else None


def extension_args(home, origin):
    """首次授权和恢复使用同一份扩展和启动参数。"""
    client = adapter()
    extension = client.prepare(home, origin, foreground_tabs=True, allow_http=True)
    return [f"--disable-extensions-except={extension}", f"--load-extension={extension}"]
