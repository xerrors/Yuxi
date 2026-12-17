# 统一网络搜索与网页抓取

## 简介

搜索供应商原先在进程启动时由环境变量决定，管理员换一家要改配置再重建容器；搜索结果里的"相关摘要"和网页正文混在一起，模型可能把摘要当成某篇网页的原文；想读一个指定网址没有单独的工具。提案把搜索和抓取拆成两个能力，各自选默认供应商，凭据在线保存并在每次调用时读取；显式指定的供应商失败就直接报错，不换另一家重试。

对使用者的影响：超级管理员在「设置 → 网络搜索」就能换供应商、填 API Key，不用重启服务；智能体用 `web_search` 搜索，用 `web_fetch` 读指定 URL 的 Markdown 正文；没有配置的能力不会进入本轮工具集合。现行行为见[网络搜索配置](../../../advanced/configuration.md#网络搜索与网页正文)和[内置工具：网页搜索](../../../agents/tools-system.md#内置工具-网页搜索)。

状态：proposed
类型：feature
Owner：backend/yuxi/modules/extensions/web/services.py

## 实施状态

记录创建于 2026-10-17。设计已经落地，剩余真实供应商探针没有执行。

| 提案内容 | 现状 | 依据 |
| --- | --- | --- |
| 三家敏感 Option、供应商适配、Search/Fetch 用例归 extensions | 已实现 | `backend/yuxi/modules/extensions/web/`、`backend/yuxi/modules/extensions/options.py` |
| 两个默认供应商存 system 配置表，取值顺序为设置值、环境变量、默认值 | 已实现 | [网络搜索配置](../../../advanced/configuration.md#网络搜索与网页正文) |
| 每次调用读有效配置，未配置的能力不绑定 | 已实现 | [内置工具：网页搜索](../../../agents/tools-system.md#内置工具-网页搜索) |
| 设置页独立配置、默认项与一键测试 | 已实现 | 同上 |
| 保存后 worker 使用新配置 | 测试与 CI 入口已存在，本轮未执行 | [网络搜索与正文工具](../../testing-guidelines.md#网络搜索与正文工具) |
| 真实供应商探针 | 未执行，需要供应商凭据 | 无 |

记录仍在 `proposed/`。按[决策生命周期](../README.md#生命周期)，证据收敛后由维护者移入 `implemented/` 并更新状态。

## 问题

### 当时的情况

- 换供应商要改环境变量并重建容器：供应商在进程导入时由环境变量决定，设置页没有入口。
- 摘要与正文语义不一致：供应商返回的相关片段和正文落在同一层，模型读到摘要就可能当作该网页的原文。
- 没有独立抓取工具：智能体只能读搜索结果里附带的正文，豆包的搜索摘要不能当作任意 URL 的正文。
- 凭据只写在环境变量里：管理员无法在线轮换，页面上也看不到当前用的是哪一份 Key。

## 提案

### 配置归属与取值顺序

- extensions 拥有三家敏感 Option、供应商适配和 Search/Fetch 用例。Option 键是 `tavily_search_opts`、`deepseek_search_opts`、`doubao_search_opts`，字段只有 `api_key`。
- system 复用现有 PostgreSQL 配置表、脱敏和提交边界，保存两个默认供应商：`web_search_provider`（环境变量 `WEB_SEARCH_PROVIDER`）和 `web_fetch_provider`（没有对应环境变量），默认值都是空串。
- 取值顺序是设置保存值、环境变量、默认值。三家的环境变量分别是 `TAVILY_API_KEY`、`DEEPSEEK_API_KEY`、`DOUBAO_SEARCH_API_KEY`。敏感项不进入 Redis 配置缓存，页面只显示来源和脱敏预览。
- 没有保存默认供应商时，Search 按 Tavily、DeepSeek、豆包的顺序选第一个有 Key 的供应商，Fetch 按 Tavily、DeepSeek 的顺序选。
- 清除凭据：后端写入空串会清掉数据库里的设置值并回退到环境变量。前端编辑时留空保存表示保留现有凭据，要勾选「清除已保存的 API Key」才提交空串。

### 供应商能力与请求映射

| 供应商 | 搜索 | 抓取正文 | 环境变量 |
| --- | --- | --- | --- |
| Tavily | 支持 | 支持，Tavily Extract | `TAVILY_API_KEY` |
| DeepSeek | 支持 | 支持，DeepSeek Fetch | `DEEPSEEK_API_KEY` |
| 豆包 Custom | 支持 | 不支持 | `DOUBAO_SEARCH_API_KEY` |

- 只请求目录里声明的固定官方端点。抓取经供应商的正文接口读取网页，不在 Yuxi 主机下载目标 URL。
- 结果分开保存 `snippet`、`relevant_content`（相关摘要）和 `raw_content`（正文）；没有请求正文时 `raw_content` 置空。分数保留供应商原始量程并带 `score_max`，不能跨供应商直接比较。
- 超限输入在调用前拒绝：搜索词长度上限 Tavily 400、DeepSeek 128（含站点与时间过滤后）、豆包 100 字符；Tavily 最多 20 条结果；DeepSeek 的正文只支持 markdown。
- URL 校验：抓取输入和供应商返回的链接都必须是 http/https、有主机、不含账号密码、不含空白或控制字符。站点过滤只接受域名。

### 失败语义

- 显式指定的供应商不支持该操作或没有 Key 时，返回 `web_credentials_missing`，提示去「设置 → 网络搜索」配置，不切换供应商。
- 调用失败不跨供应商重试。供应商 HTTP 401、402、403、404、429、432、433 各自映射为一条中文提示（`web_provider_rejected`）；超时是 `web_provider_timeout`；连接失败或响应无效是 `web_provider_unavailable`；结果结构无效是 `web_provider_invalid_response`；没有可用正文是 `web_content_unavailable`。错误里不含凭据和供应商响应正文。
- 工具执行与管理员测试调用同一个 `search_web` 和 `fetch_web`，每次调用都重新读取有效配置。测试用的 Key 草稿只覆盖本次请求，不写配置。

### 工具装配与设置页

- 运行装配按最新凭据决定本轮能绑定的网页工具。没有配置的能力记录 `component`、`reason`（`provider_unavailable` 或 `credentials_missing`）和 `available=false`，本轮不绑定。已绑定的工具在后续调用时读新配置，本轮没绑定的能力在后续 Run 构图时加入。
- HTTP 路由只处理认证和协议，错误响应脱敏。配置写入需要超级管理员，普通管理员被拒绝。
- 设置页提供独立的供应商配置和两个默认项，凭据交互与 OCR 设置同构：查看、编辑、取消、保存。
- 每张卡片右上角的「测试」用固定查询和固定文档地址分别检查搜索和抓取，豆包只检查搜索。编辑状态下要先填非空 Key 才能测试草稿。测试不保存配置、不改默认项，只显示「搜索通过」「Fetch 通过」或失败原因；空结果不算通过，也不展示测试输入与正文。

## 替代方案

- 继续只用环境变量：无法在线切换，换供应商要重建容器。
- 全局与个人双层配置：增加当前不需要的权限与费用归属。
- 自建网页抓取：自己承担网络出口和正文提取边界。
- 让抓取复用搜索摘要：会把豆包的搜索摘要当作任意 URL 的正文，所以 Fetch 单独选择供应商。

## 验收标准

| 验收主张 | 失败面 | 语义 Owner | 直接证据 | 负向案例 | 提案时结果 |
| --- | --- | --- | --- | --- | --- |
| 配置独立持久化且不泄露 Key | HTTP、数据库 | system Option、extensions web | `backend/test/integration/api/test_web_tools_settings.py`，真实 HTTP 与独立 PostgreSQL Schema | 非管理员、清除与环境回退、非法草稿凭据不回显 | Passed |
| 三家 Search、两家 Fetch 具有准确语义 | 供应商协议 | extensions web | `backend/test/integration/services/test_web_provider_protocol.py`，独立 TLS 重放进程 | 限制、无 Key、错误响应、非法 URL | Passed |
| 保存后 worker 使用新配置 | 跨进程运行 | 工具运行装配 | `backend/test/e2e/test_web_tools_e2e.py` 与 `backend/test/e2e/web-tools.compose.yml`，由 `.github/workflows/system-tests.yml` 运行 | 未配置能力不绑定 | Not run |
| 设置可编辑、切换和测试 | DOM、交互 | 网络搜索设置页 | 浏览器：固定 HTTP 响应上的生产组件交互 | 草稿测试不保存、失败不伪装空结果 | Passed |

## 风险

- 外部供应商接口可能漂移。协议重放是确定性证据，不能代替带真实凭据的探针。
- 真实供应商探针需要凭据。
- worker 端到端在独立重放拓扑执行：叠加 `web-tools.compose.yml` 的 API、worker 和重放服务，生成短期测试 CA，只适用于没有已保存搜索 Key 的隔离环境，生产拓扑不使用该 CA 或代理。
- 凭据由服务端配置持有，不放进 Agent Context、Skill 或沙盒用户环境。

## 验证

本轮只读核对源码和文档（`Inspected`），没有执行命令、测试或构建。

| 核对内容 | 结果 |
| --- | --- |
| 供应商目录、请求映射、失败映射、配置解析 | 与 `backend/yuxi/modules/extensions/web/`、`backend/yuxi/modules/extensions/options.py`、`backend/yuxi/shared/web_providers.py` 一致 |
| 清除凭据的交互 | 编辑时留空保存保留现有凭据，需勾选清除；提案原文写的"留空保存清除"与实现不符，已按实现改写 |
| 提案原文列出的"适配器单测"和"前端 unit" | 当前仓库里没有找到对应文件。现存证据是 HTTP integration、独立 TLS 协议重放、worker 端到端和浏览器组件交互 |
| worker 端到端 | 测试文件与 CI 入口已存在，本轮未执行；提案记录时为 `Not run` |
| 真实供应商探针 | 未执行，需要供应商凭据 |
