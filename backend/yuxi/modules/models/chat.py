"""聊天模型加载、供应商协议适配与通用调用入口。"""

import base64
import hashlib
import hmac
import os
import time
from functools import cached_property
from uuid import uuid4

import httpx
from langchain.chat_models import BaseChatModel
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import AIMessage, AIMessageChunk, convert_to_messages
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI
from pydantic import Field, SecretStr

from yuxi import get_version
from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.models.providers.cache import USER_UID_SIGNATURE_SECRET_ENV, ModelInfo, model_cache
from yuxi.modules.models.stream_metrics import ObserveModelStream
from yuxi.modules.models.utils import get_docker_safe_url

USER_UID_HEADER = "x-yuxi-uid"
USER_UID_TIMESTAMP_HEADER = "x-yuxi-uid-ts"
USER_UID_SIGNATURE_HEADER = "x-yuxi-uid-sig"
CHAT_HTTP_TIMEOUT = httpx.Timeout(connect=10.0, write=30.0, read=120.0, pool=10.0)


def load_chat_model(
    fully_specified_name: str | None,
    *,
    session_id: str | None = None,
    uid: str | None = None,
    **kwargs,
) -> BaseChatModel:
    """为 Agent runtime 返回完整 LangChain 模型，支持工具绑定、消息与流式协议。"""
    fully_specified_name = resolve_chat_model_spec(fully_specified_name)
    info = _require_chat_model_info(fully_specified_name)

    api_key = info.api_key
    base_url = get_docker_safe_url(info.base_url)
    if info.provider_id in {"opencode", "opencode-go"}:
        kwargs["default_headers"] = {
            **(kwargs.get("default_headers") or {}),
            "User-Agent": f"yuxi/{get_version()}",
            "x-opencode-session": session_id or str(uuid4()),
        }
    if info.request_body_overrides:
        extra_body = dict(kwargs.get("extra_body") or {})
        extra_body.update(info.request_body_overrides)
        kwargs = {**kwargs, "extra_body": extra_body}

    signing_uid = _resolve_user_uid(info, uid)

    kwargs["metadata"] = {
        **(kwargs.pop("metadata", None) or {}),
        "yuxi_provider_id": info.provider_id,
        "yuxi_provider_type": info.provider_type,
        "yuxi_model_id": info.model_id,
        "yuxi_model_spec": info.spec,
    }

    logger.debug(f"Loading model {fully_specified_name} with provider_type={info.provider_type}")

    if info.provider_type not in {"gemini", "anthropic"}:
        # 按网络阶段限制停顿，不为持续输出的长回答设置总时限。
        if "timeout" not in kwargs and "request_timeout" not in kwargs:
            kwargs["timeout"] = CHAT_HTTP_TIMEOUT

    if info.provider_type == "anthropic":
        return ChatAnthropicAdapter(
            model=info.model_id,
            api_key=SecretStr(api_key),
            base_url=base_url,
            user_uid=signing_uid,
            **kwargs,
        )
    if info.provider_type == "gemini":
        return ChatGeminiAdapter(
            model=info.model_id,
            google_api_key=SecretStr(api_key),
            **kwargs,
        )

    return ChatCompletionsAdapter(
        model=info.model_id,
        api_key=SecretStr(api_key),
        base_url=base_url,
        stream_usage=True,
        user_uid=signing_uid,
        replay_reasoning=info.provider_id
        in {
            "alibaba",
            "alibaba-cn",
            "deepseek",
            "siliconflow",
            "siliconflow-cn",
            "opencode",
            "opencode-go",
            "zhipuai",
            "zhipuai-coding-plan",
            "zai",
            "zai-coding-plan",
        },
        **kwargs,
    )


def resolve_chat_model_spec(model_spec: str | None, *, fallback: str | None = None) -> str:
    """解析空模型配置，不吞掉已经配置但无效的模型值。

    这里仅处理模型为空时的优先级：请求或配置值、调用方显式 fallback；
    具体模型是否存在、是否为聊天模型仍由 model_cache 校验。
    """
    for candidate in (model_spec, fallback):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    raise ValueError("model spec 不能为空")


class ChatGeminiAdapter(ObserveModelStream, ChatGoogleGenerativeAI):
    """Gemini 复用会话的 SDK 流采样。"""


