# 沙盒与文件系统机制

## 执行后端

`SANDBOX_BACKEND` 只允许两个值：

| 值 | 执行 Owner | 生命周期 | 隔离定位 |
|---|---|---|---|
| `cube` | 每用户一个持久 Cube VM | 跨 Run 复用，空闲休眠，显式重建 | Linux/KVM，强隔离 |
| `container`（默认） | 独立 `sandbox-runner`，每 Run 一个临时容器 | 首次 `execute` 创建，Run 交还且无后台执行时回收 | 普通 Docker/Podman，单租户或可信代码 |

两种后端复用 Agent 工具入口、Workspace 虚拟路径、审批、审计和 Run lease。每个 Run 终态（包括 yielded）都登记 `runtime_cleanup_pending`。统一的 `cleanup_run` 确认资源释放后才清除责任。已交给对话的命令独立结算。Cube 保留用户 VM；Container 有后台执行时保留容器，最后一条退出后回收。清理失败由现有恢复循环重试。

Steer 在原事务中提交旧 Run 的 yielded 状态及新 pending Run，提交后先清理旧环境再投递接续。即使周期补投提前到达，Run 领取边界也拒绝同 Thread 尚有清理责任的首次执行；清理恢复后由 pending 补投接续，不丢失已消费输入。

Container 模式的部署、挂载、资源限制和能力差异见[Container 沙盒](../advanced/container-sandbox.md)。以下“用户 VM”段落描述 Cube 后端。

## 对话后台命令

模型调用 `execute` 后，执行器有 30 秒准备环境并领取启动许可。窗口关闭时仍未领取的命令返回 `not_started`，迟到的执行请求不能启动。执行器接手后，工具按 `execute.wait_seconds` 等待，默认 10 秒，可传 1 到 300 秒的整数。命令在这段时间内退出时，工具直接返回退出码，沿用原有大输出卸载。命令仍在运行时，工具返回编号和已收到的输出，原命令继续在对话后台运行。

`execute.timeout` 是命令的硬执行时限，单位为秒，可传 1 到 3,600 的整数。参数省略或传 `null` 时使用 `SANDBOX_EXEC_TIMEOUT_SECONDS`，默认 180 秒。工具参数说明显示当前部署采用的值。

`wait_command()` 列出当前对话中正在运行和近期结束的后台命令。列表包含编号、命令文本、状态和退出码。`wait_command(command_id, wait_seconds=30)` 返回状态、可确认的退出码和新增输出。两个工具的 `wait_seconds` 只管本次调用等多久；`execute.timeout` 管命令最多能运行多久，前台与后台共用这个时限。例如，`execute(command="pytest", wait_seconds=2, timeout=600)` 在接手后等 2 秒，测试最多运行 600 秒。查询可传 1 到 300 秒，命令结束就返回；无编号的列表调用忽略等待时间。返回耗时还包含最后一次数据库读取和提交。

编号回执的 `output` 包含上次交付后收到的字符。执行器保留最近 1,024 字符，两次查询之间新增的输出超过容量时，回执给出末尾 1,024 字符并标记 `truncated`。State 和列表不会消耗输出。终态回执另有 `result_tail`，保留末尾 160 字符。下一轮用原编号查询，无新增输出时 `output` 为空，仍可读到状态、退出码和 `result_tail`。

运行中的提示可展开 State。State 只读显示命令状态、退出码和末尾最多 1,024 字符。后台命令沿用启动时的硬超时，无法确认执行结局时显示结果未知。不同对话即使共用项目目录，也只能查询各自的命令。

Container 在有后台命令时保留来源容器，新 Run 使用自己的容器；Cube 在用户 VM 内保留具体进程组。输出由原执行写入同一份对话命令记录。详见[对话后台命令决定](../develop-guides/decisions/implemented/2026-12-03-session-commands.md)。

## Cube 用户 VM

