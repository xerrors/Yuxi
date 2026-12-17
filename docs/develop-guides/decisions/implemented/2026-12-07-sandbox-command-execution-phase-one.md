# 沙盒命令执行与环境生命周期

## 简介

模型在对话里发起的 Shell 命令原先由 Agent Worker 自己盯着：`execute` 返回后 Worker 还要等进程、收输出，Worker 一退出，命令就可能没人收尾。同一条命令，调用者能读到的输出还会因为首次等待是否到期相差上百倍。

决定把模型 Shell 命令整体交给一个常驻的沙盒 Runner：命令在 PostgreSQL 里登记一次，Runner 接手后启动、执行、收尾，Agent 只决定每次等多久。每套部署只选一种执行后端。代价是每套部署要维护一个独立消费者和一个受限的数据库身份。

命令的当前行为、工具参数和事件语义由[沙盒与文件系统机制](../../../mechanisms/sandbox.md)维护；本记录保留为什么这样分工、放弃了什么、留下哪些限制。

状态：implemented

类型：architecture

Owner：backend/yuxi/sandbox_runner/commands.py

## 问题

**Worker 退出后命令无人收尾。** #1225 把模型命令的执行责任分散在 Agent Worker 和两种沙盒实现中。`execute` 返回后，原 Worker 还得盯着进程、收集输出。Worker 退出，命令就可能失去管理。

**输出容量取决于等待是否到期。** 原方案按首次等待是否到期，分别保存完整正文和短日志。同一条命令只差几毫秒，调用者能读到的内容就可能相差上百倍。

**环境按 Run 创建无法复用。** Container 按 Run 创建会阻断同一会话后续 Run 使用临时文件与本地服务。Cube 按用户复用，但仅聊天的 Run 也曾阻止空闲休眠。两种环境都需要按实际沙盒活动回收。

**追踪一个后端要来回跳转。** 环境管理与进程操作分别散在 Agent runtime 和 Runner 进程包。API 与 Runner 同时使用 Cube VM 的用户锁和实例代次，代码归组需要让两个调用方沿用同一套环境实现。

## 决策

### 交接点：登记事务提交

PostgreSQL 提交命令登记是生命周期交接点。提交前，Agent 核验 Run 的作用域、租约和 Workdir，并保留来源编号供审计。提交后，Runner 按沙盒许可处理启动、结果和清理。

停止本轮与协作树停止只处理 Agent 的 Run 和队列。要停某一条命令，用指定编号的独立请求。

| 谁 | 负责什么 | 职责到哪里结束 |
| --- | --- | --- |
| Harness / Agent Worker | 工具、授权、审批、Run 裁决、checkpoint、登记、等待和查询 | 提交命令和获批的按编号停止请求。Sandbox 负责接手与结算 |
| Sandbox Runner | 消费任务、核验许可、管理进程、保存输出和终态、响应停止、故障恢复和回收 | 只处理命令及其资源，不驱动 Agent 对话，不决定 Run 成败 |
| Container 和 Cube 各自的实现 | 准备环境、挂载 Workspace、启动进程组、读取输出、执行停止、核实退出、释放资源 | 返回进程事实，不决定跨轮保留、工具等待时间或 Run 取消范围 |

一条命令的记录分成两半，用同一个编号：`sandbox_executions` 保存状态、领取、租约、进程句柄和清理责任，`session_commands` 保存对话归属、授权的 Workdir、命令文本和有界输出。Runner 的同步操作以 `kind='request'` 登记在同一张执行表里，不保存输入输出，清理确认后删除记录。旧的 `sandbox_commands` 表已随升级删除。

### 一条命令最多启动一次

Runner 负责执行和清理，调用者决定每次等多久。“快”和“慢”只描述本次返回时命令有没有结束。命令没有前后台切换，也不需要交接执行权。

