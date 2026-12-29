# 参与贡献

日常开发先看 [Spec Loop](./spec-loop.md) 和[本地验证表](./testing-guidelines.md#本地验证与-ci)，外部贡献者从第 1 节的 Fork 流程开始。

## 开始前

搜索 [Issues](https://github.com/xerrors/Yuxi/issues) 避免重复工作；需要维护者决定兼容范围、数据去留等取舍时，先在 Issue 或 [Discussions](https://github.com/xerrors/Yuxi/discussions) 讨论，再按[何时需要决策记录](./decisions/README.md#何时需要)处理。接手不熟悉的模块先看[机制入口的任务对照表](../mechanisms/index.md#从一个任务开始)。

## 1. Fork、同步和建分支

```bash
GITHUB_USER="your-username"
git clone "https://github.com/${GITHUB_USER}/Yuxi.git"
cd Yuxi
git remote add upstream https://github.com/xerrors/Yuxi.git
git fetch upstream
git switch main
git merge --ff-only upstream/main
git push origin main
git switch -c docs/improve-guides
```

`origin` 指向你的 Fork，`upstream` 指向 `xerrors/Yuxi`；开发分支只推送到 `origin`，不要在 `main` 上开发，需要强制推送时用 `--force-with-lease`。

## 2. 开发环境

首次启动前按 `.env.template` 准备 `.env`，缺少时 `make up` 会报错退出。启动后确认服务状态：

```bash
docker compose up -d
docker compose ps
docker compose logs --tail=100 api
```

`docker compose up -d` 和 `make up` 按 `SANDBOX_BACKEND` 启动 Runner，默认 Container；选 Cube 时先按 [Cube 沙盒运维](../advanced/sandbox-operations.md)准备 Linux/KVM 节点。

`frontend` 热更新；`api` 与 `worker` 挂载 `backend/yuxi` 源码，改动后需重启，重启前检查活动任务，避免打断正在执行的 Run。例如修改后端公共代码后运行：

```bash
docker compose restart api worker
```

修改 Compose 启动命令后用 `docker compose up -d --no-deps api worker` 重新创建容器，`restart` 沿用旧启动命令；Compose 按执行目录读取配置和 `.env`，多套环境并行时在对应目录查日志。

两套环境同时运行或分支间数据库结构不兼容时，按[并行开发环境](./parallel-worktree-environments.md)配置独立槽位。

## 3. 实现原则

项目约定见根 [AGENTS.md](https://github.com/xerrors/Yuxi/blob/main/AGENTS.md)；修复缺陷先复现，已有用例能暴露原故障就复用，否则按[覆盖取舍](./testing-guidelines.md#覆盖取舍)补测；临时脚本用完删除。

### 后端

后端代码位于 `backend/`，边界见 [backend/AGENTS.md](https://github.com/xerrors/Yuxi/blob/main/backend/AGENTS.md)；新增测试按依赖放入 `backend/test/unit`、`integration` 或 `e2e`。

格式以 `backend/pyproject.toml` 和 Ruff 为准；注释只写代码无法表达的事务时序、Owner、路径边界或调用义务，公开接口写简洁中文 docstring。

### 前端

前端代码位于 `frontend/`，使用 `pnpm` 和 LESS，约定见 [frontend/AGENTS.md](https://github.com/xerrors/Yuxi/blob/main/frontend/AGENTS.md)，API 封装放在 `frontend/src/apis`。

复用 Ant Design Vue 和共享组件，颜色字体沿用 `base.css`、`base.dark.css` 变量，图标优先 `@lucide/vue`，纯图标按钮提供可访问名称；在真实页面检查深浅主题下的加载、空状态、错误和键盘焦点。

不要为单次需求引入新依赖、样式体系或抽象；确需新增时在 PR 说明用途和许可证影响。

#### 桌面适配范围

最小视口宽度为 **1024 CSS 像素**，无需适配手机。组件按容器可用空间布局，侧栏和预览面板展开后正文、输入区和主要操作仍要可读可达；涉及布局、换行、滚动或断点的改动补查 1024px 边界。

## 4. 检查和测试

按[本地验证与 CI](./testing-guidelines.md#本地验证与-ci)选择提交前检查，命令和容器跳过条件见[测试规范](./testing-guidelines.md#常用命令)。`make format` 会改写后端和前端文件，执行后检查 diff；只检查时运行 `make lint`。

## 5. 提交前 Review

改变下列任一边界的变更必须在提交前经过独立审阅，部署说明与命令示例同样适用：

- 权限、隔离、凭据；
- 持久数据、迁移、事务、队列或恢复；
- 外部副作用、公开兼容承诺、模型可执行操作；
- 合并与测试保障被削弱。

审阅由未参与实现的开发者，或未继承实现对话的 Agent 承担，向其提供原始需求、完整 diff、适用规范、决策、测试结果和未验证范围；Fork PR 的维护者合并前核对审阅记录。其余变更由提交者核对需求、改动和验证结果，独立审阅重点看出错场景、受影响调用方和测试能否发现原故障，共享接口核对[调用方与行为](./spec-loop.md#接口复用与语义边界)。审阅不能替代真实验证或合并审批。

## 6. Commit 和 Pull Request

提交信息使用中文 Conventional Commit：

```bash
git add docs/advanced/deployment.md docs/intro/quick-start.md
git commit -m "docs: 完善部署与快速开始文档"
git push -u origin docs/improve-guides
```

常用类型：`feat`、`fix`、`docs`、`refactor`、`test`、`chore`。提交前检查：

```bash
git status
git diff --check
git diff
```

使用[统一 PR 模板](https://github.com/xerrors/Yuxi/blob/main/.github/PULL_REQUEST_TEMPLATE.md)，标题说明目标，**简介必填**：读者没看过 Issue、讨论和代码，也要能知道谁在做什么、遇到什么困难、影响是什么、怎么解决，以及合并后同一操作会变成什么样。

正文补充取舍、影响范围和验证结果；有决策记录附链接，需要独立审阅附审阅结论和能暴露目标缺陷的反例。

Agent 创建 PR 前先展示标题和完整正文，得到明确确认后再创建；确认不跳过测试、敏感信息检查或 CI。

Fork 的 PR 默认读不到主仓库 Secrets，不要改工作流、打印环境变量或扩大权限绕过；必须用受保护凭证时在 PR 说明，由维护者执行。

### 候选版本与正式发布

这一节由维护者执行。版本号、changelog 和升级说明在发布前定稿。

版本号由 `scripts/bump-version.sh` 同步，以 `backend/pyproject.toml` 为准，`--dev` 跳过公开文档同步；运行后检查 diff，只提交版本文件。

从一个候选版本升到下一个时，脚本更新当前源码版本声明、构建命令和镜像标签。已发布候选的试用链接、标签文档和历史记录保留原值。新候选发布后，维护者再调整试用入口。

正式发布时脚本只改它匹配的固定写法：版本文件、Compose 和沙盒镜像默认标签、README、README.en、快速开始和文档首页的 `git clone --branch v…`，以及部署指南的 `SANDBOX_CONTAINER_IMAGE` 示例行；维护者还要核对脚本未覆盖的公开版本引用，并保留旧版迁移起点。

1. 在已审查的提交上创建并显式推送候选 tag，需要对外试用时创建 Pre-release。
2. 在 Actions 核对该 tag 的完整检查结果，真实 provider 与生产备份恢复演练按[测试规范](./testing-guidelines.md)和[部署与升级](../advanced/deployment.md)补充并记录未验证范围。
3. 修复产生新提交时创建下一个候选 tag，已推送的候选 tag 保留原指向。
4. 最终候选通过后准备正式版本号和文档，在检查通过的提交上创建正式 tag 并发布 Release，正文保留相对上一正式版本的完整功能更新及升级注意事项。应用 tag 触发检查，文档站只在 main 分支推送时部署。

CLI 使用 `packages/yuxi-cli/package.json` 的独立 npm 版本，修改后至少运行：

```bash
cd packages/yuxi-cli
npm ci
npm run typecheck
npm test
npm run pack:check
```

需要发布时先提交包版本和 `package-lock.json`，再对明确的提交手动运行 [Publish yuxi-cli](https://github.com/xerrors/Yuxi/actions/workflows/publish-yuxi-cli.yml)；包版本未变无需重复发布。

## 7. 文档维护

代码、配置、API、状态、权限或命令变化时，在同一 PR 更新说明该事实的页面；已发布变更写入 [changelog](./changelog.md)，未完成方向写入 [roadmap](./roadmap.md)；新增或移动页面同步更新导航和入站链接。文档用直接自然的现在时，写明执行者、条件、结果和失败后果。

## AI 辅助开发

AI 可以帮助搜索、实现、测试和整理文档，贡献者仍对最终代码、文档、安全性和验证结果负责；不要向不受信任的服务提供 `.env`、Secret、Token、用户数据或内部地址。
