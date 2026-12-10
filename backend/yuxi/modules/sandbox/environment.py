"""API 与 Worker 的用户环境入口和部署配置。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from yuxi.modules.sandbox.container.client import ContainerSandboxClient
    from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider

    SandboxEnvironment = CubeSandboxProvider | ContainerSandboxClient

_sandbox_provider: SandboxEnvironment | None = None


def get_sandbox_provider() -> SandboxEnvironment:
    """按部署配置取得本进程的用户环境入口。"""
    global _sandbox_provider
    if _sandbox_provider is None:
        backend = validate_sandbox_configuration()
        if backend == "cube":
            from yuxi.modules.sandbox.cube.provider import CubeSandboxProvider

            _sandbox_provider = CubeSandboxProvider()
        else:
            from yuxi.modules.sandbox.container.client import ContainerSandboxClient

            _sandbox_provider = ContainerSandboxClient()
    return _sandbox_provider


def validate_sandbox_configuration() -> str:
    """只校验业务进程连接当前执行后端所需的部署配置。"""
    backend = os.environ.get("SANDBOX_BACKEND", "container").strip().lower()
    if backend == "cube":
        validate_cube_configuration()
    elif backend == "container":
        if len(os.environ.get("SANDBOX_RUNNER_TOKEN", "").strip()) < 16:
            raise RuntimeError("SANDBOX_BACKEND=container 需要至少 16 个字符的 SANDBOX_RUNNER_TOKEN")
    else:
        raise RuntimeError("SANDBOX_BACKEND 必须是 cube 或 container")
    return backend


def validate_cube_configuration() -> None:
    """校验 Cube 节点及共享挂载配置。"""
    required = ("CUBE_API_URL", "CUBE_PROXY_NODE_IP")
    missing = [name for name in required if not os.environ.get(name, "").strip()]
    roots = [os.environ.get(name, "") for name in ("CUBE_NODE_USER_DATA_DIR", "CUBE_NODE_SKILL_PROJECTION_DIR")]
    root_names = ("CUBE_NODE_USER_DATA_DIR", "CUBE_NODE_SKILL_PROJECTION_DIR")
    bad_roots = [name for name, value in zip(root_names, roots) if not value or not Path(value).is_absolute()]
    if missing or bad_roots:
        raise RuntimeError(f"SANDBOX_BACKEND=cube 缺少或配置了非绝对路径：{', '.join(missing + bad_roots)}")
