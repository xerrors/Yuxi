# 沙盒命令执行与环境生命周期

状态：implemented
类型：architecture
Owner：backend/yuxi/sandbox_runner/main.py

## 问题

#1225 把模型命令的执行责任分散在 Agent Worker 和两种沙盒实现中。`execute` 返回后，原 Worker 还得盯着进程、收集输出。Worker 退出，命令就可能失去管理。原方案又按首次等待是否到期，分别保存完整正文和短日志。同一条命令只差几毫秒，调用者能读到的内容就可能相差上百倍。

Container 按 Run 创建会阻断同一会话后续 Run 使用临时文件与本地服务。Cube 按用户复用，但仅聊天的 Run 也曾阻止空闲休眠。两种环境都需要按实际沙盒活动回收。

## 决策

**一条命令最多启动一次。Runner 负责执行和清理，调用者决定每次等多久。** “快”和“慢”只描述本次返回时命令有没有结束。命令没有前后台切换，也不需要交接执行权。

### 实现方案

**每套部署选择一种执行后端，所有模型 Shell 命令都交给一个常驻 Runner。** Agent 只调用 Harness 注册的工具。Harness 无需知道命令最终由 Docker 还是 Cube 执行。无论哪种部署，Agent Worker 退出后，Runner 都能独立收集输出、处理超时和停止请求、保存结果、清理进程。

命令在对话内按编号跨轮查询，结果到达不会创建新 Turn。构图时独立注册命令工具，沿用正常审批和并行调用规则。同批出现需要暂停的工具时，已获批的命令仍可执行。文件工具可读写用户 Workspace，也可以只读访问已授权的 `/home/user/skills` 投影。读取、写入和搜索都不启动沙盒。

#### 图 1　第一阶段整体架构

```mermaid
flowchart TB
    A["Agent"] --> H["Harness · Agent Worker<br/>工具授权、审批与 Run 管理"]
    H --> E["execute"]
    H --> W["wait_command"]
    H --> S["stop_command / Run 取消或失败"]
    E -->|先登记| P[("PostgreSQL<br/>session_commands")]
    E -->|提交后投递编号| Q["Redis / ARQ<br/>sandbox 独立队列"]
    E -->|接手后共用等待逻辑| W
    W -->|按编号读取| P
    S -->|提交停止请求| P
    Q --> R["Sandbox Runner<br/>常驻进程"]
    R -.->|接手与终态| N["Redis Stream"]
    N -.->|唤醒| W
    R <-->|领取许可、读请求、写结果| P
    R --> B{"部署选择"}
    B -->|Container| C["Docker 容器 · 按会话复用"]
    B -->|Cube| V["个人 VM · 按用户复用"]
    C --> F[("持久化 Workspace")]
    V --> F
    classDef core fill:#def5e7,stroke:#34845d,color:#15442e
    classDef infra fill:#fff0d5,stroke:#b4842d,color:#69470f
    classDef tool fill:#e7f0ff,stroke:#4c78ac,color:#183963
    class R,B core
    class P,Q,N infra
    class H,E,W,S tool
```

图中两条后端路径按部署二选一。Harness 和 Runner 复用现有 Repository，直接读写同一套 PostgreSQL。`session_commands` 是每条命令唯一的业务记录。

| 谁 | 负责什么 | 职责到哪里结束 |
|---|---|---|
| Harness / Agent Worker | 工具、授权、审批、Run 裁决、checkpoint、登记、投递、等待和查询 | 可以关闭未接手的许可、写停止请求。命令接手后，Worker 不再持有进程、执行线程或命令心跳，也不判定进程是否已停 |
| Sandbox Runner | 消费任务、核验许可、管理进程、保存输出和终态、响应停止、故障恢复和回收 | 只处理命令及其资源，不驱动 Agent 对话，不决定 Run 成败 |
| Container 和 Cube 各自的实现 | 准备环境、挂载 Workspace、启动进程组、读取输出、执行停止、核实退出、释放资源 | 返回进程事实，不决定跨轮保留、工具等待时间或 Run 取消范围 |

**为什么用独立队列。** 复用现有 Redis 和 ARQ，在 Runner 进程里注册 `process_sandbox_command`。即使所有 Agent Worker 都在等命令，Runner 仍有自己的执行槽。独立控制协程在给活动命令续租时读取停止意图，执行槽占满也能响应。模型命令无需新增启动或取消 HTTP 接口，也无需扫描 PostgreSQL 找任务。补发只处理登记成功但尚未接手的异常记录。

