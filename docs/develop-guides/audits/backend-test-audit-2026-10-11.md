# 后端测试资产审计报告（backend/test/）

## 阅读指引

债务集中在组织形态；处置主线是合并、归位、参数化、收敛 fixture、补齐接线，可直接删除的只有死代码和个别纯墓碑测试。

- 复核轮逐条裁决 91 项主张：62 确认、29 细节修正、0 推翻；发现轮另有行号级证据，不在 91 项之内。唯一方向性改正是 `BACKGROUND_JOB_GATE_ID` 存在 CI 编排入口，结论由"存疑待核实"改为"有意设计，保留"。
- 规模、行号、文件数以复核时点磁盘状态为准；测试函数数按 `def` 统计，与 `pytest --collect-only` 相差 ±1。

**历史快照**：本报告记录审计当时的判定，不是当前待办。**后续状态**：归并已按[后端测试冗余收敛](../decisions/implemented/2026-10-11-backend-test-deduplication.md)执行，清单中多数路径已不在 `backend/test/` 下；长期可用的是判据与边界（第二、三节）。

## 审计范围

调研日期 2026-10-11（v2 修订同日）。范围为 `backend/test/` 全部测试文件：复核实测 339 个 `test_*.py`（主审快照约 336 个），约 8.9 万行、约 2400 个测试函数，外加根目录 `conftest.py`、`live_api_cleanup.py` 与 `support/`。差值未逐文件对账：审计期间 staged 新增的四个文件（`test_agent_feedback` 三件套与 `test_debug_message_projection.py`）均已补审。

本报告是审计调研，不是执行决定。执行合并或删除前，先按[测试规范](../testing-guidelines.md)补齐证据：纯移动与合并补相关 unit 和受影响的 integration，涉及 fixture 上提的补真实 HTTP integration。

## 一、总体结论

这批测试并非开发期一次性堆积：指向已删除代码或已完成使命的遗留只有约 10 处。绝大多数断言精确到字段，负向案例齐全，unit/integration/e2e 三层多为刻意分层，与[工程信任系统](../engineering-trust.md)的证据规则相符。

债务集中在组织形态，共七类（规模为复核时点实测或约数）：

1. 场景级真重复约 14 处。
2. 约 20 个 30–90 行微文件与 6 个 1000–2100 行巨石文件并存，近似场景未参数化。
3. 脚手架逐字复制：integration 55 处 no-op 清理 fixture、21 个文件手写 sqlite 引擎、`test_skill_service.py` 内联 21 个 FakeRepo；收敛可减 2000–3000 行且不丢断言。
4. 命名与归位失焦约 15 个文件，另有 8 个测试散落在 `unit/` 根目录。
5. 死代码与脆弱 oracle 少量：恒真 `assert not hasattr(...)`、永不触发的 skip、写死 `pymilvus.__version__ == "3.0.2"`、5 处零引用 helper。硬编码同样会连带失败：`"siliconflow-cn:Pro/BAAI/bge-m3"` 在 5 个文件硬编码且无单一来源，`manager.py:515-522` 创建 KB 时强校验该 spec 在 model_cache 中，内置目录改名即 30+ 用例连锁失败。
6. 覆盖与接线缺口：门控测试在 CI 零引用，4 个 integration 文件不在白名单，e2e 层 9 个文件缺 timeout。
7. patch 依赖 re-export 别名链：`ModelCache` 单例经四条别名链被 4 个测试文件 20 处 patch，仅 `test_knowledge_base_update.py:182` 用规范路径；一次 import 整理会同时打断这 4 个文件。

## 二、债务类型与处理原则

