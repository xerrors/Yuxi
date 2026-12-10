# 沙盒与文件系统机制

## 执行后端

`SANDBOX_BACKEND` 只允许两个值：

| 值 | 执行 Owner | 生命周期 | 隔离定位 |
|---|---|---|---|
| `cube` | 独立 `sandbox-runner`，每用户一个持久 Cube VM | 跨 Run 复用，空闲休眠，显式重建 | Linux/KVM，强隔离 |
| `container`（默认） | 独立 `sandbox-runner`，每会话一个临时容器 | 首次 `execute` 创建，跨 Run 复用，空闲到期销毁 | 普通 Docker/Podman，单租户或可信代码 |

两种后端复用 Agent 工具入口、Workspace 虚拟路径、审批、审计和 Run lease。Agent 从可信运行上下文取得用户 UID、当前会话的 `thread_id` 和获授权的相对 Workdir。Container 用 `thread_id` 作为环境键，按 UID 隔离。Cube 按 UID 定位个人 VM。APP 场景使用平台解析的终端用户 UID。

Sandbox Runner 独立结算已登记的命令，并按实际活动回收环境。Runner 离线时，纯聊天的 Run 仍能完成并派发下一条输入。

Steer 在同一事务中提交旧 Run 的 yielded 状态及接续的 pending Run，提交后投递接续。旧 Run 已登记的沙盒命令继续由 Runner 处理。

Container 模式的部署、挂载、资源限制和能力差异见[Container 沙盒](../advanced/container-sandbox.md)。以下“用户 VM”段落描述 Cube 后端。

## 对话后台命令

模型命令先通过授权和审批。Worker 核验 Run 的执行批次和租约，将命令与授权的 Workdir 一起登记到 PostgreSQL 的 `session_commands`。Runner 发现已提交的命令并准备环境，再按命令自身的期限和停止意图原子领取启动许可。启动准备失败或登记满 30 秒仍未接手时，关闭未领取的许可并返回 `not_started`。同一工具调用重放时沿用原编号和截止时间，最多启动一次。

| 工具 | 等待和返回规则 |
|---|---|
| `execute(command, timeout?, wait_seconds=10)` | 从接手起等 2 到 30 秒。已登记的命令都返回稳定编号，即使立即退出 |
| `wait_command(command_id, wait_seconds=30, cursor=0)` | 从调用起等 2 到 600 秒，查到命令结束即返回。中途输出不会提前结束等待 |
| `wait_command()` | 立即列出本对话所有活动命令及最近 20 条终态命令的编号、状态和命令摘要 |
| `stop_command(command_id)` | 沿用执行审批。批准后复核用户、应用和对话，可停止前几轮的指定命令。已接手时先返回 `cancel_requested=true`，可再查询确认结果 |

`timeout` 从进程启动计时，可传 1 到 3600 秒，默认取 `SANDBOX_EXEC_TIMEOUT_SECONDS`（180 秒）。等待结束、关闭页面或 Worker 断开都不改变执行时限。自然退出返回 `exited` 和真实退出码，包括 124。确认超时或取消后，状态分别为 `timed_out` 或 `cancelled`。无法确认时返回 `unknown`，Runner 继续处理未清理的资源，禁止重跑。

两种等待都轮询 PostgreSQL 中的命令状态，结束或到期时才读取输出正文。Runner 合并写入 PostgreSQL，退出时把末段与终态一起提交，按 `SANDBOX_MAX_OUTPUT_BYTES` 保留最新的完整 UTF-8 字符，默认 256 KiB。读取默认从 0 开始。续等时显式把上一份回执的 `next_cursor` 传给 `cursor`，即可只读取新增输出。游标按 Unicode 码点计数。位置早于保留窗口时返回 `truncated=true`，负数或超过末尾会报错。查询不修改命令，多个读者互不影响。

Runner 失联或执行流中断时，回执保留已提交的输出，`output_incomplete=true` 表示末尾可能缺失。即使已知退出码，或从当前游标没有读到新内容，这个标记仍然有效。命令输出与其他工具结果一样参与摘要和归档。超过工具结果阈值时，完整回执自动保存到当前 Workdir 的 `outputs/large_tool_results/`。能访问该目录的会话也能读到文件，请避免在命令中打印凭据。

命令登记提交后，Runner 按命令自己的期限接手、执行和回收。停止本轮、停止整树、Run 完成或失败时，已提交的命令继续由 Runner 处理。需要停止指定命令时使用 `stop_command`。命令结果可在环境回收后继续读取。详见[沙盒命令执行决定](../develop-guides/decisions/implemented/2026-12-07-sandbox-command-execution-phase-one.md)。

