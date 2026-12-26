# 个人助理的工程决策

状态：implemented
类型：architecture
Owner：backend/yuxi/modules/assistant/services/profile.py

## 问题

个人助理需要一个固定主会话，在多次对话之间延续工作，并能委派任务、履行用户约定和处理外部事件。长期主对话需要明确区分用户消息、助理交付和内部执行，同时沿用现有的身份、队列、文件与任务结果约束。

## 决策

### 实现方案

登记服务把本人身份、私有 Agent、Project 和主会话绑定在一起。网页和外部客户端定位同一个主会话，提交后沿用 PostgreSQL Input/Receipt、Turn/Run、worker 和 checkpoint。助理 Backend 选择自身能力，普通 Agent 承接独立委派。定时任务、唤醒预约和外部收件各自持有触发事实，到执行阶段都进入现有会话队列。成功发布的工具结果提供用户交付，完整轨迹仍从通用记录读取。

### 登记与运行

`assistants.py` 在有效用户的锁内创建并提交登记关系，唯一约束保证并发创建收敛，后续按登记识别助理身份。Web 与 Public 专用入口校验本人身份，助理会话操作还校验登记的主会话。产品 JWT 和具有 Agents 权限的本人 Key 可以访问 Public 入口，APP Key 和终端用户标识在入口拒绝。同一助理 Agent 的其他独立会话仍走通用 API。资料写入按普通 Agent 管理权限复核，把名称和交流偏好同步到主会话配置。普通目录在分页前隐藏主会话及树内后代，精确会话访问仍由后端授权。[Public API](../../../advanced/agents-public-api.md)

`input_config` 按显式输入、会话、Agent、`assistant_model` 解析模型。管理员调整专用默认值只影响后续需要取默认值的输入。已接收 Input 和同一工作中的 steer 或恢复沿用既有快照。新输入按会话、Agent 或部署目录冻结插件选择，显式空列表表示禁用插件。候选提及复用同一选择规则，并与当前授权取交集。页面用既有 steer 协议发送，后端照常处理已授权的输入和控制请求。

