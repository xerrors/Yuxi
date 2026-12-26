"""工作台文件文法，由网页投影、写后校验及沙盒脚本共用。"""

import re
from datetime import date, datetime

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from yuxi.shared.datetime import SHANGHAI_TZ
from yuxi.shared.github import github_reference

WORKBOARD_ROOT = "agents/assistant"
TASK_DIRECTORY = f"{WORKBOARD_ROOT}/tasks"
WORKBOARD_FILE_MAX_BYTES = 64 * 1024
WORKBOARD_FORMAT_VERSION = 3
OPEN_TASK_STATUSES = ("todo", "doing", "waiting")
_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_RESOURCE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_FRONT_MATTER = re.compile(r"\A---[ \t]*\n(.*?)^---[ \t]*(?:\n|\Z)", re.MULTILINE | re.DOTALL)
_HEADING = re.compile(r" {0,3}(#{1,2})(?:[ \t]+(.*)|$)")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
_BULLET = re.compile(r"^-[ \t]+")
_TIMELINE_ENTRY = re.compile(r"-[ \t]+([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2})[ \t]*\|[ \t]*(\S.*)")
_TIMELINE_SOURCE = re.compile(r"[ \t]{2,}-[ \t]+来源[：:][ \t]*(\S+)[ \t]*")


def workboard_path(item_id: str) -> str:
    """把约定的文件名标识转换为当前用户 Workspace 相对路径。"""
    if not _ID.fullmatch(item_id):
        raise ValueError("文件名须为 1–64 位小写字母、数字、短横线或下划线，并以字母或数字开头")
    return f"{TASK_DIRECTORY}/{item_id}.md"


def parse_workboard_document(item_id: str, content: bytes) -> dict:
    """投影当前字段与历史，保留约定章节中无法解析的内容。"""
    workboard_path(item_id)
    if len(content) > WORKBOARD_FILE_MAX_BYTES:
        raise ValueError("文件超过 64 KiB")
    try:
        source = content.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise ValueError("文件须使用 UTF-8") from exc
    if "\x00" in source:
        raise ValueError("文件不能包含空字符")
    match = _FRONT_MATTER.match(source)
    if match is None:
        raise ValueError("文件开头须有以 --- 包围的 YAML Front Matter")
    fields, diagnostics = _read_fields(match[1])
    current = _task_fields(fields)
    lines = source[match.end() :].split("\n")
    body, timeline, timeline_errors = _read_timeline(lines, source.count("\n", 0, match.end()) + 1)
    diagnostics.extend(timeline_errors)
    if len(diagnostics) > 20:
        diagnostics = [*diagnostics[:20], {"line": diagnostics[20]["line"], "message": f"另有 {len(diagnostics) - 20} 处格式有误"}]
    latest = timeline[0] if timeline else None
    return {
        **current,
        "id": item_id,
        "title": _text(fields, "title", required=True, limit=160),
        "description": _text(fields, "description", limit=2000),
        "refs": fields.get("refs", []),
        "body": body,
        "timeline": timeline,
        "diagnostics": diagnostics,
        "progress": latest["text"] if latest else current.get("progress", ""),
        "progress_at": latest["at"] if latest else None,
    }


def _markdown_structure(lines: list[str], first_line: int) -> tuple[list[tuple[int, str, str]], set[int]]:
    """识别顶层标题和代码围栏，供工作上下文与活动记录使用。"""
    headings = []
    literals = set()
    fence = ""
    for index, line in enumerate(lines):
        if marker := _FENCE.fullmatch(line):
            literals.add(first_line + index)
            start, suffix = marker.groups()
            if not fence:
                fence = start
            elif start[0] == fence[0] and len(start) >= len(fence) and not suffix.strip():
                fence = ""
            continue
        if fence:
            literals.add(first_line + index)
        elif heading := _HEADING.fullmatch(line):
            name = re.sub(r"[ \t]+#+[ \t]*$", "", (heading[2] or "").strip())
            headings.append((index, heading[1], name))
    return headings, literals


def work_context_sections(body: str) -> dict[str, str]:
    """从事项正文读取可选二级标题，未分类正文仅作背景，保留源文件。"""
    lines = body.split("\n")
    headings, _ = _markdown_structure(lines, 1)
    sections: dict[str, list[str]] = {}
    current = "背景"
    cursor = 0
    for index, level, name in headings:
        sections.setdefault(current, []).extend(lines[cursor:index])
        recognized = level == "##" and name in {"背景", "已确认决定", "有效约束", "待确认", "已撤销"}
        current = name if recognized else "背景"
        cursor = index + 1 if recognized else index
    sections.setdefault(current, []).extend(lines[cursor:])
    return {name: text for name, part in sections.items() if (text := "\n".join(part).strip("\n")).strip()}


