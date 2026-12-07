"""Stubbed IMRaD generation tests. No Groq, Chroma, FastEmbed or database.

Run from ``backend/`` with the backend stopped:

    python -m pytest tests/test_imrad_generation.py -q
"""
import json
import logging
import sys
import time
import types

import pytest

# Stub the two heavy import-time singletons before services.rag imports them,
# so these tests never load Chroma/FastEmbed or lock the local index.
if "services.vectorstore" not in sys.modules:
    _vectorstore_module = types.ModuleType("services.vectorstore")
    _vectorstore_module.vectorstore_service = object()
    sys.modules["services.vectorstore"] = _vectorstore_module
if "services.reranker" not in sys.modules:
    _reranker_module = types.ModuleType("services.reranker")
    _reranker_module.reranker_service = object()
    sys.modules["services.reranker"] = _reranker_module

from config import (  # noqa: E402
    ASK_EVAL_MAX_CALL_TOKENS,
    ASK_EVAL_RESERVE_TOKENS,
    ASK_EVAL_TPM_BUDGET,
    IMRAD_MAX_COMPLETION_TOKENS,
    IMRAD_RETRY_COMPLETION_TOKENS,
)
from services import rag  # noqa: E402
from services.repository_qa import RepositoryQAUnavailable  # noqa: E402
from services.token_limiter import TokenLimiter  # noqa: E402

VALID_JSON = json.dumps({
    "introduction": "Introduction summary.",
    "methods": "Methods summary.",
    "results": "Results summary.",
    "discussion": "Discussion summary.",
})


class _Response:
    def __init__(self, content, finish_reason="stop", completion_tokens=120):
        self.content = content
        self.response_metadata = {
            "finish_reason": finish_reason,
            "token_usage": {
                "completion_tokens": completion_tokens,
                "total_tokens": completion_tokens + 300,
            },
        }


class _FakeLLM:
    def __init__(self, response):
        self.response = response
        self.calls = 0

    async def ainvoke(self, messages):
        self.calls += 1
        return self.response


class _BoomLLM:
    def __init__(self, message):
        self.message = message

    async def ainvoke(self, messages):
        raise RuntimeError(self.message)


class _Research:
    id = 26
    title = "Irrigation scheduling for small farms"
    abstract = "An abstract about soil moisture sensors."
    source_stem = "irrigation-scheduling"


def _docs(count=3):
    return [
        types.SimpleNamespace(
            page_content=f"Excerpt number {index} about the paper.",
            metadata={"page": index + 1},
        )
        for index in range(count)
    ]


def _service():
    """A real service (no network) with a fresh limiter."""
    service = rag.RAGService()
    service._limiter = TokenLimiter(ASK_EVAL_TPM_BUDGET, ASK_EVAL_RESERVE_TOKENS)
    return service


def test_imrad_client_uses_low_reasoning_and_new_caps():
    service = rag.RAGService()
    initial_kwargs = service._imrad_llm.model_kwargs
    retry_kwargs = service._imrad_llm_retry.model_kwargs

    assert initial_kwargs["reasoning_effort"] == "low"
    assert initial_kwargs["include_reasoning"] is False
    assert initial_kwargs["max_completion_tokens"] == 1500
    assert retry_kwargs["reasoning_effort"] == "low"
    assert retry_kwargs["include_reasoning"] is False
    assert retry_kwargs["max_completion_tokens"] == 2100
    assert retry_kwargs["max_completion_tokens"] > initial_kwargs["max_completion_tokens"]


def test_prompt_budget_is_not_smaller_than_before():
    # Before the change: (3500 - 900 - 400) * 4 = 8800 chars.
    assert rag.RAGService._imrad_prompt_char_budget() >= 8800


