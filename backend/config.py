"""
config.py
---------
Central config for the FastAPI backend.
"""
import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
if not GROQ_API_KEY:
    raise ValueError("GROQ_API_KEY is missing from .env")

# ─────────────────────────────────────────────────────────────────────────
# Supabase (Postgres + Storage) — values come from backend .env only.
# SUPABASE_SECRET_KEY / SUPABASE_SERVICE_ROLE_KEY is server-side ONLY:
# never sent to the frontend, never returned in API responses, never logged.
# ─────────────────────────────────────────────────────────────────────────
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SECRET_KEY = (
    os.environ.get("SUPABASE_SECRET_KEY")
    or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
)
STORAGE_BUCKET = "papers"   # existing PRIVATE bucket — never made public

BASE_DIR   = Path(__file__).resolve().parent
CHROMA_DIR = str(BASE_DIR / "chroma_db")
# Staged preview files (PDF + sidecar JSON) stay on local disk — they are
# ephemeral (PREVIEW_MAX_AGE_SECONDS TTL) and pre-submission. Committed PDFs
# live in the private Supabase Storage bucket instead (see services/storage.py).
STAGING_DIR = BASE_DIR / "staging"
STAGING_DIR.mkdir(parents=True, exist_ok=True)

LLM_MODEL        = "openai/gpt-oss-120b"
EMBEDDING_MODEL  = "jinaai/jina-embeddings-v2-small-en"
RERANKER_MODEL   = "Xenova/ms-marco-MiniLM-L-6-v2"

CHUNK_SIZE       = 800
CHUNK_OVERLAP    = 150
RETRIEVAL_TOP_K  = 10
RERANK_TOP_K     = 5
SCORE_THRESHOLD  = 0.15

CHROMA_COLLECTION = "isatu_repository"

MAX_UPLOAD_SIZE    = 25 * 1024 * 1024
ALLOWED_EXTENSIONS = {"pdf"}

DISCREPANCY_THRESHOLD    = 0.85
PREVIEW_MAX_AGE_SECONDS  = 3600

LOGIN_RATE_LIMIT = "10/minute"
# Sliding-session renewal (POST /auth/refresh). Generous: a tab refreshes
# about every 30 minutes, so the limit only stops abuse, not normal use.
REFRESH_RATE_LIMIT = os.environ.get("REFRESH_RATE_LIMIT", "30/minute")

# ─────────────────────────────────────────────────────────────────────────
# Single-turn cited repository Q&A (POST /search/ask).
# SEARCH_MIN_SCORE is the cosine retrieval floor (provisional). SEARCH_TOP_K
# chunks per query are retrieved; those chunks are then reranked and gated by
# the reranker, not by their cosine score.
# ─────────────────────────────────────────────────────────────────────────
SEARCH_MIN_SCORE = float(os.environ.get("SEARCH_MIN_SCORE", "0.35"))
SEARCH_TOP_K = int(os.environ.get("SEARCH_TOP_K", "12"))
SEARCH_RERANK_TOP_N = int(os.environ.get("SEARCH_RERANK_TOP_N", "6"))
SEARCH_CACHE_TTL_SECONDS = int(os.environ.get("SEARCH_CACHE_TTL_SECONDS", "600"))
SEARCH_RATE_LIMIT_PER_MINUTE = int(os.environ.get("SEARCH_RATE_LIMIT_PER_MINUTE", "10"))
SEARCH_RATE_LIMIT_PER_DAY = int(os.environ.get("SEARCH_RATE_LIMIT_PER_DAY", "60"))

