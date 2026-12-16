#!/usr/bin/env bash
# 仅在一次性的 GitHub 托管机器安装固定版本 Cube。
set -euo pipefail
if [[ ${GITHUB_ACTIONS:-} != true || ${RUNNER_ENVIRONMENT:-} != github-hosted ]]; then
    echo '安装探针仅允许在 GitHub 临时托管执行器运行' >&2
    exit 1
fi
sudo mkdir -p /sys/fs/bpf
sudo install -d -o "$(id -u)" -g "$(id -g)" -m 0755 /data/shared/yuxi-hosted-probe
# Cubelet 要求 XFS；只格式化本探针的新文件，保留 runner 原有磁盘。
sudo mkdir -p /data/cubelet
truncate -s 24G "$RUNNER_TEMP/cubelet.xfs"
sudo mkfs.xfs -f -m reflink=1 "$RUNNER_TEMP/cubelet.xfs"
sudo mount -o loop "$RUNNER_TEMP/cubelet.xfs" /data/cubelet
if ! mountpoint -q /sys/fs/bpf; then
    sudo mount -t bpf bpf /sys/fs/bpf
fi
# 冷拉取曾超过 Cube 的 30 秒 DNS 启动探针；先准备同一镜像，保留真实就绪检查。
cube_dns_image=cube-sandbox-image.tencentcloudcr.com/opensource/coredns/coredns:1.14.2
sudo docker pull "$cube_dns_image" > "$RUNNER_TEMP/cube-coredns-image.log" 2>&1 || {
    tail -30 "$RUNNER_TEMP/cube-coredns-image.log"
    exit 1
}
# 使用发布包支持的默认镜像选择，完整安装日志留在临时执行器。
sudo env MIRROR= CUBE_PROXY_COREDNS_IMAGE="$cube_dns_image" bash docker/cube/setup-node.sh > "$RUNNER_TEMP/cube-install.log" 2>&1 || {
    sudo grep -iE 'error|fatal|failed|unsupported|must be|not found' /opt/yuxi-cube/install.log "$RUNNER_TEMP/cube-install.log" | tail -30 || true
    # DNS 日志不读取安装环境文件，可区分镜像、端口和宿主路由失败。
    sudo journalctl --no-pager -n 80 -u cube-sandbox-dns.service -u cube-sandbox-coredns.service
    sudo ss -lntup '( sport = :53 )'
    exit 1
}
sudo cp docker/cube/Dockerfile.user docker/cube/browser_*.py docker/cube/check_abridge_client.py /opt/yuxi-cube/
sudo bash docker/cube/build-template.sh
