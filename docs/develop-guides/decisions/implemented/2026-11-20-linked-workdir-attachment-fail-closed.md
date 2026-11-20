# linked Workdir 永久缺失对附件 fail-closed，不进入无限重试

状态：implemented
类型：bug-fix
Owner：backend/yuxi/modules/agents/services/attachments.py

## 问题

`directory_mode='linked'` 的 Project 绑定的是用户拥有的盘上目录：系统不创建它，用户随时可能删除或改权限。DB 绑定行仍在、目录永久不存在或不可写时，携带附件的消息进入该线程：接收事务把附件落成 `preparing`，worker 每 30 秒（`RUN_RECONCILIATION_SECONDS`）的 `recover_pending_dispatches → dispatch_next_input → prepare_input_attachments` 命中同一故障，被泛化的 `except Exception` 当作瞬时失败保留来源，下一轮再命中——traceback 每周期刷屏、补投周期任务本身持续判失败，同线程后续输入被未就绪队头挡住。该失败是永久性状态：不存在任何一轮会成功的重试语义。

## 决策

把"linked Workdir 确认缺失/超预算不可访问"识别为附件生命周期的终止性失败，在准备边界按失败发生位置分类闭合；接收边界复用 Workdir 可用门禁（`accept_message` 在生成 Input 前 `ensure_session_workdir_available`，缺失即 409，零副作用）：

- 准备边界：`prepare_input_attachments` 对 `binding.open_existing()` 与 Workdir 实际写入两处
  捕获底层异常（`StateConflictError` 取 `__cause__` 原语），按类型二分。
  `FileNotFoundError/NotADirectoryError/ValueError`（目录缺失、symlink 边界拒绝、中间组件非目录）属
  "不存在会成功的后续轮次"的永久形态，立即终止；`PermissionError` 可能是宿主卷瞬态故障（remount、
  权限修复中），按 Input `created_at` 计时保留来源重试，`WORKDIR_ACCESS_RETRY_BUDGET_SECONDS`（1h）内
  回落既有瞬时保留语义，超预算才终止。写入阶段（打开成功后目录被删、可 stat 不可写）与打开阶段共用
  同一分类；MinIO 读取失败与字节不符保持既有瞬时保留语义不变。managed 目录由系统创建，其物化异常
  显式回落瞬时保留、不终止。
- 终止收尾：附件**保留归属**（仍为 `preparing` 且 `input_id` 不解除），`pending` Input 取消，原因写入
  `origin_metadata.terminal_error`。`statuses_for_inputs` 以 Input 终态联查派生聚合：已取消 Input 下仍
  未就绪的附件明确报告 `attachment_status=failed`（`InputResponse.attachment_status` 新增该值），
  `GET /sessions/{id}/inputs/{input_id}` 同时返回 `error` 取消原因——快照不再把从未就绪的附件显示为
  ready，同一文件也不会被第二条 Input 重新绑定。prepare 入口对"已取消且带 terminal_error"的输入直接
  短路，恢复扫描自此零写入收敛。
- 打开与写入之间目录被删除的窗口由 `UserWorkspace._open_write_parent` 的 root 约束闭合：写入必须先
  打开既有授权根，只允许在根内补建上传子目录，迟到的写入抛 `FileNotFoundError` 进入终止分类，不会
  重建用户已删除的目录、更不会把附件标记为 `ready`。

### 关键取舍：保留归属派生 failed，而非退 draft 或新增状态列值

退 `draft` 并置空 `input_id`（本 PR 上一稿）会让原 Input 快照查不到附件行而误报
`attachment_status=ready`，且恢复目录后同一文件可被第二条 Input 重新绑定，归属事实丢失。新增
`status='failed'` 枚举则要改 CHECK 约束、推进 business schema 版本并连带升级链与全部消费方。
以"Input 终态 × 附件未就绪"在聚合查询处派生 failed，无 Schema 变更，且失败终态与归属来自同一
事实 Owner（agent_inputs.status 是 Input 生命周期的 Owner，preparing 行保留 input_id 即归属证据）。

## 替代方案

