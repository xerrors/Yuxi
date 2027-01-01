# 文档导入与查询 API

Yuxi 的知识库有三类对外入口：管理员用 `/api/knowledge/*` 维护文档，集成方用 `/api/v1/knowledge/tools` 只读查询，外部 MCP 客户端用 `/api/mcp` 调用同一组只读工具（见[知识库 MCP 接入](./knowledge-mcp.md)）。本页说明前两类；运行机制见[知识库机制](../mechanisms/knowledge-base.md)，图谱运维见[知识图谱](./knowledge-base-graph.md)。

前置条件：实例已开启 Knowledge，关闭后路由不注册，请求返回 `404`。导入需要管理员角色，只读查询需要登录 JWT 或 `knowledge`、`full` 级 API Key；完整 Schema 以 `<base-url>/docs` 的 OpenAPI 为准。

## 选哪个入口

| 要做的事 | 入口 | 身份 |
| --- | --- | --- |
| 上传、解析、索引、删除文档 | `/api/knowledge/*` | 管理员角色，且有目标知识库的管理权限 |
| 读配置、文件列表和原件 | `/api/knowledge/*` | 管理员角色，且有目标知识库的读取权限 |
| 列出可见知识库 | `GET /api/knowledge/knowledge-bases/accessible` | 已绑定部门的登录用户 |
| 检索、按行读原文、按文件名找文件 | `/api/v1/knowledge/tools` | 登录 JWT，或 `knowledge`、`full` Key |

除 `/accessible` 外，`/api/knowledge/*` 先要求 `admin` 或 `superadmin` 角色，再校验知识库权限。

## 身份与权限

