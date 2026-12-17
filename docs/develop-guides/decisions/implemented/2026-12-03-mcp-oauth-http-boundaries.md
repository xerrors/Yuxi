# MCP OAuth 回调与出站 HTTP 策略

## 简介

内网连接器的 HTTP 出站例外和浏览器 OAuth 回调保护的不是同一处，管理员要分清被拒绝的是哪个地址。按回调用途选例外：生产回调要求 HTTPS，非生产的 HTTP 回调须明确登记；发起授权前校验回调，兑换授权码前再核对，配置变了就结束本次授权。实验环境多一项登记；公开站点来源变更后，未兑换的授权要重新发起，现有出站例外照旧生效。

状态：implemented
类型：bug-fix
Owner：backend/yuxi/modules/extensions/mcp/oauth_config.py

## 问题

内网连接器的 HTTP 出站例外与浏览器 OAuth 回调保护的是不同链路。管理员填写 HTTPS 连接器与未获准的 HTTP Issuer 时，需要知道被拒绝的是 Issuer 地址。

## 决策

### 实现方案

MCP 传输层复用 URL 和来源校验，并按回调用途选择 HTTP 例外。公开站点回调使用部署的 `YUXI_PUBLIC_URL`。生产回调要求 HTTPS，非生产的 HTTP 回调须明确登记在 `MCP_OAUTH_LAB_HTTP_ORIGINS`。发起授权前校验回调，兑换授权码前核对当前回调与已消费事务中保存的回调。构造失败或配置改变时结束本次授权。

OAuth 配置模型为 Issuer 传输拒绝保留业务错误码与字段语义，创建和编辑经现有 API 错误处理返回脱敏原因。资源、Issuer 和授权服务器端点继续应用连接器出站策略。部署配置见 [MCP 集成](../../../agents/mcp-integration.md#配置个人-token-或-api-key)。

## 替代方案

对出站与回调应用同一例外会让连接器来源配置改变浏览器回调边界。全面取消 HTTP 例外会影响已有内网连接和 OAuth 实验环境。既有实验来源列表足以表达需要的回调例外。

## 后果

实验环境需要登记 HTTP 回调来源，生产环境需要配置 HTTPS 公开站点。公开站点来源变更后，用户需要重新发起尚未兑换授权码的授权。现有连接器出站例外继续按原策略生效，无需迁移数据库。

## 验证

真实 HTTP 与 PostgreSQL 回归检查生产发起授权、已发起的授权码兑换、站点来源变更、创建与编辑的错误响应，以及拒绝后的数据库状态。测试提供商核对授权码未被兑换。配置单测覆盖开发全局出站开关、精确实验回调来源和 HTTPS 回调。

```bash
docker compose exec api uv run --no-sync --group test pytest test/integration/services/test_mcp_oauth.py -q
docker compose exec api uv run --no-sync --group test pytest test/unit/services/test_mcp_oauth_config.py -q
```
