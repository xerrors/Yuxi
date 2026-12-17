# 使用命令行工具

`@xerrors/yuxi` 是 Yuxi 的 npm 命令行客户端，要求 Node.js 22 或更高版本。它通过 Public v1 读取智能体、创建和继续对话、发送附件与图片、查询知识库，并保存多个远程实例。

## 安装

从仓库根目录构建并安装本地包。`npm test` 先构建再运行 `test/*.test.js`，`npm pack` 重新构建并打包：

```bash
cd packages/yuxi-cli
npm ci
npm test
npm pack
npm install --global ./xerrors-yuxi-0.1.0.tgz
yuxi --version
```

维护者发布到 npm 后，也可以使用 `npm install --global @xerrors/yuxi` 安装，或用 `npx @xerrors/yuxi --help` 临时运行。包的构建与发布规则见[版本发布流程](../develop-guides/contributing.md#候选版本与正式发布)。

## 连接实例

保存实例入口地址，再选择当前实例：

```bash
yuxi remote add production https://example.com
yuxi remote use production
yuxi remote list
yuxi remote ping
```

`remote add` 规范化地址：省略协议时按 `http` 补全，只接受 `http` 和 `https`，去掉末尾的 `/` 和 `/api`。CLI 在地址后派生 `/api`，所以填写入口地址，不要填写具体接口地址。同名实例的地址不变时保留登录凭据，地址变化会清除凭据，需要重新登录。

配置保存在 `~/.yuxi/config.json`，API Key 以明文保存，POSIX 系统上目录权限为 `0700`、文件权限为 `0600`。没有这个文件时，CLI 使用名为 `local` 的实例，地址是 `http://localhost:5173`。

## 登录 {#登录和退出}

浏览器登录使用当前实例。CLI 先读取服务端的 discovery，再创建授权会话：

```bash
yuxi login
```

终端打印授权码和浏览器授权地址，并尝试打开浏览器；无法自动打开时使用 `yuxi login --no-open`，手动打开终端输出的地址。在浏览器中登录 Yuxi 并确认授权后，CLI 保存 API Key。授权会话 10 分钟内有效，CLI 每 2 秒轮询一次，过期或超时会报错。服务端为这次登录创建名为 `Yuxi CLI`、权限为 `full` 的 Key，没有过期时间。

生产环境使用 HTTPS，保护本地配置文件，不将密钥、配置或授权码放进仓库与公开日志。

## 在终端对话

先确认可用智能体，再启动对话：

```bash
yuxi agent list
yuxi agent show default-chatbot
yuxi chat --agent default-chatbot
```

`chat` 每次启动新建一个 Session，打印 `Thread: <id>`，默认智能体是 `default-chatbot`。在 `> ` 后输入文本，回复逐段显示并保留换行，结束后出现新的提示符；空行会被跳过。

```text
> 请分两行回复，第一行写甲，第二行写乙。
甲
乙
> /exit
```

`/exit`、`/quit` 或结束输入（Ctrl+D）退出，Thread 历史保留在服务端。

本轮结果决定下一步：

| Turn 状态 | CLI 行为 |
| --- | --- |
| `completed` | 输出正文，回到 `> ` 继续 |
| `failed`、`cancelled` | 报错，退出码为 1 |
| `requires_action` | 提示到 Yuxi 网页继续，结束 `chat`，退出码为 0 |

任何结束方式下这一轮都留在服务端，用打印的 Thread ID 回到服务端查它的状态。交互式 `chat` 只接收文本，附件和图片通过 `thread send` 提交。

## 继续对话和查看 Thread

`thread` 命令操作 Public API 的 Session，参数 `<thread-id>` 就是这个 Session ID，也就是 `chat` 打印的 Thread ID，用它读取状态、历史，或提交后续消息。

```bash
yuxi thread list --agent default-chatbot
# THREAD_ID 填 chat 打印的 Thread ID，或上面输出里的 data[].id
THREAD_ID="thread-id"
yuxi thread show "$THREAD_ID"
yuxi thread history "$THREAD_ID"
yuxi thread send "$THREAD_ID" "继续解释第二点"
```

`thread send` 先在标准错误输出 `Idempotency-Key: <key>`，再提交并输出 Input 回执。回执只证明服务端已经接收，不表示运行完成。消息按 follow-up 进入队列，不打断正在运行的 Turn；Thread 正在等待用户回答或审批时，提交返回 `409`。

## 退出登录

退出当前实例：

```bash
yuxi logout
```

浏览器登录创建的 Key 会在退出时撤销，导入的 Key 只清除本地凭据。撤销失败时命令报错，本地凭据保留，可以重试或改用 `yuxi logout --local-only`；要保留浏览器创建的 Key 时也使用 `--local-only`。

## 能力边界 {#第一阶段的边界}

当前 npm CLI 不包含以下能力：

- Agent eval、Langfuse Dataset experiment；
- 知识库上传、解析、索引和管理；
- MCP、Skill、模型和系统配置管理；
- 工具审批和等待点恢复；
- Session 归档、改标题，以及取消排队输入或运行中的 Turn。

管理能力和等待交互请使用 Web 界面或对应后端接口。完整智能体评估需要调用方自己用公开 API 构建，见[智能体评估](../agents/agent-evaluation.md)。

## 排查

命令失败时，CLI 在标准错误输出 `错误: <原因>`，退出码为 1。除事件流外，单次请求 30 秒超时。

`chat` 非零退出或以 `requires_action` 结束时，用打印的 Thread ID 执行 `thread show`、`thread history`、`thread turn`，并结合服务端日志检查持久状态；不要只依据终端最后一行判断 Turn 结果。
