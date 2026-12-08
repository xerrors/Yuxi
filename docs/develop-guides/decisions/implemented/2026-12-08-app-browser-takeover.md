# APP 终端用户接管托管浏览器

状态：implemented
类型：feature
Owner：backend/yuxi/modules/extensions/plugins/abridge/takeover.py

## 问题

通过 APP Key 执行的任务可能需要终端用户登录网站或填写信息。APP 已拥有终端用户登录会话，而托管浏览器、Run 和等待点由 Yuxi 管理。

## 决策

### 实现方案

aBridge 插件工具 `request_browser_takeover` 生成 LangGraph 中断。Run 收敛事务在 PostgreSQL Turn 的等待点保存五分钟期限和当前 Cube 实例。Public Session 的等待事件及快照投影同一个无票据 URL。APP 后端确认点击者后，使用 App Key 和同一终端用户 ID 请求授权 URL。票据按用途和等待点派生，使同一确认重试得到一致结果。

接管页面显式 POST 兑换票据，事务在每用户锁和当前 Turn 锁内登记浏览器证明的摘要。同一证明可以重试确认，另一浏览器不能再次兑换。观看和控制复用已有 Cube 网关，重新核对 APP 凭据、终端身份、Cube 实例和接管连接。点击交还先确认来宾已撤销这个连接的人工输入，再通过现有恢复事务消费等待点并投递同一个 Turn 的恢复 Run。来宾确认与任务恢复之间断线时，接管页凭原浏览器证明重试，已提交的恢复返回原结果。

## 替代方案

将控制票据直接放入工具结果会让复制到日志或消息的链接自行授予权限。由外部 APP 独立驱动恢复会要求接入方理解来宾交还和 Run 重试的时序。

## 后果

APP 后端负责在发出授权请求前确认其登录会话对应的终端用户。未兑换链接过期后仍保留等待点，APP 可以取消原 Turn。查看和控制要求当前已有匹配的 Cube 实例和正在运行的原生 Chromium。集成入口见 [Agents Public API](../../../advanced/agents-public-api.md#请求终端用户接管托管浏览器)。

## 验证

- `test/integration/api/test_browser_view.py` 以有效和错误的终端身份请求链接，验证过期、并发兑换和旧连接拒绝。回读 PostgreSQL 中的原 Turn 和恢复 Run，再从持久检查点恢复工具。
