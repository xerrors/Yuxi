# 演示交付修复与复跑（2026-10-18）

## 结论与限制

两项缺陷已修复并留下回归：搜索配额失败不再显示成正常零结果，同名产物修改后当前页面重新读取。复跑用真实模型、真实页面和真实文件检查了知识库入库、协作调研、可交互网页、八页 PPT 和预算变更。

证据分三类：

- **自动化回归**：命令与结果见[工程回归](#工程回归)。
- **真实链路**：真实模型、worker、PostgreSQL、页面 DOM、iframe、文件字节与 PPT/PDF 渲染。
- **历史内容重新展示**：上次保存的额度失败记录及截图，只证明页面能显示已保存的失败内容，本轮未再次触发供应商配额失败。

限制：

- PPT 一轮有操作者收束 steer，封面经一次反馈重做，本轮不是无干预的稳定演示。
- 服务重建后旧页面曾显示“正在生成回复”且无 PPT 卡片，根因未隔离；PPT 页面出现 Vite 的 `504 Outdated Optimize Dep`，重启前端开发服务后恢复。
- 静默读流验证只证明恢复路径；API 重启验证未重启活动 worker。
- 未运行全部 integration、全部 E2E 与跨浏览器测试，未做桌面 Office/WPS 编辑测试。
- 当轮待办工具属于历史行为。

本文记录 2026-10-18 对[首轮排练](./demo-rehearsal-audit-2026-10-16.md)两项缺陷的修复与复跑；客户、产品、报价与验收指标均为虚构资料，其它解析模块的并行改动不在范围。工程契约脚本现为 `scripts/ci/verify_engineering_contracts.py` 与 `scripts.ci.test_verify_engineering_contracts`。

## 两项修复与页面验证

搜索服务把供应商错误转成领域异常，注册工具再转成错误 ToolMessage；回归用真实注册工具验证 Tavily、DeepSeek、豆包三种配置下的额度失败，正常零结果仍返回成功。前端补一种历史搜索展示：结果只有非空顶层字符串 `error`、外层仍标记完成时，搜索卡片和调用汇总按失败处理。兼容范围仅限已有网页搜索工具，数据库历史内容不变。

预览终态通知使当前线程缓存失效，不依赖文件面板是否打开、产物是否在查看、页面是否在后台；活动产物重新读取，关闭后重开或切回标签时读取失效后的内容，缺少文件元数据的交付卡片重复打开时重新读取。Workdir 元数据轮询继续负责运行期刷新；不新增文件版本协议、历史快照或供应商回退。机制见[文件边界与预览](../../mechanisms/sandbox.md#文件边界)与[网络搜索与正文工具](../../agents/tools-system.md)。

历史页面重新展开两条额度失败记录，显示失败图标、失败汇总与原始错误详情，无“未找到相关搜索结果”。独立会话让真实模型调用一次 `web_search`（180 个英文 `q`），当前 DeepSeek 搜索在调用供应商前拒绝超长查询：持久结果 `status=failed`，错误正文为“搜索词超过当前供应商的长度限制”，页面显示同一原因；配额失败另由确定性 HTTP 回归与历史页面覆盖。

## 真实提案复跑

三份虚构资料重新上传、解析、入库，最终均为 `indexed`。新建私有演示 Agent 使用 `deepseek:deepseek-flash`；上次使用的模型标识已不在当前目录，本次未恢复旧配置或修改全局默认供应商。

第一轮限定最多两个直接子会话、全树最多两次搜索，实际创建内部核验与公开参考两个成员；公开工具记录为两次 `web_search`、四次 `web_fetch` 均完成，搜索词不含客户名与内部报价，未查到的项保留“未确认”。主 Turn 约 382 秒。iframe 四组金额为 6.8、9.2、10.0、12.4 万元，周期 4、6、6、8 周；预算降至 10 万元或周期缩至四周时，完整方案分别提示超预算与超期。

第二轮八页 PPT 约 358 秒，原件 293070 字节；ZIP 与八份 slide XML 检查通过，产品转换器返回有效八页 PDF，逐页渲染可读。VM 缺少 Office 渲染程序，Agent 另写简化 XML 渲染器，操作者提交一次收束 steer；该轮不能当作无干预演示，简化渲染也不等于真实 Office 渲染。

期间共享 API 与 worker 被重建：API 已返回会话完成，旧页面仍显示“正在生成回复”且无 PPT 卡片，截图与同一时刻的 API/DOM 对照保留此现象，恢复根因未隔离，刷新后读到最终历史；Vite `504 Outdated Optimize Dep` 普通刷新未恢复，重启前端开发服务后渲染出八个 PDF canvas。本轮并非全程无人工恢复。

## 继续对话与静默连接修复

需求变更轮次只更新共用 JSON，报告、HTML、PPT 的 SHA-256 与原版相同，Turn 却显示 completed；继续同一对话时供应商返回 400：工具结果缺少配对调用。checkpoint 确认最后一次 `write_file` 参数无法解析、AI 合法调用为空、`invalid_tool_calls` 非空，图因此正常结束；下一次输入时 PatchToolCallsMiddleware 补入失败 ToolMessage，发送净化删掉畸形调用却保留结果，产生不配对请求。因果由 checkpoint 与发送载荷证明，与同期服务重建无关。

结算服务现在拒绝用最终畸形调用完成 Run，沿既有失败通道记录中文原因，不猜测参数并执行；发送边界保留失败文本，仅过滤同批已移除调用对应的补齐结果，合法工具结果、跨用户/系统消息边界的真实孤儿和原始 checkpoint 保留。确定性 E2E 经实际 HTTP、worker 和 PostgreSQL 验证第一轮失败、同会话第二轮成功。

前端读流在连续 60 秒无字节时关闭失效 reader，进入既有 Turn 对账和 cursor 重连；默认 15 秒心跳保持长任务订阅，超时不取消任务。原失败会话继续一轮真实模型，约 8.2 秒完成：只读取一次现有 JSON，报告 v2.0、预算 8 万元、四周，并指出其它三个交付物仍是旧版；页面只注入一次无字节的 GET SSE 响应，约 60 秒后取消失效 reader 并显示最终回答，期间无刷新，performance.timeOrigin 未改变。这条验证只证明静默读流恢复路径。

## 需求变更与最终产物

恢复后在原会话完成预算变更，约 310 秒，报告、HTML、JSON 和八页 PPT 均按原名更新。确认无其它活动 Run 后受控重启 API，worker 保持执行，readiness 恢复后页面自动重连并读取新产物；该验证未重启活动 worker。

终态后无需整页刷新，iframe 由 20 万元预算、八周上限、12.4 万元完整方案变为 8 万元预算、四周上限、6.8 万元基础方案，performance.timeOrigin 始终相同，再点击最新同名 HTML 交付卡片内容仍为新版本；追加任一延期项均超出 8 万元与四周。新需求归属 `需求变更-20261018.md`，原会议纪要保留初始需求，计费周期统一标为未载明，验收指标保留目标与未实测状态。四份文件 SHA-256 均改变，上一版副本与基线字节一致。

真实 Office 渲染发现变更版封面副标题与大标题重叠、底部说明有孤字换行；操作者给出一次版式反馈后，Agent 只调整封面并重新生成，独立比较 slide XML 确认第 2–8 页不变。最终 PPT 为 306448 字节，产品转换得到八页 PDF 并实际渲染。分镜见[排练剧本](./demo-rehearsal-audit-2026-10-16.md#主片与短片剧本)。

## 工程回归

| 命令或验证入口 | 结果 |
| --- | --- |
| `pytest test/unit -m 'not slow'`（api 容器） | 2836 passed，97 skipped，7 subtests passed |
| `pytest backend/test/unit/config -q`（宿主） | 144 passed，补齐容器缺仓库根文件的配置验证 |
| `pytest test/e2e/test_malformed_tool_recovery_e2e.py -q`（api 容器） | 1 passed |
| `pnpm run test:unit`（frontend 容器） | 707 passed |
| `pnpm run lint:check`、`pnpm run build` | Passed |
| `ruff check`、`ruff format --check`、`bash -n backend/test/run_tests.sh` | Passed |
| `python3 scripts/verify_engineering_contracts.py`、`python3 -m unittest scripts.test_verify_engineering_contracts` | Passed，66 tests |

自动化结果不能替代真实模型、网页与 PPT 验收。代码由未继承开发上下文的独立 Reviewer 审查，新增 guard 的负向测试先在旧实现上失败；恢复边界按默认心跳配置保留，其它部署方式与重启时点未宣称覆盖。

## 剩余问题与录制边界

当前未观察到已修缺陷再次出现。建议把已有转换能力接到模型可用工具，让 Agent 在制作阶段使用受授权的真实 Office 逐页渲染；VM 中无 Office 命令，Agent 曾用自写近似渲染替代，权限与图片预算需另行设计，本次未新增该工具。

生成成果仍需来源与视觉审阅：本轮经反馈纠正了未载明的“一次性报价”、动态金额说明、新需求来源与封面换行；网页版本标签重复 `v` 已在生成脚本中修正，回读 HTML 确认为 `v2.0`。未来追加项的先后顺序无资料依据，时间轴只能作示意，不应讲成既定交付承诺。

Agent 完成文件后曾保留七条 pending 待办，独立验收后由操作者另行要求更新，实际 `write_todos` 才把七条标为 completed；平台不会无条件把未完成事项标为成功。检索次数、交付质量与默认无干预稳定性不能只靠自然语言要求承诺。当轮待办工具属于历史行为，当前能力见[移除智能体待办中间件](../decisions/implemented/2026-10-18-remove-agent-todos.md)。