每个用户固定一个持久 Cube VM。所有 Agent 对话共用普通账号 `user` 的软件、Home 和配置，自然并发执行；项目的 cwd、Run 结果、协作身份和执行名额仍分别管理。Agent 没有 sudo 权限，平台控制凭据不进入 VM 的环境变量或模型上下文。

## 文件边界

| 路径 | 文件 Owner | 是否唤醒 VM |
|---|---|---|
| `/home/user/workspace`、`~/workspace` | 宿主 UserWorkspace，读写同一份文件 | 否 |
| Workspace 内的 `agents/skills` | 用户个人 Skills，可写 | 否 |
| `/home/user/skills` | 用户获授权的共享投影，只读 | 否 |
| `/home/user/.config`、venv、其他普通账号可访问路径 | VM 文件系统 | 是 |

`/home/user/workspace` 是当前用户 UserWorkspace 的直接可写持久挂载，`~/workspace` 是同一绝对路径的 Home 缩写。`/home/user/skills` 是获授权共享 Skills 的只读投影。固定路径由 `modules/workspace/runtime_paths.py` 拥有，Cube provider、文件工具、附件、产物与 Viewer 共用此契约。路径没有环境变量覆盖或历史别名。

未选 Project 的新对话在 Workspace 内分配 `agents/tasks/YYYY-MM-DD/<前缀>-<六位标识>`。日期采用上海时间，含汉字、空文本或仅有附件时前缀为 `new-chat`，英文前缀来自首条消息。六位标识来自 Project UUID，路径已被数据库绑定或磁盘条目占用时追加 `-1`、`-2` 等序号。目录随 Project 绑定持久保存，续聊、改标题或跨日打开均沿用原路径。已有 Project 和手动选择的目录继续使用原绑定。详见[工作目录命名决策](../develop-guides/decisions/implemented/2026-11-27-agent-task-workdir.md)。

个人空间可删除对话的工作目录或其上级目录。删除文件后，Project 绑定和对话消息仍可读取。会话打开时检查绑定路径，目录缺失或不可访问时停用发送和恢复执行，并显示原因。后端在执行入口校验同一绑定，托管目录只在新建隐式 Project 时创建。同一路径恢复有效目录后，重新打开原对话即可继续。打开个人空间会初始化默认 `agents/` 目录。直接绑定该路径的 Project 也按路径恢复规则处理。

`runtime/sandbox/backend.py` 提供文件操作和同步执行接口。`modules/workspace/runtime_files.py` 将共享路径交给宿主文件边界，拒绝 symlink 越界；其他路径通过固定普通账号的受追踪进程访问。Cube v0.7.3 的 HTTP 文件接口不能证明普通用户权限，因此不使用该接口；读写、编辑和搜索均由 VM 内核执行权限边界。模型不能指定执行账号。

共享 Workspace 是用户工作文件，不是 Home 的备份。成果登记、预览和下载继续读取 Workspace 的最新文件；Home 中的成果需要先复制到 Workspace。个人 Skills 位于 Workspace 的 `agents/skills`，共享投影只包含用户获授权的来源。管理页远程 Skill CLI 在操作者 VM 的请求专属目录中运行，宿主安装边界校验发布文件，只清理该请求目录。

收到当前线程的轮次终态通知时，文件面板使该线程的预览缓存失效，并重新读取正在展示的产物。面板关闭或切到其它标签期间也保留此失效结果，返回产物时读取最新内容。重复打开缺少修改时间和大小信息的交付卡片也重新读取。运行期间从文件树打开的 Workdir 文件继续按元数据变化刷新。预览读取失败时显示文件错误，重新打开或手动刷新可再次读取。当前预览读取实时文件，保留历史版本需要另存文件，缓存不提供历史快照。前端行为由[文件面板](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/session/ui/workspace/AgentPanel.vue)与[会话工作区](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/session/ui/SessionWorkspace.vue)拥有。

工作区文件和交付产物在文件面板内使用浏览器原生播放器预览音视频。MP3、WAV、MP4 和 WebM 的播放取决于浏览器支持的编码。打开文件时仍校验读取权限和 30 MiB 预览上限，切换或关闭标签时停止播放。解码失败或文件超出上限时可使用文件面板的下载按钮。

