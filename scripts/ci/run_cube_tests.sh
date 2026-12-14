#!/usr/bin/env bash
# 真实 Cube 测试进程需要检查和销毁自己的实例，常驻 API 和 Worker 不接收节点凭据。
set -euo pipefail
[[ ${CUBE_TEST_ISOLATED_TOPOLOGY:-} == 1 ]] || { echo '仅允许使用隔离的 Cube 测试拓扑' >&2; exit 1; }
: "${CUBE_ENDPOINT:?需要隔离测试节点地址}"
export CUBE_PROXY_PORT_HTTP=${CUBE_PROXY_PORT_HTTP:-80}
export CUBE_TEMPLATE_ID=${CUBE_TEMPLATE_ID:-yuxi-user}
export CUBE_NODE_USER_DATA_DIR=${CUBE_NODE_USER_DATA_DIR:-/data/shared/yuxi/threads}
export CUBE_NODE_SKILL_PROJECTION_DIR=${CUBE_NODE_SKILL_PROJECTION_DIR:-/data/shared/yuxi/skill-projections}
exec docker compose exec -T -e CUBE_TEST_OWN_WORKERS -e CUBE_ENDPOINT -e CUBE_API_KEY \
    -e CUBE_PROXY_NODE_IP -e CUBE_PROXY_PORT_HTTP -e CUBE_TEMPLATE_ID \
    -e CUBE_NODE_USER_DATA_DIR -e CUBE_NODE_SKILL_PROJECTION_DIR \
    api uv run --no-sync --group test pytest "$@"
