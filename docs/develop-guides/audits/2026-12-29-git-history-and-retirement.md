# 架构沿革与历史代码清理

2026 年 12 月 29 日，审计基准为 [`7ed544c52`](https://github.com/xerrors/Yuxi/commit/7ed544c5226a699a29b3b368948767447baf7cc2)。核对范围包括主线可达的 3,237 个提交、51 个标签和 345 个已合并 PR。部分 PR 只进入过旧分支，判断一段代码能否删除，还要查调用方、历史数据和失败用例。

## 哪些设计要保留

| 设计沿革 | 删掉会怎样 |
| --- | --- |
| [#492](https://github.com/xerrors/Yuxi/pull/492) 将业务数据迁入 PostgreSQL，[#915](https://github.com/xerrors/Yuxi/pull/915) 让 API 和 worker 共用图检查点，[#1181](https://github.com/xerrors/Yuxi/pull/1181) 简化历史读取 | 检查点负责恢复执行，业务记录负责展示历史。两者合并会让[检查点裁剪](../decisions/implemented/2026-11-17-checkpoint-retention-governance.md)影响历史会话。旧 SQLite 检查点的写锁方案已退出，单测仍用 SQLite |
| [#852](https://github.com/xerrors/Yuxi/pull/852) 统一输入来源，[接收与消费分离](https://github.com/xerrors/Yuxi/commit/c373d229827a6a25f38eb54970666b73a50039cb) 让用户可以撤回排队中的输入 | 每次普通输入各有 Input 和 Receipt。若用正式消息去重，消费前的重试查不到回执。最终答案只取 `result_run_id` 指定的顶层 Run，避免误用子任务结果。见[输入队列](../../mechanisms/agent-request-queue.md) |
| [#1065](https://github.com/xerrors/Yuxi/pull/1065) 分开写入分块与向量，[#1216](https://github.com/xerrors/Yuxi/pull/1216) 验证了残留向量的影响 | 同代已删除文件仍可能占满召回名额。查询前要限定[活动文件](../decisions/implemented/2026-12-01-milvus-generation-parameters.md)，返回前还要复核来源。只做后一步会漏掉有效文档 |
| [#1081](https://github.com/xerrors/Yuxi/pull/1081) 区分全部、空列表和指定资源，[#1193](https://github.com/xerrors/Yuxi/pull/1193) 将专用连接交给插件 | 把空列表当成全部会放开已禁用的工具。用户打开原文时，后端仍要核对[用户权限与会话选库](../../mechanisms/mcp.md)，防止撤权后读到正文 |
| [#969](https://github.com/xerrors/Yuxi/pull/969) 引入持久工作目录，[#1225](https://github.com/xerrors/Yuxi/pull/1225) 将命令交给独立 Runner | 命令可以跨轮运行。若在 Run 结束时回收整个[执行环境](../../mechanisms/sandbox.md)，下一轮无法继续等待命令或读取输出 |

**旧数据仍需兼容。** 试删 `runtime_cleanup_pending` 检查后，旧 Run 尚未清理，接续 Run 就取得了执行权。旧导入任务的 `files` 和新任务的 `file_ids` 共用处理器版本 2，不能凭版本号删掉旧格式。[#1135](https://github.com/xerrors/Yuxi/pull/1135) 停用了 `install_skill` 工具，旧对话仍需展示安装结果。退役这些入口前要核实存量记录和旧客户端。

## 清理了什么

- [插件接手运行依赖](https://github.com/xerrors/Yuxi/commit/7f879457fda99bfd3e1ef60a5dee30ac1b3f3f7d) 后，保存 Skill 无需再读一次 `SKILL.md` 计算无人读取的 `root_revision`。单文件冲突、整包校验、发布快照和回滚仍保留。
- 删除三个内部形参，分别是智能体定义提交的 `user`、轮次事件的 `adapter` 和图检索权重计算的 `kb_id`。调用方仍检查操作者权限、事件归属和知识库范围。
- 引用阅读已迁到只读阅读器，文件管理弹窗删除 `referenceSource`。目录图标取消六种闲置变体，统计卡删除点击入口，Markdown 预览删除无人调用的字符串包装函数。
- [#1235](https://github.com/xerrors/Yuxi/pull/1235) 合并测试后，部分数据准备代码失去调用方。首批删除 580 行辅助代码，九个文件的 48 个测试函数及其装饰器保持不变。运行结算和对象回读等测试专用操作归入测试目录。

后续复查合并了重复的文件读取、数据库查询和前端目录请求。双库对照使用 PostgreSQL、Milvus、Neo4j 和固定向量。每种模式各查两个库。向量检索和混合检索各需 2 次嵌入调用，原来各需 6 次。关键词检索从 4 次降至 2 次。两库都只返回本库的有效正文。实验未测外部模型的耗时或费用。

## 四个故障与回归用例

| 原故障 | 修复后核对的结果 |
| --- | --- |
| 关闭知识库后，200 条暂停作业占满补发名额，首次投递失败的脚本检查一直等不到执行 | 补发查询先排除暂停的类型和版本，再限制条数。[暂停作业仍可取消](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_background_job_repository.py)，[脚本检查只领取一次，下一次计划可触发](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_scheduled_task_plans.py) |
| 普通读者点击搜索结果，管理接口返回 403 | [浏览器测试](https://github.com/xerrors/Yuxi/blob/main/frontend/test/browser/knowledgeFileReading.js) 核对只读正文。撤销共享后重新打开，服务端拒绝读取，页面清除旧正文 |
| 打开和查找文档的卡片显示原始 JSON | 两张卡片共用解析逻辑。[渲染测试](https://github.com/xerrors/Yuxi/blob/main/frontend/test/unit/toolRendering.test.js) 核对正文行、残缺结果和多段错误提示 |
| 版本脚本把已发布的候选标签链接改成新版本 | [升版测试](https://github.com/xerrors/Yuxi/blob/main/scripts/ci/test_bump_version.py) 核对构建版本更新和同一行的多个历史链接。旧链接文字与目标保持原样 |

## 验证范围

**Passed**　分轮回归覆盖后端单测、集成和端到端测试，前端单测及浏览器交互，命令行和发布脚本。浏览器用例使用测试账号与回放数据。知识库开关两种配置的 OpenAPI 对照中，路径、字段类型和必填项保持一致。

**Not run**　测试环境缺少 Cube、企业 MCP、设备、飞书或真实模型，52 条后端用例未执行。演示客户端另有 1 条局域网用例未执行。ModelScope 两个包的附件请求返回 403，未能验证四个包全部安装成功。