## 生命周期与并发

超级管理员的系统概览显示执行节点当前活跃 VM 数量与 VM 总数。`GET /api/dashboard/stats/vms` 只读配置节点的全部实例列表，运行中的实例计为活跃，休眠等其他实例计入总数。不会连接或唤醒 VM。数量在进入概览或点击 VM 总数旁的刷新按钮时更新，控制面不可用时显示未知值并提供重试，其他业务统计继续展示。

PostgreSQL 的 `user_sandboxes` 保存实例引用、代次、控制凭据和操作状态，`sandbox_commands` 保存所属 Run/attempt、执行标识与进程组。用户 advisory lock 协调创建、唤醒、休眠、重建与执行领取；命令运行期间不持有用户锁，因此同用户命令可以并行。

首次远端操作创建 VM，休眠后恢复原实例。默认空闲五分钟且没有活动 Run、文件操作或待清理命令时，worker 暂停 VM。状态查询和宿主文件编辑不延长 VM 活动时间。API/worker 关闭不删除环境。控制面断流或实例失联显式报错，不自动重建或盲目重试创建；中断创建通过操作标识核对 Cube 实际实例。

Run 取消监听直接清理所属命令，超时与 lease 失效清理由持久句柄恢复。执行标识、环境代次和进程组一起核验，不能取消另一个 Run 或新代次 VM。清理直接启动普通用户 Python，不读取用户 shell 启动配置。终止未确认时保留待清理状态，阻止休眠与重建，无关命令可以继续。主动 `setsid` 脱离的守护进程不在普通进程组取消保证内。

用户运行环境通过 `GET /api/user/sandbox` 读取，通过 `POST /api/user/sandbox/rebuild` 重建。认证上下文决定用户身份，没有删除接口或 Public API。正在运行、取消收尾的 Run 和活动操作阻止重建，后端在用户锁内再次检查并返回 409。空闲确认后替换 VM 并增加代次，清除软件和 Home，保留 Workspace 与 Skills。

单节点部署要求见[沙盒配置与运维](../advanced/sandbox-operations.md)。原生节点重启恢复和资源压力隔离需要按部署环境单独验证。后台进程在休眠恢复后的连续运行不是产品承诺。

用户环境变量由 `services/environment.py` 保存和验证，runner 在开始执行流时使用已有数据库 session 读取一次快照，普通 shell 命令通过执行上下文复用。快照不进入运行清单或 checkpoint，退出后释放，重试 attempt 重新读取。无 Run 操作及手动验证读取最新配置，文件及清理进程使用独立干净环境。`POST /api/user/agent-env/verify` 通过同一持久命令执行器访问当前用户 VM，不改变当前 Run 或已有进程的环境变量。生效时机、结果边界与页面操作见[用户 Agent 环境变量](../advanced/configuration.md#用户-agent-环境变量)。

## 源码定位与验证

[Sandbox 公共入口](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/sandbox/__init__.py)提供 Backend、可信上下文、后端选择及就绪检查；业务 service 不选择具体实现。[Cube provider](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/sandbox/cube_provider.py)协调用户锁、环境代次、命令登记与清理，[Cube adapter](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/sandbox/cube.py)执行远端普通账号协议，[Sandbox repository](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/repositories/sandbox.py)保存环境与命令事实。[Workspace 路径契约](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/workspace/runtime_paths.py)和[文件边界](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/workspace/runtime_files.py)决定访问宿主共享文件还是 VM 文件。

[用户环境集成测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/sandbox/test_cube_user_environment.py)覆盖环境复用与生命周期，[文件边界测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/sandbox/test_cube_shared_mount_fuzz.py)检查共享挂载的路径约束，[Agent E2E](https://github.com/xerrors/Yuxi/blob/main/backend/test/e2e/test_cube_agent_execution_e2e.py)核对执行、产物和取消。命令返回成功后仍需读取目标文件及持久命令状态。Cube 节点不可用时，明确记录未执行范围。
