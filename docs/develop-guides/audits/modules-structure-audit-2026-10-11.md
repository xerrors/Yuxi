# backend/yuxi/modules 结构审查报告（2026-10-11）

## 结论与限制

2026-10-11 结论：主链路骨架可信，问题集中在骨架周围的八类系统性模式。152 条候选发现经独立复核，2 条驳回、约 25 条修正或降级，其余确认；复核另发现约 27 条遗漏问题，含数个用户可见缺陷。九个阶段于 2026-10-13 前实施完毕：前八阶段已合入 `main`，第九阶段只在主工作区完成。

- 原始发现是 2026-10-11 快照，对象是当时的 `feat/agent-feedback-collection` 工作区（含未提交文件）；路径、行号与计数不能用来在当前代码里定位。
- 处置与验证记录当时的判断，当前行为以源码和处置链接的决策为准；未运行与按环境跳过项不记为通过。
- 状态词：已修复、已清理、已收敛、已复核保留（当前消费者要求保留）、问题不成立、待处理（未闭合）。
- 未闭合：第四节 `Workspace` 与 `ProvisionerSandboxBackend` 的平行契约仍为【待处理】。

## 方法与可信度

问题：新人通读 `backend/yuxi/modules`（10 个业务域、263 个 Python 文件、约 5.4 万行）会在哪里被结构绊住。11 个分析者按域读完，另做跨域 import 横切分析（34 条域级边、269 条文件级边，抽样零误差）；12 个复核者逐条读码并重跑 grep。

## 总体结论

主链路 `inputs.py` → `scheduler.py` → ARQ → `runner.py` → `execution.py` → `runs.py`/`messages.py` 每一跳职责真实，删掉任何一跳链路不成立；事件投影链与 knowledge 摄取链边界清晰；skills 的授权 → 投影 → 沙盒 → 激活链与 ARCHITECTURE.md 第 107、108、111 行不变量吻合。

## 一、跨域系统性模式

