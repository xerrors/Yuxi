"""助理沙盒中的工作台显示与校验命令。"""

import argparse
import json
import os
import stat
import sys
from pathlib import Path

from yuxi.modules.assistant.workboard.parser import (
    OPEN_TASK_STATUSES,
    WORKBOARD_FILE_MAX_BYTES,
    WORKBOARD_FORMAT_VERSION,
    parse_workboard_document,
    workboard_path,
)

_DIRECTORY_ENTRIES = 4096
_DIRECTORY_BYTES = 8 * 1024 * 1024
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def main() -> int:
    """在脚本所在助理目录执行纯文件操作，显式报告失败与部分结果。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"工作台文件格式 {WORKBOARD_FORMAT_VERSION}")
    modes = parser.add_subparsers(dest="mode")
    tasks = modes.add_parser("list", help="列出事项，默认只列未结束的记录")
    tasks.add_argument("--all", action="store_true", help="包含已结束的记录")
    tasks.add_argument("--limit", type=_limit, help="限制返回条数，默认返回全部")
    tasks.add_argument("--offset", type=_offset, default=0, help="使用上次 next_offset 继续读取")
    check = modes.add_parser("check", help="校验一个已保存的记录")
    check.add_argument("id", help="稳定文件 ID，不含 .md 后缀")
    args = parser.parse_args(sys.argv[1:] or ["list"])
    root = Path(sys.argv[0]).resolve().parent.parent

    try:
        if args.mode == "check":
            workboard_path(args.id)
            path = root / "tasks" / f"{args.id}.md"
            fd = os.open(root / "tasks", _DIRECTORY_FLAGS)
            try:
                content = _read(fd, path.name, WORKBOARD_FILE_MAX_BYTES)
                item = parse_workboard_document(args.id, content)
            finally:
                os.close(fd)
            errors = [{"path": str(path), **diagnostic} for diagnostic in item["diagnostics"]]
            result = {"valid": not errors, "path": str(path), "errors": errors}
        else:
            result = _list(root, args)
    except (OSError, ValueError, OverflowError) as exc:
        result = {"valid": False, "message": str(exc)}

    print(json.dumps({"format_version": WORKBOARD_FORMAT_VERSION, **result}, ensure_ascii=False))
    return 1 if result.get("valid") is False or result.get("errors") else 0


def _list(root: Path, args) -> dict:
    """分页返回可读记录，将坏文件和目录容量问题纳入诊断。"""
    items, errors = _scan(root / "tasks")
    items = [item for item in items if args.all or item["status"] in OPEN_TASK_STATUSES]
    items.sort(key=lambda item: (item["due"] or "9999-12-31", item["id"]))
    keys = ("title", "status", "next", "owner", "due", "progress", "progress_at", "refs", "timeline")
    stop = args.offset + args.limit if args.limit is not None else len(items)
    return {
        "items": [{"id": item["id"], "path": item["path"], **{key: item[key] for key in keys}} for item in items[args.offset : stop]],
        "total": len(items),
        "next_offset": stop if stop < len(items) else None,
        "errors": errors[:10],
        "error_count": len(errors),
    }


def _scan(directory: Path) -> tuple[list, list]:
    """始终从已打开的真实目录读取，按条拒绝链接及损坏的文件。"""
    try:
        fd = os.open(directory, _DIRECTORY_FLAGS)
    except FileNotFoundError:
        return [], []
    items, errors = [], []
    remaining = _DIRECTORY_BYTES
    try:
        with os.scandir(fd) as entries:
            paths = []
            for index, entry in enumerate(entries):
                if index >= _DIRECTORY_ENTRIES:
                    return [], [{"path": str(directory), "message": f"目录超过 {_DIRECTORY_ENTRIES} 项，无法完整读取"}]
                if entry.name.startswith(".") or not entry.name.endswith(".md") or entry.is_dir(follow_symlinks=False):
                    continue
                paths.append(directory / entry.name)
        for path in sorted(paths):
            limit = min(remaining, WORKBOARD_FILE_MAX_BYTES)
            try:
                content = _read(fd, path.name, limit)
                if len(content) > limit:
                    if remaining < WORKBOARD_FILE_MAX_BYTES:
                        errors.append({"path": str(directory), "message": "已达本次目录读取容量，列表不完整"})
                        break
                    raise ValueError("文件超过 64 KiB")
                remaining -= len(content)
                item = parse_workboard_document(path.stem, content)
                item.pop("body")
                item["path"] = str(path)
                items.append(item)
                errors.extend({"path": str(path), **diagnostic} for diagnostic in item["diagnostics"])
            except (OSError, ValueError) as exc:
                errors.append({"path": str(path), "message": str(exc)})
    finally:
        os.close(fd)
    return items, errors


def _read(directory_fd: int, name: str, limit: int) -> bytes:
    """读取有界普通文件，额外一个字节用于检测超限。"""
    fd = os.open(name, _FILE_FLAGS, dir_fd=directory_fd)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("只可读取普通工作文件")
        return handle.read(limit + 1)


def _offset(value: str) -> int:
    """拒绝负数分页位置。"""
    offset = int(value)
    if offset < 0:
        raise ValueError("offset 不能为负数")
    return offset


def _limit(value: str) -> int:
    """限制条数至少为一，保证分页能向前推进。"""
    limit = int(value)
    if limit < 1:
        raise ValueError("limit 须为正整数")
    return limit


if __name__ == "__main__":
    sys.exit(main())