# Query understanding, paper-level relevance and reasoning for /search/ask.
# Paper relevance is the maximum raw reranker logit over its chunks; only
# papers at or above ASK_MIN_RERANK_SCORE are used. ASK_MIN_RERANK_SCORE is
# provisional. Cosine is only the retrieval floor and a tie-breaker.
# Rewriting is on by default: the rewrite call returns a short topic phrase
# (search_queries[0]) plus up to two expansions; failure falls back silently
# to the original question.
ASK_QUERY_REWRITE = (
    os.environ.get("ASK_QUERY_REWRITE", "true").strip().lower()
    not in {"0", "false", "no", "off"}
)
ASK_MIN_RERANK_SCORE = float(
    os.environ.get("ASK_MIN_RERANK_SCORE", "-1.0")
)
ASK_MAX_PAPERS = int(os.environ.get("ASK_MAX_PAPERS", "5"))
# "low" is the cost-conscious default requested for gpt-oss-120b; override
# with ASK_REASONING_EFFORT when deeper reasoning is worth the tokens.
ASK_REASONING_EFFORT = os.environ.get("ASK_REASONING_EFFORT", "low")
# Reasoning tokens and the table rows count toward this cap; the single answer
# call now returns the prose answer plus up to ASK_MAX_PAPERS table rows. Raised
# from 3072 because a reasoning + 5-row table response could hit finish_reason
# "length" and lose the trailing TABLE_JSON block.
ASK_MAX_COMPLETION_TOKENS = int(os.environ.get("ASK_MAX_COMPLETION_TOKENS", "4096"))
# Drop chunks that are mostly bibliography/reference text from the excerpts
# sent to the answer call and the librarian judge. Default on; disable if a
# corpus legitimately puts findings in reference-looking numbered lines.
ASK_SKIP_REFERENCE_CHUNKS = (
    os.environ.get("ASK_SKIP_REFERENCE_CHUNKS", "true").strip().lower()
    not in {"0", "false", "no", "off"}
)

# Librarian-only AI evaluation of Ask answers (DeepEval + Groq judge).
# Evaluation is opt-in per response via a short-lived in-memory eval_token.
ASK_EVAL_ENABLED = (
    os.environ.get("ASK_EVAL_ENABLED", "true").strip().lower()
    not in {"0", "false", "no", "off"}
)
# Shared in-process sliding 60-second token budget (Groq is about 8K TPM).
ASK_EVAL_TPM_BUDGET = int(os.environ.get("ASK_EVAL_TPM_BUDGET", "6500"))
# Largest single call estimate (prompt estimate + completion) the judge or one
# IMRaD retry may need. Used to clamp the Ask reserve so an empty 60 s window
# can always admit one call: effective_reserve <= budget - max_call.
ASK_EVAL_MAX_CALL_TOKENS = int(
    os.environ.get("ASK_EVAL_MAX_CALL_TOKENS", "4800")
)
# Tokens kept aside for a full Ask. The judge may only reserve tokens that
# leave this much room, and Ask pacing waits for this much room before calling
# Groq. Evaluation may wait; Ask must never wait behind it. The limiter clamps
# this value to ASK_EVAL_TPM_BUDGET - ASK_EVAL_MAX_CALL_TOKENS so evaluation can
# always start in an otherwise empty window.
ASK_EVAL_RESERVE_TOKENS = int(os.environ.get("ASK_EVAL_RESERVE_TOKENS", "2500"))
# Ask waits up to this long for a full-Ask slot before returning ai_rate_limited.
ASK_PACING_MAX_WAIT_SECONDS = int(
    os.environ.get("ASK_PACING_MAX_WAIT_SECONDS", "20")
)
# One retry after a provider-backed rewrite failure, capped to this many seconds.
ASK_DEGRADED_RETRY_MAX_SECONDS = int(
    os.environ.get("ASK_DEGRADED_RETRY_MAX_SECONDS", "20")
)
ASK_EVAL_TTL_SECONDS = int(os.environ.get("ASK_EVAL_TTL_SECONDS", "900"))
ASK_EVAL_MAX_ENTRIES = int(os.environ.get("ASK_EVAL_MAX_ENTRIES", "200"))
ASK_EVAL_TIMEOUT_SECONDS = int(os.environ.get("ASK_EVAL_TIMEOUT_SECONDS", "180"))
# Double-click guard only; there is deliberately no daily evaluation cap.
ASK_EVAL_RATE_LIMIT_SECONDS = int(os.environ.get("ASK_EVAL_RATE_LIMIT_SECONDS", "3"))
ASK_EVAL_DEBUG_REASONS = (
    os.environ.get("ASK_EVAL_DEBUG_REASONS", "false").strip().lower()
    not in {"0", "false", "no", "off"}
)
# Faithfulness scoring: count the judge's "idk" claim verdicts as unfaithful.
# Default on so an invented/unsupported claim the judge is unsure about cannot
# score as faithful. It changes scoring only, not prompts or call counts.
ASK_EVAL_PENALIZE_AMBIGUOUS = (
    os.environ.get("ASK_EVAL_PENALIZE_AMBIGUOUS", "true").strip().lower()
    not in {"0", "false", "no", "off"}
)
# Judge reasons are written ONLY here (when debug is on); never logged,
# returned or stored in the database.
ASK_EVAL_DEBUG_REASONS_FILE = os.environ.get("ASK_EVAL_DEBUG_REASONS_FILE")

