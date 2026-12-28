# 知识图谱

知识图谱只支持 Milvus 知识库。这一页说明图谱何时可用、如何构建与确认完成，以及失败后从哪里定位。

## 图谱什么时候可用

图谱可用需要同时满足：知识库类型是 `milvus`；文件已有入库分块，只完成解析的文件不参与构建；抽取配置已保存；当前账号有管理权限，且 Neo4j 和 Milvus 可访问，Neo4j 连接失败时 worker 不启动。其他类型调用状态、构建、清除和重置返回 400，图谱查询返回 404，修复向量索引的任务在执行时失败。

文件重新解析、重新入库或被删除时，Yuxi 先撤销该文件在 Neo4j 和 Milvus 的图谱贡献，对应 chunk 回到待构建，需要重新构建。

## 配置抽取器

在知识库详情的“知识图谱”页签保存抽取配置，保存即锁定。当前只有 `llm` 抽取器，类型保存后不能改，改类型返回 409；其余选项可改，非法值返回 400。`model_spec` 必填，`schema` 可留空，`concurrency_count` 为 1 到 1000（默认 50），`timeout_seconds` 大于 0 且不超过 600（默认 60），`model_params` 的顶层 `enable_thinking` 会被拒绝，需要写在 `extra_body` 里。不接受自定义 Prompt，约束用 `schema` 表达。

改配置只影响之后的构建。重新构建会复用 chunk 已保存的抽取结果，所以换模型或 Schema 之后要让旧内容重算，必须先重置并清空抽取结果。

## 构建知识图谱

全库构建处理该知识库所有待构建的 chunk；单文件构建在图谱页签选中文件，或提交时带 `file_id`，文件必须属于该知识库、不是目录且已有分块，`file_id` 不是非空字符串时返回 400。抽取配置未锁定返回 400，知识库已有待执行或执行中的图谱作业、知识库正在撤销文档产物或目标文件有未完成的撤销时返回 409，文件不存在或不属于该知识库返回 404。

执行分三步：从 chunk 抽取实体和关系，写入 Neo4j 和 PostgreSQL 的图谱记录，再把实体和三元组嵌入后写入 Milvus 的图向量集合。chunk 的完成状态分两阶段：结构写入后标记 `graph_structure_indexed`，向量索引完成后标记 `graph_indexed`。

模型报告达到输出上限时，即使能从返回的正文解析出部分关系，Yuxi 也会将这次抽取判为失败，不保存残缺结果。单个 chunk 的抽取最多尝试 3 次，间隔 2 秒和 10 秒，仍失败时记录尝试次数和错误。

## 判断构建是否完成

`GET /api/knowledge/knowledge-bases/{kb_id}/graph-build/status` 返回整库计数：`total_chunks`、`pending_chunks`、`structured_chunks`、`indexed_chunks`，抽取状态计数 `extraction_counts`，图向量状态计数 `vector_counts`，以及实体数、关系数和抽取配置的锁定状态。

`build_job_status` 取该知识库最近一次 `knowledge_graph_index` 作业，不看结果，构建、清除单文件图谱和修复向量索引都登记为这种作业，没有作业或状态未知时为空。`pending`、`running` 带当前进度，`success` 显示 `completed` 和进度 100，`failed`、`cancelled` 显示 `failed` 和进度 0。作业成功只说明编排跑完：全库构建留下抽取失败的 chunk 仍可能成功，让作业失败的是写入失败、向量失败，以及既没完成也没标记为抽取失败的 chunk；单文件构建只要有抽取失败就失败。图谱是否可用要看下面的计数，不能只看这个字段。

确认构建完成要同时满足：`pending_chunks` 为 0，`extraction_counts.failed` 为 0，`vector_counts.failed` 为 0。

## 失败和修复

