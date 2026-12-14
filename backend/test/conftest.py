from __future__ import annotations

import sys
from pathlib import Path

import pytest_asyncio

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


pytest_plugins = ["pytest_asyncio", "test.support.permission_convergence"]


@pytest_asyncio.fixture
async def service_postgres():
    """在测试进程内直接调用服务时，装配 ORM 并在本次事件循环中释放连接。"""
    from yuxi.infrastructure.postgres.manager import pg_manager
    from yuxi.infrastructure.postgres.models import load_models

    load_models()
    try:
        yield
    finally:
        await pg_manager.close()
