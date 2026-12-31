<script setup>
import { ref } from 'vue'
import SandboxSetup from '../.vitepress/theme/components/SandboxSetup.vue'

const sandbox = ref('container')
</script>

# 快速开始

请准备 Git、Python 3.9 或更新版本、Docker、Docker Compose v2 和一个 SiliconFlow API Key。默认的 Container 沙盒无需额外执行节点。以下命令使用仓库根目录的开发 Compose。正式上线请看[生产部署](../advanced/deployment.md)。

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

初始化脚本在当前目录创建 `.env`，不需要安装 Python 包。首次安装请勿预先复制模板。已有 `.env` 时，脚本只校验文件，缺少配置请备份原件并手工补齐。离线使用和凭据要求见[部署指南](../advanced/deployment.md#用初始化脚本生成)。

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

首次初始化默认选择 Container，并拉取基础镜像。请填写 `SILICONFLOW_API_KEY`。安全密钥和实例标识的提示可以按回车跳过，脚本会生成这些值、沙盒数据库密码和 Runner 令牌。其他模型供应商可在登录后配置。已有部署如需切换沙盒，请备份 `.env` 并将 `SANDBOX_BACKEND` 改成 `container`，再运行脚本校验。

</template>
<template #cube>

**先启动 Cube 执行节点**

节点安装、共享挂载和验证要求由[沙盒配置与运维](../advanced/sandbox-operations.md)说明。同机嵌套开发使用其中的[嵌套节点方案](../advanced/sandbox-operations.md#当前机器的嵌套开发节点)，控制端口和代理端口需按该方案填写。

回到应用主机的仓库目录。首次安装用环境变量选择 Cube。已有 `.env` 时请先备份，直接修改文件中的相应设置，保留原密钥。

同机部署沿用默认节点地址。独立节点需设置 `CUBE_ENDPOINT`，填写 Runner 能访问的内网地址，例如 `http://cube.example.com:3000`。控制面启用认证才需填写 `CUBE_API_KEY`。代理默认走控制面主机名的 80 端口，其他布局见[节点配置](../advanced/sandbox-operations.md#原生执行节点)。

::: code-group

```bash [Linux / macOS]
SANDBOX_BACKEND=cube ./scripts/init.sh
```

```powershell [Windows PowerShell]
$env:SANDBOX_BACKEND = 'cube'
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
