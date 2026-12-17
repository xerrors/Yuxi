# 收敛上下文加载与文档指令职责

## 简介

开发约定要求每个任务预加载架构文档和五份开发指南，约 73KB，对局部文案或 bug 修复过重，还要求文档改动运行后端单元测试。现在改为按任务分级加载，文档约定只保留必须执行的约束，后端检查命令的运行目录也已修正。跨模块变更仍走完整流程。

状态：implemented
类型：process
Owner：AGENTS.md

## 问题

根 `AGENTS.md` 把 `ARCHITECTURE.md` 和五份 develop-guides 列为每个任务的预读内容，合计约 73KB。对单文件文案或局部 bug，这份固定成本与实际阅读范围不符。

另有两处约定与实际不符或互相冲突：

- 根文件的“提交前至少运行”要求文档改动运行后端 unit，与测试规范按改动面取证的表冲突。
- `backend/AGENTS.md` 把 ruff 写成从仓库根目录运行，命令实际切换到 `backend`。同一个 shell 里连续执行时，cwd 会保留，后续命令因此失败。

`docs/AGENTS.md` 重复了 `documentation-guidelines.md` 已有的写作规则。两处可以各自编辑，规则出现分歧时没有单一归属。

局部任务的加载例外还要覆盖根文件简介和子树入口，否则任务分级会被“无条件读架构文档”或“完整写作流程”重新覆盖。

## 决策

### 实现方案

- 根 `AGENTS.md` 拥有任务分级：局部改动只读根与适用子树指令及直接相关源码或文档；跨模块、状态/权限/持久化/外部副作用或架构选择才读 `ARCHITECTURE.md`，非平凡变更再读 Spec Loop 和工程信任系统，涉及测试时读测试规范；提交或创建 PR 前读贡献指南。根文件简介、各子树入口与文档规范的修改流程遵循同一加载范围。
- 前端需要界面设计、交互或响应式方案时读取设计规范；文档新增、重写或机制说明变更执行完整写作流程，局部文案、链接或机械清理读取直接相关内容。领域知识、安全边界和验证要求保持适用；文档执行相关验证，涉及高风险行为或操作说明时须独立审阅。
- [测试规范](../../testing-guidelines.md#本地验证与-ci)按改动面列出本地最低证据，CI 继续执行所选套件。[贡献指南](../../contributing.md#_5-提交前-review)按风险规定独立审阅。此分工对开发者和各类 Agent 一致。
- `backend/AGENTS.md` 的 ruff 命令改为子 shell 中进入 `backend` 执行，保持与 `ruff.yml` 的工作目录一致，并可从仓库根目录连续运行。
- `docs/AGENTS.md` 只保留进入 `docs/` 时必须执行的约束；语言、结构、示例、安全和决策记录细节由 `documentation-guidelines.md` 拥有。

## 替代方案

- 保留每次任务预加载全部文档：小任务承担约 73KB 固定成本，且与实际阅读范围不符。
- 把文档规范继续留在 `docs/AGENTS.md`：形成两个可独立编辑的 Owner。
- 用绝对路径或 `uv run --project backend` 重写 ruff 命令：与 CI 的 backend 工作目录不完全等价，且需要额外验证。

## 后果

小任务不再预加载约 73KB 文档；跨模块变更仍按 Spec Loop、工程信任和测试规范执行。文档和导航改动不再被后端 unit 阻塞。`docs/AGENTS.md` 与 `documentation-guidelines.md` 的职责边界更清楚。

## 验证

- `python3 scripts/ci/verify_engineering_contracts.py`
- `python3 -m unittest scripts.ci.test_verify_engineering_contracts`
- `cd docs && pnpm run build`
- `git diff --check`