# ─────────────────────────────────────────────────────────────────────────
# IMRaD summary for approved papers (GET /ai/{id}/imrad).
# Generated on first open, cached as JSON in ai_analysis.imrad, paper-scoped.
# The generation call uses the shared token window with judge priority (Ask
# keeps priority) and must fit ASK_EVAL_MAX_CALL_TOKENS.
# ─────────────────────────────────────────────────────────────────────────
# Chunks retrieved per section (introduction/methods/results/discussion).
IMRAD_CHUNKS_PER_SECTION = int(os.environ.get("IMRAD_CHUNKS_PER_SECTION", "3"))
# Completion cap for the first structured answer call. gpt-oss-120b is a
# reasoning model, so reasoning tokens also count against this cap.
IMRAD_MAX_COMPLETION_TOKENS = int(
    os.environ.get("IMRAD_MAX_COMPLETION_TOKENS", "1500")
)
# Retry cap used only when the first answer was cut off (finish_reason=length).
# Must stay above IMRAD_MAX_COMPLETION_TOKENS so the retry is never identical.
IMRAD_RETRY_COMPLETION_TOKENS = int(
    os.environ.get("IMRAD_RETRY_COMPLETION_TOKENS", "2100")
)
# Longest wait for a full IMRaD call to fit the shared 60 s token window.
IMRAD_PACING_MAX_WAIT_SECONDS = int(
    os.environ.get("IMRAD_PACING_MAX_WAIT_SECONDS", "45")
)
# An all-placeholder answer (retrieval found text, model supported nothing) is
# remembered in-process for this long so repeat opens do not call Groq again.
IMRAD_NEGATIVE_TTL_SECONDS = int(
    os.environ.get("IMRAD_NEGATIVE_TTL_SECONDS", "600")
)

# ─────────────────────────────────────────────────────────────────────────
# View-only PDF reader (server-rendered, watermarked page images).
# Students never receive the raw PDF; librarian review still uses the
# existing raw /pdf route.
# ─────────────────────────────────────────────────────────────────────────
PDF_READER_DPI = int(os.environ.get("PDF_READER_DPI", "110"))
PDF_READER_CACHE_SIZE = int(os.environ.get("PDF_READER_CACHE_SIZE", "8"))
PDF_READER_RATE_LIMIT = int(os.environ.get("PDF_READER_RATE_LIMIT", "120"))
ENFORCE_PDF_CONSENT = (
    os.environ.get("ENFORCE_PDF_CONSENT", "true").strip().lower()
    not in {"0", "false", "no", "off"}
)

# ─────────────────────────────────────────────────────────────────────────
# Access-token lifetime (minutes). A token is still valid until it expires;
# POST /auth/refresh slides the window by issuing a new one for an active
# user. Without a refresh the client must log in again (401 "Session expired.
# Please log in again.").
# ─────────────────────────────────────────────────────────────────────────
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.environ.get("ACCESS_TOKEN_EXPIRE_MINUTES", "120"))

CORS_ORIGINS = ["http://localhost:5500"]

# ─────────────────────────────────────────────────────────────────────────
# OTP-based registration (added — see services/otp_service.py)
# ─────────────────────────────────────────────────────────────────────────

SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USERNAME = os.environ.get("SMTP_USERNAME")  # the SCHOOL's sending Gmail address
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD")  # Gmail App Password — not the real password
OTP_EXPIRE_MINUTES = 10
OTP_MAX_ATTEMPTS = 5
# Minimum wait between two OTP requests for the SAME email address.
OTP_RESEND_COOLDOWN_SECONDS = 60

# Institutional email domains — the actual role-assignment mechanism.
# iPeek has exactly two roles: student and librarian.
# @students.isatu.edu.ph -> student
# @isatu.edu.ph          -> librarian (if on LIBRARIAN_EMAILS), else rejected
STUDENT_EMAIL_DOMAIN = "@students.isatu.edu.ph"
STAFF_EMAIL_DOMAIN   = "@isatu.edu.ph"

# Comma-separated list of actual librarian emails, set in .env.
# Any @isatu.edu.ph account NOT on this list is rejected at the OTP
# request — this is what distinguishes librarian staff from everyone
# else, since the domain alone is shared by all staff.
LIBRARIAN_EMAILS = {
    e.strip().lower()
    for e in os.environ.get("LIBRARIAN_EMAILS", "").split(",")
    if e.strip()
}