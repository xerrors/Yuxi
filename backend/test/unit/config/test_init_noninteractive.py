import base64
import json
import os
import shlex
import shutil
import subprocess
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from test.unit.config._shared import project_root


def isolated_environment():
    """子进程只继承工具定位信息，避免应用导入的真实凭据污染合成用例。"""
    return {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "HOME", "TMPDIR", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"}
    }


def run_init(tmp_path: Path, **overrides):
    """以关闭标准输入的真实 shell 入口初始化隔离环境。"""
    env = isolated_environment()
    env.update(YUXI_ENV_FILE=".env.prod", YUXI_INIT_NON_INTERACTIVE="1", YUXI_INIT_SKIP_IMAGES="1")
    env.update(overrides)
    return subprocess.run(
        ["bash", str(project_root() / "scripts/init.sh")],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
    )


def run_powershell_init(tmp_path: Path, **overrides):
    """使用与 Bash 相同的隔离环境运行 PowerShell 入口。"""
    return subprocess.run(
        ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(project_root() / "scripts/init.ps1")],
        cwd=tmp_path,
        env={**isolated_environment(), "YUXI_INIT_NON_INTERACTIVE": "1", "YUXI_INIT_SKIP_IMAGES": "1", **overrides},
        capture_output=True,
        timeout=5,
    )


def read_env(tmp_path: Path):
    """回读初始化实际写入的变量。"""
    return dict(
        line.split("=", 1) for line in (tmp_path / ".env.prod").read_text().splitlines() if "=" in line and not line.startswith("#")
    )


