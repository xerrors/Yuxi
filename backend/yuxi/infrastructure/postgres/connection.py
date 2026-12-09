"""PostgreSQL 原生消费者的连接与连接串适配。"""

import os

import psycopg
from psycopg.rows import dict_row


def postgres_conninfo(db_url: str) -> str:
    """只移除 SQLAlchemy 驱动前缀，保留凭据和查询值。"""
    raw = db_url.strip()
    for prefix in ("postgresql+asyncpg://", "postgresql+psycopg://"):
        if raw.startswith(prefix):
            return "postgresql://" + raw[len(prefix) :]
    return raw


def connect_postgres():
    """为同步消费者取得独立短连接，按列名返回结果。"""
    url = postgres_conninfo(os.environ.get("POSTGRES_URL", ""))
    if not url:
        raise RuntimeError("POSTGRES_URL is required")
    return psycopg.connect(url, autocommit=True, row_factory=dict_row, connect_timeout=5)
