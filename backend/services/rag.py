"""
services/rag.py
-----------------
Retrieval-Augmented Generation, wrapped as RAGService.

Pipeline: query -> ChromaDB cosine similarity (top 20, approved-only)
-> reranker (top 5) -> Groq LLM (async .ainvoke, never blocks event loop)

CACHING: unlike the original Flask system's in-memory dict, results are
cached in the AIAnalysis table, keyed by research_id — survives server
restarts. Cache is cleared by clear_cache_for() whenever the underlying
paper's content changes (delete, resubmission).
"""
import asyncio
import json
import logging
import re
import threading
import time
from datetime import datetime, timezone

from langchain_core.messages import HumanMessage
from langchain_core.prompts import PromptTemplate
from langchain_core.output_parsers import StrOutputParser
from langchain_groq import ChatGroq
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import (
    ASK_EVAL_MAX_CALL_TOKENS,
    GROQ_API_KEY,
    IMRAD_CHUNKS_PER_SECTION,
    IMRAD_MAX_COMPLETION_TOKENS,
    IMRAD_NEGATIVE_TTL_SECONDS,
    IMRAD_PACING_MAX_WAIT_SECONDS,
    IMRAD_RETRY_COMPLETION_TOKENS,
    LLM_MODEL,
    RETRIEVAL_TOP_K,
    SCORE_THRESHOLD,
)
from models import AIAnalysis, Research, StatusEnum
from services.repository_qa import (
    RepositoryQAError,
    RepositoryQAProviderRateLimited,
    RepositoryQASearchUnavailable,
    RepositoryQAUnavailable,
    log_provider_failure,
    map_provider_exception,
    provider_usage_total,
)
from services.token_limiter import LimiterTimeout, shared_token_limiter
from services.vectorstore import vectorstore_service
from services.reranker import reranker_service

logger = logging.getLogger(__name__)

CITATION_RULE = """
CITATION RULE: You may synthesize, paraphrase, and connect ideas across the
context in your own words — you are not limited to copying sentences. However,
every factual claim must be traceable to a specific page shown in the context
above. Cite the page inline immediately after the claim, formatted as (p. X).
If one idea draws from multiple pages, cite all of them together,
e.g. (p. 12, p. 24). Do NOT invent page numbers that are not shown in the
context. Do NOT cite a page for your own connective or transitional sentences.
"""

SIMILAR_PROMPT = PromptTemplate.from_template("""
You are a research similarity analyst for ISAT-U.
STRICT RULE: Use ONLY the context below. Do NOT reference any study outside this context.
If nothing is relevant, say: "No similar studies found in the ISAT-U repository."
""" + CITATION_RULE + """
Context:
{context}

Proposal: {question}

Discuss the top 3 most similar studies in short conversational paragraphs,
without numbered lists or section headings. For each, identify its title,
authors, year and college, explain why it is similar in 2-3 sentences with
page citations, and state whether similarity is high, moderate or low.
Distinguish retrieved studies from the proposal; do not imply their findings
are findings of the selected paper.
""")

SUMMARY_PROMPT = PromptTemplate.from_template("""
You are a research advisor at ISAT-U.
STRICT RULE: Use ONLY the context below. Do NOT use outside knowledge.
If nothing is relevant, say: "Not enough repository data to generate a summary."
""" + CITATION_RULE + """
Context:
{context}

Proposal: {question}

Write a conversational 3-4 sentence paragraph without headings covering:
1. How the proposal relates to existing ISAT-U research
2. What is already well-covered in the repository
3. What makes this proposal potentially unique
""")

GAPS_PROMPT = PromptTemplate.from_template("""
You are a research gap analyst for ISAT-U.
STRICT RULE: Identify gaps based ONLY on the context below.
If nothing is relevant, say: "Not enough repository data to identify gaps."
""" + CITATION_RULE + """
Context:
{context}

Proposal: {question}

Discuss 3-5 research gaps in short conversational paragraphs without numbered
lists or Gap/Recommendation/Urgency labels. For each, explain the gap clearly,
how the proposal could address it, and whether its urgency is high, medium or
low. Preserve evidence limitations; proposed work is not an established finding.
""")

