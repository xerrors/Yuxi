"""Cube 控制面、envd 帧，以及把来宾程序送入 VM 的传输。"""

import base64
import json
import os
import re
import struct
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import httpx

from yuxi.modules.workspace.runtime_paths import WORKSPACE_PATH
from yuxi.shared.errors import StateConflictError

USER = "user"
MAX_FRAME_BYTES = 1024 * 1024


@dataclass
class CubeConfig:
    """控制面和数据面独立寻址，管理密钥只发送给控制面。"""

    api_url: str = field(default_factory=lambda: (os.getenv("CUBE_ENDPOINT") or "http://127.0.0.1:3000").rstrip("/"))
    api_key: str = field(default_factory=lambda: os.getenv("CUBE_API_KEY", ""), repr=False)
    proxy_node_ip: str = field(default_factory=lambda: os.getenv("CUBE_PROXY_NODE_IP", ""))
    proxy_port: int = field(default_factory=lambda: int(os.getenv("CUBE_PROXY_PORT_HTTP") or "80"))
    template_id: str = field(default_factory=lambda: os.getenv("CUBE_TEMPLATE_ID") or "yuxi-user")

    def __post_init__(self) -> None:
        endpoint = urlsplit(self.api_url)
        if (
            endpoint.scheme not in {"http", "https"}
            or not endpoint.hostname
            or endpoint.username is not None
            or endpoint.query
            or endpoint.fragment
        ):
            raise RuntimeError("CUBE_ENDPOINT 必须是有效的 HTTP(S) 地址")
        self.proxy_node_ip = self.proxy_node_ip or endpoint.hostname
        if not 1 <= self.proxy_port <= 65535 or any(c in self.proxy_node_ip for c in "/@?#"):
            raise RuntimeError("CubeProxy 地址或端口无效")

    @property
    def proxy_url(self) -> str:
        """代理默认和控制面使用同一主机。"""
        host = self.proxy_node_ip.strip("[]")
        return f"http://[{host}]:{self.proxy_port}" if ":" in host else f"http://{host}:{self.proxy_port}"


@dataclass
class Environment:
    """保存实例引用与控制侧凭据，不对浏览器公开令牌。"""

    sandbox_id: str
    traffic_token: str = field(repr=False)
    envd_token: str = field(repr=False)

    def __post_init__(self) -> None:
        _sandbox_id(self.sandbox_id)


def _sandbox_id(value: object) -> str:
    """实例 ID 只能占用一个路径段，禁止将异常返回拼入后续删除请求。"""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise RuntimeError("Cube 实例身份未确认")
    return value


class CubeInstanceNotFound(RuntimeError):
    """控制面明确确认指定的 Cube 实例已经不存在。"""


def connect_events(chunks: Iterator[bytes]) -> Iterator[dict]:
    """将有界 Connect JSON 帧转换为 PID、输出字节和退出码。"""
    buffer = bytearray()
    for chunk in chunks:
        buffer.extend(chunk)
        while len(buffer) >= 5:
            flags, size = buffer[0], struct.unpack(">I", buffer[1:5])[0]
            if size > MAX_FRAME_BYTES:
                raise RuntimeError("执行协议帧超过预算")
            if len(buffer) < size + 5:
                break
            body = bytes(buffer[5 : size + 5])
            del buffer[: size + 5]
            if flags & 1:
                raise RuntimeError("不支持压缩执行帧")
            payload = json.loads(body)
            if flags & 2:
                if payload.get("error"):
                    raise RuntimeError("远端执行流返回协议错误")
                continue

            event = payload.get("event", {})
            if "start" in event:
                pid = event["start"].get("pid")
                if type(pid) is not int or pid <= 1:
                    raise RuntimeError("Cube 未返回有效的进程组标识")
            data = event.get("data", {})
            for channel in ("stdout", "stderr"):
                if channel in data:
                    try:
                        data[channel] = base64.b64decode(data[channel], validate=True)
                    except (ValueError, TypeError):
                        raise RuntimeError("Cube 来宾程序输出编码无效") from None
            if "end" in event:
                end = event["end"]
                code = end.get("exitCode", -1)
                if type(code) is int and code == -1:
                    code = _exit_code(end)
                if type(code) is not int or not 0 <= code <= 255:
                    raise RuntimeError("Cube 来宾程序退出码无效")
                end["exitCode"] = code
            yield event
    if buffer:
        raise RuntimeError("执行流包含不完整帧")