| 阶段 | 从什么时候算 | 时限 | 到期结果 |
| --- | --- | --- | --- |
| 登记到接手 | 登记提交，按数据库时钟 | 30 秒，含排队和环境准备 | 关闭启动许可，返回 `not_started`，迟到的任务不能再启动 |
| 首次等待 | Runner 写入 `claimed_at` | 2–30 秒，默认 10 秒 | 返回当前状态和已提交的输出 |
| 续等 | 本次 `wait_command` 调用 | 2–600 秒，默认 30 秒 | 同上 |
| 进程运行 | 进程启动 | `timeout` 1–3600 秒；省略时取 `SANDBOX_EXEC_TIMEOUT_SECONDS`（Compose 与代码默认 180 秒） | Runner 处理超时，记 `timed_out` |

接手和结果分开计时，避免缩短首次等待时误撤销正在冷启动的许可。参数越界时返回参数错误。

### 执行后端二选一

每套部署选择一种执行后端，所有模型 Shell 命令都交给一个常驻 Runner。Agent 只调用 Harness 注册的工具，Harness 无需知道命令最终由 Docker 还是 Cube 执行。无论哪种部署，Agent Worker 退出后，Runner 都能独立收集输出、处理超时和停止请求、保存结果、清理进程。

命令在对话内按编号跨轮查询，结果到达不会创建新 Turn。构图时独立注册命令工具，沿用正常审批和并行调用规则：`execute` 和 `stop_command` 需要审批，`wait_command` 不需要。同批出现需要暂停的工具时，已获批的命令仍可执行。文件工具可读写用户 Workspace，也可以只读访问已授权的 `/home/user/skills` 投影；读取、写入和搜索都不启动沙盒。

#### 图 1　第一阶段整体架构

```mermaid
flowchart TB
    A["Agent"] --> H["Harness · Agent Worker<br/>工具授权、审批与 Run 管理"]
    H --> E["execute"]
    H --> W["wait_command"]
    H --> S["stop_command"]
    E -->|提交命令登记| P[("PostgreSQL<br/>sandbox_executions + session_commands")]
    E -->|共用等待逻辑| W
    W -->|轮询状态、返回时读取输出| P
    S -->|提交停止请求| P
    R["Sandbox Runner<br/>常驻进程"] <-->|发现待接手命令、领取、结算| P
    R --> B{"部署选择"}
    B -->|Container| C["Docker 容器 · 按会话复用"]
    B -->|Cube| V["个人 VM · 按用户复用"]
    C --> F[("持久化 Workspace")]
    V --> F
    classDef core fill:#def5e7,stroke:#34845d,color:#15442e
    classDef infra fill:#fff0d5,stroke:#b4842d,color:#69470f
    classDef tool fill:#e7f0ff,stroke:#4c78ac,color:#183963
    class R,B core
    class P infra
    class H,E,W,S tool
```

图中两条后端路径按部署二选一。Harness 和 Runner 复用现有 Repository，直接读写同一套 PostgreSQL。

**为什么直接从 PostgreSQL 接手。** 登记事务提交后，Runner 在空闲槽位内查询仍有效的许可，环境准备完成后按条件原子领取。提交之后 Worker 退出，待接手记录仍可见。独立的 Runner 执行槽允许所有 Agent Worker 等待命令时继续启动命令。控制循环给活动命令续租并读取停止意图，执行槽占满仍能响应。

#### 图 2　Runner 与沙盒后端

```mermaid
flowchart TB
    subgraph Runner["sandbox-runner"]
        Main["main.py · 装配后端与内部 HTTP"] --> Cmd["commands.py · 轮询、控制、心跳<br/>领取、执行、停止、结算、恢复"]
    end
    subgraph Sandbox["modules/sandbox"]
        Provider["SandboxProvider"] -->|Container 部署| Container["ContainerSandboxProvider"]
        Provider -->|Cube 部署| Cube["CubeSandboxProvider"]
    end
    Main -->|启动巡检| Provider
    Cmd -->|执行与恢复| Provider
    Cmd <-->|读取待接手编号、领取与结算| DB[("PostgreSQL")]
    Container --> Engine["Docker Engine"]
    Cube --> SDK["Cube SDK"]
    classDef core fill:#def5e7,stroke:#34845d,color:#15442e
    classDef backend fill:#e7f0ff,stroke:#4c78ac,color:#183963
    class Cmd core
    class Provider,Container,Cube,Engine,SDK backend
```