class ChatAnthropicAdapter(ObserveModelStream, ChatAnthropic):
    """anthropic 家族在每次发送边界重签用户 UID 头，其余行为由上游负责。"""

    user_uid: str | None = Field(default=None, exclude=True)

    @cached_property
    def _client(self):
        """SDK 请求选项支持阶段超时，LangChain 的客户端缓存只接受标量。"""
        client = super()._client
        if "default_request_timeout" not in self.model_fields_set:
            client.timeout = CHAT_HTTP_TIMEOUT
        return client

    @cached_property
    def _async_client(self):
        """异步请求使用相同的阶段超时。"""
        client = super()._async_client
        if "default_request_timeout" not in self.model_fields_set:
            client.timeout = CHAT_HTTP_TIMEOUT
        return client

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        """流式与非流式载荷都附带当次现算的签名。"""
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        _attach_user_uid_headers(payload, self.user_uid)
        return payload


class ChatCompletionsAdapter(ObserveModelStream, ChatOpenAI):
    """在解析边界保留扩展字段，HTTP、重试和工具绑定由上游负责。"""

    replay_reasoning: bool = Field(default=False, exclude=True)
    # 开启 UID 头时的用户 uid；签名在每次发送边界现算，不缓存时间戳。
    user_uid: str | None = Field(default=None, exclude=True)

    def _convert_chunk_to_generation_chunk(self, chunk, default_chunk_class, base_generation_info):
        """在上游丢弃扩展字段前读取推理，并归一化工具续片。"""
        generation = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        if generation is None or not isinstance(generation.message, AIMessageChunk):
            return generation
        message = generation.message
        normalize_tool_call_chunks(message)
        choices = chunk.get("choices") or []
        raw = choices[0].get("delta") if choices else None
        self._add_reasoning(message, _reasoning_content(raw or {}))
        return generation

    def _create_chat_result(self, response, generation_info=None):
        """非流式响应使用同样的字符串兜底。"""
        result = super()._create_chat_result(response, generation_info)
        choices = response["choices"] if isinstance(response, dict) else response.choices
        for generation, choice in zip(result.generations, choices, strict=True):
            raw = choice["message"] if isinstance(choice, dict) else choice.message.model_dump(include={"reasoning_content", "reasoning"})
            self._add_reasoning(generation.message, _reasoning_content(raw))
        return result

    def _add_reasoning(self, message: AIMessage, reasoning: str) -> None:
        """补充简单文本帧的思考，结构化内容交给 SDK。"""
        if not isinstance(message.content, str):
            return
        if not reasoning and not self.replay_reasoning:
            return

        blocks = message.content_blocks
        if self.replay_reasoning:
            # 名单内的供应商沿用原有的文本续片合并格式。
            for block in blocks:
                if block["type"] == "text":
                    block["index"] = "lc_text"
        if reasoning:
            # 通用兜底保留 SDK 的正文位置，供 v3 合并相邻文本帧。
            position = 0 if self.replay_reasoning else len(blocks)
            blocks.insert(position, {"type": "reasoning", "reasoning": reasoning, "index": "lc_reasoning"})
        message.content = blocks
        message.response_metadata["output_version"] = "v1"

    def _get_request_payload(self, input_, *, stop=None, **kwargs):
        """在发送边界还原推理，并将纯文本工具结果序列化为字符串。"""
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        _attach_user_uid_headers(payload, self.user_uid)
        if "messages" not in payload:
            if isinstance(items := payload.get("input"), list):
                # 字符串兜底没有 Responses 的原生思考 ID。
                payload["input"] = [
                    item for item in items if not isinstance(item, dict) or item.get("type") != "reasoning" or item.get("id")
                ]
            return payload
        originals = self._convert_input(input_).to_messages()
        if self.replay_reasoning:
            self._restore_wire_reasoning(originals, payload["messages"])
        _sanitize_wire_invalid_tool_calls(payload["messages"], originals)
        # MCP 等工具返回文本块；部分 Chat Completions 网关只接受字符串工具消息。
        for message in payload["messages"]:
            content = message.get("content")
            if message.get("role") == "tool" and isinstance(content, list):
                if all(isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str) for block in content):
                    message["content"] = "\n".join(block["text"] for block in content)
        return payload

    def _restore_wire_reasoning(self, originals: list, wire_messages: list[dict]) -> None:
        """工具续答时把推理文本回填到 wire 消息，并还原被压平成块列表的文本。"""
        for original, wire in zip(originals, wire_messages, strict=True):
            if not isinstance(original, AIMessage):
                continue
            content = wire.get("content")
            if isinstance(content, list) and all(block.get("type") == "text" for block in content):
                wire["content"] = "".join(block["text"] for block in content) or None
            reasoning = "".join(
                block.get("reasoning", "") for block in original.content_blocks if block["type"] == "reasoning"
            ) or _reasoning_content(original.additional_kwargs)
            if reasoning:
                wire["reasoning_content"] = reasoning