助理统一注册为 `Assistant`。Assistant 与 Chatbot 分别声明工具和中间件，`runtime/graph.py` 组合共同执行、运行资源准备和 checkpoint 清理。选中的工具、Skill 和 MCP 仍在各自 executor 校验授权。API 和 worker 共用部署开关，关闭助理时保留登记和历史，拒绝新助理工作。离线升级同时核对版本与表结构，版本号相同而结构不符的旧开发库需按匹配版本单独处理。[部署与迁移](../../../advanced/deployment.md#助理表迁移)

### 主对话与显式交付

`send_to_user` 通过现有 Run 输出发布文字和有序媒体段。artifact 服务从持久 Run 复核用户、会话、APP 和文件授权，本地文件按已授权的路径引用，读取时继续检查实际访问权限。公网媒体保存通过 URL 校验的链接，由客户端读取。文件引用可以反映后续文件变化，外部链接的 MIME、大小和可用性取决于远端。[发送工具](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/tools/builtin/send.py)

助理对话 repository 在分页前选取真实用户消息、成功发布的交付和成功创建会话的入口。每条来源 Message 展开的气泡同页。内部唤醒、收件、定时触发、协作投递和恢复记录按持久记录识别。完整轨迹继续读 `/items`。主聊天在成功工具输出及轮次终态回读对话，按来源 Message 合并交付，按 Input 身份用正式消息接管乐观显示。成功结束的后台 Run 只有可见交付才成为未读候选。失败和取消沿用原有未读及状态规则。[对话协议与分页](../../../advanced/agents-public-api.md)

### 工作区与记忆

助理在用户 Workspace 的 `agents/assistant` 保存待办、长期摘要和按日检索的工作记录，和共享用户 Memory 分开。日记沿用通用文件工具，先读后改并回读，普通编辑没有跨调用事务或自动去重。固定 Prompt 维护角色与工作规则，笔记作为低信任参考。Workdir 与助理记忆目录由各自的 Project 和工作区服务解析，文件权限仍落在用户 Workspace 边界。

新 Turn 在当前会话加载有界的近期公开文字，连同本批完整输入写入工作消息。同 Turn 恢复或 steer 沿用 checkpoint。历史检索和近期上下文复用成功交付的文字投影并按原消息 ID 定位。检索工具沿用 Memory 开关及会话权限。正式记录与本轮工作消息分别由 PostgreSQL 和 checkpoint 维护。[工作区、来源投影与短上下文](../../../mechanisms/assistant-memory.md)

### 委派与人工待办

`create_session` 通过公共协作服务创建普通 Agent 的独立根和隐式 Project。目标沿用已发布定义中的提示词和普通可见性，委派方通过 `description` 传递范围、依据和交付要求。协作回执与消息按 Turn 和工具调用关联，超列宽的回执键使用涵盖操作和完整身份的摘要。助理与普通执行者共用协作邮箱。显式转交的参考资料在接收者下次模型调用时进入上下文，空闲接收方仍由 Input 或唤醒触发执行。

模型工具和页面共用 `delegated` 委派树摘要。资料只展示直属根，回答和审批待办包含可见后代。精确结果读取使用对应 Input 或 Turn，只有当前正等待才返回该 Turn 的原问题或审批内容。用户从目标轨迹恢复对应等待点，也可以把稳定会话引用插入主对话草稿以指明后续工作。[会话协作与授权](../../../agents/session-cooperation.md)

### 唤醒与定时任务

会话唤醒服务持久化指定时间或精确 Input 终态加超时的预约。助理登记后可以结束当前工作，worker 在锁内将一次触发与一个内部 follow-up Input 原子绑定，提交后派发。跨 Run 重放以 Turn 和工具调用识别同一次预约并保留原期限，取消可以同时撤回已提交但未消费的预约 Input。候选分批推进，判定只读精确状态列。可修复的输入错误保留在待处理预约中，供后续重试。服务以固定的单会话额度和最短延迟限制模型连续自预约。[会话唤醒](../../../mechanisms/session-wakeups.md)

用户明确约定的提醒由现有定时任务插件登记，默认回到当前主会话。本人 Agents Key 的定时工具权限限于有效 Run 所属的登记主会话和对应助理、项目。到期后 worker 提交该会话的内部 Input，助理显式交付提醒，用户仍从计划任务入口管理约定。[助理提醒协议](../../../advanced/agents-public-api.md)

定期执行有明确目标的工作使用计划任务。旧通用周期检查的设置与登记已退役，升级撤回未消费的周期工作，并保留已消费运行及预约历史。[退役迁移](../../../advanced/deployment.md#助理周期检查退役迁移)

### 事件收件与展示

Inbox 拥有外部事件的首次快照与唯一 Input 关联。接收只确认持久收件，worker 独立复核会话归属及队列门禁，将 Input、Receipt 和收件关联同事务提交。会话暂停或遇到可修复的接收错误时，worker 保留原事件供后续尝试。投递后的等待和结果从对应 Input、Turn 与 Run 派生。外部正文作为不可信参考进入模型，不产生用户授权。[收件与投递](../../../mechanisms/assistant-inbox.md)

部署的触发程序按固定来源标识提交事件。Inbox 校验目标助理，按用户、来源和外部事件编号保留首次收件，提交后才允许来源推进检查进度。已有 GitHub 收件沿用相同编号。管理员模拟投递使用专用入口，同一请求编号提交不同内容会返回冲突。

GitHub 独立轮询器以创建身份补收新 issue、PR 和可选的顶层评论，首次成功读取建立基线，收件提交后才写 SQLite 游标。跨页读取发现创建身份集合变化时保留原游标并重试。空列表的条目详情探测也保留列表游标。收件箱直接读取持久收件及结构化原文链接。[GitHub 投递部署](../../../advanced/deployment.md#运行-github-inbox-trigger)

轨迹里的 Web 事件卡片经授权的 `input-origins` 按唯一 Input 关联读取 Inbox 或唤醒字段，点击可展开正文。历史记录缺少展示字段时显示通用标题。「助理收件箱」的收件详情可打开其绑定 Turn 的轨迹。模型信封的措辞可以独立调整，正文里的分隔词与 HTML 字符按业务原文展示。[来源投影](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/services/message_origins.py)

### 界面与可见失败

助理复用会话工作区。侧栏的助理面板包含资料、设备、委派任务和近期收件。完整历史和工作记录间的关系见[收件箱与事项进展](./2026-12-12-assistant-inbox-and-progress.md)。用量、文件和产物仍在状态面板。右侧轨迹通过路由恢复。交流偏好通过资料编辑读取和保存，实际运行装配由运行轨迹解释。共享滚动控制器在宽度重排时按当前 DOM 中的可见文字锚点恢复阅读，位于底部时继续跟随新消息。[助理界面验收](../../assistant-ui-acceptance.md) · [助理资料响应决策](./2026-12-05-remove-assistant-config-view.md)

布局只在能力发现明确开启 Knowledge 后加载知识库。公开 Run/Turn 仍返回可操作的业务与提供者错误，解释器对象地址或堆栈替换为固定说明，完整错误保留在内部诊断链路。[公开状态投影](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/services/public_resources.py)

## 替代方案

- 继承 Chatbot 后按助理身份逐处裁剪，或复制整套运行栈。前者易残留普通能力的提示和状态，后者会使取消、授权和清理流程分别演化。采用独立能力声明和公共运行装配。
- 直接将模型的普通最终正文公开会打断后台检查的静默退出。采用显式发送决定是否向用户交付。公网媒体交由浏览器读取，省去后端下载和代理边界。
- 在通用 `/items` 上追加助理过滤，或把交付复制成另一条消息。前者改变现有公开记录和恢复语义，后者增加需要保持一致的交付事实。采用针对登记主会话的读取投影。
- 将委派建为助理子会话，或另外维护任务表。前者继承助理项目与协作树生命周期，后者重复已有任务状态。采用独立根和授权范围内的委派树查询。
- 把工作笔记发展为记忆数据库，或在每轮注入全文。前者引入专用写入与索引协议，后者让上下文随历史增长。使用有界近期对话和可按需核对的工作文件。
- 每次委派都触发回调会增加模型调用，挂起主会话等待则占用当前工作流程。采用显式预约，由助理决定是否需要跟进。一条任务预约同时判定终态与超时，避免两条预约各自触发新工作。
- 通用周期检查需要独立配置、模型可用性检查和积压管理。周期工作以明确的计划描述和时间表达，助理保留具体预约。
- 用一个定时系统表达等待、提醒和收件。按用户约定管理的提醒、依赖任务终态的预约和已接收的外部事实各有独立生命周期，各自在接收 Input 时复用统一队列。独立 GitHub 轮询避免为每次无事件的检查运行模型，也无需配置 Webhook 回调入口。
- 用像素或消息顶部保持阅读位置会在长消息重新换行时偏移当前行。采用字符锚点，文本移除或布局受滚动边界约束时允许重新采样。

## 后果

- 专用身份、对话投影和触发入口各自需要维护，执行授权、事务、队列和恢复仍使用共用链路。独立任务按各自的协作树占用额度，现有树限制无法充当用户全局并发上限。
- PostgreSQL 保证预约或收件关联至唯一已接收 Input。跨 Run 重放只匹配以 Turn 和工具调用标识的预约，历史 `run:` 键仅作记录保留。工作笔记更新和后续模型工具副作用仍受各自执行边界约束。真实模型是否保存重要事实、选对任务、及时跟进或克制通知，需要按交互验收规程观察。
- GitHub 列表缺少一致性快照。频繁变动会延后游标推进，两次观察都未见的短暂条目无法保证补收，游标丢失后重新建立基线。轮询覆盖创建事件与已启用的顶层讨论，条目编辑、合并和关闭沿用原收件快照。

## 验证

- 登记、专用 API 和委派用例从真实 PostgreSQL 与 HTTP 回读绑定、交付、精确等待点，覆盖重复创建、异用户、APP Key、非主会话、内部输入隐藏和相邻 Turn 隔离。[登记](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_assistant_registration.py) · [对话](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/api/test_public_assistant_conversation.py) · [委派](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/api/test_assistant_delegation_attention.py)
- 迁移集成用例回读正式 business 3 库的原记录与目标版本，并验证版本号匹配但结构不兼容时拒绝推进版本。[迁移测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_schema_migration_version.py)
- worker 回放核对唤醒、收件、同会话提醒、上下文和委派恢复，用关联 Input、Turn/Run、模型请求及工作区文件判断结果。预约和收件集成用例覆盖并发、暂停和恢复，定时授权覆盖其他会话与失效凭据。[助理 E2E](https://github.com/xerrors/Yuxi/blob/main/backend/test/e2e/test_assistant_e2e.py) · [预约](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_session_wakeups.py) · [收件投递](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_assistant_inbox.py) · [收件 HTTP](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/api/test_assistant_inbox_http.py) · [定时授权](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_schedule_tool_scope.py)
- GitHub 协议回放从 SQLite 和 PostgreSQL 核对基线、页漂移、限流与重试后的唯一收件。已有隔离实例验收用真实 PR 核对了收件、已消费 Input 和完成 Run，模型请求使用确定性回放。[GitHub 投递测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_github_inbox_trigger.py)
- 浏览器回归检查委派任务回答、事件详情的键盘交互和宽度重排后的阅读位置。[任务回答](https://github.com/xerrors/Yuxi/blob/main/frontend/test/browser/assistantTaskAnswer.js) · [事件卡片](https://github.com/xerrors/Yuxi/blob/main/frontend/test/browser/inputEventCards.js) · [阅读位置](https://github.com/xerrors/Yuxi/blob/main/frontend/test/browser/chatReadingPosition.js)
- `Not run`：文档合并未重跑产品链路。真实模型的持续协作、记忆质量和主动通知取舍按[界面端到端验收规程](../../assistant-ui-acceptance.md)验证。
