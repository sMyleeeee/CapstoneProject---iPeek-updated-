"""
services/ask_evaluation.py
--------------------------
Librarian-only AI evaluation of Ask answers (DeepEval + a Groq judge).

DeepEval is imported lazily inside the evaluation path so a broken/incomplete
install can never break Ask or app startup. Telemetry and dotenv autoloading
are disabled before that import. Judge prompts, answers, excerpts and reasons
are never logged and never returned; only reason codes, lengths, call counts
and token counts are logged.

Nothing here is persisted except the scores-only AskEvaluation rows written by
the route after a successful evaluation. The evaluated text lives only in the
bounded in-memory eval store (15 minutes, 200 entries).
"""
import asyncio
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone

# Must be set BEFORE deepeval is imported. They are set repeatedly here (and
# the import stays inside _load_deepeval) so an early import elsewhere cannot
# re-enable telemetry. CONFIDENT_API_KEY is intentionally never set.
os.environ["DEEPEVAL_TELEMETRY_OPT_OUT"] = "1"
os.environ["DEEPEVAL_TELEMETRY_ENABLED"] = "false"
os.environ["ERROR_REPORTING"] = "false"
os.environ["DEEPEVAL_DISABLE_DOTENV"] = "1"
os.environ["CONFIDENT_TRACING_ENABLED"] = "false"

from config import (  # noqa: E402
    ASK_EVAL_DEBUG_REASONS,
    ASK_EVAL_DEBUG_REASONS_FILE,
    ASK_EVAL_ENABLED,
    ASK_EVAL_MAX_ENTRIES,
    ASK_EVAL_PENALIZE_AMBIGUOUS,
    ASK_EVAL_RATE_LIMIT_SECONDS,
    ASK_EVAL_TIMEOUT_SECONDS,
    ASK_EVAL_TTL_SECONDS,
    GROQ_API_KEY,
    LLM_MODEL,
)
from services.repository_qa import (  # noqa: E402
    RepositoryQAError,
    RepositoryQARateLimited,
    RepositoryQATimeout,
    RepositoryQAUnavailable,
    _is_groq_error,
    _log_provider_failure,
    _provider_exception,
)
from services.token_limiter import (  # noqa: E402
    LimiterCancelled,
    LimiterTimeout,
    TokenLimiter,
    shared_token_limiter,
)

logger = logging.getLogger(__name__)

EVAL_STATUS = "evaluated"
EVAL_PARTIAL_STATUS = "partial"
JUDGE_LABEL = "AI-judged"
_METRIC_NAMES = ("faithfulness", "answer_relevancy")
_CITATION_MARKER_RE = re.compile(r"\[\d+\]")


class AskEvaluationError(RepositoryQAError):
    status_code = 500
    reason = "internal_error"
    retryable = True

    def __init__(self, message=None, retry_after_seconds=None, retryable=None):
        super().__init__(
            message=message,
            retry_after_seconds=retry_after_seconds,
            retryable=retryable,
        )


class AskEvaluationForbidden(AskEvaluationError):
    status_code = 403
    reason = "forbidden_role"
    retryable = False
    default_message = "Only librarians can evaluate Ask answers."


class AskEvaluationExpired(AskEvaluationError):
    status_code = 404
    reason = "eval_expired"
    retryable = True
    default_message = "This evaluation token has expired. Ask the question again."


class AskEvaluationInProgress(AskEvaluationError):
    status_code = 409
    reason = "eval_in_progress"
    retryable = True
    default_message = "An evaluation is already running. Please wait and try again."

    def __init__(self, retry_after_seconds: int | None = 5):
        super().__init__(retry_after_seconds=retry_after_seconds)


class AskEvaluationUnavailable(AskEvaluationError):
    status_code = 503
    reason = "eval_unavailable"
    retryable = False
    default_message = "AI evaluation is temporarily unavailable."