def normalize_tool_call_chunks(message: AIMessageChunk) -> None:
    """将续片空串改为 None，防止 v3 累积覆盖工具首片的名称与 ID。"""
    for tool in message.tool_call_chunks:
        for key in ("name", "id"):
            if tool.get(key) == "":
                tool[key] = None


class GeneralResponse:
    """文本任务的返回值。非流式调用保留 LangChain 归一化的结束原因。"""

    def __init__(self, content, *, finish_reason: str | None = None):
        self.content = content
        self.finish_reason = finish_reason


class LangChainChatAdapter:
    def __init__(self, model, *, model_name: str, base_url: str | None = None, info: dict | None = None):
        self.model = model
        self.model_name = model_name
        self.base_url = base_url
        self.info = info or {}

    async def call(self, message, stream=False):
        """文本任务入口；保留供应商异常类型供调用方判断与重试。"""
        messages = self._normalize_messages(message)
        try:
            if stream:
                return self._stream_response(messages)
            response = await self.model.ainvoke(messages)
            return GeneralResponse(response.text, finish_reason=response.response_metadata.get("normalized_finish_reason"))
        except Exception as e:
            err = f"Error calling model: {e}, URL: {self.base_url}, Model: {self.model_name}"
            logger.error(err)
            raise

    @staticmethod
    def _normalize_messages(message):
        if isinstance(message, str):
            return message
        return convert_to_messages(message)

    async def _stream_response(self, messages):
        async for chunk in self.model.astream(messages):
            if chunk.text:
                yield GeneralResponse(chunk.text)


def select_model(model_spec: str, **kwargs) -> LangChainChatAdapter:
    """为图谱抽取、评估等文本任务装配轻量适配器，非流式调用同时返回结束原因。"""
    if not model_spec:
        raise ValueError("model_spec 不能为空")

    info = _require_chat_model_info(model_spec)

    logger.info(f"Selecting model: {model_spec} (provider_type={info.provider_type})")

    model = load_chat_model(
        model_spec,
        **_langchain_kwargs(info.provider_type, kwargs),
    )
    return LangChainChatAdapter(
        model,
        model_name=info.model_id,
        base_url=info.base_url,
        info={"provider_type": info.provider_type, "provider_id": info.provider_id},
    )


def _require_chat_model_info(spec: str) -> ModelInfo:
    """读取聊天模型信息；spec 未配置或类型不是 chat 时显式失败。"""
    info = model_cache.get_model_info(spec)
    if not info:
        all_specs = model_cache.get_all_specs("chat")
        available_ids = [item.spec for item in all_specs[:10]]
        raise ValueError(f"未找到模型: '{spec}'。可用聊天模型 ({len(all_specs)}): {available_ids}")
    if info.model_type != "chat":
        raise ValueError(f"Model {spec} is not a chat model (type={info.model_type})")
    return info


def _resolve_user_uid(info, uid: str | None) -> str | None:
    """解析需要签名的 uid：开关未开启、未提供 uid 或 uid 为空白时返回 None。

    uid 含 HTTP 头非法字符、或签名密钥读不到时在构图期就显式失败，不等到发送请求才暴露。
    """
    if not info.include_user_uid:
        return None
    if info.provider_type == "gemini":
        raise ValueError("Gemini 供应商暂不支持请求携带用户 ID")
    header_uid = (uid or "").strip()
    if not header_uid:
        return None
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in header_uid):
        raise ValueError(f"uid 含 HTTP 头非法字符，不能注入 {USER_UID_HEADER}")
    _require_user_uid_secret()
    return header_uid


