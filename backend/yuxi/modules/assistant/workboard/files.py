"""在用户 Workspace 边界读取助理事项。"""

from datetime import datetime

from yuxi.modules.assistant.workboard.parser import (
    TASK_DIRECTORY,
    WORKBOARD_FILE_MAX_BYTES,
    parse_workboard_document,
    workboard_path,
)
from yuxi.modules.workspace.errors import FileTransferLimitError
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.shared.datetime import utc_isoformat_from_timestamp

_MAX_DIRECTORY_ENTRIES = 4096
_MAX_DIRECTORY_BYTES = 8 * 1024 * 1024


def task_activity(tasks: list[dict]) -> list[dict]:
    """按发生时间和来源位置稳定排序。"""
    entries = (
        {"kind": "task", "id": item["id"], "title": item["title"], "path": item["path"], **entry}
        for item in tasks
        for entry in item["timeline"]
    )

    def order(entry):
        return datetime.fromisoformat(entry["at"]), entry["path"], entry["line"]

    return sorted(entries, key=order, reverse=True)


def read_workboard_activity(uid: str) -> list[dict]:
    """动态摘要不加载关联资源。"""
    tasks, _ = read_workboard_files(uid, include_body=False)
    fields = ("kind", "id", "title", "at", "line", "text")
    return [{key: entry[key] for key in fields} for entry in task_activity(tasks)]


def read_workboard_files(uid: str, *, include_body: bool = True) -> tuple[list[dict], list[dict]]:
    """浏览当前真实文件，坏文件逐条报错，缺失的目录视为空。"""
    workspace = Workspace(uid)
    directory = TASK_DIRECTORY
    scope = f"/{directory}"
    try:
        workspace.require_authorized_directory(scope, root=scope)
    except FileNotFoundError:
        return [], []
    except OSError:
        return [], [{"path": directory, "message": "目录不可读，须为工作区中的真实目录"}]
    try:
        entries = workspace.list_authorized_directory(scope, root=scope, max_entries=_MAX_DIRECTORY_ENTRIES)
    except FileTransferLimitError:
        return [], [{"path": directory, "message": f"目录超过 {_MAX_DIRECTORY_ENTRIES} 项，无法完整读取"}]
    except OSError:
        return [], [{"path": directory, "message": "无法列出目录，请刷新重试"}]

    items, errors = [], []
    remaining = _MAX_DIRECTORY_BYTES
    for entry in entries:
        name = entry["name"]
        if entry["is_dir"] or not name.endswith(".md") or name.startswith("."):
            continue
        path = f"{directory}/{name}"
        readable = False
        try:
            content = workspace.read_authorized_file(f"/{path}", min(remaining, WORKBOARD_FILE_MAX_BYTES))
            readable = True
            remaining -= len(content)
            item = _document_view(name[:-3], path, content, entry["modified_at"], include_body=include_body)
            items.append(item)
            errors.extend({"path": path, "readable": True, **diagnostic} for diagnostic in item["diagnostics"])
        except FileTransferLimitError:
            if remaining < WORKBOARD_FILE_MAX_BYTES:
                errors.append({"path": directory, "message": "已达本次目录读取容量，列表不完整"})
                break
            errors.append({"path": path, "message": "文件超过 64 KiB"})
        except ValueError as exc:
            errors.append({"path": path, "message": str(exc), "readable": readable})
        except FileNotFoundError:
            errors.append({"path": path, "message": "文件在读取期间已移除", "readable": False})
        except OSError:
            errors.append({"path": path, "message": "无法读取该文件，请检查文件类型和访问权限", "readable": False})
    return items, errors


def read_workboard_file(uid: str, item_id: str) -> dict:
    """读取单个有确定标识的源文件，保留缺失与非法内容的区别。"""
    workspace = Workspace(uid)
    path = workboard_path(item_id)
    try:
        info = workspace.stat_readable_file(f"/{path}")
        content = workspace.read_authorized_file(f"/{path}", WORKBOARD_FILE_MAX_BYTES)
        return _document_view(item_id, path, content, info["modified_at"])
    except FileTransferLimitError as exc:
        raise ValueError("文件超过 64 KiB") from exc
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError("无法读取该文件，请检查文件类型和访问权限") from exc


def _document_view(item_id: str, path: str, content: bytes, modified_at: float, *, include_body: bool = True) -> dict:
    """按同一校验规则生成文件投影，摘要查询可省略 Markdown 正文。"""
    fields = parse_workboard_document(item_id, content)
    if not include_body:
        fields.pop("body")
    return {**fields, "path": path, "updated_at": utc_isoformat_from_timestamp(modified_at)}
