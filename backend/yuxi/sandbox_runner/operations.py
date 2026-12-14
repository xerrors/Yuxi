"""Runner 只接受有明确用途的操作。程序、挂载、权限和输出解析均由服务端决定。"""

import json
import secrets
import shlex
from collections.abc import Callable
from typing import Annotated, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator

from yuxi.modules.agents.repositories.environment import AgentEnvRepository
from yuxi.modules.sandbox import skills
from yuxi.modules.sandbox.managed_process import CommandIdentity, Operation
from yuxi.modules.sandbox.provider import SandboxValidationError
from yuxi.modules.sandbox.timeouts import DISK_USAGE, SCHEDULE_CHECK, SKILL_FETCH, VERIFY_ENV
from yuxi.modules.schedules.check_transport import SCRIPT_OUTPUT_BYTES, schedule_check_argv
from yuxi.modules.workspace.runtime_paths import WORKSPACE_PATH
from yuxi.shared.errors import UpstreamError


def identity(uid: str) -> CommandIdentity:
    """每次同步请求使用独立编号，没有会话归属。"""
    if not uid.strip() or len(uid) > 128 or "\0" in uid:
        raise SandboxValidationError("用户标识非法")
    return CommandIdentity(secrets.token_hex(16), uid, None, kind="request")


def schedule_check(uid: str, job_id: str, script: str, scheduled_for: str, authorize: Callable[[], str]) -> Operation:
    """以最小环境执行已授权脚本，准备和实际启动时都复核租约。"""
    return Operation(
        identity(uid),
        schedule_check_argv(script=script, scheduled_for=scheduled_for),
        "/tmp",
        SCHEDULE_CHECK.execution,
        SCRIPT_OUTPUT_BYTES,
        authorize=authorize,
        network="default",
        request_key=f"schedule-{job_id}",
    )


def disk_usage(uid: str) -> Operation:
    """固定路径只取文件系统容量，不注入用户环境。"""
    code = "import os; s=os.statvfs('/home/user'); print(s.f_blocks*s.f_frsize, (s.f_blocks-s.f_bfree)*s.f_frsize, s.f_bavail*s.f_frsize)"
    return Operation(identity(uid), ["/usr/bin/python3", "-I", "-c", code], "/home/user", DISK_USAGE.execution, 256)


def disk_result(result: dict) -> dict[str, int]:
    """保留文件系统的预留空间，拒绝不完整的容量。"""
    try:
        total, used, available = map(int, result["output"].split())
        if result["exit_code"] != 0 or result["truncated"] or total <= 0 or used < 0 or available < 0 or used + available > total:
            raise ValueError
    except ValueError:
        raise UpstreamError("磁盘用量读取失败，请重试") from None
    return {"used_bytes": used, "available_bytes": available}


def verify_env(uid: str, digests: dict[str, str]) -> Operation:
    """验证值只传摘要，变量经正式命令的注入路径进入登录 Shell。"""
    code = """import hashlib, json, os, sys
expected = json.loads(sys.argv[1])
print(json.dumps({
    key: key in os.environ and hashlib.sha256(os.environ[key].encode()).hexdigest() == digest
    for key, digest in expected.items()
}))
"""
    command = shlex.join(["/usr/bin/python3", "-I", "-c", code, json.dumps(digests)])
    return Operation(
        identity(uid),
        ["/bin/bash", "-lc", command],
        "/home/user",
        VERIFY_ENV.execution,
        32768,
        envs=AgentEnvRepository.load_for_sync_runtime(uid),
    )


def verification_result(result: dict, digests: dict[str, str]) -> dict[str, bool]:
    """探针只允许返回预期键的布尔值，不向调用方反射原始输出。"""
    try:
        matches = json.loads(result["output"])
        if (
            result["exit_code"]
            or result["truncated"]
            or not isinstance(matches, dict)
            or matches.keys() != digests.keys()
            or any(type(value) is not bool for value in matches.values())
        ):
            raise ValueError
    except ValueError:
        raise UpstreamError("环境变量验证未取得有效结果") from None
    return matches


class SearchSkills(BaseModel, extra="forbid"):
    """搜索只接受一个非选项关键字。"""

    action: Literal["search"]
    query: str = Field(min_length=1, max_length=4096, pattern=r"^[^\s\x00-][^\x00\r\n]*$")


class _SkillSource(BaseModel, extra="forbid"):
    """远程来源已经过业务白名单，在执行处再次约束协议。"""

    source: str = Field(max_length=4096, pattern=r"^https://[^\x00\r\n]+$")

    @field_validator("source")
    @classmethod
    def validate_source(cls, value: str) -> str:
        """来源不得携带凭据或以非 HTTPS 方式访问。"""
        url = urlparse(value)
        if not url.hostname or url.username is not None or url.port not in (None, 443) or url.query or url.fragment:
            raise ValueError("Skill 来源必须是无凭据的 HTTPS 地址")
        return value


class ListSkills(_SkillSource):
    """仅列举来源中的技能。"""

    action: Literal["list"]


class DownloadSkills(_SkillSource):
    """只下载明确选中的技能。"""

    action: Literal["download"]
    names: list[Annotated[str, Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$", max_length=255)]] = Field(
        min_length=1, max_length=skills.BATCH_SIZE
    )


SkillOperation = Annotated[SearchSkills | ListSkills | DownloadSkills, Field(discriminator="action")]


def fetch_skills(uid: str, request_id: str, operation: SkillOperation) -> Operation:
    """Runner 独占命令构造，输入只能选择规定的操作和本次目录。"""
    if not skills.REQUEST_PATTERN.fullmatch(request_id):
        raise SandboxValidationError("Skill 获取请求标识非法")
    if isinstance(operation, SearchSkills):
        args = ["find", operation.query]
    elif isinstance(operation, DownloadSkills):
        choices = [part for name in operation.names for part in ("--skill", name)]
        args = ["add", operation.source, *choices, "-g", "-y", "--copy", "-a", "universal"]
    else:
        args = ["add", operation.source, "--list"]
    mount = f".remote-skills/{request_id}"
    home = f"{WORKSPACE_PATH}/{mount}"
    envs = {
        "HOME": home,
        "CI": "1",
        "DISABLE_TELEMETRY": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ALLOW_PROTOCOL": "https",
    }
    return Operation(
        identity(uid),
        ["/usr/local/bin/skills", *args],
        f"{home}/workspace",
        SKILL_FETCH.execution,
        1024 * 1024,
        envs=envs,
        network="bridge",
        mount=mount,
        request_key=request_id,
    )
