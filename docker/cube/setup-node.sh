#!/usr/bin/env bash
# 在专用 Linux/KVM 执行节点以管理员安装 Cube。
set -euo pipefail
if [[ $(id -u) != 0 || ! -e /dev/kvm ]]; then
    echo '需要专用执行节点的管理员账号和 /dev/kvm' >&2
    exit 1
fi
version=v0.9.0
install_cube=1
if command -v cubemastercli >/dev/null; then
    if [[ $(cubemastercli --version 2>&1) != "cubemastercli $version "* ]]; then
        echo "此脚本只安装新节点，需要 Cube $version" >&2
        exit 1
    fi
    install_cube=0
fi
mkdir -p /data/shared/yuxi /opt/yuxi-cube
# 嵌套开发节点才需要外层 virtiofs；原生节点直接使用本地共享目录。
if [[ ${1:-} == --nested ]]; then
    if ! mountpoint -q /data/shared/yuxi; then
        mount -t virtiofs yuxi_shared /data/shared/yuxi
    fi
    if ! grep -q '^yuxi_shared ' /etc/fstab; then
        printf '%s\n' 'yuxi_shared /data/shared/yuxi virtiofs defaults 0 0' >> /etc/fstab
    fi
fi
if [[ $install_cube == 1 ]]; then
    release=cube-sandbox-one-click-$version-amd64
    cd /opt/yuxi-cube
    if [[ ! -f "$release.tar.gz" ]]; then
        curl --fail --silent --show-error --location --retry 3 \
            "https://github.com/TencentCloud/CubeSandbox/releases/download/$version/$release.tar.gz" \
            -o "$release.tar.gz.download"
        mv "$release.tar.gz.download" "$release.tar.gz"
    fi
    tar -xzf "$release.tar.gz"
    export MIRROR=${MIRROR-cn}
    proxy=ghcr.io/tencentcloud/cube-proxy
    if [[ $MIRROR == cn ]]; then
        proxy=cube-sandbox-cn.tencentcloudcr.com/cube-sandbox/cube-proxy
    fi
    export CUBE_SANDBOX_CUBE_PROXY_IMAGE=${CUBE_SANDBOX_CUBE_PROXY_IMAGE:-$proxy:$version}
    bash "$release/install.sh" --yes > install.log 2>&1
fi
curl --fail --silent --show-error http://127.0.0.1:3000/health
printf '\nCube %s 专用节点安装完成\n' "$version"
