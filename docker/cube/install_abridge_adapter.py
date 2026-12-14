"""校验 aBridge 原始发行目录，构建和旧 VM 升级共用同一兼容边界。"""

import importlib.metadata
import re
import sys
from pathlib import Path


def validate(installation: Path, playwright_version: str) -> None:
    """只接受 API 1 和唯一的 Playwright 精确版本声明，不执行发行包代码。"""
    for name in ("abridge-client-browser", "abridge_browser.py", "extension/manifest.json", "extension/connection.html"):
        if not (installation / name).is_file():
            raise ValueError(f"aBridge 浏览器发行物缺少 {name}")
    marker = installation / "adapter_api"
    if not marker.is_file() or marker.read_text().strip() != "1":
        raise ValueError("aBridge 浏览器发行物需要 adapter_api=1")
    declarations = [
        line.partition("#")[0].strip()
        for line in (installation / "requirements.txt").read_text().splitlines()
        if re.match(r"\s*playwright(?![\w.-])", line, re.IGNORECASE)
    ]
    if len(declarations) != 1 or not re.fullmatch(
        rf"playwright\s*==\s*{re.escape(playwright_version)}", declarations[0], re.IGNORECASE
    ):
        raise ValueError("当前环境的 Playwright 版本与发行物不一致")


if __name__ == "__main__":
    validate(Path(sys.argv[1]), importlib.metadata.version("playwright"))
