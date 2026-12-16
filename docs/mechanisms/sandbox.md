# 沙盒与文件系统机制

## 执行后端

API 和 Worker 通过统一的沙盒客户端查询环境或提交操作。只有 Runner 连接 Cube 或 Docker。部署时用 `SANDBOX_BACKEND` 选择执行后端。

| 值 | 执行 Owner | 生命周期 | 隔离定位 |
|---|---|---|---|
| `cube` | 独立 `sandbox-runner`，每用户一个持久 Cube VM | 跨 Run 复用，空闲休眠，显式重建 | Linux/KVM，强隔离 |
| `container`（默认） | 独立 `sandbox-runner`，每会话一个临时容器 | 首次 `execute` 创建，跨 Run 复用，空闲到期销毁 | 普通 Docker/Podman，单租户或可信代码 |

两种后端复用 Agent 工具入口、Workspace 虚拟路径、审批、审计和 Run lease。Agent 从可信运行上下文取得用户 UID、当前会话的 `thread_id` 和获授权的相对 Workdir。Container 用 `thread_id` 作为环境键，按 UID 隔离。Cube 按 UID 定位个人 VM。APP 场景使用平台解析的终端用户 UID。

Runner 通过认证的 `GET /v1/ready` 报告当前进程是否能接手命令。命令轮询、计划检查授权和执行后端都需要近期检查成功，执行槽满不会被判定为离线。Runner 离线时，新的沙盒请求会报告服务暂不可用，环境页不展示过期状态。已有对话命令仍可查询和申请停止，Runner 恢复后处理停止意图。纯聊天的 Run 仍能完成并派发下一条输入。

Steer 在同一事务中提交旧 Run 的 yielded 状态及接续的 pending Run，提交后投递接续。旧 Run 已登记的沙盒命令继续由 Runner 处理。

Container 模式的部署、挂载、资源限制和能力差异见[Container 沙盒](../advanced/container-sandbox.md)。以下“用户 VM”段落描述 Cube 后端。

## 统一执行与清理

| 使用场景 | 如何交给 Runner | 请求结束后 |
|---|---|---|
| 远程 Skill 获取、环境验证、计划脚本检查、磁盘查询 | 认证 HTTP，按操作限定参数和权限 | 同步返回，连接断开时尝试停止 |
| 对话命令 | Worker 在 PostgreSQL 事务中提交许可 | 独立执行，同一对话可按编号查询和停止 |

沙盒客户端在首次执行前准备只读挂载所需的空目录。Runner 从已授权的对话命令或同步请求生成统一的进程启动参数。同步请求的 HTTP 等待预算包含环境准备、来宾执行和收尾，浏览器对已绑定实例的探测和启动无需再预留创建时间。各操作的执行时限见[超时配置](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/timeouts.py)。

两类命令共用 `sandbox_executions`。Runner 使用同一份经过校验的执行快照，按执行类型区分同步请求与对话命令。启动前登记占用并核对授权，启动时保存原环境的进程句柄。确认清理后才释放占用。失联时恢复方核对原进程并处理清理责任，不重放命令。同步操作的参数和输出不写入执行记录，完成清理后删除记录。断开时已经完成的文件写入仍然有效。

对话命令在 `session_commands` 中按同一个编号保存会话归属、授权的 Workdir、命令和有界输出。环境回收不删除这份历史。设计取舍见[沙盒服务边界](../develop-guides/decisions/implemented/2026-12-14-cube-sandbox-09.md)。

## 对话后台命令

模型命令先通过授权和审批。Worker 核验 Run 的执行批次和租约，在同一事务中登记执行和对话命令。Runner 发现已提交的命令并准备环境，再按命令自身的期限和停止意图原子领取启动许可。启动准备失败或登记满 30 秒仍未接手时，关闭未领取的许可并返回 `not_started`。同一工具调用重放时沿用原编号和截止时间，最多启动一次。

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

