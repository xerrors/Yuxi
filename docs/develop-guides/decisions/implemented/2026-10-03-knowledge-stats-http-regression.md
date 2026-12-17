# 知识库统计投影的当前 HTTP 回归入口

## 简介

知识库统计的回归用例当时仍请求已移除的修复端点，拿到 404，而源码、路由和前端都没有使用方。文件操作后的统计从已提交状态聚合写回持久行，列表接口返回这份投影，缓存里的旧值不覆盖新值。专用回归不再进入自动化检查，覆盖政策由测试覆盖取舍决定。

状态：implemented
类型：testing
Owner：backend/yuxi/modules/knowledge/services/statistics.py

## 问题

统计投影的 HTTP 回归用例请求已移除的 `stats/repair` 端点，因此返回 404。当前源码、路由注册和前端没有该修复操作的 consumer；它的路由、manager 和 backend 实现由兼容清理提交 `9ec0d057` 移除。文件操作后的统计刷新和知识库列表的持久投影仍是当前行为。

## 决策

文件操作后的统计由 `refresh_stats` 从已提交的文件状态、Chunk 与 Token 计数聚合，并写回知识库持久行。GET 列表返回该持久投影。Redis 里被延长 TTL 的旧统计不覆盖新值。`stats/repair` 不是当前路由。

这条投影不再有专用 HTTP 回归。是否自动化由测试规范的覆盖取舍决定。

### 实现方案

聚合与写回在 `backend/yuxi/modules/knowledge/services/statistics.py`。列表读取走知识库管理路由，没有独立的统计修复入口。覆盖政策不在本记录里复制。

## 替代方案

- 重新提供已移除的统计修复能力：当前没有 consumer，需要独立产品与数据契约，不采用。
- 继续维持专用 HTTP 回归：能抓住统计未写回列表，但该投影属于知识库加工中间态，不进入当前自动化 gate。

## 后果

统计投影的产品行为仍是持久一致性与缓存隔离，不再把已移除的 `stats/repair` 当作当前契约。专用 HTTP 回归文件已退出自动化 gate，当前覆盖政策由[测试覆盖取舍](./2026-12-05-test-coverage-tradeoffs.md)拥有。

## 验证

`docker compose run --rm --no-deps -e PYTEST_ADDOPTS='-p no:cacheprovider' api uv run --no-sync pytest test/integration/services/test_knowledge_stats_refresh.py -q`：修复前 1 failed、3 passed，失败为旧端点 404；更新后 4 passed，覆盖真实 PostgreSQL、Redis 和 HTTP。

Ruff check 与 format（backend 配置）通过。负向验证在独立进程临时撤销文件操作后的投影刷新，HTTP 测试因返回 Chunk 数为 0、未反映已提交文件的 7 个 Chunk 而失败，撤销保护被检出。完整 Agent assembled path 以更新 head 的 GitHub CI 结果为准。

合入 `829f65fd` 时保留上游新增的退休端点 404 及持久事实不变回归，并独立保留当前 GET 列表的统计投影回归；两个入口分别验证退休能力拒绝和当前能力正确性。