Runner 在环境准备完成后领取一次许可。Container 记录原容器和 Docker exec 标识，Cube 记录实例、代次和启动进程组。两者复用来宾进程组包装程序，命令时限在来宾内执行，断开数据库连接也不会延长命令期限。

### 进程包与装配

- `sandbox_runner/commands.py` 同时拥有消费循环和命令执行控制。启动时装配一个 `modules/sandbox` 后端，通过 `SandboxProvider` 接口准备、启动、探测、隔离和释放进程。
- Runner 按后端提供的 `maintenance_interval_seconds` 调用 `maintain_environments()`：Container 销毁空闲容器，间隔取空闲时限与 30 秒的较小值；Cube 暂停空闲 VM，间隔 30 秒。
- 同步执行和控制使用独立线程池。Container Runner 独占 Docker socket，定时清扫孤儿和空闲容器。Cube Runner 定时清理失联的来宾操作并巡检 VM。
- API、Worker 和 Runner 共用 Cube 的用户环境实现。Container 的业务侧客户端经认证 HTTP 调用 Runner 的专用接口。托管浏览器的登记和授权归 aBridge，VM 暂停前的服务占用检查归 Cube，宿主配额归 Workspace。
- 领取与初始资源句柄 `process_ref` 在同一事务提交，恢复直接使用该句柄。确认 Cube 命令已清理时，Cube 在命令结算事务内按原实例和代次更新 VM 活动时间，再交给后端巡检。
- 模型 Shell 命令使用 Runner，远程 Skill 获取继续使用独立请求。Agent Run 的终态独立提交。来源 Run 编号用于审计，Runner 只使用沙盒命令自己的许可。Cube 的独立同步操作保留各自的持久句柄和恢复流程。纯聊天可在 Runner 离线时完成并派发下一条输入。

Cube 的同步操作由调用点选择子进程 argv、登记类型和用户环境：磁盘用量用干净环境直接运行 Python，环境验证和 Skill 获取经登录 Shell。镜像内已有程序可经 `run_guest_program` 在已运行的 VM 执行。公共执行入口只负责传递参数和管理持久占用、取消与清理。

### 失联与降级

沙盒消费者失联时，API 报告沙盒降级并继续接收流量：就绪检查里沙盒组件不是必需项。只有新命令在登记前检查消费能力。已登记的结果仍可读，停止意图仍可写入 PostgreSQL。Runner 保有独立的就绪探针。

### 环境复用与回收

Agent 从可信运行上下文取得用户 UID、当前会话的 `thread_id` 和授权的相对 Workdir，通过同一入口发起沙盒操作。APP 端使用平台解析的终端用户 UID，协作成员传各自的 `thread_id`。部署继续用 `SANDBOX_BACKEND` 选择后端，沙盒按后端规则定位环境。复用键只用于定位，命令访问和停止仍按现有身份、APP 与会话授权执行。

| 行为 | Container | Cube |
| --- | --- | --- |
| 环境归属 | 同一部署、用户和会话内跨 Run 复用。两个会话即使共享 Project，也各有容器 | 同一用户的多个会话共用个人 VM |
| 创建与回收 | 实际命令首次使用时创建。实际操作全部结束后开始空闲计时，到期销毁 | 实际使用时创建或唤醒。实际操作全部结束后允许空闲休眠，显式重建替换实例 |
| 数据保留 | 容器存活时复用临时 Home、`/tmp` 和本地网络。销毁后保留 Workdir 与持久 Skills | 休眠恢复原 VM，保留 VM 内软件和浏览器 Profile。重建清除 VM 内状态，保留 Workspace 与 Skills |

沙盒按环境协调准备、复用和回收。命令准备、执行和未完成的清理占用环境，Cube 的独立来宾操作也计入。Agent 领取 Run 无需等待 VM 生命周期锁，实际访问来宾环境时再核对锁与实例代次。纯聊天、状态查询、命令历史读取和宿主 Workspace 访问均不延长空闲时间。环境回收后仍可按编号查询模型命令结果。Workspace 用量经内部认证请求查询仍持有可写挂载的容器。

### 工具与回执