## Cube 用户 VM

每个用户固定一个持久 Cube VM。所有 Agent 对话共用普通账号 `user` 的软件、Home 和配置，自然并发执行；项目的 cwd、Run 结果、协作身份和执行名额仍分别管理。Agent 没有 sudo 权限，平台控制凭据不进入 VM 的环境变量或模型上下文。

## 文件边界

| 路径 | 访问方式 | 是否唤醒 VM |
|---|---|---|
| `/home/user/workspace`、`~/workspace` | 宿主 UserWorkspace，读写同一份文件 | 否 |
| Workspace 内的 `agents/skills` | 用户个人 Skills，可写 | 否 |
| `/home/user/skills` | 用户获授权的只读投影 | HTTP 预览无需唤醒，执行 Shell 命令需要 |
| `/home/user/.config`、venv、其他普通账号可访问路径 | VM 文件系统 | 是 |

`/home/user/workspace` 是当前用户 UserWorkspace 的直接可写持久挂载，`~/workspace` 是同一绝对路径的 Home 缩写。`/home/user/skills` 是获授权共享 Skills 的只读投影。固定路径由 `modules/workspace/runtime_paths.py` 拥有，Cube provider、文件工具、附件、产物与 Viewer 共用此契约。路径没有环境变量覆盖或历史别名。

未选 Project 的新对话在 Workspace 内分配 `agents/tasks/YYYY-MM-DD/<前缀>-<六位标识>`。日期采用上海时间，含汉字、空文本或仅有附件时前缀为 `new-chat`，英文前缀来自首条消息。六位标识来自 Project UUID，路径已被数据库绑定或磁盘条目占用时追加 `-1`、`-2` 等序号。目录随 Project 绑定持久保存，续聊、改标题或跨日打开均沿用原路径。已有 Project 和手动选择的目录继续使用原绑定。详见[工作目录命名决策](../develop-guides/decisions/implemented/2026-11-27-agent-task-workdir.md)。

个人空间可删除对话的工作目录或其上级目录。删除文件后，Project 绑定和对话消息仍可读取。会话打开时检查绑定路径，目录缺失或不可访问时停用发送和恢复执行，并显示原因。后端在执行入口校验同一绑定，托管目录只在新建隐式 Project 时创建。同一路径恢复有效目录后，重新打开原对话即可继续。打开个人空间会初始化默认 `agents/` 目录。直接绑定该路径的 Project 也按路径恢复规则处理。

`ls`、`read_file`、`glob` 和 `grep` 直接读取当前用户的 Workspace 和已授权的 `/home/user/skills` 投影。`write_file` 和 `edit_file` 只能写 Workspace。`runtime/workspace_files.py` 负责文件工具协议，`modules/workspace/runtime_files.py` 校验挂载范围并拒绝符号链接。文件操作不创建容器，也不唤醒 VM。

访问沙盒内的 `/tmp` 或其他未挂载路径使用 `execute`、`wait_command` 和 `stop_command`，沿用命令审批。需要在对话里展示的文件应先复制到当前 Workdir。

共享 Workspace 是用户工作文件，不是 Home 的备份。成果登记、预览和下载继续读取 Workspace 的最新文件；Home 中的成果需要先复制到 Workspace。个人 Skills 位于 Workspace 的 `agents/skills`，共享投影只包含用户获授权的来源。管理页远程 Skill CLI 在操作者 VM 的请求专属目录中运行，宿主安装边界校验发布文件，只清理该请求目录。

收到当前线程的轮次终态通知时，文件面板使该线程的预览缓存失效，并重新读取正在展示的产物。面板关闭或切到其它标签期间也保留此失效结果，返回产物时读取最新内容。重复打开缺少修改时间和大小信息的交付卡片也重新读取。运行期间从文件树打开的 Workdir 文件继续按元数据变化刷新。预览读取失败时显示文件错误，重新打开或手动刷新可再次读取。当前预览读取实时文件，保留历史版本需要另存文件，缓存不提供历史快照。前端行为由[文件面板](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/session/ui/workspace/AgentPanel.vue)与[会话工作区](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/session/ui/SessionWorkspace.vue)拥有。

工作区文件和交付产物在文件面板内使用浏览器原生播放器预览音视频。MP3、WAV、MP4 和 WebM 的播放取决于浏览器支持的编码。打开文件时仍校验读取权限和 30 MiB 预览上限，切换或关闭标签时停止播放。解码失败或文件超出上限时可使用文件面板的下载按钮。

## 生命周期与并发

