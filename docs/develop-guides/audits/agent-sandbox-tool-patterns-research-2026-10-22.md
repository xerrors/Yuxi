# Agent 自主创建 Sandbox 与 exec 工具模式调研

结论：Yuxi 应实现 Docker/Podman 的 `SandboxBackendProtocol`，让现有 `FilesystemMiddleware` 的 `execute` 透明工作，不新增 `sandbox.create/exec/destroy` 工具；执行进程放在独立 runner，API/worker 不持有 Docker socket。Docker 容器只够单租户或可信代码，不可信多租户要换成 gVisor、Kata 或 microVM。

调研日期 2026-10-22，Yuxi 本地基线 `6d84db563268c7c7c3f5765c219ec5aae2ad24fd`。本次只读官方文档、官方源码仓库和规范，没有在 Yuxi 环境开通或压测厂商托管服务，也没有安装对比自托管方案。文中“成熟”指官方文档或源码里有稳定 API 和生命周期语义，不代表安全审计或生产验证。后续状态：同日 [Container 沙盒后端](../decisions/implemented/2026-10-22-container-sandbox-backend.md) 记录了容器后端实际落地的取舍；当前实现以[沙盒与文件系统机制](../../mechanisms/sandbox.md)为准，本页保留调研当时的判断、证据和未核实项。

## 已证实的模式与边界