| 类型 | 判据 | 原则 |
| --- | --- | --- |
| A 场景重复 | 同前置、同入口、同结果，双方无增量 | 留断言更强或层次更合适的一份；各有独有断言则参数化 |
| B 开发期遗留 | 符号或路由已删（grep 零命中）、断言恒真、依赖已消失状态 | 直接删；会失去唯一覆盖时先确认是否仍需守护 |
| C 微文件 | 30–90 行、1–2 测、无自有复杂 fixture | 并入同被测对象文件；契约独立可保留 |
| D 巨石文件 | 800–2100 行，同模板手写或混杂 3–4 个被测对象 | 先提共享 fixture 工厂再参数化；混杂主题拆分 |
| E 脚手架复制 | 同一 helper 或 fixture 在多文件逐字出现 | 上提 conftest 或 `test/support/`，不改语义 |
| F 命名失焦 | 文件名与被测对象不符 | 更名 |
| G mock 测 mock | mock 掉被测函数或核心依赖后只断言 fake 返回值 | 重写为异常映射或副作用契约；无独占价值则删 |
| H 跨层复述 | 三层覆盖同一能力链 | 默认保留；仅当断言同构、上层增量只是把 mock 换成真实现时裁剪 |
| I 主题错置 | 内容健康但目录与被测域不符 | 搬家不改内容 |
| J 耦合 | 测试模块互 import、顺序依赖、patch 依赖 re-export 别名 | 共享物上提；顺序依赖改自足并注释；统一 patch 定义模块 |

边界与后果：