def test_env_overrides_create_selected_file_and_preserve_secrets_on_rerun(tmp_path):
    """环境输入写入独立文件，重复初始化保留持久密钥。"""
    result = run_init(
        tmp_path,
        SILICONFLOW_API_KEY="test-api-key",
        YUXI_INSTANCE_ID="Production",
        WEB_SEARCH_PROVIDER="tavily",
        TAVILY_API_KEY="test-search-key",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    values = read_env(tmp_path)
    assert values["SILICONFLOW_API_KEY"] == "test-api-key"
    assert values["YUXI_INSTANCE_ID"] == "Production"
    assert values["TAVILY_API_KEY"] == "test-search-key"
    assert values["SANDBOX_BACKEND"] == "container"
    assert len(values["SANDBOX_RUNNER_TOKEN"]) >= 32
    assert "--profile" not in result.stdout
    assert "docker compose --env-file .env.prod -f docker-compose.yml up -d" in result.stdout
    assert len(values["JWT_SECRET_KEY"]) >= 32
    assert values["JWT_SECRET_KEY"] != values["API_KEY_DERIVATION_SECRET"]
    assert not (tmp_path / ".env").exists()
    assert (tmp_path / ".env.prod").stat().st_mode & 0o777 == 0o600
    assert "test-api-key" not in result.stdout + result.stderr
    path = tmp_path / ".env.prod"
    path.chmod(0o400)
    before = path.stat()
    result = run_init(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert read_env(tmp_path) == values
    assert path.stat().st_ino == before.st_ino
    assert path.stat().st_mode == before.st_mode
    assert path.stat().st_mtime_ns == before.st_mtime_ns


def test_incomplete_configuration_is_never_filled_from_environment(tmp_path):
    """升级只能核对原件。凭据缺项时，显式提供的值也不能掩盖问题。"""
    path = tmp_path / ".env.prod"
    assert run_init(tmp_path, SILICONFLOW_API_KEY="synthetic-key").returncode == 0
    before = "".join(line for line in path.read_text().splitlines(keepends=True) if not line.startswith("YUXI_ENCRYPTION_KEY="))
    path.write_text(before)
    result = run_init(tmp_path, YUXI_ENCRYPTION_KEY=Fernet.generate_key().decode())
    assert result.returncode != 0
    assert "YUXI_ENCRYPTION_KEY" in result.stderr
    assert path.read_text() == before


@pytest.mark.skipif(not shutil.which("pwsh"), reason="需要 PowerShell 验证两个初始化入口")
def test_powershell_and_bash_share_the_selected_production_configuration(tmp_path):
    """PowerShell 创建指定生产文件，Bash 重跑可沿用全部凭据，不碰默认文件。"""
    (tmp_path / ".env").write_bytes(b"# independent deployment\n")
    result = run_powershell_init(
        tmp_path, YUXI_ENV_FILE=".env.prod", YUXI_ENV="production", SILICONFLOW_API_KEY="test-key", SANDBOX_BACKEND="cube"
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".env").read_bytes() == b"# independent deployment\n"
    assert b"docker-compose.prod.yml" in result.stdout
    values = read_env(tmp_path)
    assert values["SANDBOX_BACKEND"] == "cube"
    assert values["YUXI_ENV"] == "production"
    for name in ("POSTGRES_PASSWORD", "NEO4J_PASSWORD", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY"):
        assert len(values[name]) >= 32
    before = (tmp_path / ".env.prod").read_bytes()
    assert run_init(tmp_path).returncode == 0
    assert (tmp_path / ".env.prod").read_bytes() == before


def complete_env(**updates):
    """已部署的测试配置。值为 None 时模拟缺失字段。"""
    fields = {
        "SILICONFLOW_API_KEY": "test-key",
        "YUXI_INSTANCE_ID": "test-instance",
        "JWT_SECRET_KEY": "j" * 64,
        "API_KEY_DERIVATION_SECRET": "a" * 64,
        "YUXI_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "SANDBOX_BACKEND": "container",
        "SANDBOX_RUNNER_TOKEN": "r" * 64,
        "SANDBOX_POSTGRES_PASSWORD": "p" * 64,
        **updates,
    }
    return "".join(f"{name}={value}\n" for name, value in fields.items() if value is not None)


def stub_image_commands(folder, behavior):
    """配置读取走真实 Compose。只替代检查和下载镜像的外部操作。"""
    docker = folder / "docker"
    command = shlex.quote(shutil.which("docker"))
    docker.write_text(f'#!/bin/sh\nif [ "$1" = compose ]; then exec {command} "$@"; fi\n{behavior}\n')
    docker.chmod(0o700)
    return f"{folder}{os.pathsep}{os.environ['PATH']}"


@pytest.mark.parametrize(
    "shell", ["bash", pytest.param("pwsh", marks=pytest.mark.skipif(not shutil.which("pwsh"), reason="需要 PowerShell"))]
)
def test_concurrent_initialization_cannot_replace_winner(tmp_path, shell):
    """第一个进程准备镜像时，另一个入口已创建配置，第一个进程不得替换该文件。"""
    path = tmp_path / ".env.prod"
    tools = stub_image_commands(
        tmp_path,
        ": > ready\nwhile [ ! -e release ]; do sleep 0.02; done",
    )
    settings = {
        "YUXI_ENV_FILE": path.name,
        "YUXI_INIT_NON_INTERACTIVE": "1",
        "SILICONFLOW_API_KEY": "test-key",
    }
    with subprocess.Popen(
        [str(project_root() / "scripts/init.sh")],
        cwd=tmp_path,
        env={**isolated_environment(), **settings, "PATH": tools},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as first:
        try:
            started = time.monotonic()
            while not (tmp_path / "ready").exists():
                assert first.poll() is None and time.monotonic() - started < 10
                time.sleep(0.02)
            assert not path.exists()
            create = run_powershell_init if shell == "pwsh" else run_init
            result = create(tmp_path, **settings)
            assert result.returncode == 0
            published = path.read_bytes()
        finally:
            (tmp_path / "release").touch()
        assert first.wait(timeout=10) != 0
    assert path.read_bytes() == published
    assert not list(tmp_path.glob(".env.init.*"))


@pytest.mark.parametrize("failure", ["empty", "rotate", "reused", "malformed", "duplicate", "invalid", "late"])
def test_failed_upgrade_leaves_the_original_configuration_intact(tmp_path, failure):
    """持久密钥冲突或后续校验失败都不能留下半份配置，也不能改变原文件权限。"""
    path = tmp_path / ".env.prod"
    original = Fernet.generate_key().decode()
    overrides = {}
    encrypted = f"'{original}' # keep this key"
    if failure == "empty":
        overrides["YUXI_ENCRYPTION_KEY"] = ""
    elif failure == "rotate":
        overrides["YUXI_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    elif failure == "reused":
        overrides["JWT_SECRET_KEY"] = "a" * 64
    elif failure == "malformed":
        encrypted = f"'{original}"
    elif failure == "duplicate":
        encrypted += f"\nYUXI_ENCRYPTION_KEY={original}"
    elif failure == "invalid":
        encrypted = "invalid-fernet-key"
    else:
        overrides["SANDBOX_BACKEND"] = "invalid"
    path.write_text("# preserved\n" + complete_env(YUXI_ENCRYPTION_KEY=encrypted))
    path.chmod(0o640)
    before = path.read_bytes()
    result = run_init(tmp_path, **overrides)
    assert result.returncode != 0
    assert path.read_bytes() == before
    assert path.stat().st_mode & 0o777 == 0o640
    assert list(tmp_path.iterdir()) == [path]
    assert original not in result.stdout + result.stderr


def test_upgrade_preserves_credentials_and_comments(tmp_path, monkeypatch):
    """重跑保留旧密钥与注释，应用可解开升级前保存的 OAuth 凭据。"""
    from yuxi.modules.extensions.mcp.oauth_config import decrypt, encrypt

    key = Fernet.generate_key().decode()
    monkeypatch.setenv("YUXI_ENCRYPTION_KEY", key)
    credential = {"refresh_token": "synthetic-upgrade-token"}
    ciphertext = encrypt(credential)
    path = tmp_path / ".env.prod"
    original = f"# extra setting\nCUSTOM=value\nYUXI_ENCRYPTION_KEY='{key}' # saved key\n"
    original += complete_env(YUXI_ENCRYPTION_KEY=None)
    path.write_text(original)
    path.chmod(0o600)
    for overrides in ({}, {"YUXI_ENCRYPTION_KEY": key}):
        result = run_init(tmp_path, SILICONFLOW_API_KEY="test-key", **overrides)
        assert result.returncode == 0, result.stderr
        assert path.read_text() == original
        assert path.stat().st_mode & 0o777 == 0o600
        persisted = read_env(tmp_path)["YUXI_ENCRYPTION_KEY"].split("'")[1]
        monkeypatch.setenv("YUXI_ENCRYPTION_KEY", persisted)
        assert decrypt(ciphertext) == credential
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "assignment",
    [
        "YUXI_ENCRYPTION_KEY = '{key}' # old key",
        'export YUXI_ENCRYPTION_KEY = "{key}"',
        "YUXI_ENCRYPTION_KEY: {key}",
        "YUXI_ENCRYPTION_KEY= {key}   ",
        "ORIGINAL={key}\nYUXI_ENCRYPTION_KEY=${{ORIGINAL}}",
    ],
)
def test_legacy_encryption_key_survives_a_new_shell(tmp_path, assignment):
    """Compose 重读旧格式的密钥后仍能解密，当前进程的环境变量不能掩盖文件错误。"""
    if not shutil.which("docker"):
        pytest.skip("需要 Docker Compose 命令验证旧部署")
    key = base64.b64encode(b"\xfb\xff" * 16).decode()
    ciphertext = Fernet(key).encrypt(b"old credential")
    legacy = assignment.format(key=key) + "\n"
    path = tmp_path / ".env.prod"
    legacy += complete_env(YUXI_ENCRYPTION_KEY=None)
    path.write_text(legacy)
    (tmp_path / "compose.yml").write_text("invalid project: [")
    result = run_init(tmp_path, SILICONFLOW_API_KEY="test-key", YUXI_ENCRYPTION_KEY=key, COMPOSE_FILE="missing.yml")
    assert result.returncode == 0, result.stderr
    assert path.read_text() == legacy
    rendered = subprocess.run(
        ["docker", "compose", "--env-file", str(path), "-p", "test-init", "-f", "-", "config", "--format", "json"],
        input='services: {probe: {image: busybox, environment: {KEY: "${YUXI_ENCRYPTION_KEY}"}}}\n',
        cwd=tmp_path,
        env=isolated_environment(),
        capture_output=True,
        text=True,
        check=True,
    )
    saved = json.loads(rendered.stdout)["services"]["probe"]["environment"]["KEY"]
    assert Fernet(saved).decrypt(ciphertext) == b"old credential"


@pytest.mark.parametrize("invalid", ["TYPO! BAD", "OTHER='unfinished", "OTHER=${UNFINISHED"])
def test_invalid_file_is_not_replaced_even_when_overrides_are_valid(tmp_path, invalid):
    """未受管的配置行解析失败也要保留原文件，错误输出不含原文。"""
    path = tmp_path / ".env.prod"
    path.write_text(complete_env() + invalid + "\n")
    before = path.read_bytes()
    result = run_init(tmp_path, SILICONFLOW_API_KEY="test-key")
    assert result.returncode != 0 and "Compose" in result.stderr
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]
    assert invalid not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "name",
    [
        "JWT_SECRET_KEY",
        "API_KEY_DERIVATION_SECRET",
        "YUXI_ENCRYPTION_KEY",
        "SANDBOX_RUNNER_TOKEN",
        "SANDBOX_POSTGRES_PASSWORD",
        "POSTGRES_PASSWORD",
        "NEO4J_PASSWORD",
        "MINIO_ACCESS_KEY",
        "MINIO_SECRET_KEY",
    ],
)
def test_conflicting_secret_cannot_override_a_reference(tmp_path, name):
    """文件引用的凭据优先。显式覆盖冲突时必须指出具体字段，不输出密钥。"""
    path = tmp_path / ".env.prod"
    original = Fernet.generate_key().decode()
    path.write_text(f"ORIGINAL={original}\n" + complete_env(**{name: "${ORIGINAL}"}))
    before = path.read_bytes()
    assert run_init(tmp_path, **{name: original}).returncode == 0
    replacement = Fernet.generate_key().decode()
    result = run_init(tmp_path, **{name: replacement})
    assert result.returncode != 0 and name in result.stderr
    assert path.read_bytes() == before
    for value in (original, replacement):
        assert value not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "invalid", ["reused", "missing", "short", "non_ascii_runner", "runner_jwt", "runner_api", "runner_jwt_literal", "runner_api_literal"]
)
def test_secret_validation_and_upgrade_use_the_resolved_values(tmp_path, invalid):
    """长变量名不能掩盖重复、空白、太短或含非 ASCII 字符的凭据。"""
    path = tmp_path / ".env.prod"
    jwt = Fernet.generate_key().decode()
    derived = {"reused": jwt, "missing": "", "short": "short"}.get(invalid, Fernet.generate_key().decode())
    extra = {
        "non_ascii_runner": f"RUNNER={'密' * 34}\nSANDBOX_RUNNER_TOKEN=${{RUNNER}}\n",
        "runner_jwt": "SANDBOX_RUNNER_TOKEN=${JWT_SECRET_KEY}\n",
        "runner_api": "SANDBOX_RUNNER_TOKEN=${API_KEY_DERIVATION_SECRET}\n",
        "runner_jwt_literal": f"SANDBOX_RUNNER_TOKEN={jwt}\n",
        "runner_api_literal": f"SANDBOX_RUNNER_TOKEN={derived}\n",
    }.get(invalid, "")
    path.write_text(
        f"FIRST_APPLICATION_SECRET_FOR_TESTS={jwt}\nSECOND_APPLICATION_SECRET_FOR_TESTS={derived}\n"
        "JWT_SECRET_KEY=${FIRST_APPLICATION_SECRET_FOR_TESTS}\nAPI_KEY_DERIVATION_SECRET=${SECOND_APPLICATION_SECRET_FOR_TESTS}\n"
        f"{extra}" + complete_env(JWT_SECRET_KEY=None, API_KEY_DERIVATION_SECRET=None, SANDBOX_RUNNER_TOKEN=None if extra else "r" * 64)
    )
    before = path.read_bytes()
    checked = subprocess.run(
        ["bash", str(project_root() / "scripts/init.sh"), "--validate-security-env"],
        cwd=tmp_path,
        env={**isolated_environment(), "YUXI_ENV_FILE": path.name},
        capture_output=True,
        text=True,
        timeout=10,
    )
    upgraded = run_init(tmp_path, SILICONFLOW_API_KEY="test-key")
    for result in (checked, upgraded):
        assert result.returncode != 0
        assert ("SANDBOX_RUNNER_TOKEN" if extra else "API_KEY_DERIVATION_SECRET") in result.stderr
        assert jwt not in result.stdout + result.stderr
    assert path.read_bytes() == before


def test_distinct_secret_references_survive_repeated_initialization(tmp_path):
    """已有引用与输入值相符时保留原文，短变量名不影响密钥长度判断。"""
    if not shutil.which("docker"):
        pytest.skip("需要 Docker Compose 命令验证旧部署")
    jwt, derived = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    password = ' 密码a<b&c>d"e\\f$g '
    path = tmp_path / ".env.prod"
    initial = (
        f"FIRST={jwt}\nSECOND={derived}\nDATABASE='{password}'\n"
        "JWT_SECRET_KEY=${FIRST}\nAPI_KEY_DERIVATION_SECRET=${SECOND}\nPOSTGRES_PASSWORD=${DATABASE}\n"
    )
    initial += complete_env(JWT_SECRET_KEY=None, API_KEY_DERIVATION_SECRET=None)
    path.write_text(initial)
    result = run_init(
        tmp_path, SILICONFLOW_API_KEY="test-key", JWT_SECRET_KEY=jwt, API_KEY_DERIVATION_SECRET=derived, POSTGRES_PASSWORD=password
    )
    assert result.returncode == 0, result.stderr
    assert path.read_text() == initial
    before = path.read_bytes()
    assert run_init(tmp_path).returncode == 0
    assert path.read_bytes() == before


def test_explicit_deployment_settings_must_match_the_file(tmp_path):
    """拒绝把开发部署切到生产环境，同一份文件不会悄悄改变用途。"""
    path = tmp_path / ".env.prod"
    original = "COMPOSE_PROJECT_NAME=dev\nYUXI_ENV=${COMPOSE_PROJECT_NAME}\n" + complete_env()
    path.write_text(original)
    assert run_init(tmp_path).returncode == 0
    result = run_init(tmp_path, COMPOSE_PROJECT_NAME="production")
    assert result.returncode != 0
    assert "COMPOSE_PROJECT_NAME" in result.stderr
    assert path.read_text() == original


@pytest.mark.parametrize("mock_docker", [False, True])
def test_missing_compose_or_empty_config_output_blocks_publication(tmp_path, mock_docker):
    """离线禁止拉镜像，仍须由宿主 Compose 校验成功才能写入。"""
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("bash", "python3"):
        if location := shutil.which(name):
            (tools / name).symlink_to(location)
    if mock_docker:
        docker = tools / "docker"
        docker.write_text("#!/bin/sh\nexit 0\n")
        docker.chmod(0o700)
    result = run_init(tmp_path, PATH=str(tools), SILICONFLOW_API_KEY="synthetic")
    assert result.returncode != 0 and "Compose" in result.stderr
    assert not (tmp_path / ".env.prod").exists()
    assert not list(tmp_path.glob(".env.init.*"))


def test_init_refuses_environment_symlinks(tmp_path):
    """环境文件指向其他文件时，初始化不能改目标、替换链接或更改权限。"""
    target = tmp_path / "shared"
    target.write_text("# untouched\n")
    target.chmod(0o640)
    link = tmp_path / ".env.prod"
    link.symlink_to(target)
    result = run_init(tmp_path, SILICONFLOW_API_KEY="test-key")
    assert result.returncode != 0
    assert link.is_symlink() and target.read_text() == "# untouched\n"
    assert target.stat().st_mode & 0o777 == 0o640


def test_missing_api_key_fails_without_prompt(tmp_path):
    """无人值守缺少必填项时返回明确错误。"""
    result = run_init(tmp_path, SILICONFLOW_API_KEY="")
    assert result.returncode != 0
    assert "SILICONFLOW_API_KEY" in result.stderr
    assert not list(tmp_path.iterdir())


def test_existing_file_checks_configuration_without_pulling_images(tmp_path):
    """校验已有部署不依赖镜像仓库，也不要求主动关闭镜像下载。"""
    tools = stub_image_commands(tmp_path, ": > unexpected-image-command\nexit 1")
    path = tmp_path / ".env.prod"
    original = complete_env()
    path.write_text(original)
    result = run_init(tmp_path, PATH=tools, YUXI_INIT_SKIP_IMAGES="0")
    assert result.returncode == 0
    assert not (tmp_path / "unexpected-image-command").exists()
    assert path.read_text() == original


def test_copied_scripts_never_publish_after_image_failure(tmp_path):
    """从独立脚本目录启动，镜像站和原仓库都失败，目标目录不留下半份配置。"""
    scripts = tmp_path / "copied scripts"
    scripts.mkdir()
    for name in ("init.sh", "init.py", "pull_image.sh"):
        shutil.copy(project_root() / "scripts" / name, scripts)
    path = tmp_path / "production settings"
    tools = stub_image_commands(scripts, 'if [ "$1" = pull ]; then echo "$2" >> attempts; fi\nexit 1')
    result = subprocess.run(
        ["bash", "init.sh"],
        cwd=scripts,
        env={
            **isolated_environment(),
            "PATH": tools,
            "YUXI_ENV_FILE": str(path),
            "SILICONFLOW_API_KEY": "synthetic-update",
            "YUXI_INIT_NON_INTERACTIVE": "1",
        },
        capture_output=True,
        timeout=10,
    )
    assert result.returncode != 0
    mirror, origin = (scripts / "attempts").read_text().splitlines()
    assert mirror.endswith("/" + origin)
    assert not path.exists()
    assert b"synthetic-update" not in result.stdout + result.stderr
    assert not list(tmp_path.glob(".env.init.*"))


@pytest.mark.parametrize(
    "shell", ["bash", pytest.param("pwsh", marks=pytest.mark.skipif(not shutil.which("pwsh"), reason="需要 PowerShell"))]
)
def test_without_host_python_never_runs_docker(tmp_path, shell):
    """缺少宿主 Python 时给出依赖提示，不会下载镜像或运行容器。"""
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "bash").symlink_to(shutil.which("bash"))
    docker = tools / "docker"
    docker.write_text('#!/bin/sh\necho "$@" >> calls\nexit 0\n')
    docker.chmod(0o700)
    script = project_root() / "scripts"
    if shell == "bash":
        command, validate = ["bash", str(script / "init.sh")], "--validate-security-env"
    else:
        command, validate = (
            [shutil.which("pwsh"), "-NoProfile", "-NonInteractive", "-File", str(script / "init.ps1")],
            "-ValidateSecurityEnv",
        )
    env = {**isolated_environment(), "PATH": str(tools), "SILICONFLOW_API_KEY": "synthetic-key", "YUXI_INIT_NON_INTERACTIVE": "1"}
    for args in (command, [*command, validate]):
        result = subprocess.run(args, cwd=tmp_path, env=env, capture_output=True, timeout=10)
        assert result.returncode != 0 and b"Python 3.9" in result.stderr
        assert not (tmp_path / ".env").exists()
        assert not (tmp_path / "calls").exists()