Runner 通过统一的 `maintain_environments()` 入口巡检。Container 后端销毁空闲容器，Cube 后端清理失联的来宾操作并暂停空闲 VM。Container 的配置和运维见[Container 生命周期](../advanced/container-sandbox.md#生命周期)。

超级管理员的系统概览显示执行节点当前活跃 VM 数量与 VM 总数。`GET /api/dashboard/stats/vms` 只读配置节点的全部实例列表，运行中的实例计为活跃，休眠等其他实例计入总数。不会连接或唤醒 VM。数量在进入概览或点击 VM 总数旁的刷新按钮时更新，控制面不可用时显示未知值并提供重试，其他业务统计继续展示。

PostgreSQL 的 `user_sandboxes` 保存实例引用、代次、控制凭据和操作状态，`sandbox_commands` 保存 Cube 独立来宾操作的执行标识与进程组。用户 advisory lock 协调创建、唤醒、休眠、重建与执行领取；命令运行期间不持有用户锁，因此同用户命令可以并行。

首次远端操作创建 VM，休眠后恢复原实例。命令准备、执行、待清理进程及实际来宾操作会占用环境。纯聊天、只读状态查询和宿主文件编辑不延长空闲时间。API 或 Worker 关闭后仍保留环境。控制面断流或实例失联会报错，中断创建通过操作标识核对 Cube 实际实例。

Cube 按 Runner 的巡检周期清理失联的 VM 内操作。当前 VM 仍在运行、空闲达到阈值且没有活动操作或待清理命令时，Cube 检查 VM 是否可暂停。

满足空闲条件时，Runner 查询 VM 中由管理员安装的固定入口 `/usr/local/libexec/yuxi/vm-service-status`。未安装服务探针时可按空闲规则暂停。探针返回 `busy` 时保留 VM，返回 `idle` 时允许暂停。查询失败或结果无效时保留 VM 并报告巡检失败。服务占用不重置本地空闲计时，释放后可在下一轮巡检暂停。浏览器镜像的探针安装和既有 VM 的更新步骤见[Cube 托管浏览器](../advanced/abridge.md#cube-托管浏览器)。

`stop_command` 通过 `session_commands` 提交指定命令的停止意图。Cube 独立来宾操作的超时与租约失效清理由其持久句柄恢复。执行标识、环境代次和进程组一起核验，确保停止只作用于原进程组和原 VM。清理直接启动普通用户 Python，不读取用户 shell 启动配置。终止未确认时保留待清理状态，阻止休眠与重建，无关命令可以继续。主动 `setsid` 脱离的守护进程不在普通进程组取消保证内。

用户运行环境通过 `GET /api/user/sandbox` 读取，通过 `POST /api/user/sandbox/rebuild` 重建。认证上下文决定用户身份，没有删除接口或 Public API。已登记命令、待清理资源和当前沙盒操作阻止重建，后端在用户锁内再次检查并返回 409。空闲确认后替换 VM 并增加代次，清除软件和 Home，保留 Workspace 与 Skills。

单节点部署要求见[沙盒配置与运维](../advanced/sandbox-operations.md)。原生节点重启恢复和资源压力隔离需要按部署环境单独验证。后台进程在休眠恢复后的连续运行不是产品承诺。

Container 和 Cube 的 Runner 在每条命令预检时读取用户当前保存的环境变量和登记时保存的工作目录。配置变更对之后预检的命令生效，已经运行的进程保持原有环境。配置和验证见[用户 Agent 环境变量](../advanced/configuration.md#用户-agent-环境变量)。

## 源码定位与验证

[Runner 命令消费](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/sandbox_runner/commands.py)通过共同的 [SandboxProvider 接口](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/provider.py)调用 [Cube](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/cube/provider.py) 或 [Container](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/container/provider.py)。[用户环境入口](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/environment.py)按部署向 API 和 Worker 提供 Cube 实现或 Container HTTP 客户端。

[环境仓储](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/repositories/environments.py)管理用户锁、VM 代次及 Cube 内部操作的清理句柄。[会话命令仓储](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/repositories/session_commands.py)保存命令、启动许可与执行结果。[Workspace 路径契约](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/workspace/runtime_paths.py)和[文件边界](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/workspace/runtime_files.py)限定宿主挂载的访问范围。

[用户环境集成测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/sandbox/test_cube_user_environment.py)覆盖环境复用与生命周期，[文件边界测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/sandbox/test_cube_shared_mount_fuzz.py)检查共享挂载的路径约束，[Agent E2E](https://github.com/xerrors/Yuxi/blob/main/backend/test/e2e/test_cube_agent_execution_e2e.py)核对执行、产物和取消。命令返回成功后仍需读取目标文件及持久命令状态。Cube 节点不可用时，明确记录未执行范围。