| 工具 | 做什么 | 等多久 |
| --- | --- | --- |
| `execute(command, timeout?, wait_seconds=10)` | 登记一次，等 Runner 接手，再等结果 | 登记起最多等 30 秒接手；接手起再等 2–30 秒，默认 10 秒 |
| `wait_command(command_id, wait_seconds=30, cursor=0)` | 等同一条命令，按指定位置读取输出 | 本次调用起等 2–600 秒，默认 30 秒 |
| `wait_command()` | 列出本对话的活动命令和最近 20 条终态命令，只给编号、状态和命令摘要 | 立即返回 |
| `stop_command(command_id)` | 申请停止指定命令，可指定本对话前几轮的命令 | 返回已知终态或停止请求的受理结果 |

**命令结束就返回，等到期限就带回已有输出和当前状态。** 中途打印日志不提前结束等待。没输出也要返回状态和编号。等待到期不会杀进程、续期或再投递。用户可以中断等待，Run 取消规则见下文。

`timeout` 单独限制进程运行时间。命令还剩 15 秒就超时，即使请求等 600 秒，Runner 也要在 15 秒后处理超时。

#### 图 3　一条命令，三次等待

假设环境准备用了 25 秒，命令运行 45 秒，依次输出 A、B、C、D、E。Agent 每次拿到运行中结果就发起下一次等待。图中展示正常接手的情况，命令只登记一次。

```mermaid
sequenceDiagram
    participant A as Agent
    participant H as Harness
    participant P as PostgreSQL
    participant R as Sandbox Runner
    participant S as Container 或 Cube
    A->>H: execute(command, wait_seconds=10)
    H->>P: 登记 starting 并提交
    R->>P: 轮询已提交的待接手命令
    Note over H,R: 登记起 30 秒内完成接手，含排队和环境准备
    R->>S: 准备环境
    R->>P: 原子领取，写入 running 和 claimed_at
    H->>P: 轮询状态并读取接手时间
    R->>S: 启动一次
    Note over H,R: 从 claimed_at 起默认等 10 秒
    S-->>R: 输出 A
    R->>P: 保存 A
    H->>P: 到期读取状态和输出
    H-->>A: running，编号，A
    A->>H: wait_command(id, cursor=1)
    H->>P: 校验归属，读取命令
    H->>P: 轮询状态，最多等 30 秒
    S-->>R: 输出 BC
    R->>P: 保存 BC
    H->>P: 到期读取
    H-->>A: running，BC
    A->>H: wait_command(id, cursor=3)
    H->>P: 校验归属，读取命令
    H->>P: 轮询状态
    S-->>R: 5 秒后输出 DE 并退出
    R->>P: 提交末段输出和真实退出码
    H->>P: 读取终态和新增输出
    H-->>A: exited，DE，退出码 0
```

| 从登记起 | 发生的事 | 本次返回 |
| --- | --- | --- |
| 第 0 秒 | `execute` 提交登记 | 等接手 |
| 第 25 秒 | Runner 接手，启动进程 | 首次等待从这里算 |
| 第 35 秒 | 首次等待满 10 秒 | `running`，输出 A，游标 1 |
| 第 65 秒 | `wait_command(id, cursor=1)` 等满 30 秒 | `running`，输出 BC，游标 3 |
| 第 70 秒 | 下一次 `wait_command(id, cursor=3)` 只等了 5 秒，进程退出 | `exited`，输出 DE，游标 5，退出码 0 |

如果命令在第 28 秒退出，`execute` 就在第 28 秒返回结果。若第 30 秒仍未接手，关闭启动许可，返回 `not_started`。

启动准备失败时也关闭尚未领取的许可，避免失败的排队记录反复占据执行槽。Runner 已领取的记录由执行和恢复流程结算。

#### 输出怎么读

每次成功登记都有稳定的 `command_id`，包括首次等待内结束的命令。首次等待和续等返回相同字段。下面是表中第 65 秒的结果。

```json
{
  "command_id": "0123456789abcdef0123456789abcdef",
  "status": "running",
  "next_cursor": 3,
  "truncated": false,
  "exit_code": null,
  "cancel_requested": false,
  "output_incomplete": false,
  "output": "BC"
}
```

