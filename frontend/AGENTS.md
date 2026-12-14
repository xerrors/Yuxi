# Frontend 约定

先读[根约定](../AGENTS.md)。界面设计、交互和响应式布局见[界面设计指南](../docs/develop-guides/design.md)。

- API 调用统一放在 `src/apis`；组件不直接拼接普通 HTTP 请求。
- 跨模块导入只使用 `@/modules/<domain>`（模型/用例）或 `@/modules/<domain>/ui/**.vue`（组件）；不得直达 `model/` 或其他内部路径。
- 前端控制界面和导航，后端负责授权。
- 复用[基础色卡](src/assets/css/base.css)、[深色色卡](src/assets/css/base.dark.css)的变量和 `@lucide/vue`。不为一次性视觉需求引入新依赖。
- 先查[共享组件](src/shared/ui/)。通用控件的外观见[主题配置](src/shared/model/theme.js)和[共享样式](src/assets/css/antd.less)。
- 保留加载、空状态、错误与断线恢复行为。界面最终结果以服务端持久化的状态为准。
- 自动化测试只覆盖关键行为和必要的异常路径，同一问题只留一个代表用例。测试验证操作结果，不对界面文案、类名或 DOM 层级做断言。视觉模型查看真实页面截图，检查布局、样式和元素是否正常显示。
- `pnpm run lint:check` 只检查，`pnpm run lint` 才允许本地自动修复。

本地检查和 CI 分工见[测试规范](../docs/develop-guides/testing-guidelines.md#本地验证与-ci)。界面行为在真实页面核对，是否需要浏览器用例见[覆盖取舍](../docs/develop-guides/testing-guidelines.md#覆盖取舍)。布局和断点按[桌面适配范围](../docs/develop-guides/contributing.md#桌面适配范围)检查。
