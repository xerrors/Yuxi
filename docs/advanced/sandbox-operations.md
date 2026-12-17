# 沙盒配置与运维

默认部署使用 [Container 沙盒](container-sandbox.md)。CubeSandbox v0.9.0 需要专用 Linux/KVM 节点，执行节点与应用主机共享 Workspace 和 Skills 投影。只有 `sandbox-runner` 连接 Cube，管理密钥只发给 CubeAPI。

## 原生执行节点

在全新的 x86_64 专用 Linux 节点确认 `/dev/kvm` 可用后，在仓库根目录执行官方安装器脚本，只在执行节点安装。

```bash
sudo bash docker/cube/setup-node.sh
```

失败查 `/opt/yuxi-cube/install.log`，不要公开日志和凭据。

把 `docker/cube/` 的模板文件复制到 `/opt/yuxi-cube/`，运行 `sudo bash /opt/yuxi-cube/build-template.sh` 注册 `yuxi-user` 模板。普通账号默认 UID/GID 1000、禁用 sudo。控制面 `/health` 不覆盖模板发布、创建实例和执行命令。

### 连接应用

在应用主机的 `.env` 或 `.env.prod` 里设 `SANDBOX_BACKEND=cube`、`CUBE_ENDPOINT` 和 `CUBE_API_KEY`。独立节点填 Runner 可达的私网地址，启用认证时填密钥。升级时把 `CUBE_API_URL` 改名为 `CUBE_ENDPOINT`，旧变量不再读取。

| 变量 | Compose 默认值 |
|---|---|
| `CUBE_PROXY_NODE_IP` | 控制面主机名或 IP |
| `CUBE_PROXY_PORT_HTTP` | `80` |
| `CUBE_NODE_USER_DATA_DIR` | `/data/shared/yuxi/threads` |
| `CUBE_NODE_SKILL_PROJECTION_DIR` | `/data/shared/yuxi/skill-projections` |
| `SANDBOX_IDLE_SECONDS` | `300` |

`CUBE_NODE_*` 与 API/worker 的 `/app/user-data`、`/app/skill-projections` 指向同一份文件。先把这两份存储共享到执行节点的 `/data/shared/yuxi` 下，设变量不会创建挂载。