def test_limiter_admits_imrad_in_an_empty_window():
    limiter = TokenLimiter(ASK_EVAL_TPM_BUDGET, ASK_EVAL_RESERVE_TOKENS)
    prompt_estimate = rag.RAGService._imrad_prompt_char_budget() // 4 + 400
    call_size = prompt_estimate + max(
        IMRAD_MAX_COMPLETION_TOKENS, IMRAD_RETRY_COMPLETION_TOKENS,
    )
    admissible = ASK_EVAL_TPM_BUDGET - limiter.reserve_tokens

    assert call_size <= admissible
    assert call_size <= ASK_EVAL_MAX_CALL_TOKENS
    event = limiter.reserve_for_eval(prompt_estimate, time.monotonic() + 5)
    assert event is not None
    limiter.settle(event, 0)


@pytest.mark.asyncio
async def test_truncated_first_answer_is_fixed_by_the_larger_retry_cap():
    service = _service()
    first = _FakeLLM(_Response(
        '{"introduction": "cut off', finish_reason="length",
        completion_tokens=IMRAD_MAX_COMPLETION_TOKENS,
    ))
    second = _FakeLLM(_Response(VALID_JSON))
    service._imrad_llm = first
    service._imrad_llm_retry = second

    sections, total, estimate = await service._generate_imrad_sections(
        _Research(), _docs(),
    )

    assert sections["introduction"] == "Introduction summary."
    assert first.calls == 1
    assert second.calls == 1
    assert total > 0
    assert estimate > 0
    assert service._imrad_llm_retry is not service._imrad_llm


@pytest.mark.asyncio
async def test_two_bad_answers_raise_ai_unavailable_and_log_finish_reason(caplog):
    service = _service()
    first = _FakeLLM(_Response(
        "TOPSECRET_ANSWER_TEXT", finish_reason="length",
        completion_tokens=IMRAD_MAX_COMPLETION_TOKENS,
    ))
    second = _FakeLLM(_Response(
        "TOPSECRET_ANSWER_TEXT_AGAIN", finish_reason="length",
        completion_tokens=IMRAD_RETRY_COMPLETION_TOKENS,
    ))
    service._imrad_llm = first
    service._imrad_llm_retry = second

    caplog.set_level(logging.WARNING, logger="services.rag")
    with pytest.raises(RepositoryQAUnavailable) as error:
        await service._generate_imrad_sections(_Research(), _docs())

    assert error.value.reason == "ai_unavailable"
    assert "finish_reason=length" in caplog.text
    assert "two unusable answers" in caplog.text
    assert "TOPSECRET_ANSWER_TEXT" not in caplog.text


@pytest.mark.asyncio
async def test_provider_error_logs_exception_class_and_no_text(caplog):
    service = _service()
    service._imrad_llm = _BoomLLM("TOPSECRET_PROVIDER_TEXT")
    service._imrad_llm_retry = _BoomLLM("TOPSECRET_PROVIDER_TEXT")

    caplog.set_level(logging.WARNING, logger="services.repository_qa")
    with pytest.raises(RepositoryQAUnavailable):
        await service._call_imrad_llm("prompt", 10)

    assert "exception=RuntimeError" in caplog.text
    assert "reason=ai_unavailable" in caplog.text
    assert "TOPSECRET_PROVIDER_TEXT" not in caplog.text


@pytest.mark.asyncio
async def test_failed_generation_is_never_saved(monkeypatch):
    service = _service()
    saved = {"called": False}

    async def no_cache(*args, **kwargs):
        return None

    async def retrieve(*args, **kwargs):
        return _docs()

    async def fail(*args, **kwargs):
        raise RepositoryQAUnavailable()

    async def save(*args, **kwargs):
        saved["called"] = True
        return {}

    monkeypatch.setattr(service, "_read_imrad_cache", no_cache)
    monkeypatch.setattr(service, "_retrieve_imrad_docs", retrieve)
    monkeypatch.setattr(service, "_generate_imrad_sections", fail)
    monkeypatch.setattr(service, "_save_imrad_cache", save)

    with pytest.raises(RepositoryQAUnavailable):
        await service.get_imrad_summary(_Research(), db=None)

    assert saved["called"] is False
