# 参与贡献

日常开发从 [Spec Loop](./spec-loop.md) 和[本地验证表](./testing-guidelines.md#本地验证与-ci)开始。外部贡献者可从下面的 Fork 流程开始。所有贡献使用同一套审阅要求和 PR 模板。

## 开始前

- 搜索 [Issues](https://github.com/xerrors/Yuxi/issues)，避免重复工作。领取 GitHub Project 任务时，核对分配、验收标准和讨论。
- 一次改动解决一个问题。需要维护者决定兼容范围、数据去留等重要取舍时，在 Issue 或 [Discussions](https://github.com/xerrors/Yuxi/discussions) 讨论，参考[何时需要决策记录](./decisions/README.md#何时需要)。
- 不熟悉的模块可从[用户操作](../mechanisms/index.md#从一个任务开始)找到代码和测试。跨模块变更查阅[架构](https://github.com/xerrors/Yuxi/blob/main/ARCHITECTURE.md)相关章节。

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

项目约定见根 [AGENTS.md](https://github.com/xerrors/Yuxi/blob/main/AGENTS.md)。修复缺陷先复现问题。已有用例能暴露原故障就复用，缺少证据时按[覆盖取舍](./testing-guidelines.md#覆盖取舍)补测。临时测试脚本用完删除，不提交。需要长期防止复发的用例放入正式测试目录。

知识库管理从负责该用例的领域 service 进入，检索和处理调度由 `KnowledgeBaseManager` 选择 executor。修改前按[知识库源码定位](../mechanisms/knowledge-base.md#源码定位与验证)选择用例与验证入口。

### 后端

后端代码位于 `backend/`。新增测试放在 `backend/test/unit`、`backend/test/integration` 或 `backend/test/e2e`，按测试实际依赖选择层级。测试分层、fixture 和 skip 规则见[测试规范](./testing-guidelines.md)。

Python 版本与格式以 `backend/pyproject.toml` 和 Ruff 为准。沿用所在模块的写法。公开接口和有隐含约束的函数、类使用简洁中文 docstring，重点说明事务顺序、授权条件和调用方的责任。

### 前端

前端代码位于 `frontend/`，使用 `pnpm` 和 LESS。API 封装放在 `frontend/src/apis`。界面布局和交互参考[界面设计指南](./design.md)。

- 优先复用 Ant Design Vue 和现有共享组件。颜色与字体沿用 `base.css` 和 `base.dark.css` 的变量，通用控件的外观由主题配置和共享样式维护。
- 图标优先使用 `@lucide/vue`。Ant Design Vue 按钮使用 `#icon` 插槽，原生图标按钮复用 `lucide-icon-btn`。纯图标按钮提供可访问名称。
- 在真实页面检查浅色与深色主题下的加载、空状态、错误和键盘焦点。

不要为单次需求引入新的依赖、样式体系或抽象。确需新增依赖时，在 PR 中说明用途、替代方案和许可证影响。

#### 桌面适配范围

桌面端支持的最小浏览器视口宽度为 **1024 CSS 像素**，无需适配手机。组件按容器的可用空间布局。侧栏和预览面板展开后，正文、输入区和主要操作仍要可读、可达。

日常预览使用目标桌面宽度。涉及布局、换行、滚动或断点的改动，补查 1024px 边界。

## 4. 检查和测试

按[本地验证与 CI](./testing-guidelines.md#本地验证与-ci)选择提交前检查，命令、容器跳过条件和分批规则见[测试规范](./testing-guidelines.md#常用命令)。`make format` 会改写文件，执行后检查 diff。

## 5. 提交前 Review

改变权限、隔离、凭据、持久数据、迁移、事务、队列或恢复、外部副作用、公开兼容承诺、模型可执行操作，或削弱合并与测试保障的变更，必须在提交前经过独立审阅。影响这些边界的部署说明与命令示例同样适用。审阅可由未参与实现的开发者，或未继承实现对话的 Agent 承担。提供原始需求、完整 diff、适用规范、决策、测试结果和未验证范围。Fork PR 的维护者在合并前核对审阅记录。

其余变更由提交者自查需求、差异和验证结果。独立审阅重点检查可能出错的场景、受影响的调用方和测试能否发现原故障。共享接口要核对[调用方与行为](./spec-loop.md#接口复用与语义边界)。发现问题先修正，再复核受影响的部分，不要求固定轮数。审阅不能替代真实验证或仓库已有的合并审批。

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

使用[统一 PR 模板](https://github.com/xerrors/Yuxi/blob/main/.github/PULL_REQUEST_TEMPLATE.md)。标题说明目标，**简介必填，小改动也要讲清楚**。假设读者没看过 Issue、讨论和代码。让他们读完简介就知道谁在做什么、遇到什么困难、有什么影响、这次怎样解决，以及合并后同一操作会有什么变化。内部改动可以从开发、测试或部署中的具体困难讲起。文件清单和链接不能代替说明。

例如，修改并行环境指南的 PR 可以这样写：

> 开发者在一台机器上启动第二套 Yuxi 时，照着指南里的命令操作，会漏掉负责执行沙盒任务的服务，智能体就用不了这套环境的默认沙盒。
>
> 这次给启动命令补上了 `--profile container`。第二套环境会一起启动沙盒服务。示例还给两套环境使用的沙盒镜像取了不同的名字，重建其中一个时不会覆盖另一个。

正文补充维护者需要判断的取舍、影响范围和验证结果。有决策记录时附链接；需要独立审阅时附审阅结论和能暴露目标缺陷的反例。涉及迁移、兼容或事故复盘时，补充对应证据。UI 附件按[验证表](./testing-guidelines.md#本地验证与-ci)提供。

Agent 创建 PR 前，先把拟提交的标题和完整正文展示给用户，得到明确确认后再创建。确认不代表跳过测试、敏感信息检查或 CI。

来自 Fork 的 PR 默认无法读取主仓库 Secrets。不要通过修改工作流、打印环境变量或扩大权限绕过这一限制。如果验证必须依赖受保护凭证，应在 PR 中说明并由维护者执行对应检查。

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