def _exit_code(event: dict) -> int:
    """把 envd 的终态文字转换为稳定的 POSIX 退出码。"""
    status = event.get("status", "")
    match = re.fullmatch(r"exit status (\d+)", status)
    if match:
        return int(match.group(1))
    signal_codes = {"signal: terminated": 143, "signal: killed": 137}
    if status in signal_codes:
        return signal_codes[status]
    raise RuntimeError("Cube 执行流终态无法转换为退出码")


class CubeAdapter:
    """连接 Cube 控制面及沙盒内 envd。"""

    def __init__(self, config: CubeConfig | None = None):
        self.config = config or CubeConfig()

    def _control(self, method: str, path: str, *, timeout: float = 10, **kwargs) -> httpx.Response:
        """仅对明确提示稍后重试的读操作和恢复操作重试一次，创建和进程启动不重放。"""
        headers = {"X-API-Key": self.config.api_key} if self.config.api_key else {}
        with httpx.Client(base_url=self.config.api_url, headers=headers, timeout=timeout, trust_env=False) as client:
            response = client.request(method, path, **kwargs)
            if response.status_code == 503 and (method == "GET" or (method == "POST" and path.endswith("/connect"))):
                delay = response.headers.get("Retry-After", "")
                if delay.isdecimal() and int(delay) <= 5:
                    time.sleep(int(delay))
                    response = client.request(method, path, **kwargs)
            response.raise_for_status()
            return response

    @staticmethod
    def _proxy_headers(environment: Environment, port: int) -> dict[str, str]:
        """只把实例路由和流量凭据交给 CubeProxy。"""
        headers = {"E2b-Sandbox-Id": environment.sandbox_id, "E2b-Sandbox-Port": str(port)}
        if environment.traffic_token:
            headers["E2b-Traffic-Access-Token"] = environment.traffic_token
        return headers

    def _proxy(self, environment: Environment) -> httpx.Client:
        return httpx.Client(base_url=self.config.proxy_url, headers=self._proxy_headers(environment, 49983), trust_env=False)

    def health(self) -> dict:
        """确认控制面、模板与 HTTP 代理在线，不创建或唤醒沙盒。"""
        health = self._control("GET", "/health", timeout=5).json()
        self._control("GET", f"/templates/aliases/{self.config.template_id}", timeout=5)
        try:
            proxy = httpx.get(self.config.proxy_url + "/", timeout=5, trust_env=False)
        except httpx.HTTPError as exc:
            raise RuntimeError("CubeProxy 数据代理未能响应 HTTP 请求") from exc
        if proxy.status_code != 400 or proxy.json().get("error") != "bad request":
            raise RuntimeError(f"CubeProxy 数据代理健康探测返回异常 HTTP {proxy.status_code}")
        return health

    def create(
        self,
        *,
        mounts: list[dict],
        metadata: dict[str, str],
        envd_token: str,
        on_created: Callable[[Environment], None],
    ) -> Environment:
        """挂载独立 Workspace 并在任何用户代码运行前保护 envd。"""
        data = self._control(
            "POST",
            "/sandboxes",
            timeout=120,
            json={
                "templateID": self.config.template_id,
                "timeout": -1,
                "lifecycle": {"onTimeout": "pause", "autoResume": False},
                "network": {
                    "allowPublicTraffic": True,
                    "denyOut": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10"],
                },
                "metadata": {
                    "yuxi-sandbox": "true",
                    **metadata,
                    "host-mount": json.dumps(mounts),
                },
            },
        ).json()
        environment = Environment(data["sandboxID"], data.get("trafficAccessToken") or "", envd_token)
        on_created(environment)
        with self._proxy(environment) as client:
            client.post(
                "/init",
                json={"accessToken": environment.envd_token, "defaultUser": USER, "defaultWorkdir": WORKSPACE_PATH},
                timeout=30,
            ).raise_for_status()
        code, output = self.run_user_probe(environment, "id -u", timeout=10)
        uid = output.strip()
        if code != 0 or not uid.isdigit() or int(uid) == 0:
            raise RuntimeError("模板普通用户不可用")
        return environment

    def resume(self, environment: Environment) -> None:
        """仅在显式准备环境时唤醒原 VM。"""
        data = self._control("POST", f"/sandboxes/{environment.sandbox_id}/connect", timeout=160, json={"timeout": -1}).json()
        if data.get("sandboxID") != environment.sandbox_id or self.state(environment) != "running":
            raise RuntimeError("Cube 原实例恢复未确认")

    def state(self, environment: Environment) -> str:
        """只读详情，不触发恢复。仅明确的 404 表示实例不存在。"""
        try:
            data = self._control("GET", f"/sandboxes/{environment.sandbox_id}").json()
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise CubeInstanceNotFound("原 Cube 实例不存在") from exc
            raise
        if not isinstance(data, dict) or data.get("sandboxID") != environment.sandbox_id:
            raise RuntimeError("Cube 实例身份未确认")
        return data.get("state", "unknown")

    def _instances(self, **filters: str) -> Iterator[dict]:
        """读取全部页面，包括默认被 Cube 隐藏的创建中和异常实例。"""
        params = {"state": "running,paused,pausing,unknown", **filters}
        seen = set()
        while True:
            response = self._control("GET", "/v2/sandboxes", params=params)
            rows = response.json()
            if not isinstance(rows, list) or any(not isinstance(row, dict) or not isinstance(row.get("state"), str) for row in rows):
                raise ValueError("Cube 实例列表格式异常")
            yield from rows
            cursor = response.headers.get("x-next-token")
            if not cursor:
                return
            if cursor in seen:
                raise ValueError("Cube 实例列表分页游标重复")
            seen.add(cursor)
            params["nextToken"] = cursor

    def vm_stats(self) -> dict[str, int]:
        """统计节点全部实例，只有 running 计入活跃数。"""
        active = total = 0
        for instance in self._instances():
            total += 1
            active += instance["state"] == "running"
        return {"active_vms": active, "total_vms": total}

    def find_created(self, operation_id: str) -> list[str]:
        """先核对全部候选的操作标识和实例 ID，再允许重建删除。"""
        ids = []
        for row in self._instances(metadata=f"yuxi-operation={operation_id}"):
            if (row.get("metadata") or {}).get("yuxi-operation") != operation_id:
                raise RuntimeError("Cube 创建操作身份未确认")
            ids.append(_sandbox_id(row.get("sandboxID")))
        return ids

    def pause(self, environment: Environment) -> bool:
        """暂停原实例；返回是否由本次操作确认休眠，已暂停返回 False。"""
        state = self.state(environment)
        if state == "paused":
            return False
        if state != "running":
            raise RuntimeError("Cube 实例未就绪，无法暂停")
        self._control("POST", f"/sandboxes/{environment.sandbox_id}/pause", timeout=160)
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.state(environment).lower() == "paused":
                return True
            time.sleep(0.5)
        raise TimeoutError("Cube 未在 60 秒内完成休眠")

    def destroy(self, environment: Environment) -> None:
        """删除旧 VM，Workspace 由独立目录拥有。"""
        try:
            self._control("DELETE", f"/sandboxes/{environment.sandbox_id}", timeout=60)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise

    def run_user_probe(self, environment: Environment, command: str, *, timeout: float) -> tuple[int, bytes]:
        """按模板普通用户的登录环境核对工作区和身份。"""
        return self.run_guest_program(
            environment, user=USER, command="/bin/bash", arguments=["-lc", command], cwd=WORKSPACE_PATH, timeout=timeout
        )

    def stream_guest_program(
        self,
        environment: Environment,
        *,
        user: str,
        command: str,
        arguments: list[str],
        timeout: float,
        cwd: str = "/",
        envs: dict[str, str] | None = None,
        stdin_data: bytes | None = None,
        before_start: Callable[[], bool | None] | None = None,
    ) -> Iterator[dict]:
        """在已验证的原 VM 内执行平台指定程序，返回 envd 事件。"""
        process = {"cmd": command, "args": arguments, "cwd": cwd}
        if envs is not None:
            process["envs"] = envs
        payload = {"process": process, "stdin": stdin_data is not None}
        if self.state(environment) != "running":
            raise StateConflictError("当前 Cube 未运行", code="sandbox_changed")
        body = json.dumps(payload).encode()
        headers = {
            "Content-Type": "application/connect+json",
            "Connect-Protocol-Version": "1",
            "Connect-Content-Encoding": "identity",
            "Authorization": "Basic " + base64.b64encode(f"{user}:".encode()).decode(),
            "X-Access-Token": environment.envd_token,
            "Connect-Timeout-Ms": str(int(timeout * 1000)),
        }
        ended = False
        address = "/process.Process"
        with self._proxy(environment) as client:
            # 控制面查询与启动间可能已取消 Run，在发送进程请求前重验。
            if before_start is not None and before_start() is False:
                return
            with client.stream(
                "POST",
                f"{address}/Start",
                content=b"\x00" + struct.pack(">I", len(body)) + body,
                headers=headers,
                timeout=httpx.Timeout(connect=15, read=timeout + 10, write=30, pool=15),
            ) as response:
                response.raise_for_status()
                for event in connect_events(response.iter_raw()):
                    if "end" in event:
                        ended = True
                    yield event
                    if "start" in event and stdin_data is not None:
                        self._send_process_stdin(client, address, headers, event["start"]["pid"], stdin_data)
            if not ended:
                raise RuntimeError("执行流中断，未取得终态")

    def _send_process_stdin(self, client: httpx.Client, address: str, headers: dict[str, str], pid: int, stdin_data: bytes) -> None:
        """向同一 envd 进程按序发送全部字节及 EOF。"""
        headers = {**headers, "Content-Type": "application/json"}
        process = {"pid": pid}
        for offset in range(0, len(stdin_data), 65536):
            data = base64.b64encode(stdin_data[offset : offset + 65536]).decode()
            response = client.post(f"{address}/SendInput", json={"process": process, "input": {"stdin": data}}, headers=headers, timeout=30)
            if not self._stdin_request_succeeded(response, pid):
                return
        response = client.post(f"{address}/CloseStdin", json={"process": process}, headers=headers, timeout=30)
        self._stdin_request_succeeded(response, pid)

    @staticmethod
    def _stdin_request_succeeded(response: httpx.Response, pid: int) -> bool:
        """识别固定 envd 版本的输入关闭竞态，实际退出由 Start 流确认。"""
        if response.status_code in (404, 500):
            try:
                error = response.json()
            except ValueError:
                error = None
            if isinstance(error, dict):
                code, message = error.get("code"), error.get("message")
                if response.status_code == 404 and code == "not_found" and message == f"process with pid {pid} not found":
                    return False
                if response.status_code == 500:
                    if code == "unknown" and message == "error closing stdin: close |1: file already closed":
                        return False
                    if code == "internal":
                        prefix = f"error writing to stdin: error writing to stdin of process '{pid}': write |1: "
                        if message in (prefix + "file already closed", prefix + "broken pipe"):
                            return False
        response.raise_for_status()
        return True

    def run_guest_program(
        self,
        environment: Environment,
        *,
        user: str,
        command: str,
        arguments: list[str],
        timeout: float,
        cwd: str = "/",
        stdin_data: bytes | None = None,
        before_start: Callable[[], bool | None] | None = None,
    ) -> tuple[int, bytes]:
        """通过 envd 执行平台指定的程序，私有输入发送完毕后关闭 stdin。"""
        exit_code = None
        stdout = bytearray()
        with closing(
            self.stream_guest_program(
                environment,
                user=user,
                cwd=cwd,
                command=command,
                arguments=arguments,
                timeout=timeout,
                stdin_data=stdin_data,
                before_start=before_start,
            )
        ) as events:
            for event in events:
                if (chunk := event.get("data", {}).get("stdout")) is not None:
                    stdout.extend(chunk)
                    if len(stdout) > 4096:
                        raise RuntimeError("Cube 来宾程序输出超出限制")
                if "end" in event:
                    exit_code = event["end"]["exitCode"]
        if exit_code is None:
            raise RuntimeError("Cube 进程退出未确认")
        return exit_code, bytes(stdout)

    def browser_view_endpoint(self, environment: Environment) -> tuple[str, dict[str, str]]:
        """沿用 CubeProxy 数据面路由头，管理密钥和 envd 凭据不进入观看连接。"""
        if self.state(environment) != "running":
            raise StateConflictError("当前 Cube 未运行", code="sandbox_changed")
        uri = self.config.proxy_url.replace("http://", "ws://", 1) + "/view"
        return uri, self._proxy_headers(environment, 6081)
