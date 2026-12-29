"""共享 PostgreSQL 独立 Schema 生命周期辅助函数。"""

from __future__ import annotations

import os
import uuid
from contextlib import AsyncExitStack, asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from yuxi.infrastructure.postgres.manager import PostgresManager


def scoped_manager(engine) -> PostgresManager:
    """让独立 manager 和每次新建的会话共用测试引擎。"""
    manager = object.__new__(PostgresManager)
    PostgresManager.__init__(manager)
    manager.async_engine = engine
    manager.AsyncSession = async_sessionmaker(engine, expire_on_commit=False)
    manager._initialized = True
    return manager


@asynccontextmanager
async def isolated_schema(prefix: str):
    """每个用例使用独立 Schema。建表或断言失败也先释放业务连接，再删 Schema 并关闭管理连接。"""
    schema = f"{prefix}_{uuid.uuid4().hex[:16]}"
    url = os.environ["POSTGRES_URL"]
    async with AsyncExitStack() as cleanup:
        admin = create_async_engine(url, pool_pre_ping=True)
        cleanup.push_async_callback(admin.dispose)

        async def drop_schema():
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))

        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            # 创建成功才登记回收，提交结果丢失也会尝试删除，命名冲突不触碰已有 Schema。
            cleanup.push_async_callback(drop_schema)
        engine = create_async_engine(url, pool_pre_ping=True, connect_args={"server_settings": {"search_path": schema}})
        cleanup.push_async_callback(engine.dispose)
        yield schema, engine, scoped_manager(engine)


async def create_legacy_sandbox_commands(conn):
    """用 v2 的旧同步操作表替换空执行表，调用前需移除对话命令的外键。"""
    await conn.execute(text("DROP TABLE sandbox_executions"))
    await conn.execute(
        text("""
            CREATE TABLE sandbox_commands (
                id VARCHAR(64) PRIMARY KEY, uid VARCHAR(128) NOT NULL REFERENCES user_sandboxes(uid),
                generation INTEGER NOT NULL, run_id VARCHAR(64), owner VARCHAR(128), kind VARCHAR(16) NOT NULL,
                pgid INTEGER, phase VARCHAR(16) NOT NULL, deadline TIMESTAMPTZ NOT NULL
            )
        """)
    )