- **平台拥有生命周期**：E2B、Daytona、Modal、Cloudflare、Vercel、OpenHands 都在应用或平台代码里创建沙盒，只把 `exec` 和文件 API 交给 Agent；DeepAgents 把 provider adapter 作为 `backend` 传入，创建和销毁在 `create_deep_agent` 之外。[DeepAgents Sandboxes](https://docs.langchain.com/oss/python/deepagents/sandboxes)
- **模型自主 create/exec/destroy 集中在面向开发者的 MCP**：microsandbox MCP 提供 `sandbox_create`、`sandbox_exec`、`sandbox_remove`，宿主路径默认受 `MICROSANDBOX_MCP_HOST_PATHS` allowlist 限制，面向本机和开发环境，多租户 SaaS 默认不采用。[microsandbox MCP](https://github.com/superradcompany/microsandbox-mcp)
- **隔离分四档**：普通容器共享宿主内核，gVisor 是用户态应用内核，Kata 是每容器轻量 VM，microVM 每沙盒独立 guest 内核。E2B 与 Vercel 用 Firecracker，Cloudflare 每实例 microVM，Modal 可选 gVisor 或 VM，Daytona 分容器与 VM 两类。[E2B Runtime](https://github.com/e2b-dev/runtime)
- **Docker 承载不了不可信多租户代码**：daemon 默认需要 root，只有可信用户才应控制 daemon；bind mount 默认可写，容器可以改宿主文件。rootless Podman 把容器 root 映射到非特权用户，共享宿主内核这点不变。[Docker Engine security](https://docs.docker.com/engine/security/)
- **空闲回收与快照由平台定义**：Daytona 容器沙盒默认 15 分钟自动停止、7 天自动归档；Modal `timeout` 默认 300 秒、最长 24 小时，`idle_timeout` 到期自动终止。快照语义各不相同：E2B 区分 pause 与 snapshot，Cloudflare snapshot 只含可写根盘，microsandbox 普通 snapshot 是磁盘态，混称“持久化”会让恢复后的进程或内存与预期不符。
- **显式 shell 的第一方先例**：LangChain 1.3.17 的 `ShellToolMiddleware` + `DockerExecutionPolicy` 为每次 agent run 启动一个容器，默认 `--network none`、`--rm`，workspace 绑定挂载；镜像和容器由代码里的 policy 决定，模型只调用 `shell`，没有 create/destroy 或镜像选择权。它不实现 `SandboxBackendProtocol`，文件工具不会跟随。[Shell tool middleware](https://docs.langchain.com/oss/python/langchain/middleware/built-in#shell-tool)
- **DeepAgents 0.7.9 的扩展点**：`SandboxBackendProtocol` 增加 `id` 和 `execute(command, *, timeout=None)`；`BaseSandbox` 子类只需实现 `execute`、`upload_files`、`download_files`、`id`，docstring 说明它不缩小 `execute` 的信任边界。`FilesystemMiddleware` 检测到 backend 支持该协议才提供 `execute`，签名只有 `command` 和 `timeout`，没有 `sandbox_id`，命令交给构造时传入的单一 backend。[protocol.py](https://github.com/langchain-ai/deepagents/blob/main/libs/deepagents/deepagents/backends/protocol.py)
- **kubernetes agent-sandbox 只编排**：CRD 没有 exec API，执行由 Pod 内 Agent Server 提供；隔离交给 `RuntimeClass`（gVisor、Kata），威胁模型建议禁用 ServiceAccount token、默认 NetworkPolicy 阻断跨沙盒网络、由管理员固定镜像和 runtimeClass。[Threat model](https://github.com/kubernetes-sigs/agent-sandbox/blob/main/docs/security/threat_model.md)

## Yuxi 当前事实（核对自基线）

- `UserSandboxBackend` 继承 `BaseSandbox`，经 `CubeSandboxProvider` 把命令发到每用户持久 Cube VM；`create_agent_composite_backend()` 把它作为 `CompositeBackend.default`，`routes={}`，并设置 `artifacts_root`。
- `execute` 由 `FilesystemMiddleware` 在 backend 实现 `SandboxBackendProtocol` 后提供；`YuxiFilesystemMiddleware` 只额外处理大工具结果驱逐，保留 `ls/read_file/write_file/edit_file/glob/grep/execute`，排除 `delete`。
- 文件边界：`/home/user/workspace` 和 `~/workspace` 由宿主 UserWorkspace 直接读写，`/home/user/skills` 是只读共享投影，其他路径走 Cube VM 的普通账号进程；模型不能指定执行账号。
- 生命周期每用户一个持久 VM：PostgreSQL 保存实例引用、代次和凭据，用户锁协调创建、恢复、休眠、重建；命令句柄保存 Run/attempt、进程组和清理状态；空闲默认 300 秒暂停；重建保留 Workspace/Skills，清除 Home 和软件。每个 VM 只挂自己的 Workspace 子目录和只读 Skills，平台来源目录、数据库目录、`.env`、Docker socket 都不挂载。

## 建议

### 首选：Docker/Podman 透明 backend

新增 `ContainerSandboxBackend(BaseSandbox)`，实现 `execute`、`upload_files`、`download_files`、`id`；`execute` 调独立 runner 的 exec API，文件操作优先走宿主 Workspace 挂载，Home 路径走容器内进程；`create_agent_composite_backend()` 按 `SANDBOX_BACKEND=cube|container` 选择。

- 模型仍然只有 `execute` 和文件工具，复用现有参数校验、超时上限、结果驱逐、审批、取消和 Run 归属；镜像和挂载不暴露给模型。
- 限制：graph 构造时绑定一个 backend，`execute` 没有 `sandbox_id`，运行中不能让模型切换沙盒；空闲回收、孤儿清理、命令取消、文件 UID/GID 和挂载一致性要自己实现；容器隔离弱于 Cube VM，安全等级由部署配置明确。

### 显式 `sandbox.create/exec/destroy` 工具

先例是 microsandbox MCP 和按任务建沙盒的 coding-agent，生命周期都在工具服务器或平台手里。要做需同时满足：

- 单一执行面：只留 `sandbox_exec`，或让 `sandbox_create` 选中的沙盒成为 backend 当前沙盒，使 `execute` 和文件工具都路由到它。
- 服务端策略：镜像只从 allowlist 选并 pin digest；挂载路径由认证用户和 Workspace 记录推导，模型不能传宿主路径；网络、CPU/内存/pids、TTL 由服务端强制。
- 资源归属：每个 sandbox 绑定 user/thread/run，数据库记录 owner、generation、状态，API 崩溃后能按 label 清理孤儿。
- 文件一致性：明确 `read_file`/`write_file`/`glob` 指向哪个沙盒，否则命令在 A、文件读 B。

首版不建议同时提供两套 exec。共存时推荐显式工具只管 create/destroy/list/status，exec 和文件仍由 `execute` 走同一个 router backend，router 从 Run/Thread 解析当前沙盒；启用 `ShellToolMiddleware` 时要把它当作唯一的 shell 工具。

### 推荐架构

1. 独立 `sandbox-runner`：API/worker 不持有 Docker/Podman socket；runner 暴露窄 API `create`、`exec`、`put/get files`、`stop/remove/status/list`，只接收认证后的用户和 Workspace 记录。
2. 生命周期：每 Run 临时容器加宿主 Workspace 持久化；需要保留用户软件和 Home 时用每用户持久容器、空闲 stop 和显式 rebuild，rebuild 清除 Home。两种形态都只适用单租户或可信代码。
3. 镜像与挂载：默认镜像 pin digest，选择只走服务端 allowlist，容器内不放 registry 凭据；只挂认证用户的 Workspace 子目录和只读 Skills 投影，runner 侧用已解析绝对路径加 allowlist 校验，拒绝 `..` 和 symlink 逃逸。
4. 取消：`docker exec` 没有内建超时，客户端被杀后容器内进程仍在运行。runner 在容器内跑 supervisor 记录 pgid、按 cancel token 杀整个进程组，或用 Agent Server 模式，保证现有取消和超时清理进程组的语义。
5. 资源与硬化：`--memory`、`--cpus`、`--pids-limit`；`--network none` 或自定义网络加 egress allowlist，默认阻断私网、link-local、云元数据 `169.254.169.254` 和宿主；`--user 1000:1000`、`--read-only`、`--tmpfs /tmp`、`--cap-drop ALL`、`--security-opt no-new-privileges`、`--init`，不用 `--privileged`，不共享 host PID/IPC/network。

### 安全结论

- 单租户、可信代码、开发演示：硬化后的 rootless Podman/Docker 可用，要说明它是进程隔离。
- 多租户、不可信 Agent 代码：Docker 不够，应使用 gVisor、Kata 或 microVM。
- API/worker 挂 docker.sock：控制 daemon 等价于控制宿主；挂进 Agent 容器后，Agent 生成的代码可以直接创建 `--privileged` 容器、挂宿主 `/`、读宿主文件。
- 现实建议：Cube 继续作为强隔离生产后端；轻量部署增加容器后端，默认只承诺单租户/可信代码安全等级。

## 未核实与未验证

厂商侧（2026-10-22 读取的官方页面）：

- E2B 命令默认超时、CPU/内存默认值和 `commands.run` 完整参数集未核实；Daytona 容器沙盒底层 runtime、Modal `runtime="vm"` 的虚拟化技术、Cloudflare microVM 的底层 VMM 未核实。
- Vercel 快照是否含内存未核实，不能把 `persistent` 理解为保留运行进程。
- OpenHands `DockerWorkspace` 没有默认 `--cap-drop`、`--security-opt no-new-privileges`、`--read-only`，隔离强度取决于调用方和宿主配置。
- microsandbox 自述仍是 beta；普通 snapshot 与 CLI 的 full snapshot/fork 的关系需按版本核对。
- E2B 约 80ms 恢复、microsandbox <100ms 两个启动数字没有可追溯出处，选型不能引用。
- LangChain 1.3.17 与 DeepAgents 0.7.9 的代码事实读自上游 `master`/`main` 分支，链接指向分支而非 tag 或 commit，与发布版本是否一致没有核对。

Yuxi 侧：

- rootless 与 gVisor 组合在目标内核和发行版上的可用性未安装验证。
- Docker exec 下取消语义的等价实现没有实现或压测。
- Workspace 挂载的 UID/GID 与文件所有权（Cube 固定 1000）需原型验证，可能出现宿主文件不可写或属主变化。
- 审批与取消能否在 `ShellToolMiddleware` 上保持现有语义未验证；官方文档写持久 shell 会话目前不支持 interrupts。
- 镜像签名、扫描、私有 registry 隔离和构建节点供应链安全未评估。