每个用户 VM 只挂自己的 Workspace 子目录（读写）和授权 Skills 投影（只读）。平台来源目录、数据库目录、`.env`、Docker socket 都不挂。控制面和数据代理只供 Runner 私网访问。VM 可访问公网，但拒绝 `10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`169.254.0.0/16`、`100.64.0.0/10` 出口。

Runner 启动时检查控制面、模板别名和数据代理，任一不可用则启动失败。API 照常接流量并报告沙盒降级，新命令拒绝登记，见[沙盒与文件系统机制](../mechanisms/sandbox.md#执行后端)。管理密钥不要放进[用户环境变量](configuration.md#用户-agent-环境变量)或 Skill。

模板构建时自动下载并校验 [aBridge 浏览器客户端](abridge.md#托管浏览器部署条件)。客户端和 Viewer 共用专用账号下的同一个 Chromium 实例，与普通命令执行账号隔离。

## 打开沙盒浏览器

在个人空间「设备与运行环境」点「打开浏览器」，或从聊天侧栏选「浏览器」。首次点「连接浏览器」会启动或唤醒个人 Cube 并打开专用账号下的 Chromium，不需要创建对话或授权 aBridge。授权后 aBridge 的任务标签页显示在同一窗口，共用网站登录状态。

打开或重新连接时默认仅观看。点击「操作浏览器」会重新连接并启用键盘和鼠标。点击「停止操作」会立即停止输入并重新以只读方式连接。切换时画面会短暂中断，浏览器和当前页面保持打开。手动接管不会暂停 aBridge。

操作时连续 90 秒没有键鼠输入，沙盒会释放按下的键和鼠标按钮并断开观看。页面保持断开，点击「重新连接」后恢复只读观看。画面刷新、心跳和 aBridge 操作不会重置计时。仅观看时没有这项超时限制。

同一浏览器只保留一个观看窗口。新窗口完成画面握手后，原窗口才会断开。关闭观看窗口不会关闭 Chromium。

使用自定义反向代理时，为 `/api/user/sandbox/browser/view` 启用 WebSocket 升级，并在 `YUXI_PUBLIC_URL` 或 `YUXI_CORS_ORIGINS` 中明确配置页面来源。Runner 经 CubeProxy 访问沙盒私有端口 `6081`，无需向公网开放此端口。请配套发布前端、API、Runner 和 Cube 模板。

## 升级已有部署

按[停机与数据库升级步骤](deployment.md#_3-数据库与文件目录)让旧 Runner 排空命令并确认清理。旧服务名为 `sandbox-runner-cube` 时，停机后在旧版目录沿用原 Compose 配置执行 `docker compose --profile cube rm -sf sandbox-runner-cube`；新旧 Runner 不能同时接手命令。

重新构建并发布模板只影响新建 VM。已有 VM 缺少 Skills CLI 时，管理员可单独更新程序。旧 VM 的浏览器来宾程序没有新的观看握手和授权命令，观看与授权都会失败，需要重建 VM 才能继续使用浏览器。

### 个人 Skill 标准目录

扩展页直接调用 `/usr/local/bin/skills`，用独立临时 HOME，不加载用户登录脚本和个人环境变量。模板把 `~/.agents/skills` 指向 `/home/user/workspace/agents/skills`，CLI 全局安装进入持久 Workspace，规则见[管理 Skills](../agents/skills-management.md#安装方式)。

已有 VM 缺入口时以普通用户补建：

```bash
mkdir -p /home/user/workspace/agents/skills /home/user/.agents
ln -sT /home/user/workspace/agents/skills /home/user/.agents/skills
```

入口已存在时 `ln` 会失败并保留原内容，用 `readlink /home/user/.agents/skills` 核对指向。那里已是真实目录时，先备份并核对其中技能与 Workspace 的同名内容，不能强制覆盖或删除。

## 当前机器的嵌套开发节点

`docker/cube/compose.yml` 与 `run-vm.sh` 只用于在当前机器开发验证。准备私有 `node.env`，含 `CUBE_GUEST_BOOTSTRAP_PASSWORD`、`CUBE_DATA_DIR`、`CUBE_SHARED_DIR`、`CUBE_GATEWAY_IP` 和 `CUBE_KVM_GID`。共享目录用 Yuxi state 下的 `yuxi`，内含 `threads` 和 `skill-projections`。

```bash
docker compose --env-file .yuxi/cube-node/node.env -f docker/cube/compose.yml up -d --build
```

Guest 内以管理员运行 `setup-node.sh --nested`，外层 virtiofs 挂到 `/data/shared/yuxi`。应用配置设 `CUBE_ENDPOINT=http://host.docker.internal:13001`、`CUBE_PROXY_PORT_HTTP=18081`。

## 运维与验证

### 页面状态与操作

在个人空间「设备与运行环境」查看实例状态：未创建时点「启动沙盒」，休眠时点「唤醒 VM」，都不需要授权 aBridge，也不登记浏览器。空闲到期后 Runner 再核对操作和外部服务占用，浏览器控制会话仍有效会延后休眠，见[沙盒生命周期](../mechanisms/sandbox.md#生命周期与并发)。

重建会清除 VM 里的软件和 Home，保留 Workspace 与 Skills：选「环境操作 → 重建环境」并核对清除范围后确认。要提前结束对话命令，在原对话让智能体用 [`stop_command`](../mechanisms/sandbox.md#对话后台命令) 按编号停止，取消当前轮次不会停止已提交的命令。实例失联先核对 Cube 状态、实例标识和操作标识，恢复执行节点或确认重建，不要手工改数据库状态。

### Runner 不可用

沙盒操作和实时状态查询会失败。看 `docker compose logs --tail=100 sandbox-runner`，用 `docker compose ps sandbox-runner` 确认恢复 `healthy`，再发一条写测试文件的对话命令并从工作区回读，确认执行和共享挂载正常。

### 共享挂载阻塞与恢复

共享挂载持续阻塞时，核对执行节点 `mount` 进程是否处于 D 状态、调用栈是否停在 FUSE 请求等待；进程存活和控制面健康只证明服务在线，恢复验收要执行文件和命令并回读产物。维护前停止接收新任务，核对活动 Run 和命令，保存用户环境引用、共享文件备份与字节校验；恢复后核对原实例标识和代次，验证 Home、Workspace、休眠和唤醒。

## 路径与部署边界

宿主的 `/app/user-data` 和节点共享目录只供部署使用，模型访问文件用[沙盒路径](../mechanisms/sandbox.md#文件边界)。旧挂载 VM、旧附件引用和旧 checkpoint 不会自动转换或重建，保留资料先备份，离线处理后核对文件字节和引用。