- A：knowledge key 边界在 `test_public_knowledge_key_boundary.py` 与 `test_public_knowledge_tools.py` 各断言一次，合并须保留 boundary 的 5 条管理路径 403 与 tools 的 `download_kb_file` 404。
- G：`test_skill_router.py` 12/14 测 patch 掉权限闸门后仅断言转发，其中两个测试名声称测权限，违反[AGENTS.md](https://github.com/xerrors/Yuxi/blob/main/AGENTS.md)的权限最终执行条款。
- I：`test_ocr_service.py` 末尾测 documents/assets 上传回收，是全库唯一覆盖，必须迁移不能删。
- J：`test_background_job_worker_path.py` 依赖前测数据，是有意的 CI 编排（`.github/workflows/system-tests.yml:126-156`）；合并或删除前须先解开跨模块 import 网（integration/services 四文件链等）。

## 三、不建议清理的部分

- 三层分层覆盖各有不可替代部分（H 类），如 agent run lease 的 SQLite 状态机与 PG 锁。
- `unit/config/` 四个 compose/nginx 文件覆盖代码层测不到的部署面，且各带负控 guard。
- oracle 元测试（`test_openai_replay_contract.py`、`test_cooperation_replay_server.py`）防确定性 oracle 放水。
- 墓碑测试有防复活价值，但实测至少 12 个文件含墓碑断言，应集中而非每处退役留一个文件。
- performance 域八个模块是交付的压测工具，契约核心是不把失败伪装成成功。
- 健康范式可作对照：`test_upload_boundary.py` 的 AST 架构守卫与 `test_http_exception_passthrough.py` 的 `caught.value is error`。

## 四、P0：真重复与死代码

- `test_agent_run_lease.py` 与 `test_agent_run_manifest_and_attempts.py`：`match="lease owner"` 共 7 处断言，全部收敛到 `yuxi/modules/agents/repositories/runs.py:965-967 _require_lease_owner`。
- `test_checkpoint_state_reader.py` 与 `test_chat_service_sync.py` 的 `get_agent_state_view` 测试同函数、同 mock 手法；reader 侧用真实 InMemorySaver，更强。
- `e2e/test_agent_bound_skill_e2e.py` 与 `test_shared_skill_edit_e2e.py`：shared 主链是 bound `(False,False)` 参数的子集。
- 死代码：`test_session_workdir.py` 两个守卫守护已移除的 `workdir_path`（另 2 个迁移期副产品是活契约）；`unit/knowledge/` 三处恒真断言；`test_knowledge_stats_refresh.py` 为已删 `stats/repair` 路由起真实 uvicorn 断言 404；`live_api_cleanup.py` 的 legacy 标题模式与 5 个孤儿 marker 属有意债务，应设退役期限。

## 五、合并、拆分、收敛与归位建议

- 文件合并 31 组，预计净减约 50 个文件；巨石文件按被测对象拆分，同模板场景参数化，参数化只减样板、不减断言。
- fixture 上提：no-op 清理 fixture 改为 conftest 统一 marker；`_create_thread` 7 处、`make_file_record` 4 份、`FakeKnowledgeBase` 3 份。
- 跨入口样板可参数化，但必须保留两个入口（workspace 与 viewer 的大文件预览预算边界）。
- 命名与归位：旧模块别名的 message recorder 测试三合一；`unit/` 根目录 8 个文件按被测域迁入 `unit/knowledge/`、`unit/identity/`、`unit/support/`；`test_model_cache.py` 移 models 域。
- 目标结构：文件数从约 340 降到约 290，总行数下降约 2000–3000，全部来自样板与死代码，测试函数与断言不减少；`support/` 吸收 `live_api_cleanup.py`，marker 注册收敛到一处。

## 六、剩余风险与未验证范围

- 未运行任何测试，未验证真实 CI 行为；结论全部来自静态阅读与 grep。清单、行号与规模是审计当时的快照，重新核对后再用。
- CI 与门控零接线（已证实，优先级最高）：`test.yml:65` 只跑 `pytest test/unit -m 'not slow'`，`system-tests.yml` 是逐文件白名单，全 workflows 未引用门控变量。BUILTIN_PROVIDERS 目录事实仅由 `RUN_MODEL_PROVIDER_CONNECTIVITY` 门控的 connectivity 套件验证，`unit/services/test_model_provider_service.py:462-465` 只断言 schema，siliconflow 改名模型时无信号；沙箱镜像 grep 契约的唯一测试 `integration/sandbox/test_sandbox_native_grep.py` 由 `TEST_SANDBOX_URL` 门控，该变量全仓库零配置来源。审计时的旧后端事实见[沙盒环境决策](../decisions/implemented/2026-10-15-sandbox-environment.md#后端装配与旧执行路径的证据边界)；这两个验证文件已不在 `backend/test/` 下，接线结论需按新位置复核。其余门控变量有默认单测兜底，风险可接受，建议 CI 显式接入。
- 白名单缺口未补：`integration/graphs/`、`test_sandbox_native_grep.py`、`integration/api/test_debug_message_projection.py` 仅 `run_tests.sh integration` 能带到；`-m integration` 会漏掉零标记的 `test_provider_reasoning_live.py`。
- import 期环境副作用（8 个文件）：`os.environ.setdefault("OPENAI_API_KEY", ...)` 在收集期污染进程，含 `eval/` 三个文件、`test_oidc_service.py:11`（值不一致）与 `test_attachment_service.py:13` 直写 `YUXI_RUNTIME_DIR`（影响路径解析类测试）；改为 fixture 内 `monkeypatch.setenv`。
- e2e 稳定性：`test_agent_lifecycle_e2e.py` 混用 `http://api:8765` 与 `http://localhost:8765`，裸机运行需 host 映射；9 个 e2e 文件缺 timeout、3 个缺 slow，取值 120/180/240/360 混用。
- 覆盖不对称：`unit/sandbox/test_sandbox_download.py`（10 测）是 `download_sandbox_directory` 防护逻辑（越界、1000 文件、64 层、100MB、部分失败清理）的唯一覆盖层，消费方在 unit 层整体 mock；FakeBackend 的 `ls` 条目形状与真实 `backend.py:611` 的 `FileInfo` 无交叉验证，需补一条真实或准真实断言。
- 已知矛盾：行号含 staged 未提交修改（`support/openai_replay_server.py` 299→351 行）与 ±1 行级漂移；原分批次标注与表格条目不完全对齐（如标注到第 15 项而表只有 14 条），按 91 项裁决理解覆盖范围。
