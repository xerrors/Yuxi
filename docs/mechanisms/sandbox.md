# 沙盒与文件系统机制

## 执行后端

`SANDBOX_BACKEND` 只允许两个值：

| 值 | 执行 Owner | 生命周期 | 隔离定位 |
|---|---|---|---|
| `cube` | 独立 `sandbox-runner`，每用户一个持久 Cube VM | 跨 Run 复用，空闲休眠，显式重建 | Linux/KVM，强隔离 |
| `container`（默认） | 独立 `sandbox-runner`，每会话一个临时容器 | 首次 `execute` 创建，跨 Run 复用，空闲到期销毁 | 普通 Docker/Podman，单租户或可信代码 |

两种后端复用 Agent 工具入口、Workspace 虚拟路径、审批、审计和 Run lease。Agent 从可信运行上下文取得用户 UID、当前会话的 `thread_id` 和获授权的相对 Workdir。Container 用 `thread_id` 作为环境键，按 UID 隔离。Cube 按 UID 定位个人 VM。APP 场景使用平台解析的终端用户 UID。

Run 结算通过 PostgreSQL 的 `session_commands` 关闭未领取的许可，并在需要时记录停止意图。Run 释放 `runtime_cleanup_pending` 时从同一表核对需要停止的命令是否已结清。已交给对话的命令独立结算。环境回收独立于 Run 收尾。Runner 离线时，未登记命令的 Run 仍能完成并派发下一条输入。

Steer 在原事务中提交旧 Run 的 yielded 状态及新 pending Run，提交后先结清旧 Run 的清理责任再投递接续。即使周期补投提前到达，Run 领取边界也拒绝同 Thread 尚有清理责任的首次执行；清理恢复后由 pending 补投接续，不丢失已消费输入。

Container 模式的部署、挂载、资源限制和能力差异见[Container 沙盒](../advanced/container-sandbox.md)。以下“用户 VM”段落描述 Cube 后端。

## 对话后台命令

模型命令先通过授权和审批。Worker 在 PostgreSQL 登记命令，提交后向独立的 `sandbox` 队列投递编号。Runner 准备环境后复核 Run、执行批次、租约和取消状态。登记满 30 秒仍未接手时，许可失效，返回 `not_started`。同一工具调用重放时沿用原编号和截止时间，最多启动一次。

| 工具 | 等待和返回规则 |
|---|---|
| `execute(command, timeout?, wait_seconds=10)` | 从接手起等 2 到 30 秒。已登记的命令都返回稳定编号，即使立即退出 |
| `wait_command(command_id, wait_seconds=30, cursor?)` | 从调用起等 2 到 600 秒，命令结束立即返回。中途输出不会提前结束等待 |
| `wait_command()` | 立即列出本对话所有活动命令及最近 20 条终态命令的编号、状态和命令摘要 |
| `stop_command(command_id)` | 沿用执行审批。批准后复核用户、应用和对话，可停止前几轮的指定命令。已接手时先返回 `cancel_requested=true`，可再查询确认结果 |

`timeout` 从进程启动计时，可传 1 到 3600 秒，默认取 `SANDBOX_EXEC_TIMEOUT_SECONDS`（180 秒）。等待结束、关闭页面或 Worker 断开都不改变执行时限。自然退出返回 `exited` 和真实退出码，包括 124。确认超时或取消后，状态分别为 `timed_out` 或 `cancelled`。无法确认时返回 `unknown`，Runner 继续处理未清理的资源，禁止重跑。

两种等待共用同一份输出。Runner 合并写入 PostgreSQL，退出时把末段与终态一起提交，按 `SANDBOX_MAX_OUTPUT_BYTES` 保留最新的完整 UTF-8 字符，默认 256 KiB。首次从 0 读取，续等使用本对话上次成功回执的 `next_cursor`。游标按 Unicode 码点计数，显式传 0 可重读保留内容。位置早于保留窗口时返回 `truncated=true`，负数或超过末尾会报错。查询不修改命令，多个读者互不影响。

Runner 失联或执行流中断时，回执保留已提交的输出，`output_incomplete=true` 表示末尾可能缺失。即使已知退出码，或从当前游标没有读到新内容，这个标记仍然有效。命令输出与其他工具结果一样参与摘要和归档。超过工具结果阈值时，完整回执自动保存到当前 Workdir 的 `outputs/large_tool_results/`。能访问该目录的会话也能读到文件，请避免在命令中打印凭据。

Run 正常结束、暂停或让出后，未接手的命令关闭许可，已接手的命令仍可跨轮查询。用户取消或 Run 判失败时，Runner 在命令心跳中读取停止意图并处理该 Run 的命令，前一轮留下的命令继续运行。只要 Runner 领取过命令，Worker 遇到可重试错误也会将 Run 判失败，命令结果仍可查询。命令结果可在环境回收后继续读取。详见[沙盒命令执行决定](../develop-guides/decisions/implemented/2026-12-07-sandbox-command-execution-phase-one.md)。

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

