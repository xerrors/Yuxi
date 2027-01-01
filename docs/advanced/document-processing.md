# 文档处理与 OCR

解析会生成一个完整目录，里面是 `document.md` 和它引用的图片，图片使用相对路径。知识库先把目录发布到 MinIO 再索引；聊天附件和 Agent 的 OCR 工具都在当前 Project Workdir 里准备解析目录。

## 支持的文件

- 文本：`.txt`、`.md`、`.html`、`.htm`、`.json`、`.csv`
- Office：`.docx`、`.pptx`、`.xls`、`.xlsx`
- PDF：`.pdf`
- 图片：`.jpg`、`.jpeg`、`.png`、`.bmp`、`.tiff`、`.tif`、`.webp`
- ZIP：压缩包内必须包含 UTF-8 编码的 `.md` 文件

图片必须启用 OCR，用 `disable` 解析会失败；PDF 的 `ocr_engine` 取 `disable` 时只读文本层，扫描版通常得不到内容。`.html`、`.htm` 默认复制正文引用的本地图片，图片缺失或路径越界整篇失败；没有随文件打包图片时，在解析请求的 `params` 里设 `html_text_only: true`，解析器把 `img` 换成原 HTML 的 `alt` 文本，该参数默认 `false` 且只对 HTML 生效。

ZIP 优先取 `full.md`，否则取按路径排序的第一个 `.md`。缺少 Markdown 文件即失败，正文文件存在但内容为空是合法空白结果。绝对路径、`..`、重复归档路径、符号链接和缺失图片都会拒绝整个结果，解析失败时回收输出目录。

## 从 URL 导入网页

超级管理员在“设置 → 安全设置 → 知识库 URL 导入 → 网页域名白名单”维护允许导入的域名，保存后对新的抓取请求生效，无需重启，清空并保存即关闭导入。页面未保存时沿用部署环境里的逗号列表，两处都未配置默认关闭；页面列表优先，显式空列表不会回退到环境变量：`YUXI_URL_WHITELIST=github.com,docs.example.com,*.wikipedia.org`。允许的网页 HTML 转成 Markdown 后进入同一套知识库处理流程。

配置的域名及其子域名都能通过校验，`*.example.com` 也允许域本身。抓取器逐跳验证重定向后的地址，最多跟随 5 次，只接受 HTML，响应体默认不超过 10 MiB。每次连接只解析一次 DNS，再连接同一组已校验的 IP；解析结果里出现非公网地址或已知云元数据地址时拒绝该结果，DNS 失败或没有可用地址时直接失败。生产部署仍要按业务限制网络出口。

导入弹窗逐条显示中文原因：未启用、域名不允许、内容限制或抓取失败。配置保存在现有 Options 存储中，进行中的抓取沿用开始时读取的列表；只改环境文件时仍要按[部署流程](./deployment.md)重建 API 容器。这组白名单只用于知识库的 `/api/knowledge/files/fetch-url`；Agent 的 `web_fetch` 通过 Tavily 或 DeepSeek 的固定官方接口读取网页，使用独立的[网络搜索配置](./configuration.md#网络搜索与网页正文)，不经过导入抓取器。

## 选择 OCR 方案

可选引擎 ID：`rapid_ocr`、`mineru_ocr`、`mineru_official`、`deepseek_ocr`、`paddleocr_vl_1_6`、`paddleocr_pp_structure_v3`、`paddleocr_pp_ocrv6`。云服务会接收待解析文件，需要离线或私有化处理时选 RapidOCR 或自托管 MinerU。

`disable` 不在注册的引擎里，表示本次解析不做 OCR，可写在解析请求的 `params.ocr_engine`、文件的 `processing_params.ocr_engine` 或系统默认 `default_ocr_engine`；页面下拉只列注册的引擎。系统默认是 `rapid_ocr`。聊天附件草稿走 `POST /api/agent/files/{file_id}/parse`，不带 `parse_method` 时 PDF 默认 `disable`，图片用系统默认引擎，系统默认为 `disable` 时改用 `rapid_ocr`。

## 在页面配置

管理员在“设置 → OCR 配置”设置默认引擎并填写服务地址或云端凭证。字段优先取数据库里的非空值，否则读环境变量或默认值；凭据留空保留原值，勾选「清除已保存凭据」再保存会清掉数据库值并回到环境变量。API 不回显环境变量密钥，数据库凭证只显示脱敏预览；保存失败时配置保持原值。健康检查的 `configured` 只表示凭据已配置，解析时仍会验证。

## 引擎要点

- DeepSeek OCR 复用模型供应商 `siliconflow-cn` 的地址和 API Key，没有单独的 OCR 凭证。
- MinerU 自托管需要兼容 CUDA 13 的 NVIDIA 驱动。
- 退役的 `pp_structure_v3_ocr` 不会自动指向云端：系统默认仍是它时，解析以“不支持的 OCR 引擎”失败，需重新选择默认引擎；文件仍带旧 ID 时，重新解析要显式传注册引擎。

## 分块与配置快照

`chunk_preset_id` 选分块策略，`chunk_parser_config` 存该策略的参数；文件级 `processing_params` 保存本次的 `ocr_engine` 和参数快照，OCR 地址与凭证在执行时读取。修改策略不会重写已索引的文件，旧文件需重新解析或重新入库。

分块预算 `chunk_token_num` 使用近似 token 数，不调用嵌入模型的分词器：中文、日文、韩文和泰文等逐字计数，其余文字的每个单词或数字串计 1。

## 图片访问

知识库发布阶段把图片保存到私有 `kb-images` bucket，通过带知识库权限校验的后端路径访问；新结果持久化后回收旧产物，删除文档回收全部解析资源。MinIO 对象地址不能写成公开 URL，管理端口不能对外开放；公开图片走 `/minio/public/...` 只读代理。

正式图片通过当前 Thread 的鉴权 artifact 接口读取，时序见[图片与文件附件](./agents-public-api.md#图片与文件附件)。草稿删除只清理未绑定的来源；正式附件要等输入已消费或取消、文件已就绪且会话没有活动 Run 才允许删除。

## 文件限制与排查

- 知识库和工作区单个上传文件最大 100 MiB；聊天文件草稿上限 5 MiB，工作区一次最多上传 50 个文件。
- Agent 的 `read_file` 只读 UTF-8 文本和图片，PDF、Office 先用 `ocr_parse_file` 生成 Markdown。
- 解析完成后状态是 `parsed`，入库入口是文件列表状态标签上的“入库”或 `POST /api/knowledge/knowledge-bases/<kb_id>/documents/index`。
- 失败时状态为 `error_parsing` 或 `error_indexing`，原因在文件记录的 `error_message`，文件列表的“失败原因”可读；后台作业的 `error` 只写“处理失败，详情请查看文件状态或日志”。
- OCR 服务不可用时，先看失败文件的 `error_message`，再看 OCR 配置页的健康状态和容器日志。
- 解析完成不等于索引完成，确认 `parsed` 或 `indexed` 后再做检索验证。