class AskEvaluationCancelled(AskEvaluationError):
    """The client disconnected or a newer Ask made this evaluation stale."""

    status_code = 409
    reason = "eval_cancelled"
    retryable = True
    default_message = (
        "This evaluation was stopped because a new question started. "
        "Evaluate the new answer instead."
    )


# Kept as an alias so older call sites/tests keep importing it. The real
# implementation is shared with Ask (services/token_limiter.py).
_TokenLimiter = TokenLimiter


class _EvaluationAbandoned(Exception):
    """Internal: the client went away or a newer Ask superseded this run."""


class _JudgeRetry(Exception):
    """Internal: retry the judge call once after this many seconds."""

    def __init__(self, retry_after: float):
        self.retry_after = max(0.0, float(retry_after))
        super().__init__(self.retry_after)


class _EvalStore:
    """Bounded in-memory eval entries; nothing is written to disk."""

    def __init__(self, ttl_seconds: int, max_entries: int, clock=None):
        self.ttl_seconds = int(ttl_seconds)
        self.max_entries = int(max_entries)
        self._clock = clock or time.monotonic
        self._data: OrderedDict[str, dict] = OrderedDict()
        self._lock = threading.Lock()

    def _prune(self, now: float) -> None:
        while self._data:
            token, entry = next(iter(self._data.items()))
            if entry["expires_at"] > now:
                break
            self._data.pop(token, None)

    def create(self, question: str, answer_prose: str, retrieval_context: list) -> str:
        token = secrets.token_urlsafe(24)
        now = self._clock()
        with self._lock:
            self._prune(now)
            while len(self._data) >= self.max_entries and self._data:
                self._data.popitem(last=False)
            self._data[token] = {
                "question": question,
                "answer_prose": answer_prose,
                "retrieval_context": list(retrieval_context),
                "expires_at": now + self.ttl_seconds,
                "result": None,
            }
        return token

    def get(self, token: str) -> dict | None:
        now = self._clock()
        with self._lock:
            self._prune(now)
            return self._data.get(token)

    def set_result(self, token: str, result: dict) -> None:
        with self._lock:
            entry = self._data.get(token)
            if entry is not None and entry["expires_at"] > self._clock():
                entry["result"] = result

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


def _load_deepeval():
    """Import DeepEval lazily. Any failure becomes eval_unavailable."""
    try:
        from deepeval.metrics import AnswerRelevancyMetric, FaithfulnessMetric
        from deepeval.models import DeepEvalBaseLLM
        from deepeval.test_case import LLMTestCase
    except Exception:
        logger.warning("Ask evaluation unavailable (reason=eval_unavailable)")
        raise AskEvaluationUnavailable() from None
    return {
        "DeepEvalBaseLLM": DeepEvalBaseLLM,
        "FaithfulnessMetric": FaithfulnessMetric,
        "AnswerRelevancyMetric": AnswerRelevancyMetric,
        "LLMTestCase": LLMTestCase,
    }


def _chat_groq_factory(**kwargs):
    from langchain_groq import ChatGroq

    return ChatGroq(**kwargs)


def _strip_citation_markers(text: str) -> str:
    cleaned = _CITATION_MARKER_RE.sub("", text or "")
    return " ".join(cleaned.split())


def _usage_total(response) -> int | None:
    usage = getattr(response, "usage_metadata", None)
    if isinstance(usage, dict) and usage.get("total_tokens"):
        try:
            return int(usage["total_tokens"])
        except (TypeError, ValueError):
            return None
    metadata = getattr(response, "response_metadata", None) or {}
    token_usage = metadata.get("token_usage") if isinstance(metadata, dict) else None
    if isinstance(token_usage, dict) and token_usage.get("total_tokens"):
        try:
            return int(token_usage["total_tokens"])
        except (TypeError, ValueError):
            return None
    return None


def _message_text(response) -> str:
    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return str(content or "")


