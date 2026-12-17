# Dashboard 会话用量与图表可读性

## 简介

会话状态字段 active 只表示未归档，界面照此展示，看不出 Agent 是否正在执行；会话统计里的 Token 数不随运行用量更新，审计拿到的不是实际消耗；图表在半宽布局下标签被挤压、图例与圆环重叠。现在状态显示为“未归档”，Token 改从同一会话的运行记录汇总并标明是否完整，工具统计换成全宽表格。没有持久化用量的历史运行只能显示已记录的下界。

状态：implemented
类型：bug-fix
Owner：backend/yuxi/modules/system/repositories/dashboard.py

## 问题

会话 active 表示未归档，无法证明 Agent 正在执行。ConversationStats 的 Token 字段未随 Run 用量更新，依赖该字段的审计无法反映实际消耗。工具长名称和饼图标签受半宽布局挤压；文件类型图例与圆环重叠，自动轮播的单类数值也容易被误认为整个圆环的含义。

## 决策

### 状态展示

会话列表、筛选和详情把 active 展示为“未归档”。

### Token 汇总

DashboardRepository 从同一 conversation_id 的 AgentRun.token_usage 汇总已报告的实测 Token，用 complete 标记识别部分统计。列表先分页，再聚合当前页的 Run；详情只聚合对应会话。

无 Run 的历史会话保留非零的 ConversationStats 汇总。旧汇总的零值无法证明已采集过用量，显示未知。

### 列表与详情的显示

两者共享同一读取口径：

| 统计情况 | 显示 |
|---|---|
| 完整 | 数值 |
| 部分 | ≥ 已知值 |
| 全部缺失 | 未记录 |
| 实际报告为零 | 0 |

会话统计概览和智能体分组使用同一来源，求和含义是已记录用量。各子会话独立统计，不重复累加父子用量。

### 工具统计

ToolStatsComponent 使用全宽名称、次数和占比表，替代重复且受宽度限制的错误饼图；最常用工具按调用量取最高十项。

### 文件类型统计

KnowledgeStatsComponent 把圆环和可换行的 DOM 明细分开：圆心固定显示文件总数，明细显示每类数量和比例；非零且不足 0.1% 的比例保留“小于”提示。图表监听容器大小，卸载时释放实例和观察器。

## 替代方案

回填 ConversationStats 增加持久化同步与历史迁移责任；直接读取已有 Run 事实满足审计需求。固定半宽饼图继续限制长名称；完整表格更适合精确比较错误次数。文件类型保留圆环整体比例，同时通过明细表达很小的分类。

## 后果

不改变运行生命周期、用量写入、权限或历史持久数据。没有持久化用量事实的历史运行无法恢复真实账单，部分统计只能表示已记录的下界。列表和详情的 total_tokens 允许 null，token_usage_complete 明确表达数据完整性；会话概览的总量是已记录值之和。

## 验证

- `docker compose exec -T api uv run --no-sync --group test pytest test/unit/services/test_dashboard_service.py -q`：8 项通过。回归测试先复现旧汇总 3500 覆盖 Run 实测 200，再验证多 Run、部分缺失、全部缺失和真实零。
- `docker compose exec -T api timeout 120s uv run --no-sync --group test pytest test/integration/api/test_dashboard_router.py -q -s`：12 项通过；真实 PostgreSQL 写入与 HTTP 回读证明列表和详情在旧汇总冲突时仍返回 Run 总量及完整性。
- `docker compose exec -T api timeout 180s uv run --no-sync --group test pytest test/unit -m 'not slow' -s`：1935 项通过，53 项按既有测试条件跳过；跳过项不计为通过。默认 capture 模式在既有异步清理阶段挂起，关闭 capture 后完成。
- `docker compose exec -T frontend pnpm run test:unit`：330 项通过；`docker compose exec -T frontend pnpm run build` 通过。
- `playwright-cli -s=dashboard-fix run-code --filename=frontend/test/browser/dashboardStats.js`：页面验证覆盖 1440、1024、768、375 宽度、长工具名、八类文件、深色与空数据；图表边界使用显式合成响应，会话状态另由真实接口回读。
- 修改文件 ESLint、Ruff、工程契约及其 62 项单测通过。全量 ESLint 被未修改的 pdfPreviewAssets.test.js 中 Buffer 未声明阻断。标准 uv run 依赖同步因容器安装目录权限失败，测试使用已安装依赖和 --no-sync。
