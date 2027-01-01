# 测试规范

这份规范回答改动完成后的三个问题：跑哪些检查，跑出什么算通过，没跑的部分怎么写。先按改动范围选最小但完整的检查，命中风险再扩大。单元测试不能代替真实 HTTP、数据库、worker、文件或浏览器验证。

## 本地验证与 CI

提交前运行 `git diff --check`，按下表选择检查，命中多行就都跑；无法归类的改动按最重的一行处理。

| 改动面 | 本地提交前 | 何时扩大验证 |
| --- | --- | --- |
| 后端纯逻辑、CLI 或脚本 | 运行所在组件的相关单测；Python 后端执行其 Ruff 检查，CLI 修改执行类型检查 | 打包、依赖或入口变化时验证产物 |
| API、授权、事务或持久化 | 经真实 HTTP 验证接口和拒绝路径；锁、事务、Schema 使用真实 PostgreSQL | 跨队列、worker 或文件副作用时补端到端验证 |
| Run、FIFO、SSE、沙盒或恢复 | 运行受影响的端到端用例，核对最终状态及产物 | 依赖外部服务时区分确定性回放与真实探针 |
| 前端逻辑或交互 | 运行 `lint:check` 和相关 unit | 界面变化在真实页面核对主路径，可用截图或录屏说明关键差异；样式和布局无需逐状态截图，浏览器脚本按覆盖取舍选择；构建配置、类型契约或关键流程变化时补 build |
| 文档、示例与导航 | 核对链接并构建文档；操作示例核对其命令和生效条件 | 改变公开行为时补对应代码验证 |
| AGENTS、工程契约、测试选择或工作流 | 运行工程契约检查和检查器单测 | 修改选择或阻断条件时验证正确选择和错误拒绝 |
| 产品 Skill 或 Agent 提示词 | 核对工具名、参数、预设与权限，运行相关发现或装配测试 | 改变工具副作用或用户可见协议时补对应链路验证；声称模型效果改善需提供实际样本 |

