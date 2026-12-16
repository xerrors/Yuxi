"""模板装配入口。扩展缺失时仍可启动普通浏览器。"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from browser_runtime import serve
from browser_view import browser_home


if __name__ == "__main__":
    os.umask(0o077)
    home = browser_home()
    try:
        from browser_abridge import extension_args, handle

        args = extension_args(home)
    except (ImportError, OSError, ValueError, KeyError):
        serve(home)
    else:
        serve(home, args=args, on_request=handle, ignore_default_args=["--disable-extensions"])
