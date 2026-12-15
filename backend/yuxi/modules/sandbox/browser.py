"""API、Worker 和 Runner 共享的浏览器安装与执行身份。"""

import hashlib
import json
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

BrowserIdentity = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def browser_identity(uid: str, generation: int, sandbox_id: str) -> str:
    """绑定用户和原实例，界面只取得摘要，不能用旧确认操作重建后的环境。"""
    return hashlib.sha256(json.dumps([uid, generation, sandbox_id]).encode()).hexdigest()


class RunOwner(BaseModel):
    """Worker 必须同时声明 Run 和执行者，Runner 在副作用前复核租约。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    run_id: str = Field(min_length=1, max_length=256)
    worker_id: str = Field(min_length=1, max_length=256)


class BrowserInstance(BaseModel):
    """浏览器绑定使用的实例身份，不代表已安装客户端。重建后原身份失效，休眠和恢复不改变身份。"""

    model_config = ConfigDict(strict=True, frozen=True)
    identity: BrowserIdentity
    installation_id: BrowserIdentity
    state: str


class BrowserRequest(BaseModel):
    """普通登记显式传入空 owner，Worker 只能操作已核对的实例。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    uid: str = Field(min_length=1, max_length=128)
    identity: BrowserIdentity
    owner: RunOwner | None