#### 图 2　Runner 内部结构

```mermaid
flowchart TB
    Q["ARQ 任务 · command_id"] --> Job
    subgraph Runner["sandbox-runner"]
        Main["main.py · 启动消费者并选定后端"] --> Job["process_sandbox_command"]
        Control["独立控制协程<br/>停止、心跳、恢复"] --> Cmd
        Job --> Cmd["commands.py · 统一命令管理<br/>领取、输出、时限、终态"]
        Cmd --> Ops["后端操作<br/>prepare · execute · stop · inspect · release"]
        Ops -->|Container 部署| Manager["ContainerManager"]
        Ops -->|Cube 部署| Provider["CubeSandboxProvider"]
    end
    Cmd <-->|复用 Repository| DB[("PostgreSQL")]
    Manager --> Engine["Docker Engine"]
    Provider --> SDK["Cube SDK"]
    classDef core fill:#def5e7,stroke:#34845d,color:#15442e
    classDef backend fill:#e7f0ff,stroke:#4c78ac,color:#183963
    class Job,Control,Cmd,Ops core
    class Manager,Provider,Engine,SDK backend
```

Runner 在环境准备完成后领取一次许可。Container 记录原容器和 Docker exec 标识，Cube 记录实例、代次和启动进程组。两者复用来宾进程组包装程序，命令时限在来宾内执行，断开数据库连接也不会延长命令期限。同步执行和控制使用独立线程池。Container Runner 独占 Docker socket，并在同一循环清扫孤儿和空闲到期的容器。

#### 实现取舍

- 命令的资源句柄和结果一起保存在 `session_commands.process_ref` 及对应结果列。这样领取与初始资源身份可在同一事务提交，恢复无需关联第二条命令记录。Cube 的 `sandbox_commands` 继续管理内部同步操作。
- 模型 Shell 命令使用 Runner。远程 Skill 获取继续使用独立请求。Run 收尾与停止在 PostgreSQL 中处理命令许可和停止意图，并从 `session_commands` 核对待停止命令的状态。Cube 的独立同步操作保留各自的持久句柄和恢复流程。纯聊天可在 Runner 离线时完成并派发下一条输入。
- ARQ 任务只携带签名 JSON 编号，由 Worker 用独立队列密钥签名，Runner 用同一密钥验签。队列预留时间短于启动窗口，进程内跳过正在执行的任务。PostgreSQL 的条件更新决定是否允许启动，队列重复投递不能重复执行。
- 沙盒消费者失联时，API 报告沙盒降级并继续接收流量。只有新命令在登记前检查消费能力。已登记的结果仍可读，停止意图仍可写入 PostgreSQL。Runner 保有独立的就绪探针。
- 首次领取和等待分开计时。接手后的等待从数据库的 `claimed_at` 算起，首次响应快慢不改变输出容量。

### 环境复用与回收

Agent 从可信运行上下文取得用户 UID、当前会话的 `thread_id` 和授权的相对 Workdir，通过同一入口发起沙盒操作。APP 端使用平台解析的终端用户 UID，协作成员传各自的 `thread_id`。部署继续用 `SANDBOX_BACKEND` 选择后端，沙盒按后端规则定位环境。复用键只用于定位，命令访问和停止仍按现有身份、APP 与会话授权执行。

| 行为 | Container | Cube |
| --- | --- | --- |
| 环境归属 | 同一部署、用户和会话内跨 Run 复用。两个会话即使共享 Project，也各有容器 | 同一用户的多个会话共用个人 VM |
| 创建与回收 | 实际命令首次使用时创建。实际操作全部结束后开始空闲计时，到期销毁 | 实际使用时创建或唤醒。实际操作全部结束后允许空闲休眠，显式重建替换实例 |
| 数据保留 | 容器存活时复用临时 Home、`/tmp` 和本地网络。销毁后保留 Workdir 与持久 Skills | 休眠恢复原 VM，保留 VM 内软件和浏览器 Profile。重建清除 VM 内状态，保留 Workspace 与 Skills |

沙盒按环境协调准备、复用和回收。命令准备、执行和未完成的清理占用环境，Cube 的独立来宾操作也计入。纯聊天、状态查询、命令历史读取和宿主 Workspace 访问均不延长空闲时间。环境回收后仍可按编号查询模型命令结果。

