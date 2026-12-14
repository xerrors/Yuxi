"""仅初始化器和 Runner 需要读取的部署选择。"""

import os


def runner_backend() -> str:
    """数据库授权和执行后端使用同一部署选择。"""
    backend = os.getenv("SANDBOX_BACKEND", "container").strip().lower()
    if backend not in {"cube", "container"}:
        raise RuntimeError("SANDBOX_BACKEND 必须是 cube 或 container")
    return backend


def runner_token() -> str:
    """所有后端使用同一内部认证。"""
    token = os.getenv("SANDBOX_RUNNER_TOKEN", "").strip()
    if len(token) < 16 or not token.isascii():
        raise RuntimeError("SANDBOX_RUNNER_TOKEN 必须至少 16 个 ASCII 字符")
    return token
