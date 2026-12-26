"""GitHub 仓库及 Issue/PR 编号的本地标识文法。"""

import re


def normalize_repository(value: str) -> str:
    """校验 owner/name，并规范 GitHub 不区分大小写的仓库标识。"""
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", value) or value.split("/")[1] in {".", ".."}:
        raise ValueError("仓库须使用 owner/name 格式")
    return value.lower()


def github_reference(ref: str) -> tuple[str, int]:
    """解析限定的 GitHub 引用并规范化仓库名。"""
    if not isinstance(ref, str) or len(ref) > 180:
        raise ValueError("GitHub 引用须使用 github:owner/repo#编号")
    match = re.fullmatch(r"github:([^#]+)#([1-9][0-9]{0,18})", ref)
    if match is None or int(match[2]) > 2**63 - 1:
        raise ValueError("GitHub 引用须使用 github:owner/repo#编号")
    return normalize_repository(match[1]), int(match[2])