- **只存一份输出。** Runner 按顺序解码 UTF-8，保留最近 `SANDBOX_MAX_OUTPUT_BYTES` 字节（默认 256 KiB），只切完整字符。合并写入，退出时把最后一段输出和终态一起提交。等待到期时读取已提交的输出，尚未写入的部分留给下一次读取。各次等待共用这份记录。
- **读取位置归调用者。** 默认从 0 读。增量读取时把上一份回执的 `next_cursor` 显式传给 `cursor`。工具重试沿用本次请求中的位置。查询不更新命令记录，两个读者互不影响。
- **位置按 Unicode 码点计数。** `output_position` 是累计字符数，减去保留正文的字符数即为窗口起点。返回从请求位置到当前末尾的内容，`next_cursor` 为末尾位置。请求位置早于窗口起点时，从窗口起点读并标记 `truncated=true`。负数或超过末尾的位置报错。没有新增内容就返回空串和当前状态。
- **显示和存储分开。** 命令回执和历史读取沿用普通工具结果处理。大结果可自动写到当前 Workdir 的 `outputs/large_tool_results/`，正文可参与摘要和历史归档。能读取该目录的其他会话也能读到转存内容。回执先写命令编号、游标和状态，再写输出，以便头部预览保留回查字段。界面省去成功退出码、等待秒数和常规编号，保留运行、停止、失败和截断提示。旧对话仍能展示原回执。

### 登记、接手与等待

1. **登记。** 通过审批后，复用 `RunCommands.command_id()` 生成稳定编号。锁定 Run，核验用户、应用、对话、当前租约和 Workdir，把目录绑定与来源信息写入 `starting`。同一工具调用重放时读原记录，沿用原截止时间。相同文本的独立调用各有编号。
2. **接手。** Runner 按空闲槽位读取已提交命令、随命令保存的 Workdir 以及用户当前环境变量。后端验证目录并准备环境后，Runner 根据命令行的启动期限和停止意图原子领取。以数据库时钟为准，登记满 30 秒即失效。只有有效的 `starting` 可进入 `running`，同时写入 `claimed_at` 和 `executor_id`。提交领取后才可启动进程。到期结算与领取锁定同一命令行。启动前再检查停止意图，启动中收到停止请求就停止并核实进程组。
3. **等待。** `execute` 和 `wait_command` 共用结果读取。用 `SessionCommandRepository.get_with_clock()` 按授权范围轮询 PostgreSQL 中的状态和计时字段，到期或查到终态时读取一次输出正文。等待可被打断，数据库操作也有时限。无法确认结果就返回编号和查询错误，允许重查。

### 状态与结果判定

#### 图 4　Sandbox 命令状态

```mermaid
flowchart TB
    Start["登记 · starting"] -->|有效期内领取| Active["已接手 · running"]
    Start -->|30 秒到期或准备失败| No["not_started"]
    Start -->|取消或撤销| Cancelled["cancelled"]
    Active -->|确认自然退出| Exit["exited · 保留退出码"]
    Active -->|获批停止命令| Stop["请求停止对应进程组"]
    Active -->|执行时限到期| Stop
    Stop -->|确认取消| Cancelled
    Stop -->|确认硬超时| Timeout["timed_out"]
    Stop -->|已自然退出| Exit
    Active -->|执行器失联| Check["核对原环境和进程组"]
    Stop -->|停止未确认| Check
    Check -->|取得可信证据| Known["记录核实后的结果"]
    Check -->|无法确认| Unknown["unknown · 保留清理责任"]
    Exit --> Release["检查环境回收条件"]
    Cancelled --> Release
    Timeout --> Release
    No --> Release
    Known --> Release
    Unknown -->|确认清理或隔离后| Release
    classDef ok fill:#def5e7,stroke:#34845d,color:#15442e
    classDef warn fill:#ffeadf,stroke:#bb6143,color:#783c27
    class Active,Exit ok
    class Stop,Timeout,Unknown warn
```

**结果判定。** 自然退出记为 `exited` 并保留真实退出码，包括 124。确认因取消或硬超时终止才记为 `cancelled` 或 `timed_out`。Runner 失联时核对原执行器、环境和进程组。无法确认结局记为 `unknown`，保留未完成的清理责任，禁止重跑。旧执行器的迟到写入不得覆盖结果。恢复时能核实退出码，也无法据此证明已经收齐输出。保留已提交的正文和游标，所有读取都返回 `output_incomplete=true`，避免把丢失的末段误当成空输出。

