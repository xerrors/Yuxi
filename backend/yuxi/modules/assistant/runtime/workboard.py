"""普通文件工具保存工作记录之后的校验。"""

import asyncio

from langchain_core.messages import ToolMessage

from yuxi.modules.assistant.workboard.files import read_workboard_file
from yuxi.modules.assistant.workboard.parser import TASK_DIRECTORY
from yuxi.modules.workspace.runtime_paths import workspace_scope_from_runtime_path


async def validate_workboard_write(request, result):
    """回读已写入的文件，给 Agent 返回明确的修正原因。"""
    if not isinstance(result, ToolMessage) or result.status != "success" or request.tool_call["name"] not in {"write_file", "edit_file"}:
        return result
    raw_path = request.tool_call["args"].get("file_path")
    try:
        path = workspace_scope_from_runtime_path(raw_path)
    except ValueError:
        return result
    prefix = f"/{TASK_DIRECTORY}/"
    if not path.startswith(prefix):
        return result
    name = path.removeprefix(prefix)
    if "/" in name or not name.endswith(".md"):
        return result
    try:
        item = await asyncio.to_thread(read_workboard_file, request.runtime.context.uid, name[:-3])
    except (FileNotFoundError, ValueError) as exc:
        message = "写入后找不到文件" if isinstance(exc, FileNotFoundError) else str(exc)
    else:
        diagnostics = item["diagnostics"]
        if not diagnostics:
            return result
        message = "；".join(f"第 {error['line']} 行：{error['message']}" for error in diagnostics)
    return result.model_copy(update={"status": "error", "content": f"文件已写入，但看板格式校验失败。{path}：{message}。请修正后回读。"})