固定路径由 `modules/workspace/runtime_paths.py` 定义，Cube、文件工具、附件、产物与 Viewer 共用。文件工具和 HTTP 预览直接读取挂载文件。在 VM 内执行 Shell 命令会唤醒环境，即使命令只访问 Workspace。

未选 Project 的新对话在 Workspace 内分配 `agents/tasks/YYYY-MM-DD/<前缀>-<六位标识>`。日期采用上海时间，含汉字、空文本或仅有附件时前缀为 `new-chat`，英文前缀来自首条消息。六位标识来自 Project UUID，路径已被数据库绑定或磁盘条目占用时追加 `-1`、`-2` 等序号。目录随 Project 绑定持久保存，续聊、改标题或跨日打开均沿用原路径。已有 Project 和手动选择的目录继续使用原绑定。详见[工作目录命名决策](../develop-guides/decisions/implemented/2026-11-27-agent-task-workdir.md)。

个人空间可删除对话的工作目录或其上级目录。删除文件后，Project 绑定和对话消息仍可读取。会话打开时检查绑定路径，目录缺失或不可访问时停用发送和恢复执行，并显示原因。后端在执行入口校验同一绑定，托管目录只在新建隐式 Project 时创建。同一路径恢复有效目录后，重新打开原对话即可继续。打开个人空间会初始化默认 `agents/` 目录。直接绑定该路径的 Project 也按路径恢复规则处理。

`ls`、`read_file`、`glob` 和 `grep` 直接读取当前用户的 Workspace 和已授权的 `/home/user/skills` 投影。`write_file` 和 `edit_file` 只能写 Workspace。`runtime/workspace_files.py` 负责文件工具协议，`modules/workspace/runtime_files.py` 校验挂载范围并拒绝符号链接。文件操作不创建容器，也不唤醒 VM。

`grep` 默认最多返回 1000 条匹配，显式传入的 `max_count` 必须为正数。只有发现超出上限的额外匹配才标记截断。

访问沙盒内的 `/tmp` 或其他未挂载路径使用 `execute`、`wait_command` 和 `stop_command`，沿用命令审批。需要在对话里展示的文件应先复制到当前 Workdir。

成果登记、预览和下载读取 Workspace 的最新文件。Workspace 不包含 VM 的 Home 备份。

Skills 管理页负责来源白名单、包内容校验和发布授权。沙盒客户端提供搜索、列举和下载，负责解析输出、分批复制到草稿目录并逐项报告失败。Runner 只允许镜像内预装的 Skills CLI 执行这些操作。每批使用独立的临时目录，结束后清理，部分失败时仍保留通过校验的包。

收到当前线程的轮次终态通知时，文件面板使该线程的预览缓存失效，并重新读取正在展示的产物。面板关闭或切到其它标签期间也保留此失效结果，返回产物时读取最新内容。重复打开缺少修改时间和大小信息的交付卡片也重新读取。运行期间从文件树打开的 Workdir 文件继续按元数据变化刷新。预览读取失败时显示文件错误，重新打开或手动刷新可再次读取。当前预览读取实时文件，保留历史版本需要另存文件，缓存不提供历史快照。前端行为由[文件面板](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/session/ui/workspace/AgentPanel.vue)与[会话工作区](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/session/ui/SessionWorkspace.vue)拥有。

工作区文件和交付产物在文件面板内使用浏览器原生播放器预览音视频。MP3、WAV、MP4 和 WebM 的播放取决于浏览器支持的编码。打开文件时仍校验读取权限和 30 MiB 预览上限，切换或关闭标签时停止播放。解码失败或文件超出上限时可使用文件面板的下载按钮。

## 生命周期与并发

