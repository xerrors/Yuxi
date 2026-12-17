# Codex 子会话审批调研（2026-10-06）

## 结论与限制

Codex 把审批的显示位置和执行归属分开：审批可以在非当前线程的浮层提示用户，决策回到发起动作的原线程和原 Turn；父会话不因父子关系取得审批权限，`approvals_reviewer = "auto_review"` 由独立 Reviewer 决策。

对 Yuxi：集中展示子会话审批可复用现有 `resume_turn` 消费链路，不需要新建审批表、迁移 Schema 或改写审批归属。本轮只完成调研和设计，没有实现。

- Codex 源码与已有测试为 `Inspected`；没有构建或执行 Codex 测试，也没有在闭源桌面 App 人工触发子会话审批，CLI 的布局和主分支实现不能当作桌面 App 已验证的事实。
- Yuxi 现状为 `Inspected`；建议的交互、通知扩展和验收都是 `Not run`。

范围是子会话工具执行审批如何提出、如何提示用户、决策归谁以及如何清理；不评估自动审批策略，也不引入通用任务暂停机制。

## 证据来源与核验范围

调研日期为 2026-10-06。已打开官方 [Subagents](https://learn.chatgpt.com/docs/agent-configuration/subagents#approvals-and-sandbox-controls)、App Server 与 Auto-review 文档，只读核对 `openai/codex` 提交 [`822e58cc3d666166c7446c5b1ea2e52f5d09594c`](https://github.com/openai/codex/commit/822e58cc3d666166c7446c5b1ea2e52f5d09594c)，提交时间为 2026-10-06 03:58:55 UTC。公开源码的核验范围是 Codex core、App Server 和 CLI TUI；官方文档描述产品行为。

## Codex 怎样让用户看到子会话审批

交互 CLI 停在主会话时也弹出非当前线程的审批浮层并标明来源线程；非交互流程无法提出新审批，相关动作会失败并向父工作流返回错误。

TUI 把子线程请求存入该线程的待处理集合，同时在当前视图展示入口；未跟踪线程的请求须确认其父线程由该 TUI 管理，其他根会话的审批不混入当前会话。

## 展示位置与执行归属如何分开

外层 `requestId` 标识一次客户端交互，参数中的 `threadId`、`turnId`、`itemId` 标识实际工具动作。用户在当前视图决定后，客户端用来源线程和审批 ID 找到原始 `requestId`，服务端向原始 `CodexThread` 提交 `Op::ExecApproval`，`turn_id` 保持原值，文件修改审批同样回到原线程。这条链路等待客户端用户决策，core 的原线程通过待审批回调接收结果，未发现它为审批自动创建父会话模型轮次。[原线程等待回调](https://github.com/openai/codex/blob/822e58cc3d666166c7446c5b1ea2e52f5d09594c/codex-rs/core/src/session/mod.rs#L2747-L2852)

中断 Turn 时待审批请求被清理，core 回调销毁按 Abort 处理。关闭审批浮层会提交 Cancel 或 Deny 并清空该浮层队列，与普通切换线程不同；线程没有订阅者且空闲时会被卸载，服务端随之取消尚未解决的回调。桌面 App 关闭标签页是否触发执行取消没有核验，Yuxi 不应据此推断关闭子会话标签等于拒绝审批。

## 权限继承与不能照搬的例外

spawn 先按父线程有效配置建立子配置并应用角色配置，随后重新应用当前父 Turn 的 `approval_policy`、`approvals_reviewer`、工作目录和权限快照；自定义角色的默认值覆盖不了这些运行期选择，这也不等于子会话的每个审批请求都已得到父会话授权。

模型主动调用的 `request_user_input` 在核验版本只允许 root thread；MCP 工具审批启用 `ToolCallMcpElicitation` 时使用原线程 elicitation，未启用时非 root 被拒绝并要求向父智能体报告阻塞，`approval_policy = "never"` 下需要审批的 MCP 动作也会被拒绝。这些例外不构成 Yuxi 禁止已有子会话问答能力的依据。

## 阅读指引

文中 Yuxi 的函数和文件位置是 2026-10-06 的路径。当前工作区：协作改为按需加载的插件，`on_model_call` 只注入会话身份、不再消费收件箱；协作工具名为 `wait`；没有 `notify_turn_state` 或向父会话投递状态通知的等价实现，成员状态变化只更新业务状态，父会话用 `wait` 或 `list_sessions` 主动查询，用户在成员会话或协作状态面板处理审批与提问，见[会话协作工具按插件启用](../decisions/implemented/2026-12-11-session-cooperation-plugin.md)。

后续状态：`model/cooperationAttention.js` 按 `turn_status=waiting` 与 `waiting_for=approval/answer` 汇总其他成员的人工待办，`ui/CooperationAttention.vue` 显示数量并打开来源会话，对应文末的更小替代方案。集中审批是否仍要实现待定。

## Yuxi 当时的现状与缺口

- `notify_turn_state` 的收件人是会话自身和它的直接父会话，`abefore_model` 在下一次模型调用前消费本会话收件箱，运行中的直接父模型能得知子会话在等待审批，更深后代的通知不会直接进入根会话收件箱；恢复只作用于已在等待协作更新的 Turn，不会自动启动已结束的父 Turn。
- 审批展示绑定当前会话，未打开的子会话没有工作区显示它的审批卡片，主会话 SSE 也只读自己的 Input、Turn 和 Run，只看主会话的用户会错过审批。
- `resume_turn` 已校验用户、APP、源会话、Turn、等待点及 interrupted Run，并一次性验证全部 `call_id`、顺序与允许决策。

## 建议的交互与执行约束（未实现）

- 主工作区提供始终可发现的待处理数量与入口，集中展示当前审批卡片和待处理清单，注明来源会话、树路径、具体动作及参数。
- 仅展示等待点 `run_id` 与当前 Run 一致的请求，以源 Session、Turn、Run、waitpoint ID 识别，不用名称作为提交标识。
- 决定提交到来源子会话的现有 resume 入口，在该子会话原 Turn 创建下一 Run；子会话等待仅阻塞自己，父会话和兄弟继续运行，也不锁住主会话输入框。
- 刷新或重新打开页面后从持久状态恢复待处理集合；已解决、已取消或等待点已变更的卡片移除，提交冲突时重新读取来源 Turn；本地移除卡片不算审批成功。
- 状态通知如需投递给根模型，去重后在既有模型安全边界消费，不创建新的父 Input、不唤醒已结束父 Turn，也不赋予父模型批准工具的权限。

更小的替代方案是在主工作区只显示待审批提示，点击后打开来源子会话处理；改动更少，但多个并发请求要逐个进入不同标签。集中审批是建议方案，界面选择通过用户弹窗征询。

## 实施后的验收证据（Not run）

根会话停留时各级后代发起审批都出现来源明确的提示，父会话继续可输入；多成员同时等待时分别提交正确来源的决定，回读数据库确认原子 Turn 接续、父 Turn 未被误恢复；重复提交、取消后提交及延迟快照都不能复活旧审批；不同用户、APP、协作树的请求不混入，同一等待点批次不错配 `call_id`。本轮只新增调研记录，未执行真实用户审批或停止任务。
