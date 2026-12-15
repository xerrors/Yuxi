"""设备业务和宿主进程必须能独立于智能体插件发布。"""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3] / "yuxi"


def test_device_entrypoints_do_not_import_abridge_plugin():
    """直接依赖即使在插件未启用时也会加载代码，覆盖 Runner 的延迟导入。"""
    paths = [
        ROOT / "api/routers/extensions/devices.py",
        ROOT / "bootstrap/options.py",
        *(ROOT / "sandbox_runner").rglob("*.py"),
        *(ROOT / "modules/abridge").rglob("*.py"),
    ]
    plugin = "yuxi.modules.extensions.plugins.abridge"
    violations = []
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                imports = [f"{node.module}.{alias.name}" for alias in node.names]
            elif isinstance(node, ast.Import):
                imports = [alias.name for alias in node.names]
            else:
                continue
            if any(name == plugin or name.startswith(plugin + ".") for name in imports):
                violations.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not violations, f"设备业务依赖智能体插件: {violations}"