def _read_timeline(lines: list[str], first_line: int) -> tuple[str, list[dict], list[dict]]:
    """识别二级约定章节，保留代码块和其他 Markdown。"""
    headings, literals = _markdown_structure(lines, first_line)

    body = []
    timeline = []
    diagnostics = []
    cursor = 0
    for (start, level, name), (end, _, _) in zip(headings, [*headings[1:], (len(lines), "", "")]):
        if level != "##" or name != "进展":
            continue
        body.extend(lines[cursor:start])
        remaining, entries, errors = _timeline_section(lines[start + 1 : end], first_line + start + 1, literals)
        if remaining:
            body.extend((lines[start], *remaining))
        elif end == len(lines) and lines[-1] == "" and body and body[-1] != "":
            body.append("")
        cursor = end
        timeline.extend(entries)
        diagnostics.extend(errors)
    body.extend(lines[cursor:])
    timeline.sort(key=lambda entry: (datetime.fromisoformat(entry["at"]), entry["line"]), reverse=True)
    return "\n".join(body), timeline, diagnostics


def _timeline_section(lines: list[str], first_line: int, literals: set[int]) -> tuple[list[str], list[dict], list[dict]]:
    """逐条校验约定条目，错误条目的原文与行号可供回读修正。"""
    starts = [index for index, line in enumerate(lines) if first_line + index not in literals and _BULLET.match(line)]
    remaining = lines[: starts[0]] if starts else lines[:]
    entries = []
    diagnostics = [
        {"line": first_line + index, "message": "条目须使用 - YYYY-MM-DD HH:MM | 短描述"}
        for index, line in enumerate(remaining)
        if line.strip()
    ]
    for start, end in zip(starts, [*starts[1:], len(lines)]):
        entry, errors = _timeline_entry(lines[start:end], first_line + start)
        if errors:
            diagnostics.extend(errors)
            remaining.extend(lines[start:end])
        else:
            entries.append(entry)
    if not any(line.strip() for line in remaining):
        remaining.clear()
    return remaining, entries, diagnostics


def _timeline_entry(lines: list[str], first_line: int) -> tuple[dict, list[dict]]:
    """以工作台时区解析事实发生时间，并检查来源引用。"""
    entry = _TIMELINE_ENTRY.fullmatch(lines[0].rstrip())
    if not entry:
        return {}, [{"line": first_line, "message": "条目须使用 - YYYY-MM-DD HH:MM | 短描述"}]
    if len(entry[2]) > 500:
        return {}, [{"line": first_line, "message": "短描述须在 500 字以内"}]
    try:
        at = datetime.fromisoformat(entry[1]).replace(tzinfo=SHANGHAI_TZ)
    except ValueError:
        return {}, [{"line": first_line, "message": "时间须为有效的上海日期与时刻（YYYY-MM-DD HH:MM）"}]

    sources = []
    for index, line in enumerate(lines[1:], first_line + 1):
        if not line.strip():
            continue
        try:
            source = _TIMELINE_SOURCE.fullmatch(line)
            if source is None:
                raise ValueError("来源须以缩进的 - 来源：<引用> 书写")
            if len(sources) >= 24:
                raise ValueError("每条进展最多包含 24 条来源")
            sources.append(_ref(source[1], field="来源"))
        except ValueError as exc:
            return {}, [{"line": index, "message": str(exc)}]
    return {"at": at.isoformat(), "text": entry[2], "line": first_line, "sources": list(dict.fromkeys(sources))}, []


class _FrontMatterLoader(yaml.BaseLoader):
    """只解析短小结构和文本，拒绝标签与引用展开。"""

    def __init__(self, stream):
        """记录当前组合层级，从根映射开始。"""
        super().__init__(stream)
        self.depth = 0

    def compose_node(self, parent, index):
        """在递归进入之前拦截深层结构、锚点、别名与自定义标签。"""
        if self.depth >= 3:
            raise ValueError("Front Matter 只支持顶层字段与关联列表")
        event = self.peek_event()
        if event.anchor is not None or event.tag is not None:
            raise ValueError("Front Matter 不支持 YAML 标签、锚点或别名")
        self.depth += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self.depth -= 1