@pytest.mark.parametrize(
    "name,secret",
    [
        ("JWT_SECRET_KEY", "short"),
        ("JWT_SECRET_KEY", " padded-secret-value-that-is-at-least-32-characters "),
        ("JWT_SECRET_KEY", "密" * 34),
        ("API_KEY_DERIVATION_SECRET", "密" * 34),
        ("SANDBOX_RUNNER_TOKEN", "密" * 34),
        ("YUXI_ENCRYPTION_KEY", "a" * 44),
        ("YUXI_ENCRYPTION_KEY", "!" * 43 + "="),
    ],
)
def test_invalid_explicit_secret_is_rejected(tmp_path, name, secret):
    """显式非法密钥不能被生成值掩盖。"""
    result = run_init(tmp_path, SILICONFLOW_API_KEY="test-key", **{name: secret})
    assert result.returncode != 0
    assert name in result.stderr
    assert secret not in result.stderr
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "first,reused",
    [
        ("JWT_SECRET_KEY", "API_KEY_DERIVATION_SECRET"),
        ("JWT_SECRET_KEY", "SANDBOX_RUNNER_TOKEN"),
        ("API_KEY_DERIVATION_SECRET", "SANDBOX_RUNNER_TOKEN"),
    ],
)
def test_reused_secrets_are_rejected(tmp_path, first, reused):
    """两枚应用密钥与 Runner 令牌必须相互独立。"""
    secret = "s" * 64
    result = run_init(tmp_path, SILICONFLOW_API_KEY="test-key", **{first: secret, reused: secret})
    assert result.returncode != 0
    assert reused in result.stderr
    assert secret not in result.stderr
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name,invalid", [("YUXI_ENCRYPTION_KEY", "\t"), ("MINIO_SECRET_KEY", "left\t{key}")])
def test_explicit_whitespace_is_not_trimmed_or_replaced(tmp_path, name, invalid):
    """显式传入的空白不能变成生成指令，密钥也不能经过修剪后落盘。"""
    key = Fernet.generate_key().decode()
    result = run_init(tmp_path, SILICONFLOW_API_KEY="test-key", **{name: invalid.format(key=key)})
    assert result.returncode != 0 and name in result.stderr
    assert key not in result.stdout + result.stderr
    assert not list(tmp_path.iterdir())