Runner 通过统一的 `maintain_environments()` 入口巡检。Container 后端销毁空闲容器，Cube 后端暂停空闲 VM。Container 的配置和运维见[Container 生命周期](../advanced/container-sandbox.md#生命周期)。

超级管理员的系统概览显示运行中的环境数量和环境总数。`GET /api/dashboard/stats/vms` 保留 `active_vms` 和 `total_vms` 两个计数字段。Cube 统计整个执行节点上的 VM（`scope=node`），Container 统计本部署管理的容器（`scope=deployment`）。只有运行中的实例计入活跃数。查询不会唤醒环境。统计不可用时页面显示未知值，其他业务统计仍可查看。

PostgreSQL 的 `user_sandboxes` 保存实例引用、代次、控制凭据和操作状态。用户 advisory lock 协调创建、唤醒、休眠、重建与执行领取；命令运行期间不持有用户锁，因此同用户命令可以并行。

首次远端操作创建 VM，休眠后恢复原实例。命令准备、执行、待清理进程及实际来宾操作会占用环境。纯聊天、只读状态查询和宿主文件编辑不延长空闲时间。API 或 Worker 关闭后仍保留环境。控制面断流或实例失联会报错，中断创建通过操作标识核对 Cube 实际实例。

[沙盒浏览器](../advanced/sandbox-operations.md#打开沙盒浏览器)的观看连接和 aBridge 控制会话独立保活。Runner 与来宾使用 WebSocket 检测断流，期间用一条带代次、实例和运行状态条件的更新刷新原 VM 的活动时间，更新失败时断开。断开后停止刷新。观看不持有用户锁，因此巡检在将实例切换为 `pausing` 时还要原子核对代次、实例、运行状态和空闲时间。

Viewer 通过本人登录会话和原 VM 身份建立只读或可操作连接。每条连接独占一个 x11vnc 进程，传输权限在握手时固定。切换模式会重连，只有可操作连接的实际键鼠事件延长人工输入时间。详见[连接模式决策](../develop-guides/decisions/implemented/2026-12-16-cube-viewer.md)。

数据库先筛出已达到空闲阈值的运行实例。Runner 取得用户锁后再次核对代次、状态、最近活动时间和占用情况，跳过仍有操作或待清理命令的 VM。

新建或已暂停的 VM 默认无需外部检查。服务请求恢复原实例时，Runner 在用户锁内将 `user_sandboxes.pause_check_required` 置为真，复用在线连接也要设置。该标记只记录本轮运行可能有外部占用，不跟踪会话数量和期限。缺少检查器时拒绝新的保活请求，并推迟已标记实例的休眠。成功暂停或重建时清除，Runner 重启和暂停失败都不会丢失保护。

巡检优先处理普通实例，只对带标记的实例在原 PostgreSQL 用户锁内执行部署注册的休眠检查。检查只接收与登记时一致的安装标识，Cube 内部实例 ID 和访问凭据留在 Runner。全部允许时才暂停，持锁至暂停完成。检查发现占用就跳过该实例，检查异常时保留运行状态并报告巡检失败。检查本身不刷新空闲计时。

服务先记录正在打开的请求，再请求恢复已登记的原实例。若此时巡检已持锁，恢复方等待前一操作完成，重新确认权限后再尝试。运行中的服务会话由服务端维护。最后一个会话结束时，若空闲时间已足够，下一轮巡检即可暂停。详见[控制会话与休眠决策](../develop-guides/decisions/implemented/2026-12-14-cube-browser-session.md)和[托管浏览器部署](../advanced/abridge.md#cube-托管浏览器)。

`stop_command` 通过 `sandbox_executions` 提交指定命令的停止意图。超时或执行者失联时，Runner 依据持久句柄清理进程。执行标识、环境代次和进程组一起核验，确保停止只作用于原进程组和原 VM。清理直接启动普通用户 Python，不读取用户 shell 启动配置。终止未确认时保留待清理状态，阻止休眠与重建，无关命令可以继续。主动 `setsid` 脱离的守护进程不在普通进程组取消保证内。

用户通过 `GET /api/user/sandbox` 查看运行环境。`scope` 指明按会话隔离（`session`）或按用户共享（`user`）。页面只展示 `actions` 中列出的操作，按 `enabled` 判断是否可用，禁用时用 `reason` 解释原因。环境页只统计实际占用和待清理的操作。纯聊天不会阻止重建，已经结束的对话仍可能有后台命令占用环境。

个人 Cube 尚未创建或已休眠时，`actions.start` 允许用户调用 `POST /api/user/sandbox/start`。该操作只启动本人的环境并返回最新状态，不依赖 aBridge。若唤醒回执丢失，控制面已运行而本地仍记录休眠，页面保留「确认运行状态」操作，通过同一启动接口核对原实例。只有双方都确认运行后才提供 `actions.browser.token`。

查看浏览器登记不会创建或唤醒 VM。前端在授权前复查环境状态，按需先调用启动接口，成功后才将运行中实例的 `browser_token` 提交给 `POST /api/devices/sandbox-browser/authorize`。授权接口拒绝休眠或已替换的实例。只有本人在设备页确认授权后才能登记或换绑。`GET /api/devices/sandbox-browser` 只读登记和实例身份，不进入来宾。设备离线或 VM 休眠均不影响已生效的授权。

Agent 调用 `session_open` 时，aBridge 先核对设备权限，再通过宿主回调触发 Runner 的 `/v1/browser/restore`，只恢复已登记的原安装。Runner 在用户锁内核对实例代次和委托执行者的 Run 租约，已在线时跳过来宾查询。冷恢复时 aBridge 业务模块核对本地绑定，aBridge 在建立会话前确认设备连接和授权。

重建会清除软件和 Home，保留 Workspace 与 Skills。首次使用自动创建环境。已有环境可以重建时，页面在打开确认框时保存 `actions.rebuild.token`，确认后以 `rebuild_token` 字段提交给 `POST /api/user/sandbox/rebuild`。Runner 在用户锁内核对当前实例、故障状态和占用。若实例已替换或故障状态改变，返回 409，要求刷新后重新确认。休眠、唤醒和活动时间更新不改变原确认。已登记命令、待清理资源和当前沙盒操作也会阻止重建。认证上下文决定用户身份，没有删除接口或 Public API。

单节点部署要求见[沙盒配置与运维](../advanced/sandbox-operations.md)。原生节点重启恢复和资源压力隔离需要按部署环境单独验证。后台进程在休眠恢复后的连续运行不是产品承诺。

Container 和 Cube 的 Runner 在每条命令预检时读取用户当前保存的环境变量和登记时保存的工作目录。配置变更对之后预检的命令生效，已经运行的进程保持原有环境。配置和验证见[用户 Agent 环境变量](../advanced/configuration.md#用户-agent-环境变量)。

## 源码定位与验证

[Runner 命令消费](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/sandbox_runner/commands.py)通过共同的 [SandboxProvider 接口](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/provider.py)调用 [Cube](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/cube/provider.py) 或 [Container](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/container/provider.py)。[用户环境入口](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/client.py)向 API 和 Worker 提供同一套操作。

[环境仓储](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/sandbox/repositories/environments.py)管理用户锁、VM 代次和环境占用。[会话命令仓储](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/repositories/session_commands.py)保存命令、启动许可与执行结果。[Workspace 路径契约](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/workspace/runtime_paths.py)和[文件边界](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/workspace/runtime_files.py)限定宿主挂载的访问范围。

[用户环境集成测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/sandbox/test_cube_user_environment.py)覆盖环境复用与生命周期，[文件边界测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/sandbox/test_cube_shared_mount_fuzz.py)检查共享挂载的路径约束，[Agent E2E](https://github.com/xerrors/Yuxi/blob/main/backend/test/e2e/test_cube_agent_execution_e2e.py)核对执行、产物和取消。命令返回成功后仍需读取目标文件及持久命令状态。Cube 节点不可用时，明确记录未执行范围。
