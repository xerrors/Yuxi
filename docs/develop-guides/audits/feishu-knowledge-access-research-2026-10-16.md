# 飞书知识库授权与检索阅读接入调研

调研日期：2026-10-16。读者是 Yuxi 集成开发者，需先了解飞书应用、OAuth 和知识空间。本页只保留接入前的调查与建议，不声明飞书连接器已在 Yuxi 实现。

后续实现改用管理员配置的用户 token 共享连接，取舍见[飞书只读连接器决定](../decisions/implemented/2026-10-16-feishu-readonly-connector.md)，当前行为见[飞书只读连接配置](../../advanced/knowledge-base-api.md#飞书只读连接配置)。下文“尚未实现”“未取得用户 token”只限定本次调研。

## 结论与限制

- 授权粒度：整库和单节点都有官方路径。一次调用的结果同时受 API 权限（scope）、实际调用身份和资源访问权限制；按 `space_id` 或 `node_id` 缩小搜索范围只是调用参数约束，不撤销用户 OAuth 凭证的其他访问能力。
- 检索与阅读：官方搜索只返回文档标识和标题，不返回 RAG 分块与向量分数。基本能力应表述为“关键词查找文档，再读取正文”，首个基本版本以 docx 正文为验收范围，其他类型显式返回限制。
- 身份模型：在线检索与阅读适合每个 Yuxi 用户绑定自己的飞书账号；应用身份适合无人值守同步明确授权给应用的共享资料。
- 接入建议（尚未实现）：沿用现有知识库检索与阅读入口，在线调用用户身份搜索，对 docx 提供纯文本阅读。

限制：

- 飞书 API 验证全部 `Not run`，原因是尚未取得用户 token；真实搜索、正文读取、撤权和限频都没有执行。
- 后台与知识空间状态是 2026-10-16 的页面观察，未做调用验证。
- WeKnora 结论只覆盖其飞书连接器。
- 跨企业外部协作、应用安装和 API 可见性要结合目标企业策略实测。

后续实现与本页建议的差别在身份模型：采用管理员配置的用户 token 与空间 ID，由获授权的 Yuxi 用户共享该凭证的可读范围，不提供产品内 OAuth 登录和自动刷新。本页接口、权限和内容类型的边界是调研当时的官方契约，评估当前实现以决定和运行时文档为准。

## 证据基线

核对状态 `Inspected`。WeKnora 核对 `main` 的 `2fbfb4471581cd5e7d731bc7a2d443fe7d8e95b5`，源码链接固定到该提交，同一 HEAD 记录在[WeKnora 接入调研](./2026-10-16-weknora-integration-research.md)。本页未记录 Yuxi 侧基线提交，Yuxi 源码链接指向 `main`。

## 授权能细到什么范围

整库授权有两条官方路径：将应用机器人所在群加入知识空间可阅读成员；或由知识库管理员用自己的 `user_access_token` 调用添加空间成员接口，把应用 `open_id` 加为成员。单节点用“添加文档应用”授予协作权限，只读接入用可阅读角色即可。[官方知识库授权说明](https://open.feishu.cn/document/server-docs/docs/wiki-v2/wiki-qa)

应用后台的“应用身份权限”和“用户身份权限”要分别申请，开通 API 权限不会让应用自动读到全企业文档。[获取访问凭证](https://open.feishu.cn/document/server-docs/api-call-guide/calling-process/get-access-token)

- `user_access_token`：范围是授权用户原有的可读写范围，并受其实际授予的 scope 限制，适合每个 Yuxi 用户绑定自己的飞书账号在线检索和阅读。
- `tenant_access_token`：范围是应用身份拥有的资源权限，知识空间或节点需给应用授权，适合无人值守同步共享资料。

用户授权只让应用代理该用户使用能力，不会把该用户的组织角色复制给应用身份。Yuxi 作为服务端可持有本企业应用和用户授予的凭证调用 API，目标文档不必改为互联网公开；分享给其他企业成员受文档、知识库、企业三层策略限制，公开链接代替不了 API 所需凭证及权限。跨企业分发走商店应用，由各企业安装并审核权限。

飞书个人账号创建的知识库不支持添加管理员或成员，企业空间的群成员授权路径不能套用，其应用身份访问范围仍需按具体文档和 API 验证。

## 检索与阅读支持到哪里

| 能力 | 官方接口与最小权限 | 已确认边界 |
| --- | --- | --- |
| 搜索云文档 | `POST /open-apis/suite/docs-api/search/object`；`search:docs:read` | 仅用户 token；每次最多 50 条，`offset + count < 200`；只返回标识和标题 |
| 搜索 Wiki | `POST /open-apis/wiki/v2/nodes/search`；官方页未给确切 scope 名 | 仅用户 token；`query` 最长 50 字符，单页最多 50；`node_id` 须同时传 `space_id` |
| 读 docx 正文 | `GET /open-apis/docx/v1/documents/:document_id/raw_content`；`docx:document:readonly` | 支持用户及应用 token；纯文本丢失富文本样式，覆盖不了图片和附件；单应用每秒 5 次 |

来源：[搜索云文档](https://open.feishu.cn/document/server-docs/docs/drive-v1/search/document-search)、[搜索 Wiki](https://open.feishu.cn/document/server-docs/docs/wiki-v2/search_wiki)、[获取文档纯文本内容](https://open.feishu.cn/document/server-docs/docs/docs/docx-v1/document/raw_content)。

解析 Wiki 节点用 `GET /open-apis/wiki/v2/spaces/get_node`（`wiki:node:read` 或 `wiki:wiki:readonly`），返回实际资源的 `obj_token`、`obj_type`；Wiki URL 的节点 token 与正文文档 ID 不同。

搜索与节点信息的 `obj_type` 契约不同：搜索给整数枚举（Docx 为 `8`），节点信息给 `docx` 等字符串。搜索文档现用 v2 URL，部分 SDK 或历史资料仍出现 v1，接入前须以真实请求核对。已公开响应不含 RAG 片段，也不足以证明语义召回、正文全文覆盖或稳定相关性分数。

Wiki 可挂载新版文档、旧版文档、电子表格、多维表格、文件、思维笔记、幻灯片。读取节点不等于读取全部类型正文：docx 先用纯文本，电子表格和多维表格需分别接入范围读取与记录查询，图片、附件及富文本块另行处理。

## 接入所需配置

用户 OAuth 需要 App ID、服务端保存的 App Secret、与实际授权入口一致的重定向 URL、用户已授予的 scope、用户 token 及其有效期。持续接入要申请 `offline_access` 并实现刷新：推荐端点是 `https://accounts.feishu.cn/oauth/v3/token`，v2 获取 token 文档已标为历史版本；`refresh_token` 只能使用一次，刷新时必须保存返回的新值。[获取用户 token v3](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/authentication-management/access-token/get-user-access-token-v3)

基本版本所需，均为接入建议，尚未实现：

- 应用凭据：App ID、App Secret、所在飞书/Lark 区域，放服务端密钥配置，不写研究报告或代码仓库。
- OAuth 回调：开发与部署入口的回调须与飞书安全设置一致；身份模块发起授权、校验 state 并绑定 Yuxi 用户。
- 只读 scope：已有 `search:docs:read`；Wiki 检索及节点读取补 `wiki:wiki:readonly`；docx 正文补 `docx:document:readonly`。Wiki 搜索的 scope 名本次未从官方页取得，申请后以真实请求核对。
- 持续访问：`offline_access`、token 有效期、单次使用的 refresh token 轮换；撤销或过期应重新授权。
- 检索边界：目标 `space_id`，需要子树限制时加 `node_id`；检索参数不是飞书 OAuth 资源授权。

## 2026-10-16 的后台观察

以下为调研当天在已有登录会话中只读查看的页面状态，未做调用验证。

- Yuxi-Dev 开发者后台：App ID 可见，App Secret 被界面遮蔽；用户身份 `search:docs:read` 与应用身份 `tenant:tenant:readonly` 均显示 Added，后者只读租户信息，不构成知识文档授权。
- 已配置开发用 OAuth 回调，实际地址未写入材料，需与最终入口核对；版本页有 `1.0.1 Released`，应用顶部同时显示 Pending release，待发布配置不能当作线上已生效的证据。
- 同一会话可见一个企业知识空间，已取得目标 `space_id`（未写入材料），当前用户为 Admin，“允许页面对外分享”已选中。这只说明空间策略允许对外分享；文档是否公开、应用或 API token 是否有访问权仍未确认。

本次核查没有取得用户 token 或应用资源 ACL，没有执行真实搜索、正文读取或撤权验证，也没有发布应用、扩大权限或修改分享设置。

## WeKnora 如何支持飞书

核对对象为 Tencent/WeKnora `main` 的 `2fbfb4471581cd5e7d731bc7a2d443fe7d8e95b5`，按连接器源码确认；注册表的 `oauth2` 分类不等于个人用户 OAuth 已实现。

- 身份：要求 `app_id`、`app_secret`，经 `/auth/v3/tenant_access_token/internal` 取应用身份 token 并缓存、提前刷新，未使用用户授权码或个人 refresh token。
- 路径：资源按空间、顶层节点、子节点逐层懒加载；同步时递归遍历，支持全量、增量与可恢复流式抓取，增量依据编辑时间与游标。源码没有把用户问题交给飞书搜索 API 的实时检索路径。[Wiki 连接器](https://github.com/Tencent/WeKnora/blob/2fbfb4471581cd5e7d731bc7a2d443fe7d8e95b5/internal/datasource/connector/feishu/wiki/connector.go)
- 正文：doc/docx 默认异步导出为 docx，sheet/bitable 导出为 xlsx，普通文件下载后本地解析；`FEISHU_DOCX_PARSE_MODE=blocks` 经 blocks 转 Markdown 并处理附件，失败或为空时回退导出。该模式服务同步摄取，超出基本在线阅读所需。

资源树选择、Wiki token 解析、分页、token 缓存和按类型抓取可参考；首个在线检索阅读版本不必引入同步调度和本地索引。若改用应用身份同步，共享应用 token 无法自动保留每个终端用户 ACL，Yuxi 必须定义导入后的访问范围和撤权语义。这是基于身份模型的风险判断，不是对 WeKnora 权限系统的完整审计。

## 对 Yuxi 的接入判断与待验证项

现有 [DifyKB](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/knowledge/implementations/dify.py) 已提供外部只读检索的配置与请求模式，但 Dify 的分块和分数契约不能照搬给飞书文档搜索。飞书用户凭据必须归属于绑定的那个 Yuxi 用户，不能把本次登录用户的 token 存成所有用户共享的知识库访问凭证。

实现前需确认：选全云文档搜索还是限定空间的 Wiki 搜索；目标用户完成最小 scope 授权；真实请求验证官方 Wiki v2 URL；读取时重新检查当前用户与空间边界；撤销用户授权或资源权限后明确拒绝。

最小验收覆盖目标空间内可读 docx 的搜索与正文读取，以及空间外、无阅读权、token 失效、非 docx 类型、限频和分页结果。当前这些 API 验证均为 `Not run`，原因是尚未取得用户 token。
