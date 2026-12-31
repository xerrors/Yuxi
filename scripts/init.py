"""创建新部署的配置。已有文件只做校验，不补写或替换。"""

import base64
import getpass
import json
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path

APP_SECRETS = ("JWT_SECRET_KEY", "API_KEY_DERIVATION_SECRET")
SECURITY = (*APP_SECRETS, "SANDBOX_RUNNER_TOKEN")
CONTAINER_IMAGE = ("SANDBOX_CONTAINER_IMAGE", "SANDBOX_CONTAINER_IMAGE_DIGEST")
ENCRYPTION = "YUXI_ENCRYPTION_KEY"
STORAGE = (
    "POSTGRES_PASSWORD",
    "NEO4J_PASSWORD",
    "MINIO_ACCESS_KEY",
    "MINIO_SECRET_KEY",
)
PERSISTENT = (*SECURITY, ENCRYPTION, "SANDBOX_POSTGRES_PASSWORD", *STORAGE)
MANAGED = (
    *PERSISTENT,
    "SILICONFLOW_API_KEY",
    "WEB_SEARCH_PROVIDER",
    "DOUBAO_SEARCH_API_KEY",
    "TAVILY_API_KEY",
    "DEEPSEEK_API_KEY",
    "YUXI_INSTANCE_ID",
    "YUXI_ENV",
    "SANDBOX_POSTGRES_URL",
    "CUBE_ENDPOINT",
    "CUBE_API_KEY",
    "CUBE_PROXY_NODE_IP",
    "CUBE_PROXY_PORT_HTTP",
    "CUBE_TEMPLATE_ID",
    "CUBE_NODE_USER_DATA_DIR",
    "CUBE_NODE_SKILL_PROJECTION_DIR",
    "SANDBOX_BACKEND",
    "SANDBOX_RUNNER_URL",
    *CONTAINER_IMAGE,
    "SANDBOX_CONTAINER_NETWORK",
    "SANDBOX_CONTAINER_UID",
    "SANDBOX_CONTAINER_GID",
    "COMPOSE_PROJECT_NAME",
    "YUXI_STATE_DIR",
    "YUXI_FRONTEND_PORT",
    "YUXI_PUBLIC_URL",
    "ABRIDGE_PUBLIC_ORIGIN",
    "YUXI_ABRIDGE_PORT",
)
IMAGES = [
    "alpine:3.20",
    "python:3.13-slim",
    "node:24-slim",
    "node:22-alpine",
    "milvusdb/milvus:v3.0.2",
    "neo4j:5.26.29",
    "ghcr.io/astral-sh/uv:0.12.6",
    "nginx:alpine",
    "quay.io/coreos/etcd:v3.5.25",
    "postgres:16",
    "redis:7.4.10-alpine",
]


class InitError(Exception):
    """错误只包含配置项名称和修复提示。"""


def encode_value(name, value):
    """按 Compose 双引号规则保存字面量，禁止通过换行增加配置项。"""
    if re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", value):
        raise InitError(
            f"{name} must be a single-line value without control characters."
        )
    if re.search(r"""[\s$#"'\\]""", value):
        return (
            '"'
            + value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "$$")
            + '"'
        )
    return value


def check_assignments(content):
    """Compose 会忽略重复赋值、密钥两端空白和引号后的多余文字。初始化拒绝这些歧义。"""
    assigned = set()
    for line in content.decode("utf-8-sig").splitlines():
        match = re.fullmatch(r"\s*(?:export\s+)?(\w+)\s*[=:](.*)", line)
        if not match or match[1] not in MANAGED:
            continue
        name, raw = match.groups()
        if name in assigned:
            raise InitError(f"{name} has duplicate assignments.")
        assigned.add(name)
        if raw.lstrip().startswith(("'", '"')):
            if not re.fullmatch(r"""\s*(["'])(?:\\.|(?!\1)[^\\])*\1\s*(?:#.*)?""", raw):
                raise InitError(
                    f"{name} has an invalid quote. Check Docker Compose syntax."
                )
        elif name in SECURITY:
            value = re.split(r" +#", raw, maxsplit=1)[0]
            if value != value.strip():
                raise InitError(f"{name} has surrounding whitespace.")
    return assigned


