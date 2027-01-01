import os
import runpy
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from test.unit.config._shared import load_compose, project_root


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_compose_does_not_expose_checkpoint_backend_or_local_storage(filename):
    """LangGraph checkpoint 固定使用 PostgreSQL，不保留本地后端配置面。"""
    compose = load_compose(filename)
    assert "LANGGRAPH_CHECKPOINTER_BACKEND" not in compose["x-api-worker-env"]
    assert "YUXI_CHECKPOINT_DIR" not in compose["x-api-worker-env"]


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_api_key_derivation_secret_is_required_for_api_and_worker(filename):
    compose = load_compose(filename)
    configured = compose["x-api-worker-env"]["API_KEY_DERIVATION_SECRET"]

    assert configured.startswith("${API_KEY_DERIVATION_SECRET:?")


@pytest.fixture(params=["bash", pytest.param("pwsh", marks=pytest.mark.skipif(not shutil.which("pwsh"), reason="需要 PowerShell"))])
def security_validation(request, tmp_path):
    """从两个公开的只读入口检查安全密钥。"""
    scripts = project_root() / "scripts"
    if request.param == "bash":
        command = [str(scripts / "init.sh"), "--validate-security-env"]
    else:
        command = ["pwsh", "-NoProfile", "-NonInteractive", "-File", str(scripts / "init.ps1"), "-ValidateSecurityEnv"]
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "TMPDIR", "DOCKER_CONFIG"}}

    def run():
        return subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=10)

    return run


@pytest.mark.parametrize(
    "overrides",
    [
        {"API_KEY_DERIVATION_SECRET": "short"},
        {"API_KEY_DERIVATION_SECRET": "jwt-secret-value-that-is-at-least-32-characters"},
        {"JWT_SECRET_KEY": " padded-secret-value-that-is-at-least-32-characters "},
        {"JWT_SECRET_KEY": '"123456789012345678901234567890"'},
    ],
)
def test_shell_initialization_validation_rejects_short_reused_or_padded_secrets(tmp_path: Path, overrides: dict, security_validation):
    values = {
        "JWT_SECRET_KEY": "jwt-secret-value-that-is-at-least-32-characters",
        "API_KEY_DERIVATION_SECRET": "api-secret-value-that-is-at-least-32-characters",
        **overrides,
    }
    original = "".join(f"{name}={value}\n" for name, value in values.items())
    (tmp_path / ".env").write_text(original)

    completed = security_validation()

    assert completed.returncode != 0
    assert (tmp_path / ".env").read_text() == original


def test_shell_initialization_validation_accepts_distinct_strong_secrets(tmp_path: Path, security_validation):
    original = (
        "JWT_SECRET_KEY=jwt-secret-value-that-is-at-least-32-characters\n"
        "API_KEY_DERIVATION_SECRET=api-secret-value-that-is-at-least-32-characters\n"
    )
    (tmp_path / ".env").write_text(original)
    tmp_path.chmod(0o500)
    try:
        completed = security_validation()
    finally:
        tmp_path.chmod(0o700)

    assert completed.returncode == 0, completed.stderr
    assert (tmp_path / ".env").read_text() == original


@pytest.mark.parametrize("value", ["", "${MISSING_KEY}"])
def test_security_validation_rejects_empty_encryption_key(tmp_path: Path, security_validation, value):
    """旧文件可以缺少加密密钥，已配置的密钥和变量引用不得为空。"""
    original = (
        "JWT_SECRET_KEY=jwt-secret-value-that-is-at-least-32-characters\n"
        "API_KEY_DERIVATION_SECRET=api-secret-value-that-is-at-least-32-characters\n"
        f"YUXI_ENCRYPTION_KEY={value}\n"
    )
    path = tmp_path / ".env"
    path.write_text(original)
    result = security_validation()
    assert result.returncode != 0
    assert "YUXI_ENCRYPTION_KEY" in result.stderr
    assert path.read_text() == original


def test_backend_unit_workflow_runs_for_initialization_contract_changes():
    root = project_root()
    workflow = yaml.load((root / ".github/workflows/test.yml").read_text(), Loader=yaml.BaseLoader)

    select_checks = runpy.run_path(str(root / "scripts/ci/gate.py"))["select_checks"]

    paths = (".env.template", "scripts/init.sh", "scripts/init.ps1", "scripts/init.py")
    for path in paths:
        assert path in workflow["on"]["push"]["paths"]
        assert select_checks([path])["backend"]


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_api_healthcheck_uses_readiness_in_development_and_production(filename):
    """Compose 调度只能在核心依赖就绪后把 API 标记为 healthy。"""
    compose = load_compose(filename)

    assert compose["services"]["api"]["healthcheck"]["test"] == [
        "CMD-SHELL",
        "curl -f http://localhost:5050/api/system/ready || exit 1",
    ]


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_worker_healthcheck_uses_arq_health_contract_in_development_and_production(filename):
    compose = load_compose(filename)

    assert compose["services"]["worker"]["healthcheck"]["test"] == [
        "CMD",
        "python",
        "-m",
        "yuxi.workers.health",
    ]


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_worker_starts_owned_entrypoint_in_development_and_production(filename):
    """正式部署必须进入拥有本地任务过滤的 Worker 入口。"""
    compose = load_compose(filename)
    assert "python -m yuxi.workers.main" in compose["services"]["worker"]["command"]


def test_arq_dependency_changes_trigger_real_dispatch_regression():
    """单独升级依赖也必须触发拥有 ARQ 适配语义的真实 Redis gate。"""
    root = project_root()
    workflow = yaml.load((root / ".github/workflows/system-tests.yml").read_text(), Loader=yaml.BaseLoader)
    select_checks = runpy.run_path(str(root / "scripts/ci/gate.py"))["select_checks"]

    for path in ("backend/uv.lock", "backend/pyproject.toml"):
        assert path in workflow["on"]["push"]["paths"]
        selected = select_checks([path])
        assert selected["system"] and selected["service"]