CI 按改动路径选择套件（见[CI 环境与依赖](#ci-环境与依赖)），本地检查提供本次改动的直接证据；只跑相关用例时在 PR 写出范围，缺少服务或凭证时记录未执行项及影响。

命令成功不等于通过：结果要回读数据库、文件、对象、DOM 或协议结果，跳过的用例要写原因，不能当作通过。状态写法、未执行项的记录方式和不能单独充当证据的信号见[证据和报告](#证据和报告)。

## 常用命令

这些命令的实际 workflow 和 selector 由仓库 `.github/workflows` 与 `Makefile` 维护；文档不复制一份会漂移的 CI 配置。

### 启动开发环境

`docker compose up -d`（或 `make up`）按 `SANDBOX_BACKEND` 启动 Runner，默认 Container，选 Cube 时先准备执行节点；用 `docker compose ps` 和 `docker compose logs --tail=100 api` 确认状态。

### 后端

后端按 unit、integration/api、其余 integration 子树、E2E 分批运行，模块和 helper 按当前目录加载；脚本的 `integration` 与 `all` 同样分批。

```bash
docker compose exec api uv run --no-sync --group test pytest test/unit -m "not slow"
docker compose exec api uv run --no-sync --group test pytest test/integration/api
docker compose exec api uv run --no-sync --group test pytest test/integration --ignore=test/integration/api --ignore=test/integration/services/test_background_job_worker_path.py
backend/test/run_tests.sh e2e
backend/test/run_tests.sh e2e-cooperation  # 只运行会话协作子集（CI 独立拓扑并行）
backend/test/run_tests.sh e2e-core         # 只运行其余生命周期子集（CI 独立拓扑并行）
backend/test/run_tests.sh all
```

确定性 E2E 集合由 `backend/test/run_tests.sh` 唯一维护，CI 复用此入口；`e2e-cooperation` 与 `e2e-core` 是两个并行子集，`e2e` 等于二者之和，`e2e-all` 显式运行真实模型与外部服务探针。工作区软配额 E2E 需要小额度的独立部署与重建，由 `system-tests.yml` 直接调用，不在这两个子集里；缺少 `E2E_WORKSPACE_QUOTA_BYTES` 时跳过。涉及不兼容 Schema 时先装配[独立槽位](./parallel-worktree-environments.md)再运行测试。

后台作业启动恢复由 `system-tests.yml` 单独验证：先停 worker，保存未发布 intent，再启动 worker 并回读领域结果；`test_background_job_worker_path.py` 的跨进程阶段不进入普通 integration 批次，通用脚本不会重启正在使用的服务。完整系统验证须同时完成该步骤。

Compose API 容器只挂载 `backend/yuxi` 与 `backend/test`，部署配置测试因此跳过；这些用例须在宿主仓库根目录用 `uv run --project backend --no-sync --group test pytest backend/test/unit/config -q` 补跑，容器的 skip 不算部署契约通过，缺 `docker` 命令的用例仍会跳过。

初始化脚本测试需要宿主 Python 3.9 或更新版本、Bash 和 Docker Compose。镜像下载使用替身，配置解析走真实 Compose，不需要启动 Docker 服务。安装 PowerShell 后运行上述配置测试，覆盖两个入口并发创建同一文件的情形。再用 `pwsh -NoProfile -File scripts/ci/test_init_security.ps1` 检查 PowerShell 的密钥校验、首次生成和只读复查。

模型重放服务由测试环境启动：默认 Compose 环境启动 `test/support/openai_replay_server.py` 与 `test.support.cooperation_replay_server`，在宿主导出 `OPENAI_REPLAY_URL=http://api:8765/v1` 与 `COOPERATION_REPLAY_URL=http://api:8766/v1`，脚本和 CI 写入同样的值。依赖共享重放的场景显式读取这两个变量；需要独占状态的场景复用 `e2e/conftest.py` 的重放 fixture，不在测试文件内重复启停。

### 前端

执行 `docker compose exec frontend pnpm run lint:check` 和 `docker compose exec frontend pnpm run test:unit`；构建配置、类型契约或关键流程变化时补 `docker compose exec frontend pnpm run build`。

### CLI

在 `packages/yuxi-cli` 下执行 `npm ci`、`npm run typecheck`、`npm test` 和 `npm run pack:check`。

### 工程契约、文档与补丁

执行 `python3 scripts/ci/verify_engineering_contracts.py` 和 `python3 -m unittest scripts.ci.test_verify_engineering_contracts`；文档改动另跑 `cd docs && pnpm run build`。

### 依赖供应链

执行 `make audit-dependencies` 和 `make audit-licenses`。

## 覆盖取舍

相邻负例、替身编排的服务单元测试、同一状态机的两层集成、同一屏写两遍、源码和 CSS 归属、设置与管理外观及知识库加工中间态、历史数据形态、部署文件清单和检索效果评测不再自动化，或只留一条代表；这些面靠评审和手测，不补回归矩阵。

会话与智能体主路径、鉴权与隔离、恢复与租约、真实数据库和 worker 边界继续自动化。替代方案和接受的缺陷见[测试覆盖取舍](./decisions/implemented/2026-12-05-test-coverage-tradeoffs.md)。

## 测试分层与目录选择

纯逻辑、边界值、状态转换和失败分支放 `backend/test/unit`，不依赖 Docker 服务；真实 HTTP、认证、事务、锁、Schema、lease 和服务副作用放 `backend/test/integration`（API 放 `integration/api`），依赖 Docker Compose；从入口验证到最终 Run、文件或对象放 `backend/test/e2e`，依赖完整 Compose；前端放 `frontend/test/unit`，CLI 放 `packages/yuxi-cli/test`（Node.js 22+，静态测试不依赖服务）。不要因为测试文件少或执行快就把 integration 降成 unit。

正式回归用例放在子项目已有的测试目录。可以写小脚本复现问题、排查故障或核对结果。临时脚本不纳入版本控制，不随 PR 提交。任务结束时删除脚本、临时数据和本次生成的产物。需要长期防止复发的行为，保留正式回归用例。

高风险 Agent 主链路优先跑不依赖外部密钥的 deterministic assembled-path E2E；真实模型、浏览器和外部服务留给手工或周期探针。E2E 必须经过实际 API、worker、SSE 和最终持久化事实，不能用进程内 monkeypatch 代替。

## 命名和结构

### 跨入口与恢复的契约验证

涉及[接口语义边界](./spec-loop.md#接口复用与语义边界)时，先按真实消费者与受影响承诺选场景，再选测试层级；下面两类按风险适用，不要求对所有入口做全组合测试。

- **不同入口**：同一事实经不同页面、工具或直接服务调用读取时，断言共享字段、身份和失败语义一致；展示差异在各自投影中显式断言。完整读取与预览可以有不同内容，但预览策略不能截断完整读取。
- **跨执行恢复**：涉及持久身份或生命周期时，从持久事实经新的 Run、worker 或页面重载恢复，断言它仍关联同一业务对象，契约承诺仍然成立。同时放入同名或相邻执行的其他对象，证明恢复不会串用身份、结果或产物。

## skip 规则

只在两种情况使用 `pytest.skip`：外部可选服务确实未提供（如 OCR 或真实模型），或 E2E 所需的测试账号、环境变量没有配置。"系统没有默认数据"不是 skip 理由，用 fixture 显式创建资源或让测试失败暴露环境问题。不要用 `print`、日志关键词或 `if __name__ == "__main__"` 判断测试结果。

## CI 环境与依赖

常规质量检查和独立服务集成测试使用 GitHub 托管执行器，无需维护公网服务器。CI 准备、检查、探针与测试集中在 `scripts/ci/`，测试选择器由对应 workflow 和脚本拥有。

PR 由无路径过滤的 `.github/workflows/ci.yml` 调用可复用质量工作流，粗粒度选择由 `scripts/ci/gate.py` 拥有：`backend/` 改动选后端单测、Ruff 和独立服务集成，路径不在 `backend/test/unit/` 下时再选系统测试；`backend/yuxi/modules/extensions/skills/builtin/chat-widgets/` 下的改动同时选前端；`frontend/` 改动选前端，`docs/` 和根目录 Markdown 改动选文档，根目录 `AGENTS.md` 与 `ARCHITECTURE.md` 不算文档改动，按无法分类处理；`pyproject.toml`、`uv.lock`、`package.json`、`package-lock.json`、`pnpm-lock.yaml`、`pnpm-workspace.yaml` 按文件名选依赖审计；工程契约检查始终运行，共享入口和无法分类的路径执行全部检查。

各工作流通过 `workflow_call` 复用既有测试主体，保留原有 push、tag 和手动入口。汇总检查名为 `CI required`，选择失败、必需结果缺失、失败、取消或意外跳过都不能通过；仓库接线本身不启用 required 规则，须先部署 workflow 产生真实检查，再配置规则并验证远端行为。

顶层选择系统测试时，五个系统 job 执行完整测试并由 `check-jobs` 汇总，缺失、失败、取消或意外跳过都不能通过。四个拓扑 job（后台作业与检索、会话协作 E2E、生命周期与 worker E2E、运行时契约）各自构建镜像并持有独立 Compose 拓扑、共享镜像层缓存；沙盒容器隔离 job 只复用 sandbox 镜像，不启动拓扑。

工程契约、Ruff、后端 unit、前端、文档和依赖审计只依赖执行器工具链。

`service-integration.yml` 在临时 PostgreSQL、Redis、文件和自建 HTTP 服务上执行。

`system-tests.yml` 用完整 Compose 拓扑。

真实供应商 SSE 与 KVM/Cube 探针只在手动 workflow 运行；配额或限流导致的跳过必须核对 pytest 结果，Container CI 通过不代表 Cube 兼容。

独立服务 job 使用一次性数据库，运行应用初始化并创建基线测试管理员后执行已有集成测试；共享 API、container runner 与 Cube 地址固定为不可达，用真实数据库结果证明独立性。本地复用须提供独立的 `POSTGRES_URL`、`REDIS_URL` 与 `YUXI_SKILL_DATA_DIR`，并使用没有 `backend/.env` 的干净 checkout，禁止指向运行中的业务环境。

## 网络搜索与正文工具

设置持久化与权限由 `integration/api/test_web_tools_settings.py` 在真实 HTTP、独立 PostgreSQL Schema 上验证；`integration/services/test_web_provider_protocol.py` 启动独立 TLS 重放进程验证固定官方端点上的协议传输。供应商重放属于确定性证据，不能代替带真实凭据的外部探针。

worker 全链路在独立测试槽位叠加协议重放拓扑：

```bash
docker compose -f docker-compose.yml -f backend/test/e2e/web-tools.compose.yml up -d web-provider-replay api worker
docker compose exec -T -e E2E_USERNAME -e E2E_PASSWORD api uv run --no-sync --no-dev pytest test/e2e/test_web_tools_e2e.py -q
```

该拓扑仅用于没有已保存搜索 Key 的隔离测试环境：它生成短期测试 CA，API 与 worker 的 HTTPS 请求由重放服务提供固定结果；测试通过真实 Session SSE、worker 与持久消息确认配置切换，结束后清除自己保存的 Key。`system-tests.yml` 显式运行此测试，生产拓扑不使用该 CA 或代理。

## 性能评测

性能工具位于 `backend/test/performance/`，其单测位于 `backend/test/unit/performance/` 并由常规后端 unit 命令执行；仓库根目录使用同一模块入口，需要后端依赖：

```bash
python -m backend.test.performance --help
python -m backend.test.performance matrix --help
python -m backend.test.performance load --help
python -m backend.test.performance report tmp/load-tests/continuous/final-20260907/matrix.json
docker compose exec api uv run --no-sync --group test pytest test/unit/performance -q
```

`matrix` 测不同用户、固定 Thread、完成后立即补位的闭环调度，`load` 保留通用对话与沙盒容量场景，两者协议不同，不能混算；执行采样会产生真实模型费用。默认矩阵为 3150 请求，小实验用 `--workers`、`--concurrency`、`--rounds-per-thread` 显式缩减，不自动预热。

矩阵只在[隔离槽位](./parallel-worktree-environments.md)运行。

入口校验 `COMPOSE_PROJECT_NAME=yuxi-alpha`、`YUXI_STATE_DIR=../.yuxi/slots/alpha`，不匹配即报错。

输出目录已有 `matrix.json` 时拒绝运行，以保留已付费样本。

先导出槽位与测试认证变量，按需设 `MATRIX_FINE_TIMING=1`，执行 `docker compose -f docker-compose.yml -f backend/test/performance/compose.yml up -d --no-deps api`。

结束或中断后执行 `up -d --no-deps --force-recreate --scale worker=1 api worker` 回到普通入口。

`report` 默认只读已有样本，在同目录生成 `stages.json` 与 `report.md`，不访问容器或模型，也不改原始样本；仅在实验容器仍运行时用 `--refresh` 补齐日志并另存 `complete.json`。关键结果和运行条件写进 PR。

## 证据和报告

PR 写清实际执行的命令、结果、未验证的范围和原因。临时脚本用完删除，记录复现条件、关键操作和观察结果，让读者无需脚本也能复核。回放和真实服务的结果分开写。

`Passed` 只表示命令成功且结果已核对；`Not run` 必须说明原因。HTTP 200、任务完成提示、日志关键词、mock 调用次数和 Agent 自述都不能单独形成完成证据。

## 提交前检查

- 测试位于正确层级，名称表达行为；断言业务结果和关键副作用，不只断言 HTTP 状态码。
- 新增保护逻辑有一条能复现目标缺陷的代表反例；覆盖取舍里退出自动化的面不补矩阵。
- fixture 不依赖共享默认数据，不写真实账号、密码、Token、用户数据和本地绝对路径；已清理测试数据和临时脚本。
- skip 有明确原因：可选外部依赖，或缺失的环境变量。
- 真实 API、数据库、worker、文件或对象语义按风险验证，浏览器只验证真实 DOM 交互；expected output、fixture 和 snapshot 的更新经过人工审阅。
- PR 如实记录命令、结果和未验证范围。

相关规范：[参与贡献](./contributing.md)、[工程信任系统](./engineering-trust.md)、[Yuxi Spec Loop](./spec-loop.md)。
