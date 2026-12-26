"""后端分层边界的静态依赖方向。"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

PACKAGE_ROOT = Path(__file__).resolve().parents[3] / "yuxi"


@pytest.mark.parametrize(
    ("relative_path", "forbidden"),
    [
        ("infrastructure/oidc/client.py", ("yuxi.modules",)),
        ("migrations/main.py", ("yuxi.bootstrap",)),
        ("migrations/schema.py", ("yuxi.bootstrap",)),
        ("modules/system/options.py", ("yuxi.modules.extensions",)),
    ],
)
def test_layering_edges_do_not_regress(relative_path: str, forbidden: tuple[str, ...]) -> None:
    imports = _imports(relative_path)

    _assert_no_forbidden_imports(imports, forbidden)
    for module in forbidden:
        with pytest.raises(AssertionError, match=module):
            _assert_no_forbidden_imports(imports | {module}, forbidden)


def test_orm_registry_is_owned_by_persistence_layer() -> None:
    """Schema 初始化不得反向依赖组合根。"""
    assert (PACKAGE_ROOT / "infrastructure/postgres/models.py").is_file()
    assert not (PACKAGE_ROOT / "bootstrap/models.py").exists()


@pytest.mark.parametrize("layer", ["models", "repositories", "runtime", "services"])
def test_agent_layers_keep_assistant_at_backend_registration(layer: str) -> None:
    """通用执行域不反向依赖助理，助理只能在后端注册点接入。"""
    agents = PACKAGE_ROOT / "modules/agents"
    registration = agents / "runtime/agent_backends/__init__.py"
    for path in (agents / layer).rglob("*.py"):
        imports = {name for name in _imports(path) if name.startswith("yuxi.modules.assistant")}
        if path == registration:
            assert imports == {"yuxi.modules.assistant.runtime.graph.Assistant"}
        else:
            assert not imports, f"{path}: {imports}"


def test_agent_persistence_policy_is_registered_after_model_loading() -> None:
    """基础仓储必须在标准模型装配后得到已启用后端的持久化策略。"""
    from yuxi.infrastructure.postgres.models import load_models
    from yuxi.modules.agents.persistence_policies import _POLICIES

    load_models()
    assert "assistant" in _POLICIES


def test_channel_layer_does_not_import_assistant() -> None:
    """渠道协议与出站队列保持通用，不反向依赖个人助理。"""
    channels = PACKAGE_ROOT / "modules/channels"
    for path in channels.rglob("*.py"):
        imports = {name for name in _imports(path) if name.startswith("yuxi.modules.assistant")}
        assert not imports, f"{path}: {imports}"


def _imports(relative_path: str | Path) -> set[str]:
    tree = ast.parse((PACKAGE_ROOT / relative_path).read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


def _assert_no_forbidden_imports(imports: set[str], forbidden: tuple[str, ...]) -> None:
    for module in imports:
        assert not module.startswith(forbidden), f"forbidden import: {module}"
