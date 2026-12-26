"""助理工作区的目录、模板与短上下文加载。"""

import io
from collections.abc import Callable
from datetime import date
from functools import cache
from importlib.metadata import distribution
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import yaml

from yuxi.modules.assistant.services.work_context import focused_work_context
from yuxi.modules.assistant.workboard.parser import WORKBOARD_ROOT
from yuxi.modules.workspace.filesystem import Workspace
from yuxi.modules.workspace.paths import ensure_user_workspace
from yuxi.shared.datetime import shanghai_now

ASSISTANT_WORKDIR = WORKBOARD_ROOT
WORKBOARD_SCRIPT = "scripts/workboard.pyz"
_WORKSPACE_TEMPLATES = {
    "MEMORY.md": """# 助理长期工作记忆

只保留已核验、会反复使用的工作事实、决定与经验，并引用 memory/ 中的日记日期或成果路径。
过程和阶段结果写入每日记录；旧事实被推翻时纠正本摘要，并在日记中保留更正依据。
这是助理的工作材料，用户画像与偏好仍由用户级记忆独立管理。
""",
    "TODO.md": """# 助理待办

原有便笺留在这里。新增事项记录到 tasks/。
""",
}


def ensure_assistant_workspace(uid: str) -> None:
    """在用户文件边界内补齐目录与模板，原子创建且保留所有既有内容。"""
    ensure_user_workspace(uid)
    workspace = Workspace(uid)
    root = f"/{ASSISTANT_WORKDIR}"
    entries: dict[str, str | Callable[[], bytes] | None] = {root: None, f"{root}/memory": None, f"{root}/scripts": None}
    entries.update((f"{root}/{name}", content) for name, content in _WORKSPACE_TEMPLATES.items())
    entries[f"{root}/{WORKBOARD_SCRIPT}"] = _workboard_script
    for path, content in entries.items():
        parent, _, name = path.rpartition("/")
        try:
            info = workspace.stat_authorized_path(path, root=parent)
        except FileNotFoundError:
            try:
                if content is None:
                    workspace.create_authorized_directory(parent, name, root=parent)
                else:
                    source = content() if callable(content) else content.encode("utf-8")
                    workspace.upload_authorized_file_from_stream(
                        path,
                        io.BytesIO(source),
                        max_bytes=len(source),
                        overwrite=False,
                        create_parents=False,
                        root=parent,
                    )
                continue
            except FileExistsError:
                # 并发创建者可能放入目录或链接，按已有条目的同一边界复核。
                info = workspace.stat_authorized_path(path, root=parent)
        if content is None and not info["is_dir"]:
            raise NotADirectoryError(path)
        if content is not None and info["is_dir"]:
            raise IsADirectoryError(path)


def load_assistant_workspace_prompt(uid: str, *, today: date | None = None, focus: str = "") -> str:
    """仅按本人本批输入中的明确引用读取原文，普通对话不初始化或浏览工作区。"""
    today = today or shanghai_now().date()
    return f"工作日记日期按 Asia/Shanghai 计算，今天是 {today:%Y-%m-%d}。" + focused_work_context(uid, focus)


@cache
def _workboard_script() -> bytes:
    """用同一解析器及现有 PyYAML 的纯 Python 源码制作离线脚本。"""
    source_root = Path(__file__).resolve().parents[4]
    yaml_dist = distribution("PyYAML")
    stream = io.BytesIO()
    with ZipFile(stream, "w", compression=ZIP_DEFLATED) as bundle:
        bundle.write(Path(__file__).parents[1] / "workboard" / "cli.py", "__main__.py")
        for directory in ("yuxi", "yuxi/modules", "yuxi/modules/assistant", "yuxi/modules/assistant/workboard", "yuxi/shared"):
            bundle.writestr(f"{directory}/__init__.py", "")
        for path in (
            "yuxi/modules/assistant/workboard/parser.py",
            "yuxi/shared/datetime.py",
            "yuxi/shared/github.py",
        ):
            bundle.write(source_root / path, path)
        for path in sorted(Path(yaml.__file__).parent.glob("*.py")):
            bundle.write(path, f"yaml/{path.name}")
        for path in yaml_dist.files or ():
            if path.name.lower() == "license":
                bundle.write(yaml_dist.locate_file(path), "PyYAML-LICENSE")
                break
    return stream.getvalue()
