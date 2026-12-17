# 工程信任系统

日常开发流程见 [Spec Loop](./spec-loop.md)，提交前检查见[本地验证表](./testing-guidelines.md#本地验证与-ci)，各检查的依赖和执行入口见[CI 环境与依赖](./testing-guidelines.md#ci-环境与依赖)。[决策记录](./decisions/README.md)只解释当时为何选用某个方案；现行行为看代码与对应指南，历史验证结果只说明当时的情况。

## 判断改动是否有效

从用户或接口承诺的结果出发，找到实际写入数据或执行操作的代码，再选择能独立发现错误的检查。验证文件下载时，把下载内容和上传的原件比较。测试和下载接口共用同一个错误的转换函数时，两者会同时给出错误答案。

关键检查要能回答：原故障重现时它会因什么失败，谁会看到这个失败并处理。

## CI 失败时先看什么

PR 的检查由 `.github/workflows/ci.yml` 选择并汇总。仓库接线本身不启用 GitHub 的必需检查规则，合并是否被阻止取决于远端分支规则。失败时按下面的顺序定位。

先看 `CI required` 的输出：`scripts/ci/gate.py check` 逐行打印未通过的检查，形如 `backend: failure（必需）`；被选中的检查只接受 `success`，未选中的允许 `skipped`，缺失、失败和取消都算未通过。再看 `changes` job 打印的 `Selected checks: ...`，规则在 `scripts/ci/gate.py` 的 `select_checks`：`trust` 始终运行，`backend/`、`frontend/`、`docs/` 触发各自检查，其他路径触发全部检查；一次改动里只要有一个文件落进这条规则，其余文件的选择结果不再生效；依赖文件额外触发 `dependencies`。顶层 job 失败可能来自被调用 workflow 的 `result` 汇总 job（`test.yml`、`system-tests.yml`、`dependency-audit.yml`），要进入对应 workflow 才能看到失败步骤。`trust` 失败时看 `contracts` job 里失败的步骤名：`Verify owner-local engineering contracts` 把问题打印成 `ERROR:` 行，末尾输出 `工程信任检查失败：N 个问题`；其余步骤是 `python3 -m unittest scripts.ci.test_*` 和两个 PowerShell 脚本，末尾没有该汇总行。步骤清单以 `trust.yml` 为准，本地复现命令见[Gate 的运行与维护](#gate-的运行与维护)。

## 工程契约检查

`scripts/ci/verify_engineering_contracts.py` 只读扫描仓库，覆盖：决策记录（目录、文件名、`状态：` 与所在目录一致、`类型：` 属于六类、`Owner：` 指向仓库内真实文件，文件名日期不早于 2026-12-13 的记录在标题后有 `## 简介` 和正文）；复盘 README 与模板的七个标题；工作流接线（监听事件、真实 run step 不被 `if` 或 `continue-on-error` 跳过、`ci.yml` 不用 `pull_request_target` 且不继承 secrets、`CI required` 依赖全部检查）；四份 `AGENTS.md`（唯一 H1、相对链接有效、字符数不超预算）；`docs/` 正式 Markdown 的对举句式；架构约束（router 只从 SQLAlchemy 导入 `AsyncSession` 且不调用持久化方法，`frontend/src/apis` 之外不出现 `/api` 字面量，普通 service、repository 和 `extensions/skills` 不取得 UserWorkspace 宿主路径）。`--report` 打印检查范围的 JSON 视图，无需提交。仓库里不应存在手工维护的 `docs/develop-guides/engineering-claims.json`。

检查器能发现缺少简介、失效链接、被跳过的入口和越界导入。它判断不了读者是否看得懂，也无法证明事务、锁和租约正确，这些由测试和独立审阅承担。

## 证据等级

单元测试证明纯逻辑、状态转换和失败分支，替代不了数据库、HTTP、worker 或浏览器的真实行为；集成测试证明接口、认证、事务、锁的结果；端到端测试证明 Compose 中的真实入口和最终结果；确定性回放替代不了真实模型的效果；真实探针替代不了每个 PR 都能稳定运行的检查；独立审阅判断需求、取舍、反例和预期结果是否合理，替代不了能由程序执行的检查。

关键保护逻辑要能复现目标故障，并确认失败原因。快照、测试数据和预期结果的修改须单独审阅，CI 只读验证。并发或随机测试偶发失败时，保留复现所需的输入、随机种子或数据库状态。重试成功不能掩盖失败。测试增删见[覆盖取舍](./testing-guidelines.md#覆盖取舍)。

## Gate 的运行与维护

本地至少运行：

```bash
python3 scripts/ci/verify_engineering_contracts.py
python3 -m unittest scripts.ci.test_verify_engineering_contracts
```

调整工作流、测试选择、跳过条件或预期结果时，核对原故障能否继续被发现。频繁误报或无人使用的检查应修复或移除。削弱现有保障的变更须[独立审阅](./contributing.md#_5-提交前-review)。

[CodeQL 工作流](https://github.com/xerrors/Yuxi/blob/main/.github/workflows/codeql.yml) 在 PR、主分支或开发分支更新、版本 tag 和手工触发时分析当前源码；扫描成功只说明分析和上传完成，PR 新增的结果不等于完整基线。恢复或调整扫描装配时，先在交付分支手工触发完整分析并回读该提交的全部结果，合并后再核对默认分支的分析提交和未关闭告警；误报按实际数据流和约束逐条解释，不整体关闭安全规则。

## 事故反馈

达到[复盘门槛](./postmortems/README.md)的事故要写清实际影响、原因、原有检查为什么没发现问题，以及修复后怎样防止复发。普通缺陷保留与风险相符的回归证据即可。