def resolve(work):
    """让 Compose 在独立目录读取候选文件，隔离宿主业务环境，屏蔽可能含凭据的诊断。"""
    allowed = (
        "PATH",
        "HOME",
        "DOCKER_CONFIG",
        "USERPROFILE",
        "SYSTEMROOT",
        "PROGRAMDATA",
        "TEMP",
        "TMP",
    )
    probe = {name: "${" + name + ":-}" for name in MANAGED}
    project = {
        "name": "yuxi-init",
        "services": {"check": {"image": "busybox", "environment": probe}},
    }
    try:
        result = subprocess.run(
            [
                "docker",
                "compose",
                "--env-file",
                "candidate",
                "-f",
                "-",
                "config",
                "--format",
                "json",
            ],
            cwd=work,
            env={k: os.environ[k] for k in allowed if k in os.environ},
            input=json.dumps(project).encode(),
            capture_output=True,
            check=True,
        )
        rendered = json.loads(result.stdout)["services"]["check"]["environment"]
        # config 输出可再次作为 Compose 文件使用，美元符被多转义了一次。
        return {name: rendered[name].replace("$$", "$") for name in MANAGED}
    except (
        OSError,
        subprocess.CalledProcessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        raise InitError(
            "Cannot verify the environment file. Install Docker Compose and check the file syntax."
        ) from None


def check_credentials(values, assigned):
    """旧文件可以没有新增的密钥，但显式引用不能解析成空值。"""
    seen = set()
    for name in PERSISTENT:
        value = values[name]
        if not value and name not in APP_SECRETS and name not in assigned:
            continue
        if not value.strip():
            raise InitError(f"{name} must not be blank.")
        encode_value(name, value)
        if name == ENCRYPTION and not re.fullmatch(r"[a-zA-Z0-9_+/-]{43}=", value):
            raise InitError(f"{name} must be a valid Fernet key.")
        if name in SECURITY:
            if not re.fullmatch(r"[ -~]{32,}", value) or value.strip(" \"'") != value:
                raise InitError(
                    f"{name} requires at least 32 printable ASCII characters without surrounding whitespace or quotes."
                )
            if value in seen:
                raise InitError(f"{name} must not reuse another security secret.")
            seen.add(value)


def check_deployment(values):
    """按部署模式检查必填项，返回对应的 Compose 文件名。"""
    if values["WEB_SEARCH_PROVIDER"].strip().lower() not in (
        "",
        "tavily",
        "deepseek",
        "doubao",
    ):
        raise InitError("WEB_SEARCH_PROVIDER must be tavily, deepseek or doubao.")
    if values["SANDBOX_BACKEND"] not in ("cube", "container"):
        raise InitError("SANDBOX_BACKEND must be cube or container.")
    required = [
        "SILICONFLOW_API_KEY",
        "YUXI_INSTANCE_ID",
        ENCRYPTION,
        "SANDBOX_RUNNER_TOKEN",
    ]
    if not values["SANDBOX_POSTGRES_URL"].strip():
        required.append("SANDBOX_POSTGRES_PASSWORD")
    production = values["YUXI_ENV"] == "production"
    if production:
        required.extend(STORAGE)
        if not values["YUXI_PUBLIC_URL"] or not values["ABRIDGE_PUBLIC_ORIGIN"]:
            print(
                "Missing public origins default to localhost. Set YUXI_PUBLIC_URL and ABRIDGE_PUBLIC_ORIGIN.",
                file=sys.stderr,
            )
        if values["SANDBOX_BACKEND"] == "container":
            required.extend(CONTAINER_IMAGE)
            digest = values["SANDBOX_CONTAINER_IMAGE_DIGEST"]
            if digest and not digest.startswith("sha256:"):
                raise InitError(
                    "SANDBOX_CONTAINER_IMAGE_DIGEST must start with sha256:"
                )
    for name in required:
        if not values[name].strip():
            raise InitError(f"{name} is required.")
    return "docker-compose.prod.yml" if production else "docker-compose.yml"


def initial_content(values):
    """补齐首次安装的输入，保留预期值供 Compose 读回比对。"""
    values.setdefault("SANDBOX_BACKEND", "container")
    production = values.get("YUXI_ENV") == "production"
    if os.getenv("YUXI_INIT_NON_INTERACTIVE") != "1" and sys.stdin.isatty():
        warnings.simplefilter("error", getpass.GetPassWarning)
        if not values.get("SILICONFLOW_API_KEY"):
            values["SILICONFLOW_API_KEY"] = getpass.getpass("SILICONFLOW_API_KEY: ")
        for name in (*APP_SECRETS, "YUXI_INSTANCE_ID"):
            if name not in values:
                answer = getpass.getpass(f"{name} (Enter to auto-generate): ")
                if answer:
                    values[name] = answer
        if production and values["SANDBOX_BACKEND"] == "container":
            for name in CONTAINER_IMAGE:
                if not values.get(name):
                    values[name] = input(f"{name}: ")
    generated = SECURITY + STORAGE if production else SECURITY
    for name in generated:
        values.setdefault(name, secrets.token_hex(32))
    if not values.get("SANDBOX_POSTGRES_URL"):
        values.setdefault("SANDBOX_POSTGRES_PASSWORD", secrets.token_hex(32))
    values.setdefault("YUXI_INSTANCE_ID", "instance-" + secrets.token_hex(8))
    values.setdefault(
        ENCRYPTION, base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    )
    return "".join(
        f"{name}={encode_value(name, value)}\n" for name, value in values.items()
    ).encode()


def read_target(path):
    """拒绝链接、设备和命名管道。打开文件后再核对文件身份。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise InitError(
            "The environment file must be a regular file, not a symlink or directory."
        )
    fd = os.open(
        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(fd, "rb") as stream:
        if not os.path.samestat(info, os.fstat(fd)):
            raise InitError("The environment file changed during initialization.")
        return stream.read()


def prepare_images():
    """沿用镜像站失败后改从原仓库下载的脚本。"""
    if os.name == "nt":
        pull = [
            "powershell.exe",
            "-NoProfile",
            "-File",
            Path(__file__).with_name("pull_image.ps1"),
        ]
    else:
        pull = ["bash", Path(__file__).with_name("pull_image.sh")]
    for image in IMAGES:
        inspect = subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True, check=False
        )
        if (
            inspect.returncode
            and subprocess.run([*pull, image], check=False).returncode
        ):
            raise InitError(f"Failed to prepare {image}.")


def run():
    """校验通过后用硬链接发布新文件。若有人抢先创建了目标，系统会拒绝覆盖。"""
    os.umask(0o077)
    if sys.argv[1:] not in ([], ["--validate-security-env"]):
        raise InitError("Unknown initialization argument.")
    security_only = bool(sys.argv[1:])
    path = Path(os.getenv("YUXI_ENV_FILE") or ".env")
    original = read_target(path)
    fresh = original is None
    if fresh and security_only:
        raise InitError("The environment file does not exist.")
    if not security_only and any(
        os.getenv(name) not in (None, "", "0", "1")
        for name in ("YUXI_INIT_NON_INTERACTIVE", "YUXI_INIT_SKIP_IMAGES")
    ):
        raise InitError(
            "YUXI_INIT_NON_INTERACTIVE and YUXI_INIT_SKIP_IMAGES must be 0 or 1."
        )
    supplied = (
        {}
        if security_only
        else {name: os.environ[name] for name in MANAGED if name in os.environ}
    )
    for name in PERSISTENT:
        if name in supplied and not supplied[name].strip():
            raise InitError(f"{name} must not be blank.")
    content = initial_content(supplied) if fresh else original
    assigned = check_assignments(content)
    with tempfile.TemporaryDirectory(
        prefix=".env.init.", dir=path.parent if fresh else None
    ) as folder:
        work = Path(folder)
        candidate = work / "candidate"
        with candidate.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        values = resolve(work)
        for name, value in supplied.items():
            if values[name] != value:
                raise InitError(
                    f"{name} differs from the Compose value. Existing files are never updated."
                )
        check_credentials(values, assigned)
        if security_only:
            return
        compose = check_deployment(values)
        if fresh:
            if os.getenv("YUXI_INIT_SKIP_IMAGES") != "1":
                prepare_images()
            if read_target(candidate) != content:
                raise InitError("The candidate changed during initialization.")
            try:
                os.link(candidate, path)
            except FileExistsError:
                raise InitError(
                    "The environment file was created during initialization. Check it and retry."
                ) from None
    print(
        "Configuration created."
        if fresh
        else "Existing configuration verified. No changes made."
    )
    if path == Path(".env") and compose == "docker-compose.yml":
        print("Start services with docker compose up -d.")
    else:
        print(
            f"Start services with docker compose --env-file {shlex.quote(str(path))} -f {compose} up -d. Keep YUXI_ENV_FILE set."
        )


if __name__ == "__main__":
    try:
        run()
    except InitError as error:
        sys.exit(str(error))
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        sys.exit("Secure input cancelled or unavailable.")
    except (OSError, UnicodeError):
        sys.exit(
            "Cannot read or create the environment file. Check permissions, UTF-8 encoding and hard link support."
        )
