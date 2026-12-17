# 测试覆盖取舍

## 简介

不少用例只覆盖同一拒绝原因的另一种写法、假仓库状态机和路由替身页面，相邻改动却要改一排断言。规则只写进测试规范：同一拒绝原因留一条代表输入，密集 mock 的单测和路由替身页面不再收集，主路径、鉴权、恢复和真实数据库仍自动化。产品行为和数据不变，代价是 CI 变绿不再证明这些缺陷不存在，只能靠评审或手测。

状态：implemented
类型：testing
Owner：docs/develop-guides/testing-guidelines.md

## 问题

同一拒绝原因的相邻非法输入、假仓库上的服务状态机、同一条转移的服务测试和 HTTP 测试、用 `page.route` 重写的页面、源码字符串、历史库形态、部署文件清单和检索效果探针各自都有测试，但不保护会话执行、鉴权、恢复或真实数据库边界。这些用例让每一次相邻改动都要改一排相似断言。

## 决策

自动化覆盖以测试规范的「覆盖取舍」为准。生产路由、权限、存储和页面行为不因本决定改变。

### 实现方案

规则只维护在 `docs/develop-guides/testing-guidelines.md`。[Spec Loop](../../spec-loop.md) 的验证步骤、根 `AGENTS.md` 的证据规则、[工程信任系统](../../engineering-trust.md) 和 `frontend/AGENTS.md` 的页面验收都指向这份取舍，不再另写一套更宽的测试义务。当前执行方式：

- 同一 `reason` 或 `error` 只留一条代表输入。不同失败原因仍然各留一条。
- 密集 mock 的服务、仓储和中间件单元测试不再收集。纯函数、鉴权、检索护栏和知识库访问收窄仍留在 `pytest test/unit`。
- 服务集成与 HTTP 集成不再各写一整套。未进入 `scripts/ci/run_service_integration.sh` 或 `system-tests.yml` 的重复服务测试删除。仍在服务集成里的会话协作和 MCP OAuth 只留主路径、一条负例，以及锁、租约和并发。
- 浏览器脚本只留键盘、阅读滚动、真实输入组件和来源弹层。样式、布局和 `page.route` 重写的页面不再有脚本。前端单元测试仍只收集 `frontend/test/**/*.test.js`。
- 设置页、仪表盘、主题、文案、源码字符串、知识库解析、分块、评估内部状态、文档重置、图谱构建状态、索引进度和统计刷新不再自动化。
- `test_schema_migration_version.py` 与 `test_agent_plugin_migration.py` 仍由服务集成执行，但只留当前迁移能跑、不兼容版本会停，以及迁移锁。历史版本矩阵删除。
- `test_docker_compose_service_boundaries.py` 只保留 API/worker 不挂载已删除宿主依赖，以及恢复该挂载时失败。信任流水线继续执行 `scripts/ci/verify_engineering_contracts.py` 及其 unittest。
- `.github/workflows/system-tests.yml` 不再运行 Milvus 检索端到端、OCR 配置、文档解析产物，以及图谱子图预算。文件图谱清除仍在。`scripts/ci/test_resource_boundaries.py` 只核对系统测试使用托管 container、不安装 Cube，并确认上述文件不再出现。步骤名、缓存键和 job 数量不再逐项冻结。
- 服务集成入口仍执行 schema 迁移、输入并发和 run lease。信任流水线仍执行决策 Owner 与格式检查。
- 会话与智能体主路径、鉴权与隔离、恢复与租约、真实数据库和 worker 边界继续自动化。

## 替代方案

- 保持全量矩阵：同一守卫的每种非法拼写、每个假仓库状态机和每个设置页都有回归，测试维护量继续随表面增长。
- 只删除完全重复的断言：服务替身、浏览器重写和历史迁移矩阵还在，体积下不来。
- 连恢复、租约和真实数据库一起停掉：行数更少，长会话和持久化故障不再有自动化证据。不采用。
- 连决策 Owner 与格式检查一起停掉：悬空 Owner 和工作流入口被删时不再有门禁。不采用。工作流步骤清单本身收成一条部署冒烟。

## 后果

用户可见的产品行为不变，也没有数据迁移。CI 变绿不再证明下列缺陷不存在，它们要靠评审或手测发现：

- 同一拒绝原因的另一种非法拼写。不同失败原因仍会失败。
- 假仓库里才能看见的服务状态机。例如 runner、skill、chat、MCP 服务在 mock 上的分支。纯函数和仍被其他测试引用的单元测试仍会失败。
- 服务层与 HTTP 层重复覆盖的那一层。会话协作和 MCP OAuth 里删掉的路径变体、身份矩阵、`auth_mode` 和 `transport` 组合不再跑。锁、租约、并发、主路径和一条负例仍会失败。
- 用路由替身重写的页面、样式和布局。浏览器脚本本来就不在 `pnpm test:unit` 里。
- 设置、管理、仪表盘、主题、空态、布局、界面文案、CSS 类名归属和 `.vue` / `.css` 源码字符串。口令修改和权限的后端契约仍会失败。
- 知识库加工中间态：解析器丢掉正文、分块漂移、评估取消没有停住另一轮、文档重置半截状态、图谱或索引进度不一致、统计没有写回列表。上传入口、访问控制、检索护栏和对象生命周期仍会失败。
- 旧 schema 或旧插件数据的另一种历史形态。当前版本迁移失败，或不兼容版本被放行，仍会失败。
- 部署清单里的文件名、连接池默认值、日志轮转和 MIME。API/worker 重新挂上模型目录或 Docker socket 仍会失败。
- Milvus 检索效果：假库索引、高分残留、向量、关键词和混合通道的排序。系统测试不再执行该端到端文件。
- OCR 配置中心和文档解析产物。图谱子图的节点预算和抽样。文件图谱清除仍会失败。
- 系统测试工作流的步骤改名、缓存键或 job 数量变化。托管 runner 被换成 self-hosted，或 push 路径重新安装 Cube，仍会失败。

## 验证

原件保留属于数据契约。系统测试中的 `test_knowledge_reparse.py` 上传一份 DOCX，等待首次解析和重新解析任务完成，通过文件下载接口比对原始字节。这一用例无需入索引、构图或检查派生产物。

旧能力不存在：工作流和 shell 不再选择 `test_knowledge_document_resets.py`、`test_graph_build_status.py`、`test_knowledge_projection_integrity.py`、`test_knowledge_stats_refresh.py`、`test_milvus_text_retrieval_e2e.py`、`test_ocr_config_center_e2e.py`、`test_document_parsing_artifacts_e2e.py`、`test_file_subgraph.py`、`test_seed_subgraph.py`。前端不再引用 `settingsStyles.js` 和 `toolRendererLoading.test.js`。资源边界测试只断言系统测试工作流不含 Milvus 检索、OCR 配置和文档解析产物入口。

重新引入条件：该类缺陷在预发或线上重复出现，或评审认定该边界已经进入会话、鉴权、恢复或持久化主路径。重新引入时只加一条代表失败，不恢复整张矩阵。

`pytest test/unit -m 'not slow' -q`：1649 passed。`node --test test/**/*.test.js test/**/*.spec.js`：1120 passed。`python3 -m unittest scripts.ci.test_resource_boundaries scripts.ci.test_verify_engineering_contracts scripts.ci.test_gate scripts.ci.test_release_workflows`：90 passed。`python3 scripts/ci/verify_engineering_contracts.py`：通过。服务集成和端到端未运行。