def test_invalid_existing_secret_is_not_rotated(tmp_path):
    """已有非空非法密钥导致失败且保留原值。"""
    (tmp_path / ".env.prod").write_text(complete_env(JWT_SECRET_KEY="short"))
    result = run_init(tmp_path)
    assert result.returncode != 0
    assert read_env(tmp_path)["JWT_SECRET_KEY"] == "short"


def test_production_generates_credentials_for_same_host_cube(tmp_path):
    """生产初始化默认连接同机节点，两种后端使用同一认证流程。"""
    result = run_init(tmp_path, YUXI_ENV="production", SANDBOX_BACKEND="cube", SILICONFLOW_API_KEY="test-key")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "YUXI_PUBLIC_URL" in result.stderr and "ABRIDGE_PUBLIC_ORIGIN" in result.stderr
    values = read_env(tmp_path)
    for name in ["POSTGRES_PASSWORD", "NEO4J_PASSWORD", "MINIO_ACCESS_KEY", "MINIO_SECRET_KEY"]:
        assert len(values[name]) >= 32
    assert values["YUXI_ENV"] == "production"
    assert values["SANDBOX_BACKEND"] == "cube"
    assert len(values["SANDBOX_RUNNER_TOKEN"]) >= 32
    result = run_init(
        tmp_path,
        YUXI_ENV_FILE=".env.public",
        YUXI_ENV="production",
        SANDBOX_BACKEND="cube",
        SILICONFLOW_API_KEY="test-key",
        YUXI_PUBLIC_URL="https://site.example",
        ABRIDGE_PUBLIC_ORIGIN="https://bridge.example",
    )
    assert result.returncode == 0 and "localhost" not in result.stderr
    assert "ABRIDGE_PUBLIC_ORIGIN=https://bridge.example" in (tmp_path / ".env.public").read_text()


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.prod.yml"])
@pytest.mark.parametrize("paths", [None, "", "/data/shared/custom"])
def test_cube_compose_defaults_and_explicit_paths_after_init(tmp_path, filename, paths):
    """真实初始化和 Compose 解析保留默认目录或部署者指定的映射。"""
    if not shutil.which("docker"):
        pytest.skip("需要 Docker Compose 命令验证部署配置")
    overrides = {}
    if paths is not None:
        overrides = {
            "CUBE_NODE_USER_DATA_DIR": f"{paths}/threads" if paths else "",
            "CUBE_NODE_SKILL_PROJECTION_DIR": f"{paths}/skills" if paths else "",
        }
    result = run_init(
        tmp_path,
        YUXI_ENV="production" if ".prod." in filename else "development",
        SANDBOX_BACKEND="cube",
        SILICONFLOW_API_KEY="test-key",
        CUBE_ENDPOINT="http://node:3000" if paths else "",
        CUBE_PROXY_NODE_IP="proxy" if paths else "",
        CUBE_API_KEY="test-cube-key",
        **overrides,
    )
    assert result.returncode == 0, result.stderr
    env_file = tmp_path / ".env.prod"
    rendered = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(project_root() / filename),
            "config",
            "--format",
            "json",
        ],
        env={**isolated_environment(), "YUXI_ENV_FILE": str(env_file)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert rendered.returncode == 0, rendered.stderr
    services = json.loads(rendered.stdout)["services"]
    assert "sandbox-image" not in services
    assert set(services["redis"]["networks"]) == {"queue-network"}
    assert "queue-network" not in services["frontend"]["networks"]
    runner = services["sandbox-runner"]
    assert runner["user"] == "1000:1000"
    assert "sandbox-image" not in runner["depends_on"]
    assert runner["environment"]["SANDBOX_BACKEND"] == "cube"
    assert runner["depends_on"]["identity-init"]["condition"] == "service_completed_successfully"
    assert {volume["source"] for volume in runner["volumes"] if volume["type"] == "volume"} == {"abridge-host"}
    mounts = {volume["target"]: volume for volume in runner["volumes"]}
    assert runner["environment"]["YUXI_USER_DATA_DIR"] in mounts
    assert mounts[runner["environment"]["YUXI_SKILL_PROJECTION_DIR"]]["read_only"]
    assert "SANDBOX_CONTAINER_IMAGE" not in runner["environment"]
    assert_runner_readiness(services)
    assert all("docker.sock" not in volume["target"] for volume in runner["volumes"])
    assert "yuxi_sandbox:" in runner["environment"]["POSTGRES_URL"]
    assert "YUXI_ENCRYPTION_KEY" not in runner["environment"]
    env = runner["environment"]
    assert env["CUBE_ENDPOINT"] == ("http://node:3000" if paths else "http://host.docker.internal:3000")
    assert env["CUBE_PROXY_NODE_IP"] == ("proxy" if paths else "")
    assert env["CUBE_API_KEY"] == "test-cube-key"
    assert env["CUBE_NODE_USER_DATA_DIR"] == (f"{paths}/threads" if paths else "/data/shared/yuxi/threads")
    assert env["CUBE_NODE_SKILL_PROJECTION_DIR"] == (f"{paths}/skills" if paths else "/data/shared/yuxi/skill-projections")
    assert env["CUBE_PROXY_PORT_HTTP"] == "80"
    assert env["CUBE_TEMPLATE_ID"] == "yuxi-user"
    token = env["SANDBOX_RUNNER_TOKEN"]
    assert len(token) >= 32
    assert services["app-init"]["environment"]["SANDBOX_BACKEND"] == "cube"
    for name in ("api", "worker", "app-init"):
        app = services[name]["environment"]
        assert not any(value for key, value in app.items() if key.startswith("CUBE_"))
        if name != "app-init":
            assert not app.get("SANDBOX_BACKEND")
            assert not app.get("SANDBOX_POSTGRES_PASSWORD")
            assert not app.get("SANDBOX_POSTGRES_URL")
            assert app["SANDBOX_RUNNER_TOKEN"] == token


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_existing_abridge_credentials_stay_scoped_to_consumers(tmp_path, filename):
    """旧配置保留原私钥与凭据，各进程仅取得自己的权限。"""
    if not shutil.which("docker"):
        pytest.skip("需要 Docker Compose 命令验证旧部署")
    result = run_init(tmp_path, YUXI_ENV="production", SANDBOX_BACKEND="cube", SILICONFLOW_API_KEY="test-key")
    assert result.returncode == 0, result.stderr
    env_file = tmp_path / ".env.prod"
    key = tmp_path / "provider.pem"
    key.touch()
    with env_file.open("a") as output:
        output.write(
            f"YUXI_OIDC_PROVIDER_PRIVATE_KEY_FILE={key}\nYUXI_OIDC_PROVIDER_KEY_GID=1234\n"
            "YUXI_OIDC_PROVIDER_CLIENT_SECRET=old-client\nABRIDGE_ADMIN_TOKEN=old-admin\nABRIDGE_BROWSER_HOST_TOKEN=old-host\n"
        )
    rendered = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "--profile",
            "all",
            "-f",
            str(project_root() / filename),
            "config",
            "--format",
            "json",
        ],
        env={**isolated_environment(), "YUXI_ENV_FILE": str(env_file)},
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    services = json.loads(rendered.stdout)["services"]
    for name in ("api", "worker"):
        service = services[name]
        assert service["environment"]["YUXI_OIDC_PROVIDER_CLIENT_SECRET"] == "old-client"
        assert service["group_add"] == ["1234"]
        mount = next(v for v in service["volumes"] if v["target"] == "/run/yuxi-identity/provider.pem")
        assert mount["source"] == str(key) and mount["read_only"]
    assert services["abridge"]["environment"]["ABRIDGE_OIDC_CLIENT_SECRET"] == "old-client"
    for name, service in services.items():
        env = service.get("environment", {})
        assert bool(env.get("ABRIDGE_ADMIN_TOKEN")) == (name == "abridge")
        assert bool(env.get("ABRIDGE_BROWSER_HOST_TOKEN")) == (name in {"api", "abridge", "sandbox-runner"})
        assert bool(env.get("YUXI_OIDC_PROVIDER_CLIENT_SECRET")) == (name in {"api", "worker"})


