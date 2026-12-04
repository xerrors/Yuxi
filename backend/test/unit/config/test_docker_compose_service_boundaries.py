from copy import deepcopy
import re
import shlex

import pytest
from test.unit.config._shared import load_compose


FORBIDDEN_API_WORKER_TARGETS = frozenset({"/app/checkpoints", "/app/models", "/app/saves", "/var/run/docker.sock"})
REQUIRED_STORAGE_TARGETS = {
    "api": frozenset({"/app/user-data", "/app/skill-sources", "/app/skill-projections"}),
    "worker": frozenset({"/app/user-data", "/app/skill-sources", "/app/skill-projections"}),
}
FORBIDDEN_API_WORKER_ENV_KEYS = frozenset({"YUXI_DOCKER_API_BASE"})
EXPECTED_RUNTIME_DIRS = {"api": "/app/runtime/api", "worker": "/app/runtime/worker"}
EXPECTED_REDIS_CONNECTION_CAPACITY = {
    "api": "${API_REDIS_MAX_CONNECTIONS:-256}",
    "worker": "${WORKER_REDIS_MAX_CONNECTIONS:-256}",
}
EXPECTED_AGENT_CAPACITY = {
    "api": {
        "POSTGRES_POOL_SIZE": "${API_POSTGRES_POOL_SIZE:-120}",
        "POSTGRES_MAX_OVERFLOW": "${API_POSTGRES_MAX_OVERFLOW:-40}",
        "LANGGRAPH_POSTGRES_POOL_SIZE": "${API_LANGGRAPH_POSTGRES_POOL_SIZE:-10}",
        "LANGGRAPH_POSTGRES_POOL_TIMEOUT_SECONDS": "${API_LANGGRAPH_POSTGRES_POOL_TIMEOUT_SECONDS:-30}",
    },
    "worker": {
        "ARQ_MAX_JOBS": "${ARQ_MAX_JOBS:-140}",
        "POSTGRES_POOL_SIZE": "${WORKER_POSTGRES_POOL_SIZE:-120}",
        "POSTGRES_MAX_OVERFLOW": "${WORKER_POSTGRES_MAX_OVERFLOW:-40}",
        "LANGGRAPH_POSTGRES_POOL_SIZE": "${WORKER_LANGGRAPH_POSTGRES_POOL_SIZE:-120}",
    },
}
FORBIDDEN_DIRECT_DOCKER_ACCESS_MARKERS = frozenset(
    {"--unix-socket", "/var/run/docker.sock", "YUXI_DOCKER_API_SOCKET", "docker.from_env(", "DockerClient("}
)
SANDBOX_CLEANUP_OWNER_PATHS = (
    "backend/test/integration/conftest.py",
    "backend/test/live_api_cleanup.py",
)
WORKSPACE_PERMISSION_OWNER_PATHS = (
    "backend/yuxi/infrastructure/filesystem.py",
    "backend/yuxi/modules/workspace/paths.py",
    "backend/yuxi/modules/workspace/filesystem.py",
    "backend/yuxi/modules/workspace/services/files.py",
)
LEGACY_WORKSPACE_PERMISSION_MARKERS = frozenset({"0o777", "0o666", "chmod a+rwx", "_ensure_user_data_writable", "_chmod_writable"})


def _volume_target(volume: object) -> str:
    """读取 Compose 短格式或长格式 volume 的容器目标路径。"""
    if isinstance(volume, dict):
        return str(volume.get("target") or "")
    if not isinstance(volume, str):
        return ""

    # 未插值的环境变量默认值含冒号，不属于挂载分隔符。
    parts = re.sub(r"\$\{[^}]*\}", "_env_", volume).split(":")
    return parts[1] if len(parts) >= 2 else parts[0]


def _volume_is_read_only(volume: object) -> bool:
    """读取 Compose volume 的只读标记。"""
    if isinstance(volume, dict):
        return bool(volume.get("read_only"))
    return isinstance(volume, str) and len(volume.split(":")) >= 3 and volume.split(":")[-1] == "ro"


def _forbidden_api_worker_mounts(compose: dict) -> set[tuple[str, str]]:
    violations: set[tuple[str, str]] = set()
    for service_name in ("api", "worker"):
        volumes = compose["services"][service_name].get("volumes") or []
        for volume in volumes:
            target = _volume_target(volume)
            if target in FORBIDDEN_API_WORKER_TARGETS:
                violations.add((service_name, target))
    return violations


def _forbidden_api_worker_env_keys(compose: dict) -> set[tuple[str, str]]:
    """识别 API/worker 中已失去 consumer 的环境变量。"""
    violations: set[tuple[str, str]] = set()
    for service_name in ("api", "worker"):
        environment = compose["services"][service_name].get("environment") or {}
        for key in FORBIDDEN_API_WORKER_ENV_KEYS & environment.keys():
            violations.add((service_name, key))
    return violations