def _read_fields(source: str) -> tuple[dict, list[dict]]:
    """读取平面字段与关联列表，拒绝重复键和拼错的字段。"""
    allowed = {"title", "description", "refs", "status", "next", "owner", "due", "progress"}
    try:
        root = yaml.compose(source, Loader=_FrontMatterLoader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f"，文件第 {mark.line + 2} 行" if mark is not None else ""
        raise ValueError(f"Front Matter 的 YAML 格式有误{location}") from exc
    if not isinstance(root, MappingNode):
        raise ValueError("Front Matter 须由字段名及字段值组成")
    fields = {}
    diagnostics = []
    for key, value in root.value:
        if not isinstance(key, ScalarNode):
            raise ValueError("Front Matter 字段名须为文本")
        name = key.value
        if name not in allowed:
            raise ValueError(f"未知字段 {name[:80]!r}")
        if name in fields:
            raise ValueError(f"字段 {name!r} 重复")
        if name == "refs":
            if not isinstance(value, SequenceNode) or any(not isinstance(item, ScalarNode) for item in value.value):
                raise ValueError("refs 须为文本列表")
            fields[name] = _refs(value.value, diagnostics)
        elif isinstance(value, ScalarNode):
            fields[name] = value.value
        else:
            raise ValueError(f"字段 {name!r} 须为文本")
    return fields, diagnostics


def _text(fields: dict, name: str, *, limit: int, required: bool = False) -> str:
    """把缺省文本解释为空，并为必填和超长字段返回定位信息。"""
    value = fields.get(name, "").strip()
    if required and not value:
        raise ValueError(f"缺少必填字段 {name}")
    if len(value) > limit:
        raise ValueError(f"字段 {name} 须在 {limit} 字以内")
    return value


def _task_fields(fields: dict) -> dict:
    """校验事项进展和下一步的责任归属。"""
    status = _text(fields, "status", required=True, limit=20)
    if status not in (*OPEN_TASK_STATUSES, "done", "cancelled"):
        raise ValueError("status 须为 todo、doing、waiting、done 或 cancelled")
    owner = fields.get("owner", "assistant").strip()
    if owner not in {"assistant", "user", "external"}:
        raise ValueError("owner 须为 assistant、user 或 external")
    due = _text(fields, "due", limit=10)
    if due:
        try:
            if not _DATE.fullmatch(due):
                raise ValueError("due 须为日期")
            date.fromisoformat(due)
        except ValueError as exc:
            raise ValueError("due 须为有效的 YYYY-MM-DD 日期") from exc
    return {
        "status": status,
        "next": _text(fields, "next", required=status in OPEN_TASK_STATUSES, limit=500),
        "owner": owner,
        "due": due or None,
        "progress": _text(fields, "progress", limit=500),
    }


class _UnknownReference(ValueError):
    """未知类型不能解析为资源，但不影响事项的其他关联。"""


def _refs(nodes: list[ScalarNode], diagnostics: list[dict]) -> list[str]:
    """保留有效引用，未知类型按 YAML 位置报告，已知类型仍严格校验。"""
    if len(nodes) > 24:
        raise ValueError("refs 最多包含 24 条关联")
    refs = []
    for node in nodes:
        try:
            refs.append(_ref(node.value, field="refs"))
        except _UnknownReference as exc:
            diagnostics.append({"line": node.start_mark.line + 2, "message": str(exc)})
    return list(dict.fromkeys(refs))


def _ref(value: str, *, field: str) -> str:
    """只接受精确资源标识，解析不证明资源存在或有权查看。"""
    kind, _, target = value.partition(":")
    if kind == "github":
        try:
            repository, number = github_reference(value)
        except ValueError as exc:
            raise ValueError(f"{field} GitHub 引用格式无效：{value[:80]!r}") from exc
        return f"github:{repository}#{number}"
    if kind == "task":
        if _ID.fullmatch(target):
            return value
    elif kind in {"thread", "schedule", "wakeup", "inbox"}:
        if _RESOURCE_ID.fullmatch(target):
            return value
    elif kind == "input":
        thread_id, _, input_id = target.partition("/")
        if _RESOURCE_ID.fullmatch(thread_id) and _RESOURCE_ID.fullmatch(input_id):
            return value
    elif kind and target:
        raise _UnknownReference(f"{field} 不支持的关联类型：{kind[:80]!r}")
    raise ValueError(f"{field} 关联格式无效：{value[:80]!r}")
