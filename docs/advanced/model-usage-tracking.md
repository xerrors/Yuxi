# 按用户统计模型用量

本页面向网关开发者或平台管理员。开启后，智能体对话的聊天模型请求会附加带 HMAC 签名的用户标识请求头，外部或供应商网关验签后即可把用量记到用户名下。开关在供应商新增或编辑表单的「请求携带用户 ID」，默认关闭，只对开启它的供应商生效。

## 哪些请求会带这个头

开启开关的供应商，其聊天模型请求都带头：智能体主模型的每次调用（含工具调用后的续答），以及上下文摘要、会话标题生成、回答来源标注等附属调用。

嵌入和重排模型不带头；由 `select_model` 装配的后台任务（知识库抽取、样本问题生成、知识库评测）也不带头，其用量按系统 API Key 计量。

走 Agents Public API 的会话签该会话的资源用户 UID：产品 JWT 和未绑定 APP 的 Key 签调用者本人，绑定 APP 的 Key 签 `X-End-User-Id` 对应的终端用户，缺省时是该 APP 的默认终端用户，规则见[身份与作用域](./agents-public-api.md#身份与作用域)。

网关按 UID 记下的用量因此多于 Dashboard：Dashboard 只累加主 Agent 的模型调用；网关收到但 Yuxi 未成功返回的重试请求也按新请求计量。Yuxi 不写费用字段，账单以供应商或网关为准，估算与黑名单口径见[Token 用量](../agents/middleware.md#token-用量)。

## 开启前提

用 `openssl rand -hex 32` 生成值，写入 API 和 worker 共同读取的 `.env`（开发）或 `.env.prod`（生产）：

```dotenv
YUXI_UID_SIGNATURE_SECRET=<generated-hex-value>
```

密钥只从这一个固定变量读取，不写入数据库，同一实例内所有开启该开关的供应商共用；不要复用 `JWT_SECRET_KEY` 等认证密钥，混用后一处泄漏会同时放大两类风险。保存供应商配置时缺少该变量会拒绝保存并提示配置方法；改过容器环境变量后需重新创建 API 和 worker，见[生产部署](./deployment.md)。

该头只覆盖 OpenAI 兼容与 Anthropic 供应商的聊天模型，Gemini 不支持，Yuxi 会禁用该选项并拒绝通过管理 API 开启。打开开关前先确认供应商或中间网关接受这个额外请求头。

## 请求头与签名

Yuxi 对 `uid=<uid>\nts=<unix 时间戳>` 计算 HMAC-SHA256，随请求附加三个头：

| 请求头 | 内容 |
| --- | --- |
| `x-yuxi-uid` | 用户 UID |
| `x-yuxi-uid-ts` | 签名时的 Unix 时间戳（秒） |
| `x-yuxi-uid-sig` | `base64(HMAC-SHA256(密钥, "uid=<uid>\nts=<ts>"))` |

每次发送都现算时间戳和签名，一轮任务里的每次模型请求以及重试中间件重新发起的请求都会重新签名。

重试在网关侧是独立请求，签名里没有请求标识，网关每收到一次就记一次，已转发的尝试还可能产生实际用量；Yuxi 只在模型调用成功返回后累计 Run 用量。网关要避免重复计量，需在协议里加入每请求唯一的标识并自行去重。

## 网关侧验签

网关按请求使用的 API Key 找到对应密钥，校验时间戳窗口后重算比对，超出窗口（示例 ±300 秒）即拒绝：

```python
import base64, hashlib, hmac

def verify(secret: str, uid: str, ts: str, sig: str, *, now: int, window: int = 300) -> bool:
    try:
        issued_at = int(ts)
    except (TypeError, ValueError):
        return False
    if abs(now - issued_at) > window:
        return False
    expected = base64.b64encode(
        hmac.new(secret.encode(), f"uid={uid}\nts={ts}".encode(), hashlib.sha256).digest()
    ).decode()
    return hmac.compare_digest(expected, sig)
```

签名能证明产出方持有共享密钥、uid 未被篡改；持有密钥的 Yuxi 管理员仍可伪造身份。签名只覆盖 UID 和时间戳，没有 nonce，被截获的头在窗口内可重复使用。

Provider 或网关需在自有安全配置中保存同一把密钥，按接入的 API Key 映射到对应实例的签名密钥，验签成功后才把 UID 写入用量记录；反向代理必须在移除或重写自定义请求头之前完成验签。未经验签的 `x-yuxi-uid` 不能用作配额或计费身份。

## 失败与核对

- **保存被拒绝**：缺少 `YUXI_UID_SIGNATURE_SECRET` 或供应商类型是 Gemini 时返回 `400`；开关值不是布尔值时返回 `422`。
- **运行时缺少密钥**：构图和每次发送都会检查，读不到就报错，请求不会发出；所有发送请求的 API 和 worker 副本配置必须一致。
- **网关按窗口拒绝**：时间戳取自发出请求的主机时钟，窗口按网关时钟判断；被拒请求的 `x-yuxi-uid-ts` 与到达时间相减，差值稳定且超过窗口即为时钟偏差，同步两边时钟。
- **核对开关状态**：界面只有供应商表单里的开关；`GET /api/system/model-providers` 返回每个供应商的 `include_user_uid`。