1. 【已修复】HTTPException 渗透域层（244 处、24 个文件）：全部改为领域异常，适配器保留原状态码与业务 code。
2. 【已收敛并复核保留】幂等回执五份、Run 创建四份、终态收敛三份、预检样板约 13 处：共用键与冲突归叶子契约，响应形状、锁与删除重放按消费者保留。
3. 【已收敛并复核保留】分层倒置与跨域循环：访问契约拆到叶子，ARQ 连接归 infrastructure，Dashboard 直接查报表事实。
4. 【已修复】`BaseContext` 12 个动态私有属性构成跨域契约，`getattr` 默认空值使工具检查静默放行：运行字段已声明，缺装配即拒绝，`_enabled_mcps` 更名 `disabled_mcp_tools`。
5. 【已收敛并复核保留】同名异义：读取、订阅与写入分别命名；`AgentStateRepository` 保留 CompiledStateGraph。
6. 【已收敛并复核保留】路径校验漂移：共用 runtime 校验与 `normalize_artifact_path`；ELOOP 与远端 wire 的异常映射保留差异，见[沙盒机制](../../mechanisms/sandbox.md#文件边界)。
7. 【已收敛并复核保留】同一数据多份表示：Milvus 装配归 storage，列表读持久统计、详情读实时聚合；advisory lock 常量保留原值，兼容滚动实例。
8. 【已完成复核与清理】死代码与仅测试供养的代码：有消费者的入口保留；`list_top_level_runs_after_sequence` 的退役依据见[局部可理解性决定](../decisions/implemented/2026-11-17-local-understanding-rules.md)。

## 二、高优先级发现

- 【已修复】H1 每步重复全量重授权（单步约 10–15 次 DB 往返加 2–3 次文件扫描）：输入准备、实际请求与返回身份三处检查保留，未引入授权缓存；实测哈希扫描 6 → 2 次、可见性 SQL 6 → 3 次。
- 【已修复】H2 准备与刷新统一调用 `refresh_agent_context_resources`。
- 【已收敛】H3–H5：治理策略移出仓储，路由不再绕过 services；Message 写入分散在 7 个仓储文件；identity 写用例缺事务 Owner。服务统一提交，仓储只 flush。
- 【已修复】H6 工具来源或 Skill 快照缺失即拒绝。
- 【已收敛并复核保留】H7 `skills/shared.py` 633 行 6 类职责按 access、builtin/sync、content 拆分，显式导出保留，见[Skills 管理](../../agents/skills-management.md#运行时文件行为)。
- 【已收敛】H8 公共装配归 `knowledge/storage/milvus.py`，并发预算归 `storage/offload.py`。
- 【已清理】H10 `services/commands.py`、H11 `list_file_tree` 三层链：生产零引用，已删除。

## 三、复核发现的用户可见缺陷

- 【问题不成立】D1 Milvus 引用标题恒为“未知来源”：返回前已有 PostgreSQL 文件名补齐。
- 【已修复】D2 Redis 故障伪装成配置错误：改抛基础设施错误，未新增 PG 回源。
- 【已修复】D3 知识库重名竞态：活动名称加 lower(name) 部分唯一索引，冲突返回 409；历史增量迁移由[首个 Schema 基线决策](../decisions/implemented/2026-10-19-schema-baseline-one.md)取代。
- 【已修复，原成因已更正】D9 `UserRepository._session()`：自建会话上下文本身会 commit，真实风险是 detached 实体；写操作现要求注入调用方事务。
- 【已修复】D4–D8：后台失败绕过统计刷新、内置 Skill 权限矛盾、web_search 静默缺席、MCP 建连失败语义相反、异步上下文中的同步 IO。

## 四、中优先级发现（按域）

原始发现文字未全部留存，以下为复核结论与处置。

- agents：授权、作用域、工具结果序列化、事务归属与反向依赖已收敛；工具入口规整一次 ToolResult。
- knowledge：tombstone、状态映射、文件读写、批量删除、评估钩子与图服务依赖已收敛；可见范围仍归 knowledge service。
- extensions：反向依赖消除，死导出清理，web_search 走 registry 公共注册；`get_common_kb_tools` 保留，[工具系统](../../agents/tools-system.md#知识库工具)拥有扩展消费者。
- workspace + identity：路径映射、OIDC 用例归属与 resource_ownership 已收敛；相对标识、Workdir、uid Workspace 与 runtime 虚拟空间四种路径不可混用。
- 五个小域与跨域：健康键、ARQ 连接、JOB_DEFINITIONS 与 options 归属已收敛；`modules/models` 保留为文档化入口。
- 【待处理】`Workspace` 与 `ProvisionerSandboxBackend` 的 `*_authorized_*` 五组契约签名各异、无共享协议，`extensions/tools/knowledge/tools.py:262` 直接实例化他域 backend。

## 五、低优先级

以模式 8 的逐项结论为准：死导出、死常量、恒真守卫与零星参数清理；`ATTACHMENT_ALLOWED_EXTENSIONS` 删除，公开 limits 保持 `allowed_extensions: []`；promote_input 锁前检查与 `get_pending_steer` 丢弃返回值因锁序保留。

## 六、被驳回与被修正的发现

驳回 2 条、实质性修正约 25 条。代表性修正：`commit_agent_definition` 的 `user` 参数确有消费者；`runtime/__init__.py` 导出是文档化扩展 API；messages.py 三处隐式提交不存在，`commit=True` 默认值是未引爆的脚枪；幂等回执缺 `default=str` 降为中，漂移在 `_accepted` 返回形状。

## 七、实施步骤与验收范围

验收要求真实 HTTP/PG/文件与 worker、沙盒链路，新拒绝边界须有能恢复原缺陷的负例；快照行号与数量不作为新实现依据。

- Step 1–4【已完成】：死代码清理 `7e97aef4`、D1–D9 复核 `1432b719`、领域异常分离 `a17c1503`、授权收敛 `f088bc28`（[授权执行边界](../decisions/implemented/2026-10-12-runtime-authorization-boundaries.md)）。
- Step 5【已完成】运行、Skill 与工具边界 `af8b6afd`（[决策](../decisions/implemented/2026-10-12-runtime-extension-contracts.md)）：unit 2700 passed、60 skipped；PG/HTTP 93；E2E 15。
- Step 6【已完成】事务与生命周期 `660661c4`（[决策](../decisions/implemented/2026-10-12-agent-transaction-lifecycle.md)）：unit 2707 passed / 60 skipped；HTTP/PG 207 项；worker/SSE E2E 32 项，首轮两项超时，补齐后通过；后续结构简化 `e1011628`（不含 Step 7）合计 136 个 integration 场景。
- Step 7【已完成】身份用例（[决策](../decisions/implemented/2026-10-13-identity-usecase-transactions.md)）：unit 2741 passed / 60 skipped；HTTP/PG/Redis/MinIO 61。
- Step 8【已完成】知识存储（[决策](../decisions/implemented/2026-10-13-knowledge-storage-usecases.md)）：集成 76 项、unit 2747 项通过，60 项跳过；1,200 文件删除查询量固定。
- Step 9【已收敛并复核保留】共享技术与剩余审计（[决策](../decisions/implemented/2026-10-13-shared-technical-boundaries.md)）：unit 2750 项、集成 20 项、E2E 1 项通过，60 项跳过。

未验证：真实远程源故障恢复、真实外部模型、Kubernetes 与生产部署；skip 不记为通过。

## 附：分域问题计数（原始审计快照，未扣除已完成项）

高/中/低：agents 6/14/15、knowledge 2/15/16、extensions/skills 1/10/4、extensions/tools+mcp 1/7/4、workspace+identity 2/9/4、models/schedules/bg-jobs/documents/system 0/5/5、跨域横切 3/4/2。