IMRAD_PROMPT = PromptTemplate.from_template("""
You are a research advisor at ISAT-U writing an IMRaD-style reading guide.
STRICT RULE: Use ONLY the context below. Do NOT use outside knowledge.
If nothing is relevant, say: "Not enough repository data to generate an IMRaD summary."
""" + CITATION_RULE + """
Context:
{context}

Proposal: {question}

Structure your answer as EXACTLY four sections, each starting with its own
line in this exact format (bold header followed by a colon):

**Introduction:**
**Methods:**
**Results:**
**Discussion:**

Write 2-4 sentences per section covering, respectively: the background and
purpose of the proposal; how the study was carried out; the key findings or
expected results; and the interpretation, limitations, and implications.
Do not add any text before, between, or after the four section headers.
""")

# ── IMRaD summary (GET /ai/{id}/imrad) ────────────────────────────────
# One approved paper, its own chunks only. The four sections are cached as
# JSON in ai_analysis.imrad (no schema change) so GET and POST always share
# the same summary. Unsupported sections are the literal placeholder.
IMRAD_SECTIONS = ("introduction", "methods", "results", "discussion")
IMRAD_PLACEHOLDER = "Not stated in the paper."
IMRAD_ASPECT_QUERIES = {
    "introduction": (
        "background problem statement objectives research questions purpose"
    ),
    "methods": (
        "methodology research design participants respondents instruments "
        "data collection procedure"
    ),
    "results": "results findings data analysis outcomes measurements",
    "discussion": (
        "discussion interpretation limitations implications conclusion "
        "recommendations"
    ),
}
# Plain-text section cap so one runaway section cannot dominate the cache.
IMRAD_SECTION_CHAR_CAP = 1200

IMRAD_SUMMARY_PROMPT = PromptTemplate.from_template("""
You are a research assistant at ISAT-U writing an IMRaD summary of ONE paper.
STRICT RULES:
- Use ONLY the excerpts below, which all come from this paper.
- Do NOT use outside knowledge and do NOT invent facts, numbers or sources.
- Every sentence must be directly supported by an excerpt.
- If the excerpts cannot support a section, write exactly: Not stated in the paper.
- Do not add citations, headings, markdown fences or any text outside the JSON.

Return EXACTLY one JSON object with these four string keys and nothing else:
{{"introduction": "...", "methods": "...", "results": "...", "discussion": "..."}}

Excerpts:
{context}

Paper title: {question}

JSON:""")


