from copy import deepcopy
import re

import pytest
from test.unit.config._shared import load_compose


FORBIDDEN_API_WORKER_TARGETS = frozenset({"/app/checkpoints", "/app/models", "/app/saves", "/var/run/docker.sock"})


def _volume_target(volume: object) -> str:
    """读取 Compose 短格式或长格式 volume 的容器目标路径。"""
    if isinstance(volume, dict):
        return str(volume.get("target") or "")
    if not isinstance(volume, str):
        return ""

    # 未插值的环境变量默认值含冒号，不属于挂载分隔符。
    parts = re.sub(r"\$\{[^}]*\}", "_env_", volume).split(":")
    return parts[1] if len(parts) >= 2 else parts[0]


def _forbidden_api_worker_mounts(compose: dict) -> set[tuple[str, str]]:
    violations: set[tuple[str, str]] = set()
    for service_name in ("api", "worker"):
        volumes = compose["services"][service_name].get("volumes") or []
        for volume in volumes:
            target = _volume_target(volume)
            if target in FORBIDDEN_API_WORKER_TARGETS:
                violations.add((service_name, target))
    return violations


@pytest.mark.parametrize("filename", ["docker-compose.yml", "docker-compose.prod.yml"])
def test_api_and_worker_do_not_mount_unused_host_dependencies(filename: str):
    """API/worker 不得重新依赖模型目录或 Docker daemon。"""
    assert _forbidden_api_worker_mounts(load_compose(filename)) == set()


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
