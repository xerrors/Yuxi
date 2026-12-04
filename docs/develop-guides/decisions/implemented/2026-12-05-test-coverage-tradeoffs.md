# 测试覆盖取舍

状态：implemented
类型：testing
Owner：docs/develop-guides/testing-guidelines.md

## 问题

同一拒绝原因的相邻非法输入、设置与管理外观、知识库加工中间态、界面文案和源码字符串各自都有测试，但不保护会话执行、鉴权、恢复或真实数据库边界。这些用例让每一次相邻改动都要改一排相似断言。

## 决策

自动化覆盖以测试规范的「覆盖取舍」为准。生产路由、权限、存储和页面行为不因本决定改变。

### 实现方案

规则只维护在 `docs/develop-guides/testing-guidelines.md`。当前执行方式：

- 同一 `reason` 或 `error` 只留一条代表输入。不同失败原因仍然各留一条。MCP 清单、远程 MCP 配置、OIDC 交换和知识库 MCP 边界按此收窄。
- 设置页、账号与 API Key 表单、模型供应商、设备与 OCR、仪表盘、主题、头像、空态、布局和源码字符串不再有单元或浏览器测试。前端单元测试仍只收集 `frontend/test/**/*.test.js`。
- 知识库解析、分块、评估任务内部状态、文档重置、图谱构建状态、索引进度和统计刷新退出 unit 收集，也不再列入 `scripts/ci/run_service_integration.sh` 与 `.github/workflows/system-tests.yml`。访问控制、上传、检索、对象生命周期和检索护栏仍由各自现有测试证明。
- 会话与智能体主路径、鉴权与隔离、恢复与租约、真实数据库和 worker 边界继续自动化。

## 替代方案

- 保持全量矩阵：同一守卫的每种非法拼写和每个设置页都有回归，测试维护量继续随表面增长。
- 只删除完全重复的断言：设置页和知识库中间态的独立证据还在，体积下不来。
- 连恢复、租约和真实数据库一起停掉：行数更少，长会话和持久化故障不再有自动化证据。不采用。

## 后果

用户可见的产品行为不变，也没有数据迁移。CI 不再因下列缺陷失败，它们要靠评审或手测发现：

- 同一拒绝原因的另一种非法拼写。例如同属 HTTP URL 的另一种非法地址被放过，或同属 `invalid_client` 的另一种 OIDC 字段被放过。传输错误、URL 错误、headers 错误这种不同原因仍会失败。
- 设置、管理、仪表盘、主题、空态和布局回归，包括 API Key 表单、设备与 OCR 选项、账号菜单的界面问题。口令修改和权限的后端契约仍会失败。
- 知识库加工中间态：解析器丢掉正文或图片、分块边界漂移、评估任务取消没有停住同数据集的另一轮、文档重置留下半截状态、图谱构建状态或索引进度与持久结果不一致、统计没有写回列表。上传入口、检索结果、访问控制和对象生命周期仍会失败。
- CSS 类名归属、界面文案和 `.vue` / `.css` 源码字符串漂移。

## 验证

旧能力不存在：`yml`、`sh`、`py`、`js` 中不再引用已删除的 `test_knowledge_document_resets.py`、`test_graph_build_status.py`、`test_knowledge_projection_integrity.py`、`test_knowledge_stats_refresh.py` 和 `settingsStyles.js`。

重新引入条件：该类缺陷在预发或线上重复出现，或评审认定该边界已经进入会话、鉴权、恢复或持久化主路径。重新引入时只加一条代表失败，不恢复整张相邻矩阵。

`pytest test/unit/services/test_mcp_manifest.py test/unit/services/test_knowledge_mcp_boundaries.py -q`：27 passed。集成、端到端和前端全量单元测试未运行。
