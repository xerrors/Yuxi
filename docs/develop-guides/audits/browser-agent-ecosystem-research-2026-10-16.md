# Agent 浏览器方案与 Yuxi 部署建议

调研日期 2026-10-16，状态 `Inspected`。范围：Playwright、browser-use、Stagehand、Browserbase、Playwright MCP、Chrome DevTools MCP、Vercel agent-browser；外部事实取自官方文档与仓库，本地现状取自 Yuxi 文档、Cube 模板与部署文件，候选项目未安装对比。

## 建议先复用现有 Playwright 与 Cube VM

Cube 用户 VM 模板已装固定版本的 Python Playwright、匹配的 Chromium 和 Linux 系统库（`/home/user/.cache/ms-playwright`）；每位用户一台持久 VM，所有 Agent 对话复用同一普通账号和 Home。[Cube 用户模板](https://github.com/xerrors/Yuxi/blob/main/docker/cube/Dockerfile.user)

跨对话共用登录态的首要条件是每次操作使用同一个持久 `user_data_dir`，不用关闭即丢弃的临时 BrowserContext，并对同一 Profile 串行化；暂不引入 browser-use、Stagehand 或 Browserbase。Agent 继续通过现有 `execute` 在用户 VM 中运行 Playwright，由提示词规定适用任务和调用路径，换框架不会让模型自动知道何时调用浏览器。

最小建议：在 VM 内设置固定且权限受限的浏览器数据目录并串行启动、关闭；验收是“A 对话登录、B 对话读取受保护页面的真实 DOM”。显式“重建环境”会清除 VM，只存在 VM Home 的 Profile 随之丢失；若要求重建后仍保留登录态，再评估独立的用户级持久存储和权限边界。[沙盒运维说明](../../advanced/sandbox-operations.md)

## 开源方案处于不同层次

调研时 GitHub 星标（Playwright 约 97.8k、browser-use 约 118k、Chrome DevTools MCP 约 53.6k、agent-browser 约 44k、Playwright MCP 约 38.2k、Stagehand 约 25.7k）只说明关注度，不等于安装量、生产使用量或成功率。

- **browser-use**：Python Agent 框架，自带 Agent 循环、浏览器工具和系统提示；默认 Profile 是临时目录，需显式指定稳定路径。
- **Playwright MCP**：浏览器操作暴露为 MCP 工具；需 Node.js 20+ 和 MCP 客户端注册，`--isolated` 关闭时丢弃存储。
- **agent-browser**：CLI 加常驻 daemon，snapshot 与引用式点击可经 shell 调用；`--profile` 与 `--session --restore` 可恢复含认证状态的文件。
- **Stagehand 与 Browserbase**：Stagehand 本地 `userDataDir` 关闭后保留；Browserbase 是托管平台，依赖云端 API、账户和凭据，本地并发、维护或网络成为瓶颈后再评估。

## 对话 A 登录后，对话 B 怎样复用

- **固定持久 Profile**：Cookies、Local Storage、IndexedDB、缓存和站点状态留在浏览器数据目录，必须由单个浏览器实例独占。
- **`storage_state` 文件**：只含 Cookies 与 Local Storage（IndexedDB 需显式开启，不含 `sessionStorage`），适合把登录状态复制给临时 BrowserContext；状态文件可代表用户账号，Playwright 警告不要提交到仓库。

**已证实**：example.com 上对话 A 写入并读回合成 `localStorage` 标记，关闭浏览器并重启 API/Worker 后，独立对话 B 读到相同值；数据库回读确认两次运行成功，用户 VM generation 保持 2。这只证明同一 VM 上 Profile 跨对话和 API/Worker 重启复用，不证明真实第三方登录、VM 暂停/恢复或 VM 重建后的行为。

同一 Profile 同一时间只能由一个浏览器实例使用：最小做法是在执行边界按用户 Profile 加锁，同一时间只允许一个 Run 启动它；需要并发时再设计每用户单一浏览器 Owner 和会话隔离；不要把 Profile 挂载成所有用户共享的目录。

Chrome 136 起默认数据目录不再响应 `--remote-debugging-port` 或 `--remote-debugging-pipe`，远程调试必须配合非默认 `--user-data-dir`，Chrome 官方将此归因于防止利用远程调试窃取 Cookie。不要把用户桌面 Chrome 的默认 Profile 开放给 Agent，也不要把 CDP 端口暴露到 VM 外网。[Chrome 官方远程调试安全说明](https://developer.chrome.com/blog/remote-debugging-port?hl=zh-CN)

## 区分代码包、浏览器二进制和系统库

代码包装在运行 Agent 工具的 Cube 用户 VM，不必装进 API/Worker 容器；浏览器二进制和 Linux 系统库、字体、sandbox 条件在镜像构建阶段安装，避免对话首次运行时下载；更新时把包、浏览器和系统依赖作为同一镜像版本验证。

当前模板固定 Playwright 1.64.0；模板更新只影响新建 VM，已有 VM 需显式重建，重启 API 和 Worker 不会改写它们，发布前要说明现有实例的更新策略和数据影响。本地 Python Playwright 不需要 Node.js，MCP 或 CLI 才增加 Node/npm。

## 对 Yuxi 的务实取舍

1. 保持现有 Python Playwright/Chromium 模板，同步更新包与 Chromium，不要只升包而留下旧浏览器二进制。
2. 先实现跨对话 Profile 复用与串行所有权，不先加 Agent 框架；静态知识整理、纯文本改写和用户要求不联网时不强行调用浏览器。
3. 若模型难以发现经 shell 调用的 Playwright，可先拿 agent-browser CLI 对比，用真实对话 E2E 证明可发现性和最终 DOM 行为确有收益再采用。
4. 浏览器操作若要成为一等 MCP 工具，Playwright MCP 与 Chrome DevTools MCP 是现成候选，但都需要 MCP server 启动、工具注册、用户 VM Node 环境及并发和 Profile 生命周期管理。
5. 只在需要自然语言弹性操作和跨域结构化抽取时评估 Stagehand，只在需要自带 Agent 循环或云浏览器时评估 browser-use；两者都不替代 Yuxi 对工具可见性、授权和操作验证的责任。

## 证据状态与后续

**已证实**：稳定常识不触发工具。旧提示词（历史版本）下一项简单官方文档事实触发 4 次 `web_search` 和 4 次结果 `grep`；改为简单问题最多搜索一次后，新对话只调用 1 次 `web_search` 并引用官方链接。指定页面任务按需读取 browser 与 chat-widgets Skill，用 Playwright 打开 example.com 并保存截图；数据库中的最终回复使用 Image Widget，真实 DOM 图片尺寸 1280×823，没有 `present_artifacts` 调用。

**后续状态（晚于调研日期）**：数据库 schema v1→v4 已在部署侧直接调整，应用代码没有保留历史迁移脚本，见[数据库调整记录](../decisions/implemented/2026-10-19-schema-baseline-one.md)。浏览器操作已接入官方 `agent-browser` 和 `playwright-cli` Skill，入口与配置边界见[浏览器能力决策](../decisions/implemented/2026-10-16-agent-browser-capability-boundary.md)；上文 Python Playwright 基线结果不覆盖这两个 CLI 的运行与登录态。

**未验证**：真实第三方账号登录、同一用户并行 Profile 冲突、VM 重建后的状态保留、浏览器镜像体积和运行性能。
