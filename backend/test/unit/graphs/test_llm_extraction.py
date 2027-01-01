"""图谱抽取区分模型主动结束与达到输出上限。"""

import pytest

from yuxi.modules.knowledge.graphs.extractors.llm import LLMGraphExtractor
from yuxi.modules.models.chat import ChatCompletionsAdapter, LangChainChatAdapter


@pytest.mark.parametrize("responses_api", [False, True])
@pytest.mark.parametrize("limited", [True, False])
async def test_extraction_rejects_token_limit_even_when_json_can_be_repaired(httpx_mock, responses_api, limited):
    """相同的可修复正文，只有明确达到输出上限的响应需要重试。"""
    model = ChatCompletionsAdapter(model="gpt-4o", api_key="test-key", base_url="http://test.local/v1", use_responses_api=responses_api)
    extractor = LLMGraphExtractor()
    extractor._model = LangChainChatAdapter(model, model_name="gpt-4o")
    content = '{"relations": ['

    if responses_api:
        body = {
            "id": "resp_test",
            "object": "response",
            "status": "incomplete" if limited else "completed",
            "incomplete_details": {"reason": "max_output_tokens"} if limited else None,
            "output": [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": content, "annotations": []}]}],
        }
    else:
        message = {"role": "assistant", "content": content}
        body = {"choices": [{"message": message, "finish_reason": "length" if limited else "stop"}]}
    httpx_mock.add_response(json=body)

    if limited:
        with pytest.raises(ValueError, match="输出上限"):
            await extractor.extract("分块正文")
    else:
        assert await extractor.extract("分块正文") == {"relations": []}