def _iso_utc(when: datetime | None) -> str:
    """ISO-8601 UTC string with a trailing Z (no timezone-naive values)."""
    value = when or datetime.now(timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _estimate_text_tokens(text: str) -> int:
    """Conservative reservation estimate matching Ask's formula."""
    return max(1, len(text or "") // 4 + 400)


class RAGService:
    @staticmethod
    def _make_imrad_llm(max_completion_tokens: int) -> ChatGroq:
        """gpt-oss client for IMRaD: low reasoning, reasoning excluded.

        gpt-oss counts reasoning tokens against max_completion_tokens, so low
        effort leaves room for the JSON; ``include_reasoning=False`` keeps
        reasoning out of the answer content and everything that logs it.
        """
        model_kwargs = {
            "reasoning_effort": "low",
            "include_reasoning": False,
        }
        if max_completion_tokens > 0:
            model_kwargs["max_completion_tokens"] = max_completion_tokens
        return ChatGroq(
            model=LLM_MODEL, api_key=GROQ_API_KEY, temperature=0.2,
            model_kwargs=model_kwargs,
        )

    def __init__(self):
        self._llm = ChatGroq(model=LLM_MODEL, api_key=GROQ_API_KEY, temperature=0.3)
        self._parser = StrOutputParser()
        self._imrad_llm = self._make_imrad_llm(IMRAD_MAX_COMPLETION_TOKENS)
        self._imrad_retry_cap = max(
            IMRAD_MAX_COMPLETION_TOKENS + 1, IMRAD_RETRY_COMPLETION_TOKENS,
        )
        self._imrad_llm_retry = self._make_imrad_llm(self._imrad_retry_cap)
        # Per-paper single-flight. Locks are scoped to the running event loop
        # so a new loop (tests, reload) never inherits a bound lock.
        self._imrad_locks: dict[int, asyncio.Lock] = {}
        self._imrad_lock_loop = None
        self._imrad_lock_guard = threading.Lock()
        # In-memory negative note: retrieval found text but the model
        # supported nothing. Never written to the database.
        self._imrad_negative: dict[int, tuple[float, str]] = {}
        self._imrad_negative_lock = threading.Lock()
        self._limiter = shared_token_limiter

    # ── Cache (DB-backed via AIAnalysis) ────────────────────────────

    async def _get_cached(self, research_id: int, field: str, db: AsyncSession):
        result = await db.execute(select(AIAnalysis).where(AIAnalysis.research_id == research_id))
        analysis = result.scalar_one_or_none()
        if analysis and getattr(analysis, field):
            try:
                sources = json.loads(analysis.sources) if (field == "similar_studies" and analysis.sources) else []
            except (ValueError, TypeError):
                return None  # Regenerate this result only; do not clear other fields.
            logger.info(f"Cache hit: {field} for research_id={research_id}")
            return {"result": getattr(analysis, field), "sources": sources}
        return None

    async def _save_cache(self, research_id: int, field: str, data: dict, db: AsyncSession, save_sources: bool = False):
        result = await db.execute(select(AIAnalysis).where(AIAnalysis.research_id == research_id))
        analysis = result.scalar_one_or_none()
        if not analysis:
            analysis = AIAnalysis(research_id=research_id)
            db.add(analysis)
        setattr(analysis, field, data["result"])
        if save_sources:
            analysis.sources = json.dumps(data["sources"])
        await db.commit()
        logger.info(f"Cached {field} for research_id={research_id}")

    async def clear_cache_for(self, research_id: int, db: AsyncSession):
        """Called on delete or resubmission — the paper's content changed,
        so any cached analysis describing the old content is now stale."""
        self._clear_imrad_negative(research_id)
        result = await db.execute(select(AIAnalysis).where(AIAnalysis.research_id == research_id))
        analysis = result.scalar_one_or_none()
        if analysis:
            await db.delete(analysis)
            await db.commit()
            logger.info(f"Cleared analysis cache for research_id={research_id}")

    # Fields worth naming the paper for when retrieval comes back empty.
    _PAPER_SCOPED_ANALYSES = {"summary", "imrad", "research_gaps"}

    async def _source_stem_for(self, research_id: int, db: AsyncSession) -> str:
        result = await db.execute(
            select(Research.source_stem).where(Research.id == research_id)
        )
        return result.scalar_one_or_none() or f"id={research_id}"

    async def _save_if_usable(
        self, research_id: int, field: str, data: dict, db: AsyncSession,
        save_sources: bool = False,
    ) -> dict:
        """Return the analysis to the caller, but persist it to ai_analysis
        ONLY when the run actually used retrieved documents AND produced
        non-empty text. A no-context or blank answer is deliberately left
        uncached so the next view retries instead of freezing a bad answer."""
        result_text = data.get("result") or ""
        if not data.get("had_docs"):
            if field in self._PAPER_SCOPED_ANALYSES:
                stem = await self._source_stem_for(research_id, db)
                logger.warning(
                    f"No retrieved context for '{field}' (paper '{stem}', "
                    f"research_id={research_id}) — result returned but not cached"
                )
        elif result_text.strip():
            await self._save_cache(research_id, field, data, db,
                                   save_sources=save_sources)
        else:
            logger.info(
                f"Blank '{field}' result for research_id={research_id} — not cached"
            )
        return {"result": data["result"], "sources": data["sources"]}

    # ── IMRaD summary (paper-scoped, cached, single-flight) ──────────

    def _imrad_lock_for(self, research_id: int) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._imrad_lock_guard:
            if self._imrad_lock_loop is not loop:
                self._imrad_locks.clear()
                self._imrad_lock_loop = loop
            lock = self._imrad_locks.get(research_id)
            if lock is None:
                lock = asyncio.Lock()
                self._imrad_locks[research_id] = lock
            return lock

    def _negative_note_get(self, research_id: int) -> str | None:
        now = time.monotonic()
        with self._imrad_negative_lock:
            entry = self._imrad_negative.get(research_id)
            if entry is None:
                return None
            expires_at, generated_at = entry
            if expires_at <= now:
                self._imrad_negative.pop(research_id, None)
                return None
            return generated_at

    def _negative_note_set(self, research_id: int, generated_at: str) -> None:
        if IMRAD_NEGATIVE_TTL_SECONDS <= 0:
            return
        with self._imrad_negative_lock:
            self._imrad_negative[research_id] = (
                time.monotonic() + IMRAD_NEGATIVE_TTL_SECONDS, generated_at,
            )

    def _clear_imrad_negative(self, research_id: int) -> None:
        with self._imrad_negative_lock:
            self._imrad_negative.pop(research_id, None)

    @staticmethod
    def _placeholder_sections() -> dict:
        return {name: IMRAD_PLACEHOLDER for name in IMRAD_SECTIONS}

    async def _read_imrad_cache(self, research_id: int, db: AsyncSession) -> dict | None:
        """Return the stored JSON summary, or None for missing/legacy/invalid.

        Legacy non-JSON `imrad` text (the old repository-wide reading guide)
        is ignored and replaced on the next successful generation.
        """
        result = await db.execute(
            select(AIAnalysis).where(AIAnalysis.research_id == research_id)
        )
        analysis = result.scalar_one_or_none()
        if not analysis or not analysis.imrad:
            return None
        try:
            payload = json.loads(analysis.imrad)
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        sections = {}
        for name in IMRAD_SECTIONS:
            value = payload.get(name)
            if not isinstance(value, str) or not value.strip():
                return None
            sections[name] = value.strip()
        generated_at = payload.get("generated_at")
        if not isinstance(generated_at, str) or not generated_at.strip():
            generated_at = _iso_utc(analysis.created_at)
        return {
            "sections": sections,
            "cached": True,
            "generated_at": generated_at.strip(),
        }

    async def _save_imrad_cache(
        self, research_id: int, sections: dict, generated_at: str,
        db: AsyncSession,
    ) -> dict:
        """Upsert ONLY `ai_analysis.imrad` as JSON.

        A unique violation from a race with another process is not an error:
        roll back, re-read the row the winner wrote, and return that summary.
        """
        payload = json.dumps({**sections, "generated_at": generated_at})
        result = await db.execute(
            select(AIAnalysis).where(AIAnalysis.research_id == research_id)
        )
        analysis = result.scalar_one_or_none()
        if analysis is None:
            db.add(AIAnalysis(research_id=research_id, imrad=payload))
        else:
            analysis.imrad = payload
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            logger.info(
                "IMRaD cache upsert raced research_id=%d — reusing stored row",
                research_id,
            )
            existing = await self._read_imrad_cache(research_id, db)
            if existing:
                return existing
            return {
                "sections": dict(sections),
                "cached": False,
                "generated_at": generated_at,
            }
        return {
            "sections": dict(sections),
            "cached": False,
            "generated_at": generated_at,
        }

    async def _retrieve_imrad_docs(self, research: Research) -> list:
        """Retrieve this paper's own chunks for each IMRaD aspect."""
        source = (research.source_stem or "").strip()
        if not source:
            return []
        base = f"{research.title} {research.abstract or ''}".strip()
        per_section = max(1, IMRAD_CHUNKS_PER_SECTION)
        docs, seen = [], set()
        try:
            for name in IMRAD_SECTIONS:
                query = f"{base} {IMRAD_ASPECT_QUERIES[name]}".strip()
                found = await vectorstore_service.similarity_search(
                    query, per_section, {source}, SCORE_THRESHOLD,
                )
                for doc in found or []:
                    key = (doc.metadata.get("page"), (doc.page_content or "")[:120])
                    if key in seen:
                        continue
                    seen.add(key)
                    docs.append(doc)
        except Exception:
            raise RepositoryQASearchUnavailable()
        return docs

    @staticmethod
    def _imrad_prompt_char_budget() -> int:
        """Prompt chars that keep every IMRaD call within the admissible size.

        estimate = chars // 4 + 400 (Ask's formula). The prompt must fit next
        to the larger of the first and retry completion caps, so a retry with
        more completion room never overflows ASK_EVAL_MAX_CALL_TOKENS.
        """
        largest_cap = max(
            max(1, IMRAD_MAX_COMPLETION_TOKENS),
            max(1, IMRAD_RETRY_COMPLETION_TOKENS),
        )
        admissible = max(0, ASK_EVAL_MAX_CALL_TOKENS - largest_cap)
        return max(0, (admissible - 400) * 4)

    def _build_imrad_context(self, docs: list, question: str) -> str:
        """Format excerpts, stopping before the prompt token budget is exceeded."""
        template_wo_context = IMRAD_SUMMARY_PROMPT.format(context="", question=question)
        budget = self._imrad_prompt_char_budget() - len(template_wo_context)
        parts, used, seen = [], 0, set()
        for doc in docs:
            page = doc.metadata.get("page", "?")
            content = (doc.page_content or "").strip()
            key = (page, content[:120])
            if not content or key in seen:
                continue
            seen.add(key)
            block = f"[Page {page}]\n{content}"
            if used + len(block) + 7 > budget:
                remaining = budget - used - 7
                if remaining < 120:
                    break
                block = block[:remaining].rstrip()
            parts.append(block)
            used += len(block) + 7
            if used >= budget:
                break
        return "\n\n---\n\n".join(parts)

    @staticmethod
    def _parse_imrad_json(raw: str) -> dict | None:
        text = (raw or "").strip()
        if text.startswith("```"):
            text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
        try:
            payload = json.loads(text)
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        sections = {}
        for name in IMRAD_SECTIONS:
            value = payload.get(name)
            if not isinstance(value, str):
                return None
            value = " ".join(value.split()).strip()
            sections[name] = (
                value[:IMRAD_SECTION_CHAR_CAP].rstrip() or IMRAD_PLACEHOLDER
            )
        return sections

    @staticmethod
    def _imrad_response_meta(response) -> tuple[str | None, int | None]:
        """Return (finish_reason, completion_tokens); numbers/codes only."""
        metadata = getattr(response, "response_metadata", None) or {}
        if not isinstance(metadata, dict):
            return None, None
        finish_reason = metadata.get("finish_reason")
        if not isinstance(finish_reason, str):
            finish_reason = None
        token_usage = metadata.get("token_usage")
        completion_tokens = None
        if isinstance(token_usage, dict):
            try:
                completion_tokens = int(token_usage.get("completion_tokens"))
            except (TypeError, ValueError):
                completion_tokens = None
        return finish_reason, completion_tokens

    def _parse_imrad_response(self, response, attempt: int):
        """Parse one answer; failures log numbers only, never answer text."""
        content = getattr(response, "content", "") or ""
        if not isinstance(content, str):
            content = ""
        finish_reason, completion_tokens = self._imrad_response_meta(response)
        sections = self._parse_imrad_json(content)
        if sections is None:
            logger.warning(
                "IMRaD answer invalid (attempt=%d finish_reason=%s "
                "completion_tokens=%d content_empty=%s content_chars=%d)",
                attempt, finish_reason or "unknown",
                completion_tokens if completion_tokens is not None else 0,
                not content.strip(), len(content),
            )
        return sections, finish_reason

    async def _call_imrad_llm(
        self, rendered: str, estimate: int, attempt: int = 1,
        retry: bool = False,
    ):
        """One Groq call under the shared window with judge (Ask-last) rules."""
        deadline = time.monotonic() + max(1, IMRAD_PACING_MAX_WAIT_SECONDS)
        try:
            reservation = await asyncio.to_thread(
                self._limiter.reserve_for_eval, estimate, deadline,
            )
        except LimiterTimeout:
            wait = await asyncio.to_thread(
                self._limiter.eval_capacity_wait, estimate,
            )
            retry_after = max(1, min(int(wait if wait else 1) + 1, 60))
            raise RepositoryQAProviderRateLimited(
                retry_after_seconds=retry_after,
            )
        llm = self._imrad_llm_retry if retry else self._imrad_llm
        try:
            response = await llm.ainvoke(
                [HumanMessage(content=rendered)]
            )
        except Exception as exc:
            self._limiter.settle(reservation, 0)
            mapped = map_provider_exception(exc)
            log_provider_failure("imrad", mapped, attempt, type(exc).__name__)
            raise mapped
        total = provider_usage_total(response)
        self._limiter.settle(reservation, total)
        return response, total

    async def _generate_imrad_sections(
        self, research: Research, docs: list,
    ) -> tuple[dict, int | None, int]:
        """Return (sections, provider_total_tokens, prompt_estimate)."""
        question = f"{research.title} {research.abstract or ''}".strip()
        context = self._build_imrad_context(docs, question)
        rendered = IMRAD_SUMMARY_PROMPT.format(context=context, question=question)
        estimate = _estimate_text_tokens(rendered)
        response, total = await self._call_imrad_llm(rendered, estimate, attempt=1)
        sections, finish_reason = self._parse_imrad_response(response, 1)
        if sections is not None:
            return sections, total, estimate

        # One retry on a malformed/blank JSON answer. A truncated answer
        # (finish_reason=length) is retried with a larger completion cap, so
        # the retry is never the identical request.
        retry_for_length = finish_reason == "length"
        response, total = await self._call_imrad_llm(
            rendered, estimate, attempt=2, retry=retry_for_length,
        )
        sections, finish_reason = self._parse_imrad_response(response, 2)
        if sections is not None:
            return sections, total, estimate
        logger.warning(
            "IMRaD generation failed: two unusable answers "
            "(finish_reason=%s larger_cap_retry=%s)",
            finish_reason or "unknown", retry_for_length,
        )
        raise RepositoryQAUnavailable()

    def _log_imrad(
        self, research_id: int, cached: bool, excerpts: int,
        prompt_estimate: int, total_tokens, duration_ms: int,
        reason: str | None = None,
    ) -> None:
        logger.info(
            "IMRaD summary research_id=%d cached=%s excerpts=%d "
            "prompt_tokens_est=%d total_tokens=%s duration_ms=%d "
            "reason=%s",
            research_id, cached, excerpts, prompt_estimate,
            total_tokens if total_tokens is not None else 0, duration_ms,
            reason or "ok",
        )

    async def get_imrad_summary(self, research: Research, db: AsyncSession) -> dict:
        """Cached-or-generated IMRaD for ONE approved paper.

        Single-flight per paper: a second simultaneous first request waits,
        re-checks the cache and returns the first result. Successful results
        only are stored; failures/blank/all-placeholder answers are never
        cached in the database.
        """
        research_id = research.id
        started = time.monotonic()
        cached = await self._read_imrad_cache(research_id, db)
        if cached:
            self._log_imrad(
                research_id, True, 0, 0, None,
                int((time.monotonic() - started) * 1000), "cache_hit",
            )
            return cached

        lock = self._imrad_lock_for(research_id)
        async with lock:
            cached = await self._read_imrad_cache(research_id, db)
            if cached:
                self._log_imrad(
                    research_id, True, 0, 0, None,
                    int((time.monotonic() - started) * 1000), "cache_hit",
                )
                return cached

            negative_generated_at = self._negative_note_get(research_id)
            if negative_generated_at is not None:
                self._log_imrad(
                    research_id, False, 0, 0, None,
                    int((time.monotonic() - started) * 1000), "negative_cache",
                )
                return {
                    "sections": self._placeholder_sections(),
                    "cached": False,
                    "generated_at": negative_generated_at,
                }

            docs = await self._retrieve_imrad_docs(research)
            generated_at = _iso_utc(None)
            if not docs:
                self._log_imrad(
                    research_id, False, 0, 0, None,
                    int((time.monotonic() - started) * 1000), "no_excerpts",
                )
                return {
                    "sections": self._placeholder_sections(),
                    "cached": False,
                    "generated_at": generated_at,
                }

            try:
                sections, total_tokens, estimate = await self._generate_imrad_sections(
                    research, docs,
                )
            except RepositoryQAError:
                self._log_imrad(
                    research_id, False, len(docs), 0, None,
                    int((time.monotonic() - started) * 1000), "generation_failed",
                )
                raise

            if all(value == IMRAD_PLACEHOLDER for value in sections.values()):
                self._negative_note_set(research_id, generated_at)
                self._log_imrad(
                    research_id, False, len(docs), estimate, total_tokens,
                    int((time.monotonic() - started) * 1000), "all_placeholders",
                )
                return {
                    "sections": sections,
                    "cached": False,
                    "generated_at": generated_at,
                }

            saved = await self._save_imrad_cache(
                research_id, sections, generated_at, db,
            )
            self._log_imrad(
                research_id, saved["cached"], len(docs), estimate, total_tokens,
                int((time.monotonic() - started) * 1000),
                "stored" if not saved["cached"] else "cache_raced",
            )
            return saved

    # ── Retrieval ────────────────────────────────────────────────────

    async def _get_approved_sources(self, db: AsyncSession) -> set:
        result = await db.execute(select(Research.source_stem).where(Research.status == StatusEnum.approved))
        return {row[0] for row in result.all()}

    async def _retrieve_and_rerank(
        self, query: str, db: AsyncSession, exclude_source: str | None = None
    ) -> list:
        approved = await self._get_approved_sources(db)
        if exclude_source:
            approved.discard(exclude_source)
        if not approved:
            return []
        docs = await vectorstore_service.similarity_search(
            query, RETRIEVAL_TOP_K, approved, SCORE_THRESHOLD,
            exclude_source=exclude_source,
        )
        if not docs:
            return []
        return await reranker_service.rerank(query, docs)

    def _format_context(self, docs: list) -> str:
        if not docs:
            return "No relevant documents found in the repository."
        parts, seen = [], set()
        for doc in docs:
            title = doc.metadata.get("title", "Untitled")
            page = doc.metadata.get("page", "?")
            key = (title, page)
            if key in seen:
                continue
            seen.add(key)
            parts.append(
                f"[{title} | {doc.metadata.get('authors','?')} | "
                f"{doc.metadata.get('year','?')} | {doc.metadata.get('college','?')} | "
                f"Page {page}]\n{doc.page_content}"
            )
        return "\n\n---\n\n".join(parts)

    def _get_sources(self, docs: list, exclude_source: str | None = None) -> list:
        """One entry per paper. exclude_source keeps the analysed paper out
        of its own similarity source list."""
        seen = {}
        for doc in docs:
            source = doc.metadata.get("source")
            if not isinstance(source, str) or not source:
                continue  # A title is not a reliable document identifier.
            if exclude_source and source == exclude_source:
                continue
            title = doc.metadata.get("title", "Untitled")
            page = doc.metadata.get("page", None)
            key = source
            if key not in seen:
                seen[key] = {
                    "title": title, "authors": doc.metadata.get("authors", "Unknown"),
                    "year": doc.metadata.get("year", "Unknown"), "college": doc.metadata.get("college", "Unknown"),
                    "pages": [],
                    "source_stem": source,
                }
            if page is not None and page not in seen[key]["pages"]:
                seen[key]["pages"].append(page)
        sources = list(seen.values())
        for s in sources:
            s["pages"].sort()
        return sources

    async def _enrich_sources(self, sources: list, db: AsyncSession) -> list:
        """Resolve exact identifiers in one query; never expose unapproved rows."""
        stems = {s.get("source_stem") for s in sources
                 if isinstance(s, dict) and isinstance(s.get("source_stem"), str)
                 and s["source_stem"]}
        if not stems:
            return []
        result = await db.execute(select(Research).where(
            Research.source_stem.in_(stems), Research.status == StatusEnum.approved,
        ))
        papers = {paper.source_stem: paper for paper in result.scalars().all()}
        enriched = []
        for source in sources:
            stem = source.get("source_stem") if isinstance(source, dict) else None
            paper = papers.get(stem) if isinstance(stem, str) else None
            if paper is None:
                continue
            if source.get("research_id") not in (None, paper.id):
                continue  # A reused stem cannot validate another paper's cached prose.
            enriched.append({**source, "research_id": paper.id,
                             "source_stem": paper.source_stem, "abstract": paper.abstract})
        return enriched

    async def _run(
        self, prompt: PromptTemplate, query: str, db: AsyncSession,
        exclude_source: str | None = None,
    ) -> dict:
        docs = await self._retrieve_and_rerank(query, db, exclude_source=exclude_source)
        sources = await self._enrich_sources(self._get_sources(docs, exclude_source), db)
        eligible = {source["source_stem"] for source in sources}
        docs = [doc for doc in docs if doc.metadata.get("source") in eligible]
        context = self._format_context(docs)
        chain = prompt | self._llm | self._parser
        result = await chain.ainvoke({"context": context, "question": query})   # async — never blocks the event loop
        return {"result": result, "sources": sources,
                "had_docs": bool(docs)}

    # ── Public methods ──────────────────────────────────────────────

    async def get_similar_studies(self, proposal: str, research_id: int, db: AsyncSession) -> dict:
        cached = await self._get_cached(research_id, "similar_studies", db)
        if cached and isinstance(cached["sources"], list) and cached["sources"]:
            enriched = await self._enrich_sources(cached["sources"], db)
            if (len(enriched) == len(cached["sources"])
                    and all(s["research_id"] != research_id for s in enriched)):
                return {**cached, "sources": enriched}
        # Similarity is the ONLY analysis that must not see the paper's own
        # chunks, including refinement. Unresolvable legacy caches regenerate
        # only similar_studies and its sources through the normal save path.
        stem = await self._source_stem_for(research_id, db)
        data = await self._run(SIMILAR_PROMPT, proposal, db, exclude_source=stem)
        return await self._save_if_usable(
            research_id, "similar_studies", data, db, save_sources=True
        )

    async def get_summary(self, proposal: str, research_id: int, db: AsyncSession) -> dict:
        cached = await self._get_cached(research_id, "summary", db)
        if cached:
            return cached
        data = await self._run(SUMMARY_PROMPT, proposal, db)
        return await self._save_if_usable(research_id, "summary", data, db)

    async def get_research_gaps(self, proposal: str, research_id: int, db: AsyncSession) -> dict:
        cached = await self._get_cached(research_id, "research_gaps", db)
        if cached:
            return cached
        data = await self._run(GAPS_PROMPT, proposal, db)
        return await self._save_if_usable(research_id, "research_gaps", data, db)

    async def get_imrad(self, research: Research, db: AsyncSession) -> dict:
        """Legacy POST shape over the shared structured cache.

        Same generation path, cache, lock, status guard (in the router) and
        typed errors as GET /ai/{id}/imrad; only the response shape differs.
        """
        summary = await self.get_imrad_summary(research, db)
        text = "\n\n".join(
            f"**{name.capitalize()}:**\n{summary['sections'][name]}"
            for name in IMRAD_SECTIONS
        )
        return {"result": text, "sources": []}

    async def refine(self, proposal: str, target: str, research_id: int, db: AsyncSession) -> dict:
        """Re-run a specific analysis with a user-refined query. Bypasses cache."""
        prompt_map = {"similarity": SIMILAR_PROMPT, "summary": SUMMARY_PROMPT, "gap": GAPS_PROMPT, "imrad": IMRAD_PROMPT}
        prompt = prompt_map.get(target)
        if not prompt:
            raise ValueError(f"Invalid refine target: {target}")
        if target == "similarity":
            stem = await self._source_stem_for(research_id, db)
            return await self._run(prompt, proposal, db, exclude_source=stem)
        return await self._run(prompt, proposal, db)


rag_service = RAGService()