Container 的空闲计时由 Runner 管理。配置和运维见[Container 生命周期](../advanced/container-sandbox.md#生命周期)。以下巡检和重建规则适用于 Cube。

超级管理员的系统概览显示执行节点当前活跃 VM 数量与 VM 总数。`GET /api/dashboard/stats/vms` 只读配置节点的全部实例列表，运行中的实例计为活跃，休眠等其他实例计入总数。不会连接或唤醒 VM。数量在进入概览或点击 VM 总数旁的刷新按钮时更新，控制面不可用时显示未知值并提供重试，其他业务统计继续展示。

PostgreSQL 的 `user_sandboxes` 保存实例引用、代次、控制凭据和操作状态，`sandbox_commands` 保存 Cube 独立来宾操作的执行标识与进程组。用户 advisory lock 协调创建、唤醒、休眠、重建与执行领取；命令运行期间不持有用户锁，因此同用户命令可以并行。

首次远端操作创建 VM，休眠后恢复原实例。命令准备、执行、待清理进程及实际来宾操作会占用环境。纯聊天、只读状态查询和宿主文件编辑不延长空闲时间。API 或 Worker 关闭后仍保留环境。控制面断流或实例失联会报错，中断创建通过操作标识核对 Cube 实际实例。

Worker 定时巡检。当前 VM 仍在运行、本地空闲已达阈值（默认五分钟），且没有活动命令或待清理操作时，Worker 检查 VM 内服务占用。普通账号先检查托管浏览器是否发布了由 root 所有的 `/opt/yuxi-managed-browser/vm-service-status` 链接。未发布入口的 VM 可按空闲规则暂停。入口存在时，Worker 直接以 `managed-browser` 账号调用客户端的 `status`。返回的布尔字段 `active` 为 `true` 时保留 VM，为 `false` 时可暂停。查询失败或结果无效时保留 VM 并报告巡检失败。服务占用不重置本地空闲计时，释放后可在下一轮巡检暂停。aBridge 的会话和部署见[Cube 托管浏览器](../advanced/abridge.md#cube-托管浏览器)。

Run 取消通过 `session_commands` 请求 Runner 停止命令。Cube 独立来宾操作的超时与租约失效清理由其持久句柄恢复。执行标识、环境代次和进程组一起核验，不能取消另一个 Run 或新代次 VM。清理直接启动普通用户 Python，不读取用户 shell 启动配置。终止未确认时保留待清理状态，阻止休眠与重建，无关命令可以继续。主动 `setsid` 脱离的守护进程不在普通进程组取消保证内。

用户运行环境通过 `GET /api/user/sandbox` 读取，通过 `POST /api/user/sandbox/rebuild` 重建。认证上下文决定用户身份，没有删除接口或 Public API。已登记命令、待清理资源和当前沙盒操作阻止重建，后端在用户锁内再次检查并返回 409。空闲确认后替换 VM 并增加代次，清除软件和 Home，保留 Workspace 与 Skills。

单节点部署要求见[沙盒配置与运维](../advanced/sandbox-operations.md)。原生节点重启恢复和资源压力隔离需要按部署环境单独验证。后台进程在休眠恢复后的连续运行不是产品承诺。

Container 和 Cube 的 Runner 在每条命令预检时读取用户当前保存的环境变量和会话绑定的工作目录。配置变更对之后预检的命令生效，已经运行的进程保持原有环境。配置和验证见[用户 Agent 环境变量](../advanced/configuration.md#用户-agent-环境变量)。

## 源码定位与验证

[Sandbox 公共入口](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/sandbox/__init__.py)提供 Backend、可信上下文、后端选择及就绪检查；业务 service 不选择具体实现。[Cube provider](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/sandbox/cube_provider.py)协调用户锁、环境代次、命令登记与清理，[Cube adapter](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/sandbox/cube.py)执行远端普通账号协议，[Sandbox repository](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/repositories/sandbox.py)保存环境与命令事实。[Workspace 路径契约](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/workspace/runtime_paths.py)和[文件边界](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/workspace/runtime_files.py)限定宿主挂载的访问范围。

[用户环境集成测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/sandbox/test_cube_user_environment.py)覆盖环境复用与生命周期，[文件边界测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/sandbox/test_cube_shared_mount_fuzz.py)检查共享挂载的路径约束，[Agent E2E](https://github.com/xerrors/Yuxi/blob/main/backend/test/e2e/test_cube_agent_execution_e2e.py)核对执行、产物和取消。命令返回成功后仍需读取目标文件及持久命令状态。Cube 节点不可用时，明确记录未执行范围。
