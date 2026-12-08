# Cube 原生浏览器窗口与共享操作

状态：implemented
类型：architecture
Owner：docker/cube/browser_runtime.py

## 问题

Cube 已提供 Chromium。由 aBridge 客户端启动和授权人工观看，会让仅使用 Cube 的部署无法操作浏览器，也会在 aBridge 故障时中断已经运行的 Chromium 观看。

## 决策

### 实现方案

标准 Cube 模板使用专用账号和私有 Profile 运行 Chromium。显式启动使用唯一的 Profile 锁。Yuxi 从 PostgreSQL 解析当前用户的 VM，通过固定的 Cube 私有程序启动、观看及控制。键鼠权限属于当前 viewer 连接。断开或替换连接时清除输入和按下状态。

可选的 aBridge 适配模板将受信发行物的扩展和绑定逻辑交给原生 supervisor；首次启用扩展时用原 Profile 重启 Chromium。aBridge 保留它自己的设备授权和 Agent 工具链。插件的接管工具可以在 aBridge 连接器不可用时加载。普通人工输入与自动化可同时发生。Agent 主动请求人工操作时，[Yuxi 的等待点](2026-12-08-app-browser-takeover.md)暂停该任务，交还时停用该链接的键鼠后恢复原 Turn。

## 替代方案

可为人工操作单独启动 Chromium，但 Agent 会丢失同一个标签与登录状态。全局冻结 aBridge 操作会把人工输入重新绑定到可选插件。

## 后果

基础启动和观看部署要求使用含原生组件的 Cube 模板。用户和 Agent 共用同一个窗口时，可能改变对方正在操作的页面。Agent 应重新观察，再决定下一步。

## 验证

- 真实 HTTP、WebSocket 和 PostgreSQL 用例在 aBridge 调用被禁用时验证启动、输入、链接兑换和交还后恢复原检查点。
- 来宾协议测试在没有扩展或 aBridge 凭据的情况下回读 VNC 按键及交还是否释放按下状态。
