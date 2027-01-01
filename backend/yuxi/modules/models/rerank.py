import asyncio
import math
from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import Any

import aiohttp
import numpy as np

from yuxi.infrastructure.observability.logging import logger
from yuxi.modules.models.providers.cache import model_cache
from yuxi.modules.models.utils import get_docker_safe_url


def sigmoid(x):
    return 1 / (1 + np.exp(-x))


class BaseReranker(ABC):
    def __init__(self, model_name, api_key, base_url, **kwargs):
        self.url = get_docker_safe_url(base_url)
        self.model = model_name
        self.api_key = api_key
        self.headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        self.session: aiohttp.ClientSession | None = None
        self.timeout = aiohttp.ClientTimeout(total=30)
        self.parameters: dict[str, Any] = dict(kwargs.get("parameters", {}))

    async def _ensure_session(self) -> None:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession(headers=self.headers, timeout=self.timeout)

    @abstractmethod
    def _build_payload(self, query: str, documents: list[str]) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def _extract_results(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def acompute_score(
        self,
        sentence_pairs: Sequence[Sequence[str]],
        batch_size: int = 32,
        max_length: int = 512,
        normalize: bool = True,
    ) -> list[float]:
        """按输入顺序评分。保留旧调用的 max_length，供应商请求不使用该长度。"""
        if not sentence_pairs or len(sentence_pairs) < 2:
            return []

        query, sentences = sentence_pairs[0], sentence_pairs[1]
        documents = [sentences] if isinstance(sentences, str) else list(sentences)

        if not documents:
            return []

        await self._ensure_session()

        all_scores: list[float] = []
        batch_size = max(1, int(batch_size))
        total_batches = (len(documents) + batch_size - 1) // batch_size

        for batch_no, start in enumerate(range(0, len(documents), batch_size), start=1):
            batch = documents[start : start + batch_size]
            try:
                scores = await self._batch_rerank(query, batch)
                all_scores.extend(scores)
                logger.debug(f"Reranking batch {batch_no}/{total_batches} completed")
            except Exception as exc:
                logger.error(f"Reranking batch {batch_no} failed: {exc}")
                # 占位数量等于该批文档数。负无穷经同一 sigmoid 后仍低于任何有限真实分。
                all_scores.extend([float("-inf")] * len(batch))

        if normalize:
            all_scores = [float(sigmoid(score)) for score in all_scores]

        return all_scores

    async def _batch_rerank(self, query: str, documents: list[str]) -> list[float]:
        if not documents:
            return []

        payload = self._build_payload(query, documents)

        await self._ensure_session()
        assert self.session is not None

        try:
            async with self.session.post(self.url, json=payload) as response:
                response.raise_for_status()
                result: dict[str, Any] = await response.json()
        except TimeoutError as exc:
            total_timeout = self.timeout.total if self.timeout else 0.0
            logger.error(f"Reranking request timeout after {total_timeout:.1f}s")
            raise exc
        except aiohttp.ClientError as exc:
            logger.error(f"Reranking request failed: {exc}")
            raise exc

        results = self._extract_results(result)
        if len(results) != len(documents):
            raise ValueError("Rerank response must contain one result per document")

        scores = [0.0] * len(documents)
        seen = set()
        for entry in results:
            if not isinstance(entry, dict):
                raise ValueError("Rerank response contains an invalid result")
            index = entry.get("index")
            if type(index) is not int or not 0 <= index < len(documents) or index in seen:
                raise ValueError("Rerank response contains an invalid or duplicate index")

            raw_score = entry.get("relevance_score")
            if isinstance(raw_score, bool):
                raise ValueError("Rerank response contains an invalid relevance_score")
            try:
                score = float(raw_score)
            except (TypeError, ValueError, OverflowError):
                raise ValueError("Rerank response contains an invalid relevance_score") from None
            if not math.isfinite(score):
                raise ValueError("Rerank response contains a non-finite relevance_score")

            seen.add(index)
            scores[index] = score

        return scores

    async def test_connection(self) -> tuple[bool, str]:
        try:
            scores = await self._batch_rerank("test query", ["test document"])
            if scores:
                return True, "连接正常"
            return False, "响应无效"
        except Exception as e:
            error_msg = str(e)
            logger.error(f"Rerank connection test failed: {error_msg}")
            return False, error_msg
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        if self.session and not self.session.closed:
            await self.session.close()

    def __del__(self) -> None:
        if self.session and not self.session.closed:
            try:
                loop = asyncio.get_event_loop()
            except RuntimeError:
                asyncio.run(self.aclose())
                return

            if loop.is_closed():
                asyncio.run(self.aclose())
            elif not loop.is_running():
                loop.run_until_complete(self.aclose())


class OpenAIReranker(BaseReranker):
    def _build_payload(self, query: str, documents: list[str]) -> dict[str, Any]:
        return {
            "model": self.model,
            "query": query,
            "documents": documents,
        }

    def _extract_results(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        return list(result.get("results", []))


class DashscopeReranker(BaseReranker):
    def _build_payload(self, query: str, documents: list[str]) -> dict[str, Any]:
        params = {"top_n": len(documents), "return_documents": False}
        instruct = self.parameters.get("instruct")
        if instruct:
            params["instruct"] = instruct
        return {
            "model": self.model,
            "input": {"query": query, "documents": documents},
            "parameters": params,
        }

    def _extract_results(self, result: dict[str, Any]) -> list[dict[str, Any]]:
        return list(result.get("output", {}).get("results", []))


def get_reranker(model_id: str, **kwargs) -> BaseReranker:
    """选择供应商协议，调用参数覆盖模型配置中的同名参数。"""
    info = model_cache.get_model_info(model_id)
    if not info:
        raise ValueError(f"Unknown reranker model spec: {model_id}")
    if info.model_type != "rerank":
        raise ValueError(f"Model {model_id} is not a rerank model (type={info.model_type})")
    if not info.api_key:
        raise ValueError(f"{info.display_name} api_key is required")

    parameters = dict(info.extra.get("parameters") or {})
    parameters.update(kwargs.pop("parameters", {}) or {})
    protocol = info.extra.get("rerank_protocol") or info.extra.get("protocol")
    adapter = DashscopeReranker if protocol == "dashscope" else OpenAIReranker
    return adapter(model_name=info.model_id, api_key=info.api_key, base_url=info.base_url, parameters=parameters, **kwargs)