**停止一条命令。** 查询和停止核对用户、应用、对话。越权和不存在统一返回“命令不可用”。`stop_command(id)` 沿用审批和审计，获批后只处理指定编号，包括前几轮登记的命令。

- Runner 的控制循环约每半秒续租一次并读取已提交的停止意图，执行槽占满也能响应。过期许可清扫和失联恢复最多每 2 秒一轮。
- 未接手的取消记为 `cancelled`。已接手时返回 `running` 和 `cancel_requested=true`，直到确认停止。重复请求不覆盖已知结果。
- 停止探测有独立期限，输出流卡住也会升级到强制清理原进程组。强制停止仍无法确认时，Runner 记录该命令为未知并保留待清理责任，继续核对原进程组。强制停止和随后的隔离只作用于原命令的进程组，同一环境的其他命令继续运行；保留的清理责任对环境回收的影响见[后果与限制](#后果与限制)。

### 与 Agent 生命周期的边界

等待到期只改变本次工具调用的返回值。Run 完成、失败、失联、等待、让出或取消时，Runner 按原期限继续接手和执行已提交命令。协作树停止只影响该树的 Run 与输入队列。等待回答或审批的 Turn 取消时，Agent 清理自己的等待点。

**Run 执行失败。** 重新执行原输入可能重复产生工具副作用，Run 取得执行权后遇到未处理的错误即结算失败，持久租约负责收敛失联。模型调用中间件仍可在单次调用内重试，投递失败仍由扫描补投持久 `pending` Run。Runner 按已有许可继续处理，命令结果保留供查询。

## 替代方案

- **继续让 Worker 跟踪进程。** 会保留 Worker 退出时丢失结果的风险。
- **用队列投递和通知发现工作。** 试用方案通过专用 ARQ 队列投递编号，通过 Redis Stream 通知等待者。它需要独立验签、投递补偿和通知回查，但命令是否可接手、是否退出仍须核对 PostgreSQL。直接从已提交记录发现工作只需维护启动许可和原子领取。
- **按 Run 或按命令建环境。** 按 Run 建容器可缩短挂载寿命，但后续 Run 无法访问同一会话的临时状态和本地服务。每条命令单建会增加冷启动，按用户合用 Container 会混用不同会话的临时状态与项目挂载。单次远程 Skill 获取继续使用独立网络与临时目录，见[远程 Skill 获取](../../../advanced/container-sandbox.md#远程-skill-获取)。
- **把两个后端都放进 Runner 进程包。** 会让用户环境用例依赖 Runner 的实现。把 VM 状态与执行策略一起归入 `modules/sandbox` 后，业务侧和执行侧可以复用实例身份校验，Runner 的装配和轮询归属清晰。

## 后果与限制

**部署。** 每套部署维护一个独立消费者和一个受限数据库身份。开发和生产分别按 `--profile container` 或 `--profile cube` 启动。两种后端按命令读取当前配置，同一 Run 中后续命令可以使用更新后的环境变量，已经启动的进程保持原有环境。正式版数据库升级创建对话命令表：当前升级入口 `backend/yuxi/migrations/business_v3.py` 在同一事务里建立 `sandbox_executions` 与 `session_commands` 并删除旧同步操作表，版本基线见[数据库升级](../../../advanced/deployment.md#_3-数据库与文件目录)与[沙盒数据库与密钥](../../../advanced/deployment.md#沙盒数据库与密钥)。

**输出与轮询。** 所有结果使用同一输出上限，持续输出增加数据库写入量。省略游标会从头重读保留日志。最近 20 条结果包含快速退出的命令，更早的命令可以按编号回查。控制面无法确认停止时保留清理责任。Runner 有空闲槽位时和每个工具等待期间约每半秒各发一次 PostgreSQL 短查询。等待轮询省略输出正文，终态可见延迟受轮询间隔影响。

**隔离。** Runner 管理原环境中的目标进程组。Container 适用于可信代码。Cube 同一用户在 VM 内共用普通账号，命令之间没有新的用户级隔离。

**复用与切换。** 会话复用延长了挂载寿命。复用前核对 Workdir 和挂载来源。挂载变化时，Runner 等原容器的命令结清后再替换容器，尚有待结清的命令时拒绝新执行。局部进程无法确认停止时，隔离只停止原命令的进程组，不回收原环境，同一环境的其他命令继续运行。保留的清理责任同时阻止环境回收：Container 不清扫也不替换原容器，Cube 不休眠也不重建，直到原进程被核对或隔离。Runner 按原实例核实结果。部署切换前排空旧 Run 容器的执行和清理责任，Runner 在本部署 scope 内按原容器 ID 回收遗留容器。已保存的命令结果和挂载数据保留。

## 验证

以下场景从工具回执、数据库、进程和工作区文件交叉核对。两种部署各用一套 Agent E2E：`test_container_agent_execution_e2e.py` 与 `test_cube_agent_execution_e2e.py`。许可竞争、作用域、重放和恢复由 `test_session_command_scope.py` 覆盖。

| 场景 | 预期结果 |
| --- | --- |
| 两种部署共用执行入口 | 分别用 Container 和 Cube 跑同一套测试。同一编号最多成功领取一次，只有 Runner 能启动进程。Worker 不发模型执行 HTTP 请求，也不调用 Cube SDK 启动命令 |
| Worker 退出与槽位占满 | 接手后退出 Worker，Runner 在 Run 判失败后继续写入输出和终态，新 Worker 能读回。Agent 槽位全满仍能启动命令，沙盒槽位全满仍能处理停止 |
| 资源隔离 | 同一会话启动两条命令，即使停止一条时探针故障，另一条也能继续。最后一条命令清理后，容器空闲到期销毁，Cube VM 符合休眠条件时暂停。旧句柄不能停止新环境中的进程 |
| 同一 Run 中更新环境变量 | 已启动的进程沿用原值，下一条命令读取新值 |
| 提问与命令同批调用 | 按正常审批和暂停流程执行，恢复后同一调用不重复启动 |
| 两条命令各输出 100 KiB，分别在首次等待到期前后退出 | 从当前 Workdir 回读两份完整的工具结果，退出码正确。调整等待时间只影响分几次返回 |
| 第 25 秒接手、到期并发领取、同编号重复领取 | 首次默认可等到第 35 秒。已过期的任务没有文件副作用，并发领取最多启动一次 |
| 增量、重读、并发、中文截断 | 依次读到 A、BC、DE。保留范围内可用同一游标重读，两个读者互不消耗。超限有标记，无残缺字符 |
| 等待 600 秒，命令时限 180 秒 | 命令仍受原时限约束。取消 Run 能打断等待，执行槽占满时仍可按编号停止命令 |
| 正常跨轮、异常结束、停止旧命令 | Run 取消或失败后，已登记许可仍可领取，已启动命令继续。拒绝审批无副作用，跨对话无法读或停 |
| Worker 退出、Runner 崩溃、投递恢复 | 人工或故障重启后仍只接手有效的待启动记录。已接手命令不重跑。Run 执行出错后结算失败，仍为 `pending` 的 Run 可补投，已提交命令继续由 Runner 处理 |
| 两种后端与升级 | 用真实 Container 和 Cube 验证停止、回收、代次隔离和空环境。早期迁移演练在清理旧同步命令后把业务域版本从 9 升到 10；版本编号后来重置，现值见部署文档 |
| Cube 结算与空闲回收 | `test_finishing_cube_command_updates_idle_clock` 从 PostgreSQL 回读命令终态与原 VM 的 `last_active_at`。没有沙盒操作的纯聊天期间空闲 VM 可以休眠，由 `test_idle_vm_pauses_while_a_chat_run_has_no_sandbox_operation` 回读运行和暂停状态 |

Container E2E 通过 API、Worker 和 Runner 回读同会话两个 Run 的主机名和临时文件。Docker 集成测试覆盖共享 Workdir 的两个会话各用独立容器，以及容器销毁后项目文件保留。Runner 离线场景通过 API 检查同一会话的纯聊天输入依次完成。

Cube 集成测试使用真实 PostgreSQL、VM 和 envd，回读原实例状态。