def _require_user_uid_secret() -> str:
    """读取固定 UID 签名密钥；缺失即显式失败，不发出未签名请求。"""
    secret = (os.getenv(USER_UID_SIGNATURE_SECRET_ENV) or "").strip()
    if not secret:
        raise ValueError(f"UID 签名密钥环境变量 {USER_UID_SIGNATURE_SECRET_ENV} 未设置或为空，已拒绝发送未签名的 {USER_UID_HEADER}")
    return secret


def _attach_user_uid_headers(payload: dict, uid: str | None) -> None:
    """把每次现算的 UID 签名头写进出站载荷，调用方自带的请求头保留。"""
    if not uid:
        return
    payload["extra_headers"] = {**(payload.get("extra_headers") or {}), **_build_user_uid_headers(uid)}


def _build_user_uid_headers(uid: str) -> dict[str, str]:
    """为单次出站请求生成新鲜的 UID 签名头。

    模型实例由主 Agent 和摘要长期复用，而网关按 ±300 秒窗口验签，因此时间戳与签名
    只能在每次发送边界现算，不能在构图时固定。密钥读不到时同样显式失败。
    """
    secret = _require_user_uid_secret()
    timestamp = str(int(time.time()))
    return {
        USER_UID_HEADER: uid,
        USER_UID_TIMESTAMP_HEADER: timestamp,
        USER_UID_SIGNATURE_HEADER: _sign_user_uid(secret, uid, timestamp),
    }


def _sign_user_uid(secret: str, uid: str, timestamp: str) -> str:
    """对 uid 与时间戳计算 HMAC-SHA256 签名；规范化消息即外部网关的验签契约。"""
    message = f"uid={uid}\nts={timestamp}"
    return base64.b64encode(hmac.new(secret.encode(), message.encode(), hashlib.sha256).digest()).decode()


def _reasoning_content(message: dict) -> str:
    """读取供应商原始推理文本，保持空白与工具续答输入不变。"""
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _langchain_kwargs(provider_type: str, kwargs: dict) -> dict:
    langchain_kwargs = dict(kwargs.pop("model_params", {}) or {})
    langchain_kwargs.update(kwargs)
    if provider_type == "anthropic" and "max_completion_tokens" in langchain_kwargs:
        langchain_kwargs.setdefault("max_tokens", langchain_kwargs.pop("max_completion_tokens"))
    return langchain_kwargs


def _sanitize_wire_invalid_tool_calls(messages: list[dict], originals: list) -> None:
    """把 wire 消息里来自 invalid_tool_calls 的截断 function 转成失败反馈。

    langchain_openai 把 AIMessage.invalid_tool_calls 序列化成 type:"function"、
    arguments 为截断 JSON 的 tool_call，DeepSeek 等接口因此报参数解析失败。这里在
    发送边界移除截断调用及同批补齐结果，在 content 中保留失败反馈。
    合法调用、其它孤儿结果和原始 checkpoint（LangChain 消息对象）不动。
    """
    filtered = []
    invalid_ids: set[str] = set()
    for wire, original in zip(messages, originals, strict=True):
        # 只过滤同批已删除调用的补齐结果，后续 AI 复用相同 ID 仍是独立调用。
        if wire.get("role") == "tool" and wire.get("tool_call_id") in invalid_ids:
            continue
        filtered.append(wire)
        if not isinstance(original, AIMessage):
            if wire.get("role") != "tool":
                invalid_ids = set()
            continue
        invalid = list(original.invalid_tool_calls or [])
        invalid_ids = {call.get("id") for call in invalid if call.get("id")}
        if not invalid:
            continue
        tool_calls = wire.get("tool_calls")
        if isinstance(tool_calls, list):
            kept = [call for call in tool_calls if call.get("id") not in invalid_ids]
            if kept:
                wire["tool_calls"] = kept
            else:
                wire.pop("tool_calls", None)
        feedback = "；".join(
            f"[工具调用失败] {call.get('name') or 'unknown'}: {call.get('error') or 'arguments malformed or truncated'}" for call in invalid
        )
        content = wire.get("content")
        if isinstance(content, list):
            content.append({"type": "text", "text": feedback})
        elif content:
            wire["content"] = [{"type": "text", "text": content}, {"type": "text", "text": feedback}]
        else:
            wire["content"] = [{"type": "text", "text": feedback}]
    messages[:] = filtered
