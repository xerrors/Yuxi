# 前端架构审计摘要（2026-10-02）

> 源码结论已抽查；CSS 产物膨胀、bundle 成本、内存影响和可利用 XSS 需独立构建、运行时或安全探针证据。行号只对应 `06ebcb19` 前后代码，报告未记录 HEAD 与分支。

## 总体判断

`06ebcb19` 把旧的 `components / views / stores / router` 搬入 `app / pages / modules / shared / apis` 五层骨架，方向成立，边界规则有真实约束力。问题集中在三处：迁移只搬文件未收敛、依赖方向有边界规则管不到的破坏、会话域风险最高。5647 行的 `SessionWorkspace.vue` 承载约十种职责，[既有重构提案](../decisions/proposed/2026-09-30-agent-view-frontend-refactor.md)已识别大半，本次补充提案未覆盖的机制级问题。

## 结构性问题

- **依赖环与层级倒挂（严重，提案未覆盖）**：`apis` 与 `identity` 之间两条 import 环，靠 store 在函数体内延迟调用才没在运行时爆栈；投影层 import 展示层 `toolRegistry`。
- **superadmin 守卫空转（中）**：`apis/base.js` 的四个 `apiSuperAdmin*` 变体用 `checkSuperAdminPermission()` 做前置守卫，该函数只返回布尔值、从不 throw，调用处不接返回值，守卫是空操作；安全由后端兜底，同名 `checkAdminPermission` 走 throw 风格，契约不一致。
- **SessionWorkspace.vue（严重，提案已覆盖大半）**：脚本约 3090 行加样式 1730 行，装配 6 个 store 与按线程分桶的运行时；scoped 块 `@import '@/assets/css/main.css'` 把全局样式复制进组件；`keepAlive: true` 让组件连同全部监听器常驻内存。

## 横切基建问题

- **token 分裂（中高）**：`user_token` 有三处写入点，`DebugComponent.vue` 超管模拟登录直写 localStorage，绕过 user store 会话状态机。token 存 localStorage 意味着 XSS 即会话接管；缓解靠 DOMPurify，但 `AgentFilePreview.vue` 有 `v-html` 注入 hljs 输出。
- **双错误处理体系（中）**：`apis/base.js` 与 `shared/lib/errorHandler.js` 各映射一遍，401 文案不一致，可能出现双重 toast；`base.js` 把运维指令直接显示给终端用户。
- **依赖与样式（中）**：antd 全量注册进 vendor；shiki 与 highlight.js 能力重叠；`extensions.less` 被 11 个组件的 scoped 块各自 `@import`，带 11 种 scope hash 重复编译。

## 会话域机制问题

提案未点名：

1. 审批弹窗是全局单例，多线程同时 waiting 时只能显示一个。
2. 输入领取靠每条 1 秒轮询、无退避；提案要前端只投影服务端 FIFO，却没给领取通知机制。
3. 重连无退避：主流 1s、子流 2s 固定频率重压。
4. 事件 delta 与快照都用 `JSON.parse(JSON.stringify)` 克隆，长流式 run 的 CPU 成本未列入提案性能清单。
5. 草稿 store 双实例，模块级与组件级操作同一批 localStorage 键。
6. 主聊天与子线程各用一套投影消费者。
7. `ToolCallRenderer.vue` 静态 import 全部 24 个渲染器，低频 renderer 无懒加载。

## 工程化与健康面

- TS 迁移几乎未开始，typecheck 实际只检查一个文件。
- 测试是亮点：89 个 unit 测试文件加载真源码，另有 Playwright browser 测试；覆盖面限于 JS/model 层，5647 行编排组件靠 browser 测试兜底。
- 重构时别误伤：边界规则加回归测试的约束真实有效；`apis/` 是干净的薄包装，`base.js` 的日志脱敏与 422 白名单质量高；session 的 SSE 解析、reducer、流平滑器可独立测试。

## 优先级建议

1. **P0**：修 `apiSuperAdmin*` 守卫空转（统一契约）；收敛 token 三处写入到 user store 单点。
2. **P1**：打断 `apis ↔ identity` 双环（改为 token 注入）；消除 `messageGrouping → toolRegistry` 倒挂；按提案拆分 SessionWorkspace，把 7 个机制问题补进提案清单，其中审批单例与轮询领取会影响目标架构形状。
3. **P2/P3**：antd 按需引入；shiki/hljs 收敛为一个；`extensions.less` 全局引入一次；pages 层大页面下沉 modules；TS 扩到 model 层；router meta 统一。

## 边界

本摘要不能替代源码、测试、构建产物或决策记录；每项是否完成以语义 Owner、负向测试和独立 Review 为准。
