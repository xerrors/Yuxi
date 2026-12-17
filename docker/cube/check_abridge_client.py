"""Cube 模板的 aBridge 发行包检查。"""

import importlib.metadata
import re
import sys
from pathlib import Path


def validate(bundle: Path, playwright_version: str) -> None:
    """只接受当前 Cube 能满足的依赖，不执行发行包代码或安装额外软件。"""
    for name in ("adapter_api", "abridge_browser.py", "abridge_connect.py", "extension/manifest.json", "extension/connection.html"):
        if not (bundle / name).is_file():
            raise ValueError(f"aBridge 浏览器发行物缺少 {name}")
    if (bundle / "adapter_api").read_text().strip() != "1":
        raise ValueError("aBridge 浏览器适配器版本不匹配")

    required = []
    for line in (bundle / "requirements.txt").read_text().splitlines():
        requirement = line.partition("#")[0].strip()
        if not requirement:
            continue
        # Cube 使用 Python 3.13，自带 tomllib。旧版 Python 的回退依赖不参与版本比较。
        if sys.version_info >= (3, 11) and re.fullmatch(
            r'tomli==[0-9.]+;\s*python_version\s*<\s*"3\.11"', requirement
        ):
            continue
        required.append(requirement)
    if required != [f"playwright=={playwright_version}"]:
        raise ValueError(
            "发行物需要唯一且匹配的 Playwright 固定版本，不能有其他生效的依赖"
        )


if __name__ == "__main__":
    validate(Path(sys.argv[1]), importlib.metadata.version("playwright"))