`share_config` 使用 version 2，分别保存 `read_scope` 和 `manage_scope`，`access_level` 可以是 `global`、`department` 或 `user`，遵循[资源权限的同类型子集规则](../mechanisms/resource-permissions.md#共享资源)。管理范围超出读取范围、缺少 version 2 或读取范围为空返回 `400`；读到非法配置时后端记录日志并拒绝访问。不传 `share_config` 时读取范围是 `global`，管理范围为空。`superadmin` 和拥有该库的 `admin` 可读可管。其他 `admin` 命中读取范围可读，同时命中读取与管理范围才可管。`user` 只在命中读取范围时可读。权限不足返回 `403`，知识库不存在返回 `404`；最终授权在后端执行，前端和 Agent 配置只缩小可见范围。

API Key 沿用绑定用户的角色和知识库权限：`full` Key 要求绑定用户是 `admin` 或 `superadmin` 且命中该知识库范围，`knowledge` Key 调用管理接口返回 `403`，只能访问五个工具路径和 `/api/mcp`，见[API Key 接入](./api-key-integration.md#权限级别决定可调用的路径)。查询入口按凭据绑定的用户重新解析可见知识库，调用方不能指定别人的身份：凭据缺失或无效返回 `401`，Key 级别不覆盖该路径返回 `403`，用户未绑定部门返回 `400`。

## 导入文档

### 上传原件到暂存区

```http
POST /api/knowledge/files/upload?kb_id=<kb-id>
```

multipart 字段为 `file`，要求管理员身份，带 `kb_id` 时还要有该知识库的管理权限。单文件上限 100 MiB，不支持的扩展名返回 `400`，可用扩展名由 `GET /api/knowledge/files/supported-types` 返回。响应包含 `file_path`、`content_hash`、`size` 和 `filename`，后续导入用 `file_path` 作对象地址、`content_hash` 作内容指纹。

### 一体化导入

```http
POST /api/knowledge/knowledge-bases/{kb_id}/documents
Authorization: Bearer <admin-jwt-or-full-api-key>
Content-Type: application/json

{
  "items": ["<minio-file-url>"],
  "params": {"content_hashes": {"<minio-file-url>": "<content-hash>"}, "auto_index": true}
}
```

`items` 必须是暂存区里的 MinIO 地址，路径在 `{kb_id}/upload/` 或 `unknown/upload/` 下，每个对象都要在 `params.content_hashes` 给出指纹；`params` 必填，`import_id` 可选，`params.content_type` 只能是 `file`。`params.source_paths` 的键是本次 `items` 里的地址，值是还原目录结构用的相对来源路径，单个对象可用 `params.source_path`；引用本次之外的对象、路径不是相对路径或层级过深返回 `422`。

失败状态：知识库不存在返回 `404`，只支持检索时返回 `400`；`items` 为空、含空字符串或非 MinIO 地址，`params` 或 `content_hashes` 不是对象，对象缺少指纹，`content_type` 不是 `file` 返回 `400`；超过 500 个或重复对象、对象不在本知识库暂存区、内容与指纹不一致、`import_id` 超过 128 个字符返回 `422`；相同 `import_id` 配不同请求，或新的导入登记与同库写任务冲突时返回 `409`。

响应包含 `import_id`、`status`、`items`、`failed_items`、`added` 和 `failed`，`added` 与 `failed` 是两个数组的长度；`items` 每项带 `index`、`item`、`file_id`、`status` 和 `file_meta`，`failed_items` 每项带 `index`、`item`、`status`、`error` 和 `code`，`error` 是可公开的领域消息。存在待处理文件时响应还带 `job_id`，`status` 为 `queued`，是否全部成功看 `failed`；没有待处理文件时不登记作业，`status` 是 `success`、`partial_failed` 或 `failed`。

`import_id` 按操作者隔离：相同标识配相同请求重放时返回已保存的响应，配不同请求返回 `409`，不传时由服务按 `items` 生成。重放不重新校验原件，也不补跑 `failed_items`，文件删除后仍返回原响应，要重试失败项需换新的 `import_id`。内容指纹、大小和解析器都相同的未删除文件会被复用并返回已有 `file_id`。

### 分步导入

1. 上传原件，保存 `file_path`、`content_hash` 和 `size`。
2. `POST /api/knowledge/knowledge-bases/{kb_id}/documents/add`，请求体 `{"items":["<file_path>"],"params":{"content_hashes":{"<file_path>":"<content-hash>"}}}`：只创建文件记录，不解析、不索引、不登记作业，校验和任务冲突规则与一体化入口相同。
3. `POST /api/knowledge/knowledge-bases/{kb_id}/documents/parse`，请求体是文件 ID 数组或 `{"file_ids":[...],"params":{...}}`，完成后回读文件状态确认是 `parsed`。
4. `POST /api/knowledge/knowledge-bases/{kb_id}/documents/index`，请求体含 `file_ids` 和可选 `params`，完成后回读文件状态确认是 `indexed`。

`parse` 和 `index` 单次最多 1000 个文件 ID，超出返回 `400`，都会登记作业并返回 `job_id`。同库有排队或执行中的写任务时返回 `409`。

`/documents/parse-pending` 处理 `uploaded` 文件，`/documents/index-pending` 处理 `parsed` 和 `error_indexing` 文件。没有待处理文件时返回 `queued_count: 0`，不登记作业。只有同一账号用相同参数重复提交同一种待处理任务，且原作业尚未请求取消，才能复用该作业。

`GET /api/background-jobs/{job_id}` 要求管理员身份，`success` 只表示 worker 已完成编排，最终结论按[知识库机制](../mechanisms/knowledge-base.md#文档状态机)回读文件状态。`chunk_preset_id` 取值来自 `GET /api/knowledge/chunk-presets`，未知值或非字符串返回 `400` 且不登记作业。`POST /api/knowledge/files/fetch-url` 经 URL 白名单校验后返回 `file_path`、`content_hash`、`size` 和 `final_url`，白名单与 SSRF 防护见[文档处理与 OCR](./document-processing.md#从-url-导入网页)；`content_type=url` 直接传给文档导入接口会返回 `400`。

### 重新解析或修改正文

以下路径以 `/api/knowledge/knowledge-bases/{kb_id}/documents/{doc_id}` 为前缀。两种操作都需要管理权限。

- 重新解析原件用 `POST /reparse`，可在请求体的 `params` 中指定解析参数。
- 修改正文用 `GET /markdown` 读取正文 `content`、修订号 `revision` 和该修订的索引状态 `has_active_chunks`。若值为 `true`，请让用户确认保存会移除索引并暂停已有图谱。用 `POST /markdown` 提交新正文 `content` 和原修订号 `expected_revision`。修订冲突返回 `409`，请保留草稿，重新读取正文和索引状态后再确认。

两个 POST 接口都返回 `job_id`。新版发布前，旧正文和原索引仍可用。任务成功后文件回到 `parsed`，请重新入库。若图谱已暂停，请管理员[重建全库图谱](./knowledge-base-graph.md#构建知识图谱)。

### 删除文件

删除文件或文件夹都用 `DELETE /api/knowledge/knowledge-bases/{kb_id}/documents/batch`。删除无法撤销。删除已有分块会暂停该库的现有图谱，需管理员[重建全库图谱](./knowledge-base-graph.md#构建知识图谱)。

用 `GET /api/knowledge/knowledge-bases/{kb_id}/documents` 读取文件列表。请从每个目标复制以下四个字段，放入 `targets`。根目录下的文件须显式传 `parent_id: null`，子目录下填直属父目录 ID。

```json
{"targets":[{"file_id":"<file-id>","filename":"周报.md","parent_id":null,"is_folder":false}]}
```

一次提交同一目录的 1 至 500 份文件，或单独提交一个文件夹（`is_folder: true`）。删除文件夹会删除提交时的整棵子树。`deleted_count` 只统计提交的目标，文件夹计为 1。`stats` 返回删除后的知识库统计。

旧版文件 ID 数组、缺少字段、重复目标或跨目录提交返回 `422`。旧版单删路径 `DELETE /api/knowledge/knowledge-bases/{kb_id}/documents/{doc_id}` 返回 `405`。目标变化、文件正在处理或同库有写任务时返回 `409`，整批不删除。请刷新列表后重新确认。详见[删除与外部清理](../mechanisms/knowledge-base.md#删除与外部清理)。

## 外部查询接口

五个只读工具位于 `/api/v1/knowledge/tools`，与 Agent 工具和 CLI 共用 `yuxi.modules.knowledge.services.tools`。

| 方法 | 路径 | 请求体 | 结果 |
| --- | --- | --- | --- |
| `GET` | `/list_kbs` | 无 | 可见知识库数组，每项含 `kb_id`、`name`、`description` |
| `POST` | `/query_kb` | `kb_id`、`query_text`，可选 `file_name` | `kb_id` 与 `results` |
| `POST` | `/open_kb_document` | `kb_id`、`file_id`，可选 `line`、`offset`、`window_size` | 带行号的正文窗口 |
| `POST` | `/find_kb_document` | `kb_id`、`file_id`、`patterns`，可选 `use_regex`、`case_sensitive`、`max_windows`、`window_size` | `match_mode`、`total_matches` 和 `windows` |
| `POST` | `/search_file` | `kb_id`、`kb_name`、`query` 至少一个，可选 `offset`、`limit` | `files`、`total`、`offset`、`limit`、`has_more` |

默认值与范围：`open_kb_document` 的 `line` 不小于 1 且优先于 `offset`，`offset` 不小于 0，`window_size` 默认 1800、范围 1–2000；`find_kb_document` 的 `use_regex`、`case_sensitive` 默认 `false`，`max_windows` 默认 5、范围 1–20，`window_size` 默认 80、范围 1–200；`search_file` 的 `offset` 默认 0，`limit` 默认 300、范围 1–5000。

- `search_file` 的 `query` 只匹配文件名，指定知识库时可以不带查询词直接列出文件，同时传 `kb_id` 和 `kb_name` 时两者都要匹配。
- `open_kb_document` 返回 `start_line`、`end_line`、`total_lines`、`offset`、`window_size`、`has_more_before`、`has_more_after` 和 `next_offset`，长文用 `next_offset` 继续并省略 `line`，窗口受字节上限约束，可能短于请求行数。`find_kb_document` 默认按字面关键词匹配且不区分大小写，`use_regex=true` 才用正则，无效正则返回 `400`。每条检索结果包含 `id`、`kb_id`、`file_id`、`content` 和 `metadata`，分数、高亮和原文行号在 `metadata` 中。

| 状态 | 含义 |
| --- | --- |
| `401` | 缺少或无效凭据 |
| `403` | Key 的权限级别不覆盖该路径 |
| `400` | 业务条件不满足，例如缺少查询词或 pattern、知识库不支持文件操作、无效正则、文件还没有解析后的正文 |
| `404` | 知识库或文件不存在、当前不可见 |
| `422` | 请求体字段缺失、类型不符或数值越界 |
| `413` | 单行超过正文窗口字节上限 |

原件下载用 `GET /api/knowledge/knowledge-bases/{kb_id}/documents/{doc_id}/download`，沿用管理员角色和读取权限校验。Dify 和 Notion 只支持 `query_kb`，飞书还支持 `open_kb_document`，其余工具对它们返回 `400`。

## 飞书只读连接配置

管理员新建知识库时选择“飞书”，`kb_type` 为 `feishu`，`additional_params` 填 `feishu_user_token` 与 `feishu_space_id`，不需要嵌入模型。空间 ID 是飞书知识库设置页面 URL 中的数字标识，非数字会被拒绝；token 不能包含空白字符，需要 `wiki:wiki:readonly`、`docx:document:readonly` 权限，且其代表的用户可阅读目标知识库和文档。共享权限决定哪些 Yuxi 用户可以使用此连接；配置响应省略 token，更新时不提交 token 则保留原值，过期后在知识库“配置”中填入新 token。参考[飞书 Wiki 搜索](https://open.feishu.cn/document/server-docs/docs/wiki-v2/search_wiki)和[新版文档正文接口](https://open.feishu.cn/document/server-docs/docs/docs/docx-v1/document/raw_content)。

搜索关键词 1–50 个字符，超出返回 `400`；`final_top_k` 返回 1–50 篇文档，默认 10。结果 `content` 是文档标题，`metadata.result_type` 为 `document`，`file_id` 是 Wiki 节点标识，可交给 `open_kb_document` 按行分页读取实时正文，不含图片和附件。跨空间、快捷方式和非 Docx 类型读取会被拒绝；资源被删除、撤权或 token 失效后阅读报错，已有搜索结果不构成访问授权；飞书侧请求失败返回 `502`。能力边界见[知识库机制](../mechanisms/knowledge-base.md#能力边界)。

## Milvus 文本检索参数

公共 `query_kb` 使用知识库保存的默认检索配置，只接受 `file_name` 过滤。有管理权限的调用方用 `PUT /api/knowledge/knowledge-bases/{kb_id}/query-params` 保存默认值，接口按字段合并保存且不校验类型，`GET` 同一路径返回参数声明并把已保存的值填进 `default`。管理侧 `POST /query-test` 和 `POST /query` 省略 `meta` 或传 `{}` 时使用保存的配置；显式传入非空 `meta` 是单次覆盖，按键的声明校验类型和范围，`file_ids` 还要属于目标知识库，且不修改保存的配置。

```json
{
  "search_mode": "hybrid",
  "required_terms": "Milvus",
  "excluded_terms": "legacy",
  "exact_phrase": "vector database",
  "highlight_results": true
}
```

`search_mode` 支持 `vector`、`keyword`、`hybrid`，默认 `vector`，三个文本条件默认为空字符串。必含与排除条件以空白分隔，每个词项用 `TEXT_MATCH` 判断，完整短语用不允许间隔词项的 `PHRASE_MATCH` 判断，三者与 `file_name`、`file_ids` 一起组成过滤表达式；正文字段使用 Milvus 中文 analyzer，词项过滤按分词结果判断，不等同于字面子串搜索。

`highlight_results` 默认为 `true`，设为 `false` 时不返回 `highlights`；外部结果在 `results[i].metadata.highlights` 返回 `{"text":"命中词","matched":true}` 形式的文字段数组，排除词不高亮。`metadata.score_type` 标识 `cosine`、`bm25`、`hybrid` 或图谱融合的 `fusion`，`metadata.score` 是该类型的分数，`metadata.rerank_score` 是可选的重排分数；只有纯向量检索按 `similarity_threshold` 过滤，重排调用失败时按原分数排序并记录日志，不中断检索。

`meta` 含未知键、类型不符、超出范围或 `file_ids` 不属于该知识库时，`query-test` 与公共工具返回 `422`；保存的配置非法时 `query-test` 返回 `400`、`/query` 返回 `500`；执行失败都返回 `500`，失败不会当作空结果返回。`file_name` 不超过 200 个字符，`file_ids` 最多 10000 个且标识不含空白、长度不超过 64，其他字符串参数不超过 500 个字符。片段的 `metadata` 带 `chunk_index`、`start_line` 和 `end_line`，行号从 1 开始且包含首尾行，历史未重新索引的片段为 `null`；行号来源见[知识库存储机制](../mechanisms/knowledge-base.md#各存储负责什么)。

## 验证

修改导入、权限或查询接口时运行真实 HTTP integration，并从 PostgreSQL、MinIO、Milvus 或 Neo4j 回读最终结果：[知识库 HTTP integration](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/api/test_knowledge_router.py)、[Public 工具 integration](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/api/test_public_knowledge_tools.py)。
