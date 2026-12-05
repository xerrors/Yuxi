# 参与贡献

欢迎提交 Bug 修复、功能改进，也欢迎测试和文档。本文是 Fork → 开发 → 验证 → PR 的完整流程。只想了解仓库入口时，可以先看 [CONTRIBUTING.md](https://github.com/xerrors/Yuxi/blob/main/.github/CONTRIBUTING.md)。

## 开始前

- 先搜索 [Issues](https://github.com/xerrors/Yuxi/issues)，确认问题没有重复。
- 如果任务来自 GitHub Project，读完任务描述、关联 Issue、验收标准和讨论，并确认任务已经分配给你。
- 判断需求是否非平凡、何时需要 decision，按[工程决策记录](./decisions/README.md#何时需要)和 [Yuxi Spec Loop](./spec-loop.md)执行；需要时先在 Issue 或 [Discussions](https://github.com/xerrors/Yuxi/discussions) 对齐方案。
- 一个 PR 解决一个清楚的问题。无关的格式化、重构请另开 PR，“顺手优化”也请另开 PR。

接手不熟悉的模块时，从用户遇到的问题进入[按任务阅读机制](../mechanisms/index.md#从一个任务开始)，再沿对应入口核对当前 service、持久事实和测试。跨模块变更先读 [ARCHITECTURE.md](https://github.com/xerrors/Yuxi/blob/main/ARCHITECTURE.md) 中的进程与业务边界。

## 1. Fork、同步和建分支

```bash
git clone https://github.com/<your-username>/Yuxi.git
cd Yuxi
git remote add upstream https://github.com/xerrors/Yuxi.git
git fetch upstream
git switch main
git merge --ff-only upstream/main
git push origin main
git switch -c docs/improve-guides
```

`origin` 指向你的 Fork，`upstream` 指向 `xerrors/Yuxi`。不要把开发分支直接推送到 `upstream`，也不要在 `main` 上开发。

如果开发期间 `main` 有更新，只有在出现冲突、CI 明确要求更新，或维护者要求时才同步 `upstream/main`。涉及 rebase 和强制推送时使用 `--force-with-lease`，并先确认该分支没有其他贡献者共同开发。

分支名可以使用：

```text
feat/<topic>      新功能
fix/<topic>       Bug 修复
docs/<topic>      文档更新
refactor/<topic>  重构
test/<topic>      测试改进
chore/<topic>     工程辅助
```

## 2. 开发环境

Yuxi 的开发拓扑以 Docker Compose 为准。首次启动前，根据 `.env.template` 准备 `.env`，再运行：

```bash
docker compose --profile container up -d
docker compose --profile container ps
docker compose --profile container logs --tail=100 api
```

默认 Container 需启用 `container` profile；显式选择 Cube 时去掉该参数并先准备执行节点。`make up` 同样默认启用 Container，Cube 可用 `make COMPOSE="docker compose" up`。

`frontend` 使用 Vite 热更新。`api` 与 `worker` 保留源码挂载，源码修改通过显式重启生效。重启前检查活动任务，避免中断正在执行的 Run。按改动范围选择服务，例如后端公共代码修改后运行：

```bash
docker compose restart api worker
```

修改 Compose 启动命令后，运行 `docker compose up -d --no-deps api worker` 重新创建受影响的容器；`restart` 沿用已有容器的命令。容器名由 Compose project 生成。使用 `docker compose logs api worker frontend` 查看当前槽位日志。

## 3. 实现原则

根 [AGENTS.md](https://github.com/xerrors/Yuxi/blob/main/AGENTS.md) 记录项目共同遵循的实现原则，包括变更范围、事务顺序、后端授权、文件隔离及中文 docstring。修复 Bug 时先补一个能稳定复现问题的回归测试，再改实现。

知识库管理从负责该用例的领域 service 进入，检索和处理调度由 `KnowledgeBaseManager` 选择 executor。修改前按[知识库源码定位](../mechanisms/knowledge-base.md#源码定位与验证)选择用例与验证入口。

### 后端

后端代码位于 `backend/`。新增测试放在 `backend/test/unit`、`backend/test/integration` 或 `backend/test/e2e`，按测试实际依赖选择层级。测试分层、fixture 和 skip 规则见[测试规范](./testing-guidelines.md)。

以下排版规则只适用于 `backend/` 的 Python。Ruff 行宽上限为 140，配置由 `backend/pyproject.toml` 拥有；行宽是上限。行宽不是填满目标。

能清楚写在一行的调用保持一行：

```python
if not await repo.try_lock(turn_id):
    raise StateConflictError("本轮正在标注来源，请稍后读取结果", code="references_busy")
```

需要折行的调用按参数分行，关键字参数各占一行；参数内的集合或表达式继续按自身结构展开。只折开括号、多个参数仍挤在同一行的布局，改成清楚的单行调用或按参数分行。多行数据、有说明性注释的参数和复杂调用保留有意义的分组，不为压缩行数强行合并。

不同语义阶段之间留空行，例如授权与读取之间，也包括事实写入与提交、提交与投递；紧密相关的短语句放在一起。必要注释靠近约束或副作用，说明非显然的事务时序、Owner、路径边界或调用义务；较长的处理段可在段首用一句话概括该段职责与阶段。显然的赋值、条件和函数名不逐行复述。保持完整配置、SQL、prompt 与其他字符串内容不变，用等价排版改善阅读。

### 前端

前端代码位于 `frontend/`，使用 `pnpm` 和 LESS：

- API 封装放在 `frontend/src/apis`；
- 图标优先使用 `@lucide/vue`；
- 颜色优先使用 `base.css` 和 `base.dark.css` 的变量；
- 浅色、暗色、loading、empty、error、focus 和响应式状态都要检查，适配与验收宽度遵循[设计规范的响应式范围](./design.md#_8-响应式行为)；
- UI 改动遵循[产品体验与界面设计规范](./design.md)。

不要为单次需求引入新的依赖、样式体系或抽象。确需新增依赖时，在 PR 中说明用途、替代方案和许可证影响。

## 4. 检查和测试

按[本地验证与 CI](./testing-guidelines.md#本地验证与-ci)选择提交前检查，命令、容器跳过条件和分批规则见[测试规范](./testing-guidelines.md#常用命令)。`make format` 会改写文件，执行后检查 diff。

## 5. 提交前 Review

改变权限、隔离、凭据、持久数据、迁移、事务、队列或恢复、外部副作用、公开兼容承诺、模型可执行操作，或削弱合并与测试保障的变更，必须在提交前经过独立审阅。影响这些边界的部署说明与命令示例同样适用。审阅可由未参与实现的开发者，或未继承实现对话的 Agent 承担。提供原始需求、完整 diff、适用规范、决策、测试结果和未验证范围。Fork PR 的维护者在合并前核对审阅记录。

局部文案、机械更名及不触及上述边界的常规修复，提交者自查需求、diff 和相关测试即可。仓库既有合并审批照常执行。独立审阅关注以下问题：

1. 主路径、边界、错误处理和回归测试是否完整；
2. 路由、服务、仓储、前端 API 和测试是否位于正确边界；涉及接口复用或新增条件分支时，按[语义边界检查](./spec-loop.md#接口复用与语义边界)核对契约与消费者；
3. 是否引入不必要的抽象、fallback、配置或维护表面；
4. 权限、文件隔离、事务、Run ownership 和外部副作用是否闭合；
5. 文档是否写对当前行为，oracle 是否独立，负向案例是否能让目标缺陷变红。

发现影响功能、边界、证据可信度或认知负担的问题，先修正再提交。独立 Review 不能替代真实测试和最终事实回读。

## 6. Commit 和 Pull Request

提交信息使用中文 Conventional Commit：

```bash
git add <changed-files>
git commit -m "docs: 完善部署与快速开始文档"
git push -u origin docs/improve-guides
```

常用类型是 `feat`、`fix`、`docs`、`refactor`、`test` 和 `chore`。提交前检查：

```bash
git status
git diff --check
git diff
```

PR 标题说明目标。简介写给还没看过 Issue 和代码的维护者。用一两个短段落讲清谁在做什么、遇到了什么困难、这次怎样解决，以及合并后有什么变化。修复缺陷可以对照同一个操作的前后结果。内部改动也可以从开发、测试或部署中的具体困难讲起。

例如，修改并行环境指南的 PR 可以这样写：

> 开发者在一台机器上启动第二套 Yuxi 时，照着指南里的命令操作，会漏掉负责执行沙盒任务的服务，智能体就用不了这套环境的默认沙盒。
>
> 这次给启动命令补上了 `--profile container`。第二套环境会一起启动沙盒服务。示例还给两套环境使用的沙盒镜像取了不同的名字，重建其中一个时不会覆盖另一个。

正文补充维护者需要判断的取舍、影响范围和验证结果。非平凡变更链接决策记录；需要独立审阅时附审阅结论和能暴露目标缺陷的反例。涉及迁移、兼容或事故复盘时，补充对应证据。UI 附件按[验证表](./testing-guidelines.md#本地验证与-ci)提供。

Agent 创建 PR 前，先把拟提交的标题和完整正文展示给用户，得到明确确认后再创建。确认不代表跳过测试、敏感信息检查或 CI。

PR 正文按创建方式选择模板：

- Agent 创建的 PR 使用默认的 [Agent PR 模板](https://github.com/xerrors/Yuxi/blob/main/.github/PULL_REQUEST_TEMPLATE.md)；
- 人工或其他非 Agent 方式创建的 PR 可使用[简化模板](https://github.com/xerrors/Yuxi/blob/main/.github/PULL_REQUEST_TEMPLATE/non-agent.md)。使用 GitHub compare 页面时增加 `template=non-agent.md` 查询参数，使用 GitHub CLI 时传入 `--template .github/PULL_REQUEST_TEMPLATE/non-agent.md`。

两种模板遵循相同的验证和审阅条件。来自 Fork 的 PR 默认无法读取主仓库 Secrets。不要通过修改工作流、打印环境变量或扩大权限绕过这一限制。如果验证必须依赖受保护凭证，应在 PR 中说明并由维护者执行对应检查。

### 候选版本与正式发布

维护者在发布前定稿版本号、changelog 和升级说明。版本脚本在候选升级时只同步现有候选引用，保留正式版安装入口。正式发布时，维护者还需核对安装命令、页面说明、部署示例和更新说明中的版本，保留旧版迁移起点。功能更新以最近的正式 tag 为基线，例如 0.7.3 使用 `v0.7.2..HEAD`；候选版本之间的修复归并到对应功能，不单独替代完整发布说明。

1. 在已审查的提交上创建候选 tag，例如 `v0.7.3.rc1`，显式推送该 tag。需要对外试用时创建 GitHub Release 并标记 Pre-release。
2. 在 Actions 核对该 tag 的工程契约、后端单测、Ruff、Web、运行链路、依赖审计和文档构建结果；tag 检查覆盖完整范围。真实 provider 与生产备份恢复演练按[测试规范](./testing-guidelines.md)和[升级指南](../advanced/deployment.md)补充，记录未验证范围。
3. 修复产生新提交时创建下一个候选 tag；已推送的候选 tag 保留原指向。
4. 最终候选通过后，准备正式版本号及文档。在正式版本检查通过的提交上创建正式 tag，并发布正式 Release。Release 正文保留相对上一正式版本的完整功能更新及升级注意事项。应用 tag 触发检查，文档站只在 main 分支推送时部署。

CLI 使用 `packages/yuxi-cli/package.json` 中的独立 npm 版本。修改 CLI 后至少运行：

```bash
cd packages/yuxi-cli
npm ci
npm run typecheck
npm test
npm run pack:check
```

需要发布 CLI 时先提交包版本和 `package-lock.json`，再对明确的提交手动运行 [Publish yuxi-cli](https://github.com/xerrors/Yuxi/actions/workflows/publish-yuxi-cli.yml)。工作流使用 npm Trusted Publishing，应用 Release 不触发 npm 上传。包版本未变时无需重复发布。上传失败须检查包版本和发布工作流身份。

## 7. 文档维护

代码、配置、API、状态、权限或命令变化时，同一 PR 更新对应的 owning page：

- `intro/` 保持完成用户任务的顺序；
- `advanced/` 保持配置、部署和外部集成参考；
- `agents/` 保持 Agent 扩展和操作方法；
- `mechanisms/` 保持运行链路、状态、权限和失败语义；
- 已发布变更写入 [changelog](./changelog.md)，未完成方向写入 [roadmap](./roadmap.md)，不要同时把同一事项写成完成和计划；
- 新增页面或移动页面时同步更新 `.vitepress/config.mts` 和全部入站链接。

文档使用直接、自然的现在时，写明执行者、条件、结果和失败后果。教程要有可观察验收，参考要有默认值和生效时机，机制页要链接源码和验证入口。完整规则见[文档编写与维护规范](./documentation-guidelines.md)。

文档检查见[本地验证与 CI](./testing-guidelines.md#本地验证与-ci)。

## AI 辅助开发

AI 可以帮助搜索、实现，也可以帮助测试和整理文档，但贡献者仍对最终代码、文档、安全性和验证结果负责。不要向不受信任的服务提供 `.env`、仓库 Secret、Token、用户数据或内部地址。AI 辅助贡献和人工贡献使用相同的 Review、测试和 PR 要求。

## 获取帮助

- Bug 和功能讨论：[GitHub Issues](https://github.com/xerrors/Yuxi/issues)
- 方案讨论：[GitHub Discussions](https://github.com/xerrors/Yuxi/discussions)
- 贡献入口：[CONTRIBUTING.md](https://github.com/xerrors/Yuxi/blob/main/.github/CONTRIBUTING.md)