定位时先看后台任务的最终状态和错误：执行超时、worker 中断或租约过期会把作业标记为 `failed`，并且不会自动重放，因为外部副作用的结果未知。再看抽取失败的 chunk：`knowledge_chunks.graph_extraction_details` 的 `status` 为 `failed`，并记录 `attempt_count`、`last_error` 和 `last_attempt_at`；`failed-chunks` 接口最多返回 10 条样例。最后分别回读 PostgreSQL、Neo4j 和 Milvus，不要从作业状态推断三者一致。

作业接口返回的错误是脱敏提示，原始错误在 `background_jobs` 表的 `error` 列和服务日志里；该表只保留最近 200 条终态记录。部署关闭 Knowledge 时图谱作业不会投递，一直停在 `pending`。

修复手段按影响从小到大。重新提交构建时，抽取失败的 chunk 会重新尝试，已有的抽取结果会复用，已完成的结构写入不会重跑。修复向量索引（`reconcile`）的 `mode=failed` 只重排失败和租约过期的在途记录，`mode=all_vectors` 丢弃图向量集合并重排全部，同时撤回 chunk 的 `graph_indexed`；两种模式都不重跑抽取，也不重写 Neo4j，只接受全库范围。重置（`reset`）删除该知识库在 Neo4j、PostgreSQL 和 Milvus 的图谱数据，chunk 回到待构建，chunk 本身和普通检索索引不动；范围是整库，不按文件或代次筛选，不可逆，有活动图谱作业或文档撤销时返回 409。`clear_extraction_result` 默认 `true`，为 `true` 时另外清空 `extraction_result`、`ent_ids`、`tags` 并把 `graph_extraction_details` 复位为 `pending`；`clear_config` 默认 `false`；界面上的“清空并重建图谱”两者都传 `true`，并解除抽取器类型锁定。保留抽取结果时，重建只重新写入，不再调用模型。

## 清除单个文件的图谱

文件列表的“清除图谱”提交一个后台任务：保留原件、Markdown、分块和普通检索，只移除该文件的抽取结果、图谱关联和图向量，之后可以重新构建。目录返回 400，文件正在处理返回 409，排队期间文件代次发生变化时返回 409。

## 查看图谱

查看图谱只需要读取权限，只读用户看不到配置和构建入口。`GET /api/graph/subgraph` 接受 `max_nodes`（1 到 1000）、`max_depth`（1 到 5，服务端封顶 3）、`exclude_chunk` 和 `file_id`，结果按 PostgreSQL 的可见范围过滤。图谱为空可能只是过滤的结果，不能据此判断从未构建过。

## 检索时使用图谱

图检索默认关闭。在知识库编辑弹窗的“检索配置”里打开“启用图检索”后，检索先用实体和三元组向量召回种子，连同已召回 chunk 的实体一起在 2 跳子图上做 PPR 排序，再按 RRF 与文本结果融合，融合结果的 `score_type` 是 `fusion`。图向量用知识库的嵌入模型生成，模型不可用时向量记录会失败，图向量集合还不存在时图召回返回空。图召回为空时不做融合，结果保持原有分数类型；失败时降级为空结果，主检索照常返回，失败原因写进日志。图召回的 chunk 仍受同一次检索的文件和代次过滤。

## 权限

查看图谱、读构建状态和失败样例、检索需要读取权限；保存抽取配置、提交构建、清除文件图谱、重置、修复向量索引和保存检索参数需要管理权限；`/api/graph/list` 需要管理员。界面隐藏按钮只影响呈现，接口在执行处再校验。

## API 入口

构建、清除、重置和修复向量索引是 `POST /api/knowledge/knowledge-bases/{kb_id}/graph-build/` 下的 `index`、`files/{file_id}/clear`、`reset`、`reconcile`，保存抽取配置是同前缀的 `config`，都需要管理权限；读取用同前缀的 `GET status`、`files/{file_id}/status`、`failed-chunks`，以及 `/api/graph/labels`、`/api/graph/stats` 和 `/api/graph/subgraph`。接口字段以部署实例的 Swagger 页面为准。
