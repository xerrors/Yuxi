<script setup>
import { ref } from 'vue'
import SandboxSetup from '../.vitepress/theme/components/SandboxSetup.vue'

const sandbox = ref('container')
</script>

# 快速开始

开始前准备 Git、Docker、Docker Compose v2 和一个 SiliconFlow API Key。默认路径只需要 Docker，不需要额外的执行节点。本文使用仓库根目录的开发 Compose，命令都在仓库根目录执行；正式上线改用[生产部署](../advanced/deployment.md)。

## 1. 下载代码

```bash
git clone --depth 1 https://github.com/xerrors/Yuxi.git
cd Yuxi
```

::: warning 使用全新数据目录

首次部署请使用独立数据目录，保留旧环境。已有部署先阅读[数据库与文件目录](../advanced/deployment.md#_3-数据库与文件目录)，确认版本与停机步骤。

:::

## 2. 选择沙盒并初始化

后端由配置显式选择，Cube 不可用时不会自动切换。Container 与宿主共享内核，不适合不可信多租户代码。

<SandboxSetup v-model="sandbox">
<template #container>

::: code-group

```bash [Linux / macOS]
./scripts/init.sh
```

```powershell [Windows PowerShell]
.\scripts\init.ps1
```

:::

两个脚本都默认选择 Container，并拉取基础镜像。脚本只要求填写 `SILICONFLOW_API_KEY`；应用安全密钥、实例标识、沙盒数据库密码和 Runner 令牌由脚本生成，安全密钥和实例标识的提示直接回车即可，只有手动配置 `.env` 时才需要自己填。其他模型供应商在登录后配置。已有 `.env` 时保留原有后端和密钥；如需切换，先把 `SANDBOX_BACKEND` 改成 `container` 再初始化。Docker Desktop 使用 Linux 容器模式，并允许项目目录共享。

</template>
<template #cube>

**先启动 Cube 执行节点**

节点安装、共享挂载和验证要求由[沙盒配置与运维](../advanced/sandbox-operations.md)说明。同机嵌套开发使用其中的[嵌套节点方案](../advanced/sandbox-operations.md#当前机器的嵌套开发节点)，控制端口和代理端口需按该方案填写。

回到应用主机的仓库目录，先复制配置模板。已有 `.env` 时直接编辑，保留原有密钥，不要用模板覆盖。

::: code-group

```bash [Linux / macOS]
cp .env.template .env
chmod 600 .env
```

```powershell [Windows PowerShell]
Copy-Item .env.template .env
```

:::

编辑 `.env`，把 `SANDBOX_BACKEND` 改成 `cube`。同机部署沿用默认地址。独立节点把 `CUBE_ENDPOINT` 设为 Runner 能访问的内网地址，例如 `http://cube.example.com:3000`。只有控制面启用认证时才需要填写 `CUBE_API_KEY`。代理默认走控制面主机名的 80 端口，其他布局见[节点配置](../advanced/sandbox-operations.md#原生执行节点)。

保存后运行初始化：

::: code-group

```bash [Linux / macOS]
./scripts/init.sh
```

```powershell [Windows PowerShell]
.\scripts\init.ps1
```

:::

</template>
</SandboxSetup>

Windows 下的 Docker Desktop 不支持启动 Cube。可以选择 Container；如果需要 Cube，必须另备 Linux/KVM 执行节点，Windows 只运行 Yuxi 应用并连接该节点。

## 3. 启动并验证

两种沙盒用同一条启动命令，Compose 按 `SANDBOX_BACKEND` 选择 Runner。Container 会同时构建沙盒镜像；Cube 需要先完成步骤 2 的节点配置。

```bash
docker compose config --quiet
docker compose up --build -d
```

`config --quiet` 只校验配置，通过后再启动服务。首次启动会下载镜像并构建应用。

查看服务状态，等待就绪接口返回 `status: ready`：

```bash
docker compose ps
curl --fail http://localhost:5050/api/system/ready
```

打开 **<http://localhost:5173>**，按页面提示创建超级管理员账号。用默认的「智能助手」新建对话，发送：

> 请执行 `pwd`，并在当前工作目录创建 `hello.txt`，内容为 `hello Yuxi`。

默认审批模式下，命令执行会先请求批准，批准后继续。命令成功后，在对话侧栏的「工作区文件」打开 `hello.txt` 核对内容，至此完成部署验证。

## 常见配置

| 需要调整什么 | 配置或入口 |
| --- | --- |
| 模型供应商 | 初始化脚本要求 `SILICONFLOW_API_KEY`；其他供应商见[模型配置](./model-config.md) |
| Web 端口 | `YUXI_FRONTEND_PORT`，默认 `5173` |
| 数据目录 | `YUXI_STATE_DIR`，默认 `./docker/volumes`；更换目录不会自动迁移已有数据 |
| 应用安全密钥 | `JWT_SECRET_KEY`、`API_KEY_DERIVATION_SECRET`，由初始化脚本生成，需独立且至少 32 字符；重新部署时保留 |
| 容器镜像、联网与资源 | 见[Container 沙盒](../advanced/container-sandbox.md)；默认禁止联网 |
| Cube 节点、模板与休眠 | 见[沙盒配置与运维](../advanced/sandbox-operations.md) |