def test_container_backend_generates_runner_token_in_development(tmp_path):
    """开发 container 模式也自动生成 runner token，避免首次启动健康检查失败。"""
    result = run_init(tmp_path, SANDBOX_BACKEND="container", SILICONFLOW_API_KEY="test-key")
    assert result.returncode == 0, result.stdout + result.stderr
    assert len(read_env(tmp_path)["SANDBOX_RUNNER_TOKEN"]) >= 32


def assert_runner_readiness(services):
    """就绪探针在容器内读取令牌，Runner 仅需与应用和数据库互通。"""
    runner = services["sandbox-runner"]
    for name in ("postgres", "api", "worker"):
        assert set(runner["networks"]) & set(services[name]["networks"])
    assert not runner.get("profiles")
    assert "queue-network" not in runner["networks"]
    assert "redis" not in runner["depends_on"]
    assert "REDIS_URL" not in runner["environment"]
    kind, command = runner["healthcheck"]["test"]
    assert kind == "CMD-SHELL"
    assert "/v1/ready" in command and "SANDBOX_RUNNER_TOKEN" in command
    assert "-H @-" in command
    assert runner["environment"]["SANDBOX_RUNNER_TOKEN"] not in command


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_default_container_initialization_renders_complete_compose(tmp_path, filename):
    """默认初始化配合文档启动参数，为应用和 runner 注入同一认证。"""
    if not shutil.which("docker"):
        pytest.skip("需要 Docker Compose 命令验证默认部署")
    production = ".prod." in filename
    overrides = (
        {
            "YUXI_ENV": "production",
            "SANDBOX_CONTAINER_IMAGE": "registry.example/yuxi-sandbox:0.8.0",
            "SANDBOX_CONTAINER_IMAGE_DIGEST": "sha256:" + "a" * 64,
        }
        if production
        else {}
    )
    result = run_init(tmp_path, SILICONFLOW_API_KEY="test-key", **overrides)
    assert result.returncode == 0, result.stderr
    env_file = tmp_path / ".env.prod"
    rendered = subprocess.run(
        [
            "docker",
            "compose",
            "--env-file",
            str(env_file),
            "-f",
            str(project_root() / filename),
            "config",
            "--format",
            "json",
        ],
        env={**isolated_environment(), "YUXI_ENV_FILE": str(env_file)},
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    services = json.loads(rendered.stdout)["services"]
    values = read_env(tmp_path)
    Fernet(values["YUXI_ENCRYPTION_KEY"].encode())
    assert len(values["SANDBOX_POSTGRES_PASSWORD"]) == 64
    runner = services["sandbox-runner"]
    assert_runner_readiness(services)
    assert ("build" in services["sandbox-image"]) is not production
    assert runner["user"] == "0:0"
    assert "sandbox-image" in runner["depends_on"]
    assert any(volume["target"] == "/var/run/docker.sock" for volume in runner["volumes"])
    token = values["SANDBOX_RUNNER_TOKEN"]
    assert len(token) >= 32
    assert "YUXI_ENCRYPTION_KEY" not in runner["environment"]
    for name in ("api", "worker", "sandbox-runner"):
        assert services[name]["environment"]["SANDBOX_RUNNER_TOKEN"] == token
    for name in ("api", "worker"):
        assert not services[name]["environment"].get("SANDBOX_BACKEND")
    assert runner["environment"]["SANDBOX_BACKEND"] == "container"
    assert not services["abridge"].get("profiles")
    assert services["api"]["depends_on"]["abridge"]["condition"] == "service_started"
    assert services["identity-init"]["network_mode"] == "none"
    site = "https://localhost" if production else "http://localhost:5173"
    origin = "https://localhost:18765" if production else "http://localhost:18765"
    bridge = services["abridge"]["environment"]
    assert bridge["YUXI_PUBLIC_URL"] == site
    assert bridge["ABRIDGE_PUBLIC_ORIGIN"] == origin
    for name in ("api", "worker"):
        app = services[name]["environment"]
        assert app["YUXI_OIDC_PROVIDER_ISSUER"] == bridge["ABRIDGE_OIDC_ISSUER_URL"]
        assert app["YUXI_PUBLIC_URL"] == site
        assert app["YUXI_OIDC_PROVIDER_REDIRECT_ORIGIN"] == origin
        assert not app["ABRIDGE_ADMIN_TOKEN"]
    for service, expected in {
        "api": {"abridge-client", "abridge-host", "abridge-identity"},
        "worker": {"abridge-client", "abridge-identity"},
        "abridge": {"abridge-client", "abridge-host", "abridge-admin"},
        "sandbox-runner": set(),
    }.items():
        volumes = [v for v in services[service]["volumes"] if v["target"].startswith("/run/")]
        assert {v["source"] for v in volumes} == expected
        assert all(v["read_only"] for v in volumes)
        if expected:
            assert services[service]["depends_on"]["identity-init"]["condition"] == "service_completed_successfully"
    assert services["sandbox-image"]["image"] == services["sandbox-runner"]["environment"]["SANDBOX_CONTAINER_IMAGE"]


def test_production_container_backend_requires_runner_credentials(tmp_path):
    """生产 container 模式要求镜像 digest，并自动生成 runner token。"""
    result = run_init(tmp_path, YUXI_ENV="production", SANDBOX_BACKEND="container", SILICONFLOW_API_KEY="test-key")
    assert result.returncode != 0
    assert "SANDBOX_CONTAINER_IMAGE" in result.stderr
    result = run_init(
        tmp_path,
        YUXI_ENV="production",
        SANDBOX_BACKEND="container",
        SILICONFLOW_API_KEY="test-key",
        SANDBOX_CONTAINER_IMAGE="registry.example/yuxi-sandbox:0.8.0",
        SANDBOX_CONTAINER_IMAGE_DIGEST="sha256:" + "a" * 64,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    values = read_env(tmp_path)
    assert len(values["SANDBOX_RUNNER_TOKEN"]) >= 32
    assert values["SANDBOX_CONTAINER_IMAGE_DIGEST"].startswith("sha256:")


@pytest.mark.parametrize(
    "overrides,error",
    [
        ({"SILICONFLOW_API_KEY": "key\nINJECTED=value"}, "single-line"),
        ({"WEB_SEARCH_PROVIDER": "unknown"}, "WEB_SEARCH_PROVIDER"),
        ({"YUXI_INIT_NON_INTERACTIVE": "yes"}, "must be 0 or 1"),
    ],
)
def test_invalid_configuration_fails_without_leaking_values(tmp_path, overrides, error):
    """边界拒绝配置注入、未知供应商与非法开关。"""
    result = run_init(tmp_path, **{"SILICONFLOW_API_KEY": "test-key", **overrides})
    assert result.returncode != 0
    assert error in result.stderr
    assert "INJECTED=value" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "key",
    [
        "test-$UNSET_VARIABLE-${UNSET_VARIABLE}-#-quote'and\\slash",
        "test-$FOO\\",
        "test-\\'quote",
        "test-\\\\'quote\\",
    ],
)
def test_environment_values_roundtrip_through_compose_without_interpolation(tmp_path, key):
    """Compose 实际解析后的凭据保留美元符、引号与注释字符。"""
    if not shutil.which("docker"):
        pytest.skip("需要 Docker Compose 命令验证 dotenv 协议")
    result = run_init(tmp_path, SILICONFLOW_API_KEY=key)
    assert result.returncode == 0, result.stderr
    (tmp_path / "compose.yml").write_text("services:\n  probe:\n    image: busybox\n    env_file: [.env.prod]\n")
    parsed = subprocess.run(
        ["docker", "compose", "--env-file", ".env.prod", "-f", "compose.yml", "config", "--environment"],
        cwd=tmp_path,
        env=isolated_environment(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert dict(line.split("=", 1) for line in parsed.stdout.splitlines() if "=" in line)["SILICONFLOW_API_KEY"] == key
    service_config = subprocess.run(
        ["docker", "compose", "--env-file", ".env.prod", "-f", "compose.yml", "config", "--format", "json"],
        cwd=tmp_path,
        env=isolated_environment(),
        capture_output=True,
        text=True,
        check=True,
    )
    # config 输出再次转义美元符，供输出内容作为 Compose 文件复用。
    injected = json.loads(service_config.stdout)["services"]["probe"]["environment"]["SILICONFLOW_API_KEY"]
    assert injected.replace("$$", "$") == key
    rerun = run_init(tmp_path)
    assert rerun.returncode == 0, rerun.stderr
    parsed = subprocess.run(
        ["docker", "compose", "--env-file", ".env.prod", "-f", "compose.yml", "config", "--environment"],
        cwd=tmp_path,
        env=isolated_environment(),
        capture_output=True,
        text=True,
        check=True,
    )
    assert dict(line.split("=", 1) for line in parsed.stdout.splitlines() if "=" in line)["SILICONFLOW_API_KEY"] == key


@pytest.mark.parametrize("quoted_key", ['"test-existing-key"', "'test-existing-key' # inline comment"])
def test_existing_quoted_key_is_preserved_on_rerun(tmp_path, quoted_key):
    """已有 dotenv 引号与行末注释不能变成凭据正文。"""
    existing = complete_env(SILICONFLOW_API_KEY=quoted_key)
    (tmp_path / ".env.prod").write_text(existing)
    result = run_init(tmp_path)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / ".env.prod").read_text() == existing


@pytest.mark.parametrize("value", ["'unterminated", '"key"unexpected'])
def test_malformed_existing_dotenv_value_fails_clearly(tmp_path, value):
    """已有非法引号值不被伪装成可用配置。"""
    (tmp_path / ".env.prod").write_text(complete_env(SILICONFLOW_API_KEY=value))
    result = run_init(tmp_path)
    assert result.returncode != 0 and "SILICONFLOW_API_KEY" in result.stderr
    assert value not in result.stderr


def test_search_keys_are_optional_and_deepseek_environment_is_preserved(tmp_path):
    """初始化不询问搜索凭据，已有缺 Key 选择也不阻断部署。"""
    result = run_init(
        tmp_path,
        SILICONFLOW_API_KEY="test-model-key",
        WEB_SEARCH_PROVIDER="doubao",
        DOUBAO_SEARCH_API_KEY="",
        DEEPSEEK_API_KEY="test-deepseek-key",
    )
    assert result.returncode == 0, result.stdout + result.stderr
    values = read_env(tmp_path)
    assert values["WEB_SEARCH_PROVIDER"] == "doubao"
    assert values["DEEPSEEK_API_KEY"] == "test-deepseek-key"
    assert "test-deepseek-key" not in result.stdout + result.stderr