Cube Worker 仅在本地空闲阈值已到、当前 VM 仍在运行且无活动命令或待清理操作时查询 VM 内服务占用。有效 aBridge 会话阻止暂停，释放后下一轮巡检可按原空闲时间暂停。状态入口见[沙盒生命周期](../../../mechanisms/sandbox.md#生命周期与并发)，配套版本和原地安装见[aBridge 接入](../../../advanced/abridge.md#cube-托管浏览器)。启用 noVNC 的独立分支可复用同一入口。

### 工具怎么用

| 工具 | 做什么 | 等多久 |
|---|---|---|
| `execute(command, timeout?, wait_seconds=10)` | 登记并投递一次，等 Runner 接手，再等结果 | 登记起最多等 30 秒接手，含排队和环境准备。接手起再等 2–30 秒，默认 10 秒 |
| `wait_command(command_id, wait_seconds=30, cursor?)` | 等同一条命令，读取自上次返回以来的输出 | 本次调用起等 2–600 秒，默认 30 秒 |
| `wait_command()` | 列出本对话的活动命令和最近 20 条终态命令，只给编号、状态和命令摘要 | 立即返回 |
| `stop_command(command_id)` | 申请停止指定命令，可指定本对话前几轮的命令 | 返回已知终态或停止请求的受理结果 |

接手和结果分开计时，避免缩短首次等待时误撤销正在冷启动的许可。两次结果等待共用同一条规则。**命令结束就返回，等到期限就带回已有输出和当前状态。** 中途打印日志不提前结束等待。没输出也要返回状态和编号。等待到期不会杀进程、续期或再投递。用户可以中断等待，Run 取消规则见下文。

`timeout` 单独限制进程运行时间。Runner 从进程启动计时，默认取 `SANDBOX_EXEC_TIMEOUT_SECONDS`（Compose 默认 180 秒），显式值为 1–3600 秒。命令还剩 15 秒就超时，即使请求等 600 秒，Runner 也要在 15 秒后处理超时。参数越界时返回参数错误。

#### 图 3　一条命令，三次等待

假设环境准备用了 25 秒，命令运行 45 秒，依次输出 A、B、C、D、E。Agent 每次拿到运行中结果就发起下一次等待。图中展示正常接手的情况，命令只投递一次。

```mermaid
sequenceDiagram
    participant A as Agent
    participant H as Harness
    participant P as PostgreSQL
    participant Q as Redis / ARQ
    participant R as Sandbox Runner
    participant S as Container 或 Cube
    A->>H: execute(command, wait_seconds=10)
    H->>P: 登记 starting 并提交
    H->>Q: 投递 command_id
    Q->>R: 消费命令
    Note over H,R: 登记起 30 秒内完成接手，含排队和环境准备
    R->>S: 准备环境
    R->>P: 原子领取，写入 running 和 claimed_at
    R->>Q: 提交后通知已接手
    Q-->>H: 唤醒并核对接手时间
    R->>S: 启动一次
    Note over H,R: 从 claimed_at 起默认等 10 秒
    S-->>R: 输出 A
    R->>P: 保存 A
    H->>P: 到期读取状态和输出
    H-->>A: running，编号，A
    A->>H: wait_command(id)
    H->>P: 校验归属，读取命令
    H->>Q: 等终态通知，最多 30 秒
    S-->>R: 输出 BC
    R->>P: 保存 BC
    H->>P: 到期读取
    H-->>A: running，BC
    A->>H: wait_command(id)
    H->>P: 校验归属，读取命令
    H->>Q: 继续等终态通知
    S-->>R: 5 秒后输出 DE 并退出
    R->>P: 提交末段输出和真实退出码
    R->>Q: 通知已结束
    Q-->>H: 唤醒
    H->>P: 读取终态和新增输出
    H-->>A: exited，DE，退出码 0
```

| 从登记起 | 发生的事 | 本次返回 |
|---|---|---|
| 第 0 秒 | `execute` 登记并投递 | 等接手 |
| 第 25 秒 | Runner 接手，启动进程 | 首次等待从这里算 |
| 第 35 秒 | 首次等待满 10 秒 | `running`，输出 A，游标 1 |
| 第 65 秒 | `wait_command(id)` 等满 30 秒 | `running`，输出 BC，游标 3 |
| 第 70 秒 | 下一次 `wait_command(id)` 只等了 5 秒，进程退出 | `exited`，输出 DE，游标 5，退出码 0 |

如果命令在第 28 秒退出，`execute` 就在第 28 秒返回结果。若第 30 秒仍未接手，关闭启动许可，返回 `not_started`，迟到的任务不能再启动。

### 输出怎么读

每次成功登记都有稳定的 `command_id`，包括首次等待内结束的命令。首次等待和续等返回相同字段。下面是表中第 65 秒的结果。

```json
{
  "command_id": "0123456789abcdef0123456789abcdef",
  "status": "running",
  "output": "BC",
  "next_cursor": 3,
  "truncated": false,
  "exit_code": null,
  "cancel_requested": false
}
```

- **只存一份输出。** Runner 按顺序解码 UTF-8，保留最近 `SANDBOX_MAX_OUTPUT_BYTES` 字节（默认 256 KiB），只切完整字符。合并写入，退出时把最后一段输出和终态一起提交。等待到期时读取已提交的输出，尚未写入的部分留给下一次读取。各次等待共用这份记录。
- **读取位置归调用者。** 首次从 0 读。续等时 Harness 复用本对话中该编号上次成功回执的 `next_cursor`，模型只需传编号。同一工具调用重试时沿用原起点。显式 `cursor` 优先，传 0 可重读保留内容。找不到上次回执就从 0 读，允许重复。查询不更新命令记录，两个读者互不影响。
- **位置按 Unicode 码点计数。** `output_position` 是累计字符数，减去保留正文的字符数即为窗口起点。返回从请求位置到当前末尾的内容，`next_cursor` 为末尾位置。请求位置早于窗口起点时，从窗口起点读并标记 `truncated=true`。负数或超过末尾的位置报错。没有新增内容就返回空串和当前状态。
- **显示和存储分开。** 命令回执和历史读取沿用普通工具结果处理。大结果可自动写到当前 Workdir 的 `outputs/large_tool_results/`，正文可参与摘要和历史归档。能读取该目录的其他会话也能读到转存内容。回执元数据保留命令编号和游标。界面省去成功退出码、等待秒数和常规编号，保留运行、停止、失败和截断提示。旧对话仍能展示原回执。

### 登记和投递

1. **登记。** 通过审批后，复用 `RunCommands.command_id()` 生成稳定编号。锁定 Run，核验用户、应用、对话、当前执行批次（attempt）、租约，写入 `starting`。同一工具调用重放时读原记录，沿用原截止时间。相同文本的独立调用各有编号。
2. **投递。** 事务提交后调用 `enqueue_job("process_sandbox_command", command_id, _queue_name="sandbox", _job_id="sandbox:" + command_id)`。队列只传编号。Worker 每 5 秒补发 30 秒窗口内仍有效的待接手记录。消息可重复，启动许可只能领一次。
3. **接手。** Runner 预检时读取当前用户环境变量和会话绑定的工作目录。后端完成环境准备，调用 Runner 的领取函数。函数按 Run → 命令的顺序加锁，复核工作目录、批次、租约、运行状态、截止时间和取消标记。以数据库时钟为准，登记满 30 秒即失效。仅有效的 `starting` 可写为 `running`，同时写入 `claimed_at` 和 `executor_id`。提交后才可启动进程。到期结算使用相同锁序，若已接手就按 `claimed_at` 算等待期限。启动前再检查取消，启动中收到取消就停止并核实进程组。
4. **等待。** `execute` 和 `wait_command` 共用结果读取。先查授权和记录，已结束就返回。Runner 提交接手或终态后写入短期 Redis Stream，工具从上次事件位置等新通知，唤醒或到期后重读该编号。接手前最多等一秒就复查，因为 Run 可以直接撤销许可。接手后等 Runner 的结果通知，Redis 故障时低频回查。等待可被打断，数据库操作也有时限。无法确认结果就返回编号和查询错误，允许重查。

### Run 结束、取消与恢复

#### 图 4　Run 事件如何影响命令

```mermaid
flowchart TB
    Start["登记 · starting"] -->|有效期内领取| Active["已接手 · running"]
    Start -->|30 秒到期或 Run 正常释放| No["not_started"]
    Start -->|取消或撤销| Cancelled["cancelled"]
    Active -->|等待到期、页面关闭| Stay["进程继续，仍可查询"]
    Active -->|Run 正常结束、暂停或让出| Stay
    Stay -->|生命周期不变| Active
    Active -->|确认自然退出| Exit["exited · 保留退出码"]
    Active -->|用户取消、Run 判失败或获批停止| Stop["请求停止对应进程组"]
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
    class Active,Stay,Exit ok
    class Stop,Timeout,Unknown warn
```

等待到期只改变本次工具调用的返回值。命令是否停止，由所属 Run 的裁决、针对该命令的停止请求和执行时限决定。

| 事件 | 未接手 | 已接手 |
|---|---|---|
| Run 正常结束、暂停或让出（`completed`、`interrupted`、`yielded`） | 关闭许可，记为 `not_started` | 继续运行，可跨轮查询 |
| 用户取消、Run 失败、超时或租约过期判失败 | 撤销许可 | 停止该 Run 的命令，包括取消等待审批或回答的 Turn 所对应的 Run |
| `stop_command(id)` 获批 | 撤销指定许可 | 只停止该编号，发起停止的 Run 可继续 |
| 查询结束、页面关闭、Agent Worker 断开 | 原许可期限仍有效 | Runner 继续管理，按 Run 的最终裁决处理 |

**停止范围。** 查询和停止都核对用户、应用、对话。停止沿用 `execute` 的审批和审计，批准后复核范围。越权和不存在统一返回“命令不可用”。同一 Turn 发生 steer 时，普通取消只影响当前 Run，已经让出的 Run 保留其命令。取消本轮不会停止前一轮正常结束后留下的命令。明确取消协作树时沿用原授权范围。

**停止确认。** Run 触发停止时，Run 状态与停止请求在同一事务写入。Runner 的独立控制协程通常每秒续租并读取已提交的停止意图，执行槽占满也能响应。未接手的取消记为 `cancelled`。已接手时返回 `running` 和 `cancel_requested=true`，直到确认停止。重复请求不覆盖已知结果。停止探测有独立期限，输出流卡住也会升级到强制清理原进程组。若停止进程组失败，Container 可能需要销毁整个容器。此时逐条核实受影响命令的结果，不能把其他命令记成用户主动取消。

**结果判定。** 自然退出记为 `exited` 并保留真实退出码，包括 124。确认因取消或硬超时终止才记为 `cancelled` 或 `timed_out`。Runner 失联时核对原执行器、环境和进程组。无法确认结局记为 `unknown`，保留未完成的清理责任，禁止重跑。旧执行器的迟到写入不得覆盖结果。恢复时能核实退出码，也无法据此证明已经收齐输出。保留已提交的正文和游标，所有读取都返回 `output_incomplete=true`，避免把丢失的末段误当成空输出。

**同一个 Run 重试。** Worker 持有 Run 锁时检查命令领取记录。未被领取的许可在交回队列的事务中撤销，确认没有待停止的命令后沿用普通重试。只要 Runner 领取过一条命令，Worker 遇到可重试错误就将 Run 判失败，按现有失败流程请求停止仍在运行的命令，保留已保存的结果供查询。此前已交回队列的 Run 同样在执行前检查领取记录。即使命令已经退出，也不自动重试该 Run，因为再次执行原输入可能生成新的工具调用并重复产生副作用。

## 替代方案

继续让 Worker 跟踪进程，会保留 Worker 退出时丢失结果的风险。Runner 另开启动和取消 HTTP 接口，或靠扫描 PostgreSQL 领任务，都要另写投递和重试逻辑。现有 ARQ 可以投递命令，独立队列也能避免等待者占满执行所需的槽位。

按 Run 建容器可缩短挂载寿命，但后续 Run 无法访问同一会话的临时状态和本地服务。每条命令单建会增加冷启动，按用户合用 Container 会混用不同会话的临时状态与项目挂载。单次远程 Skill 获取继续使用独立网络与临时目录。[远程 Skill 获取](../../../advanced/container-sandbox.md#远程-skill-获取)

## 后果

每套部署维护一个独立消费者和一个受限数据库身份。开发和生产分别按 `--profile container` 或 `--profile cube` 启动。两种后端按命令读取当前配置，同一 Run 中后续命令可以使用更新后的环境变量。已经启动的进程保持原有环境。Run 批次释放时关闭未接手的许可。business 10、11 是试用版本。新库和从 9、10、11 升级的库使用 business 12。旧版读取位置、回执缓存和前后台标记只在旧库保留，回滚到 10 时按需补齐。升级、回滚和密钥管理见[部署指南](../../../advanced/deployment.md#对话命令迁移)。

所有结果使用同一输出上限，持续输出增加数据库写入量。找不到上次回执时可能重复显示日志。最近 20 条结果包含快速退出的命令，更早的命令可以按编号回查。控制面无法确认停止时保留清理责任。终态通知与数据库提交分开，通知丢失可能延迟等待者看到结果，期限到达后直接读回 PostgreSQL。

Runner 管理原环境中的目标进程组。Container 适用于可信代码。Cube 同一用户在 VM 内共用普通账号，命令之间没有新的用户级隔离。

会话复用延长了挂载寿命。复用前核对 Workdir 和挂载来源。挂载变化时，Runner 等原容器的命令结清后再替换容器，尚有待结清的命令时拒绝新执行。局部进程无法确认停止时，最终隔离可能回收原容器并中断同会话的其他命令。Runner 按原实例核实结果。部署切换前排空旧 Run 容器的执行和清理责任，Runner 在本部署 scope 内按原容器 ID 回收遗留容器。已保存的命令结果和挂载数据保留。

## 验证

以下场景从工具回执、数据库、进程和工作区文件交叉核对。两种部署共用 `test_container_agent_execution_e2e.py` 中的命令场景，Cube 另用 `test_cube_agent_execution_e2e.py` 验证用户 VM 与 Worker 故障。许可竞争、作用域、迁移和回滚由 `test_session_command_scope.py` 覆盖，队列和控制心跳由 `test_arq_worker_dispatch.py` 覆盖。

| 场景 | 预期结果 |
|---|---|
| 两种部署共用执行入口 | 分别用 Container 和 Cube 跑同一套测试。同一编号重复投递也只成功领取一次，只有 Runner 能启动进程。Worker 不发模型执行 HTTP 请求，也不调用 Cube SDK 启动命令 |
| Worker 退出与槽位占满 | 接手后退出 Worker，Run 尚未被判失败时，Runner 继续写入输出和终态，新 Worker 能读回。Agent 槽位全满仍能启动命令，沙盒槽位全满仍能处理停止 |
| 资源隔离 | 同一 Run 启动两条命令，正常停止一条，另一条继续。最后一条命令清理后，容器空闲到期销毁，Cube VM 符合休眠条件时暂停。旧句柄不能停止新环境中的进程 |
| 同一 Run 中更新环境变量 | 已启动的进程沿用原值，下一条命令读取新值 |
| 提问与命令同批调用 | 按正常审批和暂停流程执行，恢复后同一调用不重复启动 |
| 两条命令各输出 100 KiB，分别在首次等待到期前后退出 | 从当前 Workdir 回读两份完整的工具结果，退出码正确。调整等待时间只影响分几次返回 |
| 第 25 秒接手、到期并发领取、重复投递 | 首次默认可等到第 35 秒。已过期的任务没有文件副作用，重复消息只启动一次 |
| 增量、重读、并发、中文截断 | 依次读到 A、BC、DE。保留范围内可用同一游标重读，两个读者互不消耗。超限有标记，无残缺字符 |
| 等待 600 秒，命令时限 180 秒 | 命令仍受原时限约束。主动取消能打断等待，执行槽占满也能停止 |
| 正常跨轮、异常结束、停止旧命令 | 正常结束后可查原结果。异常只停所属命令。拒绝审批无副作用，跨对话无法读或停 |
| 丢消息、Worker 退出、Runner 崩溃、重试 | 只补发有效且未接手的记录。已接手命令不重跑。已领取过命令的 Run 遇到可重试错误即失败，保留命令记录和已存输出 |
| 两种后端、升级和回滚 | 用真实 Container 和 Cube 验证停止、回收、代次隔离和空环境。旧回执可读，旧任务不重跑 |

Container E2E 通过 API、Worker 和 Runner 回读同会话两个 Run 的主机名和临时文件。Docker 集成测试覆盖共享 Workdir 的两个会话各用独立容器，以及容器销毁后项目文件保留。Runner 离线场景通过 API 检查同一会话的纯聊天输入依次完成。

Cube 集成测试使用真实 PostgreSQL、VM 和 envd，核对占用中的原实例、空闲时间及普通用户无法改写探针。无占用的纯聊天 VM 可以休眠。另在一次性 Cube 内原地升级 aBridge 客户端，启动真实 Chromium 和本地 aBridge Server，通过 MCP 打开控制会话。首条浏览器操作前已到期的 VM 仍保持运行，关闭会话后回读同一实例已休眠。noVNC 的联合验证留在独立浏览器分支。