- 对所有失败统一给重试次数上限：权限类故障按预算有界重试是本轮采纳的形态，但对确认缺失的目录计数只是把黑洞多留 N 个周期；类型二分比计数更快收敛且语义诚实。
- 接收边界仅对带附件输入加专用门禁：上游已将 Workdir 可用校验前移到所有消息接收（缺失 409），专用门禁成为重复机制，删除。
- 把附件状态改为新枚举 `failed`：需要 CHECK 约束迁移与版本推进，且"Input 已取消"本身已携带终态事实，跨表派生比双写终态更少漂移面。

## 后果

- 附件上传后、提交前目录被删：提交直接 409，草稿文件留在 MinIO 由既有到期回收清理。
- 接收后目录才消失（竞态/运行期删除/可 stat 不可写）：该 Input 取消、附件保留 `preparing`+归属；
  线程后续消息照常领取，无需运维介入。终止附件的 MinIO 来源对象随行保留（不进入草稿 TTL 回收），
  留待会话删除级联清理；这是归属保留换来的有界残留。
- 快照聚合新增一次对 agent_inputs 的联查（按 input_id 索引，与既有单表读同数量级）。
- 409 文案不含宿主路径；准备侧日志只记原因与 Input。
- 无 Schema 变更。

## 验证

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
|---|---|---|---|---|---|
| linked 目录缺失时接收即 409：零 Input/Receipt、附件保持 draft | 生成必然失败的 preparing 行并进入重试循环 | inputs.accept_message 的 ensure_session_workdir_available | `pytest test/integration/services/test_input_attachments.py::test_accept_rejects_attachments_when_linked_workdir_missing`（真实 PG+MinIO+文件系统） | 移除接收门禁 → Input/Receipt 计数断言红 | Pending |
| 接收后目录消失的 Input 一轮收敛：附件保留归属、Input 取消、快照报 failed 并带原因；后续消息实际被领取 | 每 30s traceback 刷屏并挡住同线程队头 | attachments.prepare_input_attachments 窄分类 + repositories/attachments.statuses_for_inputs | `pytest test/integration/services/test_input_attachments.py::test_missing_linked_workdir_terminates_stuck_preparation`（终止轮断言 cancelled/preparing/input_id 保留/snapshot failed；随后第二条输入被领取并创建 Run） | 去掉窄分类（回落泛化 except）→ 归属/终态断言红；去掉 prepare 入口短路 → 再轮扫描改写 error 断言红 | Pending |
| 打开后下载期间目录被删：写入不重建根、不标 ready | 用户已删除目录复活、附件假就绪 | filesystem._open_write_parent root 约束 + 写入阶段分类 | `pytest test/integration/services/test_input_attachments.py::test_workdir_deleted_during_download_is_not_recreated_as_ready`（真实文件竞态：`not root.exists()` 且 snapshot failed） | 写入 catch 不含 FileNotFoundError → Input 停留 pending/traceback 红 | Pending |
| 权限类失败预算内保留重试、超预算终止且快照返回原因 | 可恢复故障被过早取消，或永久不可访问伪装成瞬时刷屏 | attachments._linked_workdir_termination_reason 双分支 + inputs.get_input_snapshot | `pytest test/integration/services/test_input_attachments.py::test_permission_denial_retries_within_budget_then_terminates`（真实 PG：首轮 pending/preparing；`created_at` 老化 2h 后 cancelled/preparing 且 snapshot error 含终止原因；再轮恢复零改写） | 把 PermissionError 并入立即终止 → 首轮断言红；删除预算判定 → 老化轮断言红 | Pending |
| managed 物化异常仍走瞬时保留、不终止 | 宿主卷瞬态故障被误判永久，Input 被无谓取消 | bindings.WorkdirBinding.materialize_managed 豁免 | `pytest test/integration/services/test_input_attachments.py::test_managed_transient_workdir_failure_keeps_source_for_retry` | 去掉 managed 豁免 → pending/preparing 断言红 | Pending |
| 既有失败保留与取消路径语义不变 | 瞬时失败被误终止、丢来源 | 同上 | `test_input_attachments.py` 全文件回归（含接收后删除目录的 managed 恢复链、崩溃重放） | — | Pending |