def _runtime_directory_violations(compose: dict) -> set[tuple[str, str]]:
    """识别共享、持久或未按服务隔离的运行目录。"""
    violations: set[tuple[str, str]] = set()
    for service_name, expected in EXPECTED_RUNTIME_DIRS.items():
        environment = compose["services"][service_name].get("environment") or {}
        actual = str(environment.get("YUXI_RUNTIME_DIR") or "")
        if actual != expected:
            violations.add((service_name, actual))
    return violations


def _forbidden_direct_docker_access(source: str) -> set[str]:
    """识别绕过 provisioner 直接访问 Docker daemon 的测试代码。"""
    return {marker for marker in FORBIDDEN_DIRECT_DOCKER_ACCESS_MARKERS if marker in source}


def _legacy_workspace_permission_markers(source: str) -> set[str]:
    """识别已由统一运行身份取代的权限补丁。"""
    return {marker for marker in LEGACY_WORKSPACE_PERMISSION_MARKERS if marker in source}


def _backend_reload_services(compose: dict) -> set[str]:
    """识别会因源码编辑而重启进程的后端启动命令。"""
    return {name for name in ("api", "worker") if {"--reload", "watchfiles"} & set(shlex.split(compose["services"][name]["command"]))}


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_api_and_worker_do_not_mount_unused_host_dependencies(filename: str):
    """API/worker 不得重新依赖模型目录或 Docker daemon。"""
    assert _forbidden_api_worker_mounts(load_compose(filename)) == set()


def _app_dependency_violations(compose):
    """识别未等待共享初始化成功的运行进程。"""
    return {
        name
        for name in ("api", "worker")
        if compose["services"][name].get("depends_on", {}).get("app-init", {}).get("condition") != "service_completed_successfully"
    }


def _shared_initialization_calls(source):
    """检测运行进程重新取得共享定义同步职责。"""
    return {
        name
        for name in (
            "ensure_options_in_db",
            "ensure_builtin_mcp_servers_in_db",
            "init_builtin_skills",
            "initialize_agent_presets",
            "ensure_builtin_model_providers_in_db",
        )
        if f"{name}(" in source
    }


@pytest.mark.parametrize(
    ("service_name", "mount", "expected_target"),
    [
        ("api", "./docker/volumes/models:/app/models", "/app/models"),
        ("worker", "/var/run/docker.sock:/var/run/docker.sock", "/var/run/docker.sock"),
        ("api", "${YUXI_STATE_DIR:-./docker/volumes}/models:/app/models:ro", "/app/models"),
    ],
)
def test_mount_guard_detects_reintroduced_api_worker_host_dependencies(
    service_name: str,
    mount: str,
    expected_target: str,
):
    """恢复已删除挂载时，边界 guard 必须在正确目标上失败。"""
    compose = deepcopy(load_compose("docker-compose.yml"))
    compose["services"][service_name].setdefault("volumes", []).append(mount)

    assert _forbidden_api_worker_mounts(compose) == {(service_name, expected_target)}


def _maps_mjs_to_javascript_mime(source: str) -> bool:
    """检测 nginx 配置是否为 .mjs 声明 JavaScript MIME。"""
    return re.search(r"application/javascript\s+mjs\s*;", source) is not None


_ENV_DIR_PATTERN = re.compile(
    r"""RAPIDOCR_MODEL_DIR=\s*("[^"]*"|'[^']*'|[^\s]+?)(?:\s+\w+=.*|)\s*$""",
    re.MULTILINE,
)


def _rapidocr_compose_dirs() -> dict[str, str]:
    dirs = {}
    for name in ("docker-compose.yml", "docker-compose.prod.yml"):
        env = load_compose(name).get("x-api-worker-env") or {}
        dirs[name] = str(env.get("RAPIDOCR_MODEL_DIR", ""))
    return dirs


def _rapidocr_model_preinstall_defects(dockerfile: str, compose_dirs: dict[str, str]) -> list[str]:
    """检查镜像是否把 rapidocr 包内模型预置到 RAPIDOCR_MODEL_DIR 指向的目录，并与 Compose 注入值一致。"""
    env_match = _ENV_DIR_PATTERN.search(dockerfile)
    if env_match is None:
        return ["缺少 RAPIDOCR_MODEL_DIR 配置"]
    model_dir = env_match.group(1).strip("\"'").rstrip("/")

    copy_match = re.search(r"\*\.onnx\s+(\S+?)/?\s*(?:\\\n|\n)", dockerfile)
    if copy_match is None:
        return [f"未把 rapidocr 包内 *.onnx 拷贝到 {model_dir}"]

    copy_target = copy_match.group(1).rstrip("/")
    if copy_target != model_dir:
        return [f"模型拷贝目标 {copy_target} 与 RAPIDOCR_MODEL_DIR {model_dir} 不一致"]
    for name, injected in compose_dirs.items():
        if injected.rstrip("/") != model_dir:
            return [f"{name} 注入的 RAPIDOCR_MODEL_DIR {injected} 与镜像预置目录 {model_dir} 不一致"]
    return []