def _build_judge_llm(
    DeepEvalBaseLLM, limiter: _TokenLimiter, deadline: float, stats: dict,
    should_stop=None,
):
    """Create the Groq judge class lazily (so deepeval is never imported at
    module load time). `stats` collects numbers only (call count, total
    tokens and how many calls reported usage); nothing else is recorded."""

    class GroqJudgeLLM(DeepEvalBaseLLM):
        def __init__(self):
            super().__init__(model=LLM_MODEL)

        def load_model(self):
            # temperature 0; no client retries; JSON mode. Whether Groq
            # accepts response_format for this model is verified live only.
            return _chat_groq_factory(
                model=LLM_MODEL,
                api_key=GROQ_API_KEY,
                temperature=0,
                max_retries=0,
                model_kwargs={
                    "reasoning_effort": "low",
                    "include_reasoning": False,
                    "response_format": {"type": "json_object"},
                },
            )

        def get_model_name(self):
            return LLM_MODEL

        def _sleep_with_deadline(self, seconds: float) -> None:
            end = time.monotonic() + max(0.0, float(seconds))
            while True:
                self._check_stop()
                now = time.monotonic()
                if now > deadline:
                    raise RepositoryQATimeout()
                remaining = min(end, deadline) - now
                if remaining <= 0:
                    return
                # Short slices so an abort is noticed within about one second
                # even during a long provider retry wait.
                time.sleep(min(remaining, 1.0))

        def _check_stop(self) -> None:
            if should_stop is not None and should_stop():
                raise _EvaluationAbandoned()

        def _reserve(self, estimated: int):
            try:
                return limiter.reserve_for_eval(
                    estimated, deadline=deadline, should_stop=should_stop,
                )
            except LimiterTimeout:
                raise RepositoryQATimeout() from None
            except LimiterCancelled:
                raise _EvaluationAbandoned() from None

        def _invoke(self, prompt: str) -> str:
            self._check_stop()
            if time.monotonic() > deadline:
                raise RepositoryQATimeout()

            estimated = max(1, len(prompt) // 4 + 400)
            reservation = self._reserve(estimated)
            self._check_stop()

            def _call(attempt: int):
                stats["calls"] += 1
                try:
                    return self.model.invoke(prompt)
                except Exception as exc:
                    if not _is_groq_error(exc):
                        logger.warning(
                            "Ask evaluation judge call failed (reason=ai_unavailable)"
                        )
                        raise RepositoryQAUnavailable() from None
                    mapped = _provider_exception(exc)
                    _log_provider_failure("judge", mapped, attempt)
                    if mapped.reason == "ai_rate_limited":
                        if mapped.retry_after_seconds is None:
                            mapped.retry_after_seconds = 60
                        if mapped.retry_after_seconds <= 60 and attempt == 1:
                            logger.info(
                                "Ask evaluation judge retrying (attempt=2 "
                                "reason=ai_rate_limited retry_after=%s)",
                                mapped.retry_after_seconds,
                            )
                            raise _JudgeRetry(
                                mapped.retry_after_seconds
                            ) from None
                    raise mapped from None

            try:
                try:
                    response = _call(1)
                except _JudgeRetry as retry:
                    self._sleep_with_deadline(retry.retry_after)
                    self._check_stop()
                    # The rejected call spent nothing; reserve again for the
                    # retry so every call waits on the shared budget.
                    limiter.settle(reservation, 0)
                    reservation = self._reserve(estimated)
                    response = _call(2)
                self._check_stop()
                total = _usage_total(response)
                limiter.settle(reservation, total)
                if total:
                    stats["tokens"] += int(total)
                    stats["usage_calls"] += 1
                return _message_text(response)
            except RepositoryQAError:
                raise
            except _EvaluationAbandoned:
                raise

        def generate(self, prompt, *args, **kwargs):
            # `schema` (when supplied by deepeval) is intentionally ignored:
            # the model runs in JSON mode and returns a JSON string.
            return self._invoke(prompt)

        async def a_generate(self, prompt, *args, **kwargs):
            return await asyncio.to_thread(self._invoke, prompt)

    return GroqJudgeLLM()


class _AskEvaluationService:
    def __init__(self):
        # Shared with Ask: Ask reserves/settles its own calls here.
        self.limiter = shared_token_limiter
        self.store = _EvalStore(ASK_EVAL_TTL_SECONDS, ASK_EVAL_MAX_ENTRIES)
        self._busy = threading.Lock()
        self._user_lock = threading.Lock()
        self._user_last: dict[int, float] = {}
        # Per-user Ask generation counter. An evaluation records the value it
        # started from and stops as soon as a newer Ask exists.
        self._ask_lock = threading.Lock()
        self._ask_generation: dict[int, int] = {}

    # ── Ask priority / abandonment ──────────────────────────────────

    def note_ask_started(self, user_id: int) -> None:
        with self._ask_lock:
            self._ask_generation[user_id] = (
                self._ask_generation.get(user_id, 0) + 1
            )

    def ask_generation(self, user_id: int) -> int:
        with self._ask_lock:
            return self._ask_generation.get(user_id, 0)

    def _newer_ask_started(self, user_id: int, started_at: int) -> bool:
        return self.ask_generation(user_id) > started_at

    # ── token creation (called from Ask) ─────────────────────────────

    def create_token(self, question: str, answer_prose: str, retrieval_context: list) -> str:
        return self.store.create(question, answer_prose, retrieval_context)

    # ── evaluation ───────────────────────────────────────────────────

    def _check_user_rate(self, user_id: int) -> None:
        if ASK_EVAL_RATE_LIMIT_SECONDS <= 0:
            return
        now = time.monotonic()
        with self._user_lock:
            last = self._user_last.get(user_id)
            if last is not None and now - last < ASK_EVAL_RATE_LIMIT_SECONDS:
                wait = max(1, int(ASK_EVAL_RATE_LIMIT_SECONDS - (now - last)) + 1)
                raise RepositoryQARateLimited(
                    message="Please wait before starting another evaluation.",
                    retry_after_seconds=wait,
                )
            self._user_last[user_id] = now

    def _write_debug_reason(self, metric_name: str, reason) -> None:
        if not ASK_EVAL_DEBUG_REASONS or not ASK_EVAL_DEBUG_REASONS_FILE:
            return
        if not isinstance(reason, str) or not reason:
            return
        try:
            with open(ASK_EVAL_DEBUG_REASONS_FILE, "a", encoding="utf-8") as handle:
                handle.write(
                    f"{datetime.now(timezone.utc).isoformat()} {metric_name}: "
                    f"{reason}\n"
                )
        except Exception:
            logger.warning("Ask evaluation debug reason could not be written")

    def _run_with_lock(self, entry: dict, deadline: float, should_stop=None) -> dict:
        if not self._busy.acquire(blocking=False):
            raise AskEvaluationInProgress()
        try:
            return self._run_evaluation(entry, deadline, should_stop)
        finally:
            self._busy.release()

    def _run_evaluation(self, entry: dict, deadline: float, should_stop=None) -> dict:
        if time.monotonic() > deadline:
            raise RepositoryQATimeout()
        if should_stop is not None and should_stop():
            raise _EvaluationAbandoned()

        loaded = _load_deepeval()
        stats = {"calls": 0, "tokens": 0, "usage_calls": 0}
        judge = _build_judge_llm(
            loaded["DeepEvalBaseLLM"], self.limiter, deadline, stats,
            should_stop=should_stop,
        )
        test_case = loaded["LLMTestCase"](
            input=entry["question"],
            actual_output=_strip_citation_markers(entry["answer_prose"]),
            retrieval_context=list(entry["retrieval_context"]),
        )

        metric_classes = {
            "faithfulness": loaded["FaithfulnessMetric"],
            "answer_relevancy": loaded["AnswerRelevancyMetric"],
        }
        scores: dict[str, float] = {}
        failed: list[str] = []

        try:
            for name in _METRIC_NAMES:
                if should_stop is not None and should_stop():
                    raise _EvaluationAbandoned()
                if time.monotonic() > deadline:
                    raise RepositoryQATimeout()
                try:
                    metric_kwargs = {
                        "model": judge,
                        "threshold": 0.5,
                        "async_mode": False,
                        "strict_mode": False,
                        "include_reason": ASK_EVAL_DEBUG_REASONS,
                    }
                    if name == "faithfulness":
                        # "idk" claim verdicts count as unfaithful by default.
                        metric_kwargs["penalize_ambiguous_claims"] = (
                            ASK_EVAL_PENALIZE_AMBIGUOUS
                        )
                    metric = metric_classes[name](**metric_kwargs)
                    score = metric.measure(
                        test_case,
                        _show_indicator=False,
                        _log_metric_to_confident=False,
                    )
                    scores[name] = float(score)
                    if ASK_EVAL_DEBUG_REASONS:
                        self._write_debug_reason(name, getattr(metric, "reason", None))
                    logger.info("Ask evaluation metric complete (metric=%s)", name)
                except RepositoryQAError:
                    # Provider/timeout/daily errors are not partial results.
                    raise
                except Exception as exc:
                    if _is_groq_error(exc):
                        raise _provider_exception(exc) from None
                    failed.append(name)
                    logger.warning(
                        "Ask evaluation metric failed (metric=%s reason=metric_failed)",
                        name,
                    )
        finally:
            # Numbers only: how many judge calls were made and the tokens the
            # provider reported. Never log prompts, answers or reasons here.
            logger.info(
                "Ask evaluation judge usage (calls=%d usage_calls=%d total_tokens=%d)",
                stats["calls"], stats["usage_calls"], stats["tokens"],
            )

        if not scores:
            raise RepositoryQAUnavailable()

        status = EVAL_PARTIAL_STATUS if failed else EVAL_STATUS
        return {
            "status": status,
            "faithfulness": scores.get("faithfulness"),
            "answer_relevancy": scores.get("answer_relevancy"),
            "judge": JUDGE_LABEL,
            "model": LLM_MODEL,
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
        }

    async def evaluate(
        self, eval_token: str, user_id: int, db,
        disconnected=None,
    ) -> dict:
        if not ASK_EVAL_ENABLED:
            raise AskEvaluationUnavailable()

        entry = self.store.get(eval_token)
        if entry is None:
            raise AskEvaluationExpired()
        if entry.get("result") is not None:
            return dict(entry["result"])

        # A second request while an evaluation is running must be 409, not
        # the short double-click guard's 429.
        if self._busy.locked():
            raise AskEvaluationInProgress()
        self._check_user_rate(user_id)

        started_at = self.ask_generation(user_id)

        def should_stop() -> bool:
            try:
                if disconnected is not None and disconnected():
                    return True
            except Exception:
                pass
            return self._newer_ask_started(user_id, started_at)

        deadline = time.monotonic() + ASK_EVAL_TIMEOUT_SECONDS
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    self._run_with_lock, entry, deadline, should_stop,
                ),
                timeout=ASK_EVAL_TIMEOUT_SECONDS,
            )
        except _EvaluationAbandoned:
            # Partial results are discarded and nothing is stored.
            logger.info("Ask evaluation stopped (reason=eval_cancelled)")
            raise AskEvaluationCancelled() from None
        except asyncio.TimeoutError:
            logger.warning("Ask evaluation timed out (reason=ai_timeout)")
            raise RepositoryQATimeout() from None

        self.store.set_result(eval_token, result)

        # Scores only; a storage failure must never block the response.
        try:
            from models import AskEvaluation

            db.add(AskEvaluation(
                faithfulness=result.get("faithfulness"),
                answer_relevancy=result.get("answer_relevancy"),
                judge=result.get("judge", JUDGE_LABEL),
                model=result.get("model", LLM_MODEL),
            ))
            await db.commit()
        except Exception:
            try:
                await db.rollback()
            except Exception:
                pass
            logger.warning("Ask evaluation row could not be stored (reason=storage_failed)")

        return dict(result)


ask_evaluation_service = _AskEvaluationService()
