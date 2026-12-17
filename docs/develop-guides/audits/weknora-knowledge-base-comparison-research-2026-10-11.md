# WeKnora 与 Yuxi 知识库能力对比调研（2026-10-11，企业应用视角）

选型调研的保存记录，不是当前实现说明。调研日期 2026-10-11，对比 [Tencent/WeKnora](https://github.com/Tencent/WeKnora) v0.8.2（2026-09-24）与本仓库 Yuxi 平台。结论、差异与建议均为当日记录，此后变化见文末“后续状态”。

## 读前限制

- WeKnora 侧事实取自当日 GitHub 仓库、官方文档站和第三方安全披露；stars（约 33k）、issue 编号、版本号均为 2026-10-11 实测。
- Yuxi 侧结论带当日代码位置证据。仓库此后重构，原文路径和行号不再对应当前文件；本页未记录基线 commit，需用 `git log -1 --before=2026-10-12 --format=%H` 取当日最后一次提交作起点。
- 检索质量、召回提升、合规价值没有实验数据；投入产出排序没有成本估算。

## 证据状态

- `Inspected`（当日一手来源）：WeKnora 的解析、分块、检索、图谱、引用、评估实现（官方仓库 `website-docs/` 与源码）；部署形态、IM 矩阵、连接器、MCP（`README_CN.md` 与[官方安装文档](https://weknora.weixin.qq.com/docs/01-getting-started/02-installation)）；Yuxi 的解析引擎、分块预设、检索配置、图谱检索、引用校验、工具与权限。
- 未逐条复现：WeKnora 的安全历史与社区集中度。
- `Inferred`：检索质量对比、建议的投入产出排序。

## 结论（当日判断）

- 检索算法同代：向量 + BM25 混合 + rerank + 图谱。
- WeKnora 领先在用户直接感知的企业落地面：摄取格式、分块工程、溯源体验、集成生态、部署形态。
- Yuxi 更强：图谱检索深度（PPR 全图排序）、引用逐字校验、权限执行纪律、三存储一致性、评估持久化与 UI。
- 战略判断：借鉴它的面，坚持我们的线；补掉企业落地面最大的差距，不必动摇 Yuxi 架构根基。

## 已核实差异（代表例）

- 定位：WeKnora 把知识库做成产品主入口；Yuxi 的知识库服务于 LangGraph 多智能体平台，投入偏工程纪律。
- 分块：WeKnora 有父子分块、ContextHeader 面包屑、只读预览端点；Yuxi 有 6 套 RAGFlow 风格预设，无此三项。
- 检索：WeKnora 有 rerank 复合打分 + MMR + 多级兜底；Yuxi 有必含词、排除词、短语匹配和服务端高亮，rerank 默认关闭。
- 图谱：WeKnora 取一跳邻居；Yuxi 用 PersonalizedPageRank 对 Chunk 节点全图排序，再按权重与主检索融合。
- 引用：WeKnora 引用先行，带 page/bbox/sheet/row 定位和图片还原；Yuxi 事后标注并逐字校验 quote，撤权后来源自动隐藏。
- 评估：WeKnora 指标更广（NDCG/MRR/MAP、BLEU/ROUGE），结果存内存、重启即丢；Yuxi 持久化 runs 并有前端工作台。
- 部署与生态：WeKnora 有 Compose/Helm/Lite 单二进制/桌面四种形态、IM 矩阵、数据源连接器和内置 MCP Server；Yuxi 只有 Docker Compose 单一拓扑，集成靠 public_v1 API 和少量只读连接器。
- 权限：双方都是知识库级权限，都没有文档级 ACL。WeKnora 多出空间级审计日志；Yuxi 在列表、路由、工具执行、引用回放四处校验。

## 选型尽调事实

- 安全：OPSWAT Unit 515 于 2026-03 披露 8 个漏洞（CVE-2026-30247 SSRF、CVE-2026-30857 跨租户克隆绕过、CVE-2026-30860 SQL 注入、CVE-2026-30861 RCE 等）。v0.8.2 后仍有 SSRF 绕过 open issue（#4092）。
- 其他未收敛问题：VLM 限速 429 被静默标记 skipped，导致图片内容丢失（#4064）；Helm 生产示例在单 RWO 卷上扩副本（#4106）；跨空间共享检索不通（#4084）。
- 社区：MIT、33k stars、双周发布、贡献集中于腾讯微信团队、无商业版与 SLA。

## 建议（当日投入产出排序，非当前待办）

P0 快赢：分块预览只读 API；rerank 复合打分 + MMR（默认关闭保持兼容）；面包屑进 embedding；评估指标补 NDCG@k/MRR/MAP；知识库 MCP Server。

P1 中期整合：父子分块；解析产物补页码与 sheet/row 定位；图片 caption/OCR 双子 chunk；批量网页抓取（保留现有 SSRF 防护，不削弱）；数据源连接器体系；操作审计日志；FAQ 知识库类型。

P2 观察项（不进内核）：Wiki 自动生成、IM 机器人矩阵、Lite/桌面形态、图搜图、多检索后端可插拔。

明确不做：

- 照搬多引擎自动回退解析调度。Yuxi 已有 7 引擎 + 健康检查 + 显式切换，显式选择更可审计；只借鉴“产物质量校验后回退”。
- 为追功能放宽安全边界。权限与隔离在实际读写和执行处校验，失败就拒绝；可选能力降级要说明受影响的组件、原因和剩余能力（根 `AGENTS.md`、`backend/AGENTS.md`，该约束在仓库里仍然有效）。

## 后续状态（2026-10-11 之后）

- P0 #5 知识库 MCP Server 已落地：`/api/mcp` 提供 Streamable HTTP MCP，发布 `list_kbs`、`query_kb`、`search_file`、`open_kb_document`、`find_kb_document` 五个只读工具，外部客户端凭实例签发的 API Key 连接。写入、原件下载、OAuth 和带浏览器 Origin 的客户端不在范围内。接入方法见[知识库 MCP 接入](../../advanced/knowledge-mcp.md)。
- 第 1 节把父子分块算作低成本细节、把 MCP Server 算作中期整合，与第 6 节分级不一致，以第 6 节为准。
- 其余条目按当日记录读，判断现状以当前源码和指南为准。

WeKnora 作为知识来源接入 Yuxi 的可行性见[WeKnora 接入调研](./2026-10-16-weknora-integration-research.md)。

## 来源

- 仓库与文档：https://github.com/Tencent/WeKnora ；`website-docs/`；[Releases](https://github.com/Tencent/WeKnora/releases)（v0.8.2 = 2026-09-24）
- 企业能力：`README_CN.md`；https://weknora.weixin.qq.com/docs/01-getting-started/02-installation
- 短板 issues：#4084、#4092、#4106、#4064、#4077
- 安全披露：OPSWAT Unit 515（https://chinese.opswat.com）；SentinelOne 漏洞库
- Yuxi 侧证据：原文各表 `file:line`，关键位置 `backend/yuxi/modules/knowledge/`、`backend/yuxi/infrastructure/document_parsing/`、`backend/yuxi/modules/agents/services/references.py`、`backend/yuxi/modules/extensions/tools/knowledge/tools.py`
