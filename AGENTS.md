# iPeek: rules for coding agents

## Stack
FastAPI backend, vanilla JS frontend, Python 3.11. Runs locally (no deployment).
Supabase Postgres (asyncpg) plus a PRIVATE storage bucket `papers` (pending/, public/,
versions/), served only through server-side signed URLs. ChromaDB is local and rebuilt
with reindex_chroma.py. Embeddings and reranker run locally (ONNX, FastEmbed). Groq is
the only LLM. SMTP is used for OTP and generated-password emails.

## Auth and roles
- iPeek has exactly two roles: student and librarian. Role is always derived on the
  server from the email domain; never trust a client role. @students.isatu.edu.ph =
  student; @isatu.edu.ph on the LIBRARIAN_EMAILS allowlist = librarian; every other
  address is rejected at the OTP request (400 "Only student school emails can
  register"). Never create a faculty user. `faculty` stays in RoleEnum only as a
  deprecated legacy value (the Postgres enum already has it); a legacy faculty
  account gets 403 "This account type is no longer supported".
- Passwords: bcrypt used directly (pinned 4.0.1). Never add passlib.
- Email is the login identifier and cannot be changed after registration.
- Registration requires students to pick a seeded college: an unresolved
  `department` is a 400, and only the canonical college name is stored.
  Librarians are exempt (they are not tied to a college).
- Self-registration requires `accepted_terms: true` (missing/false is a 422 in
  the shared `{"detail": [...]}` shape) and stores `terms_accepted_at` (UTC) and
  `terms_version` (`"1"`) on the user row at registration only. Admin-created
  and pre-existing users keep both columns NULL, and neither field is ever
  returned in a response or logged.
- Password recovery is self-service by email OTP only, which emails a newly generated
  password. There is no admin password reset and no refresh token: POST /auth/refresh
  only slides a still-valid token for an active user (rate-limited); JWT lifetime comes
  from ACCESS_TOKEN_EXPIRE_MINUTES in config.py.
- A logged-in password change requires the current password AND an OTP emailed to the
  account's own address (`POST /auth/change-password/request-otp`, then
  `POST /auth/change-password`); the old `PUT /auth/password` route is removed. OTP
  rows carry a purpose (`registration`, `password_reset`, `password_change`) and a code
  for one purpose never works for another; a new request replaces only its own purpose.
  A successful change keeps the caller's session and invalidates the user's older
  in-memory tokens (no schema change); a forgot-password reset still leaves existing
  JWTs valid until expiry. Never log or return OTPs, passwords or email text.
- Users are soft-deleted only (is_active). Never hard-delete users or cascade-delete
  their research.

## Data rules
- create_all never alters existing tables. A new column needs an explicit idempotent
  migration in init_db().
- Row Level Security must be enabled on every public table. After adding a table, tell
  the user to run ALTER TABLE ... ENABLE ROW LEVEL SECURITY.
- Never print or log secrets or .env values.
- Storage object keys must only be built by safe_object_key() in
  services/storage.py — never by formatting pending/, public/, or versions/ keys by hand.
- Do not run scripts that write real data (bulk_ingest real run, reindex_chroma,
  migrations against Supabase) without asking first.

## Scope
- Ask Research (`POST /search/ask`) supports context-aware follow-ups for students
  and librarians using bounded, request-local conversation context. Resolve references
  into standalone retrieval questions; clarify ambiguity and allow explicit topic changes.
  Previous answers are context, never evidence. Ground answers in approved-paper passages;
  comparisons retrieve from the referenced papers without restricting later searches to them.
  Validate supplied research IDs and preserve permissions and college/year filters.
  Cache keys must isolate conversation context. Persisted conversation history stays out of scope.
- Students never receive the raw PDF: the view-only reader
  (`/repository/{id}/reader`) serves server-rendered, watermarked JPEG pages,
  and the raw `/repository/{source_stem}/pdf` route is librarian-only (owner
  included). Screenshots cannot be prevented; the frontend must disable
  right-click, drag and print shortcuts and must never embed a PDF URL.
- The OPAC / Library Viewing Station (kiosk sessions) is out of scope and has
  been removed from the backend. The `kiosk_sessions` table stays unused in
  Supabase. Background and a suggested approach live in
  `docs/recommendations_for_future_researchers.md`.
- The research detail page is standalone for ONE paper (`GET /repository/{id}`
  returns metadata, abstract and the reader gate). `/auth/me` returns a
  `landing` hint (`"ask"` for students, `"dashboard"` for librarians) for the
  frontend only — it is never used for access control.
- IMRaD summaries are served by `GET /ai/{id}/imrad` for approved papers only
  (legacy `POST /ai/{id}/imrad` shares the same cache and rules), generated on
  first open, never at approval. Sections are stored as JSON in
  `ai_analysis.imrad` (no schema change), single-flight per paper, saving only
  successful non-all-placeholder results. Generation uses the shared token
  limiter with judge priority (Ask first, 45 s max wait) and the typed Ask
  `ai_*` errors; unsupported sections say "Not stated in the paper." The client
  uses `reasoning_effort="low"`/`include_reasoning=False`; the first answer caps
  at 1500 completion tokens and a `finish_reason=length` retry uses 2100, never
  the identical request. Generation logs numbers/codes only (finish reason,
  token counts, empty flag, exception class), never paper text or summaries,
  and failed results are never cached. Keep clearing this cache on
  resubmission/delete.
- Minimal diffs. Do not touch unrelated areas. When a task says "investigate first",
  report findings before editing.
- Frontend design system: cream base, neomorphic raised elements, glass/blur only for
  floating overlays, navy/yellow/orange palette. Do not reinterpret it per page.

### Ask maintenance and verification
- Ask resolves context only when the request carries it: a first-turn question
  uses the user's question for the answer and skips the resolver. With context,
  the resolver may return `clarify` only for a genuine follow-up (pronouns,
  `again`, `that one`, `compare them`, `the second paper`) or a question with no
  topic. `topic_changed` is decided by subject, not wording: only an unrelated
  subject (or the first question) is a new topic; a self-contained question on
  the same subject or its papers/aspects (methods, results, limitations,
  applications, "these researches", "compare them") is not a topic change. A
  self-contained question is searched even when context exists, but that wording
  only keeps `resolved_query` as the user's original question, trimmed, with no
  added words; it never decides `topic_changed`. Only genuine follow-ups are
  rewritten.
  ASK_QUERY_REWRITE is on by default: the rewrite call returns a short topic
  phrase followed by up to two expansions, retrieval uses those, each chunk is
  reranked against every rewrite query and keeps its best logit, and a
  parse-only rewrite failure falls back silently to the original question. A
  rewrite failure caused by a Groq 429/timeout must never look like
  `no_relevant_research`: Ask retries the rewrite once after the provider wait
  (capped at 20 s) and then returns typed `ai_rate_limited` with
  `retry_after_seconds`. Paper relevance is the
  maximum reranker logit over its chunks, gated by ASK_MIN_RERANK_SCORE and
  capped by ASK_MAX_PAPERS; cosine is only the SEARCH_MIN_SCORE retrieval floor
  and a tie-breaker. ASK_MIN_RERANK_SCORE is read from the environment at
  import and startup logs its active numeric value. No paper passing the gate
  returns `no_relevant_research` without an answer call. Displayed scores are a
  sigmoid relevance estimate, not a probability of correctness. Only fully
  answered results are cached.
  Ask registers its rewrite, resolver and answer calls with the shared
  in-process 60 s token limiter (`services/token_limiter.py`,
  ASK_EVAL_TPM_BUDGET) and has priority over evaluation: before calling Groq it
  waits up to 20 s for room for a full Ask (ASK_EVAL_RESERVE_TOKENS) and
  otherwise returns typed `ai_rate_limited` instead of calling Groq.
  The judge may reserve only while no Ask is in flight and only if a full Ask
  reserve stays free; evaluation may wait, Ask must not. The reserve is clamped
  to `ASK_EVAL_TPM_BUDGET - ASK_EVAL_MAX_CALL_TOKENS` (defaults 6500, 2500,
  4800) so one judge call always fits an empty window; startup logs one
  numbers-only WARNING if the configured values make evaluation impossible. A
  waiting judge polls for a client disconnect or a newer Ask from the same user
  about once per second and abandons without storing anything.
  Reasoning (ASK_REASONING_EFFORT) is never returned, stored or logged. Ask
  uses query rewriting and reasoning only as server-side pipeline steps and
  remains single-turn on the server: the bounded request context is its only
  memory, and no conversation history is persisted.
- A comparison table is generated only when `topic_changed` is true or the
  request has no context (the first question). A same-topic follow-up uses an
  answer-only prompt with no TABLE_JSON instructions and no table retry, returns
  `status: answered`, `table: null`, `table_notice: null` and
  `table_skipped: true` (never `partial`). When a table is requested, the same
  answer call emits strict JSON SUMMARY/GAP/RECOMMENDATION rows for
  every paper that passed the relevance gate. The server validates ids and
  cells, fills skipped papers with "Not stated in the retrieved excerpts.",
  drops rows whose three cells are all that placeholder unless the answer cites
  the paper, caps cells at 60 words, sorts rows by relevance and never
  HTML-processes text. A short topic or open "what is known about X" question
  is summarized from the excerpts (applications, methods, results), and
  `INSUFFICIENT_EVIDENCE` is used only when none of the excerpts relate to the
  topic. If no rows remain the result is `no_relevant_research`, but only when
  every row is all-placeholder and uncited; that path logs papers passing the
  gate, rows built and rows supported (numbers only).
  One malformed JSON retry is allowed; then the answer still returns with
  `table: null` and a `table_notice`. Each invalid/missing table block logs one
  numbers-only WARNING with the failure type (`missing_marker`,
  `json_parse_error`, `schema_mismatch` or `truncated`), the completion cap and
  the output token count. ASK_MAX_COMPLETION_TOKENS defaults to 4096 so a
  reasoning + table response is less likely to hit `finish_reason=length`.
  Successful answers carry a `disclaimer`. Every Ask summary log line includes
  `table=generated|skipped` and the answer output token count (numbers only).
  Ask outcomes are honest and specific: `status` distinguishes an empty
  repository from insufficient evidence and from a partial answer, and failures
  use the typed `reason`/`retryable`/`retry_after_seconds` contract rather than
  a generic error.
- Same-topic follow-ups pin retrieval to the papers cited by the latest
  same-topic context exchange (validated, still-approved ids that pass the
  current college/year filters). Pinned retrieval searches each pinned paper
  separately with queries built from the asked aspect plus the conversation
  topic (methods → methodology, research design, procedure, tools, instruments,
  data collection; also results, limitations, applications). The reranker only
  orders chunks: it must not gate pinned papers. Keep up to 3 chunks per pinned
  paper within the normal excerpt budget, use the answer-only prompt with no
  table (`table_skipped: true`), and name plainly any pinned paper whose
  excerpts do not describe the asked aspect; never invent. A new topic, an
  explicit compare, empty/expired context, or no still-approved valid id falls
  back to normal retrieval and the existing table rules. Log
  `pinned_papers=n`, `pinned_excerpts=n`, `mode=pinned|normal` (numbers only).
- Completed work: Ask, the watermarked reader, the student/librarian role model,
  and removal of active kiosk functionality follow the scope and auth rules above.
- Historical verification counts (not permanent expected values): reindex completed
  with 86 approved papers and 18,464 chunks, with no skipped or failed papers.
  The original Ask query now returns a relevant answer, as reported in prior verification.
- Confirmed historical citation bug: the model emitted `【1】` or `【1†L52-L55】`,
  but the parser recognized only `[1]`, producing an empty `citations` array.
  Current `backend/services/repository_qa.py` implements the fix; all six isolated
  tests in `backend/tests/test_repository_qa_citations.py` passed on 2026-11-14.
- Citation requirements: normalize supported alternate markers to `[n]` and validate
  numbers against retrieved sources. Use actual source/page metadata and discard
  generated line references. Never return `found:true` with zero citations or cache
  invalid answers; evict legacy cached answers with that invalid shape.
- Every 200 Ask response carries `status` (`answered`, `no_relevant_research`,
  `insufficient_evidence`, `partial`), human `message` and `answer` (string or null).
  For every status, `citations` is the union of every remaining table row and every
  paper cited in the answer prose. Numbering is assigned last: after the gate, row
  drops and citation validation, remaining rows are renumbered `1..k` in table order,
  answer `[n]` markers are remapped, and markers for dropped papers are removed.
  `citations[].n == table.rows[].citation_n`; `research_id` is the stable key.
  All-`"Not stated"` rows are dropped unless cited; if none remain, the result is
  `no_relevant_research` with no table and no citations. `partial` has a null table
  and keeps the renumbered answer citations. Only `answered` results are cached.
- Every non-2xx Ask response uses one shape:
  `{"detail", "reason", "retryable", "retry_after_seconds"}`. Handle Groq exceptions
  by type (rate limit, daily limit, timeout, connection, bad request) and map
  retrieval failures to `search_unavailable`. Never expose provider text, keys or
  stack traces. Distinguish generation failures (including missing valid citations;
  HTTP 502) from genuine retrieval no-results responses (`found:false`).
- The answer prompt states that only approved repository research is visible and
  forbids inventing sources; the answer model must emit `INSUFFICIENT_EVIDENCE` when
  the excerpts cannot answer, and the server turns that into the stable message.
  Every finding/result/number sentence must end with its excerpt `[n]`; sentences
  without a supporting excerpt, and uncited general or "common challenges"
  statements, are left out.
- Chunks that are mostly bibliography (References/Bibliography/Appendix heading,
  numbered citation lines, DOIs, "Retrieved from", "et al." or URLs) are excluded
  from the excerpts sent to the answer call and the judge; the removed/total count
  is logged numbers-only. `ASK_SKIP_REFERENCE_CHUNKS` (default true) can disable it.
- Unresolved finding: the earlier empty-index claim is not established; the
  pre-reindex backup contained 75 sources and 16,031 chunks.
- Pending verification: confirm the citation fix through the live Ask endpoint with
  the original query; isolated tests do not establish end-to-end behavior. Reconcile
  the earlier empty-index claim with the populated pre-reindex backup.
- Librarian-only Ask evaluation is opt-in: an answered/partial `POST /search/ask`
  response may carry `eval_token` and `eval_available: true` (15 minutes, max 200
  entries); students never get eval fields. `POST /search/ask/evaluate` accepts only
  `{eval_token}` and returns 403 `forbidden_role` for students. Evaluated text
  (question, answer prose, excerpts) lives only in the bounded in-memory store for
  librarians; the `ask_evaluations` table stores scores only (`faithfulness`,
  `answer_relevancy`, `judge`, `model`, `evaluated_at` — no question, answer,
  excerpts or reasons) and has RLS enabled.
- DeepEval is pinned `deepeval==3.9.9` and imported lazily inside the evaluate path;
  telemetry/dotenv are disabled before import and CONFIDENT_API_KEY is never set.
  Judge reasons, answers, excerpts and prompts are never logged, returned or stored;
  only reason codes, lengths, judge call counts and token totals are logged. Local
  `.deepeval` artifacts are gitignored. Only Ask answer-evaluation needs deepeval.
  `ASK_EVAL_PENALIZE_AMBIGUOUS` (default true) sets
  `FaithfulnessMetric(penalize_ambiguous_claims=...)`, so `idk` claim verdicts count
  as unfaithful; it changes scoring only, not prompts or call/token counts.
  An evaluation stops between judge calls when the client disconnects or a newer Ask
  from the same user exists; partial results are discarded, nothing is stored, and
  the response is 409 `eval_cancelled`.
  Frontend contract: `docs/frontend_wiring_ask_evaluation.md`; cost:
  `docs/ask_token_cost.md`.
- Application loggers must print at INFO to the uvicorn console. A Groq rate
  limit/timeout logs exactly one WARNING with numeric/code fields only — which call
  (`resolver`, `rewrite`, `answer`, `judge`), reason code, `retry_after_seconds`,
  attempt number — never question, answer, excerpt or judge text. One numbers-only
  Ask summary line carries `rewrite_used` and the reason code. `GET /health` returns
  `{"status":"ok"}` with no auth and no data.

## Reference files
backend/bulk_ingest.py loads archive PDFs, with the folder name deciding the college.
Test, check, calibration and evaluation scripts live in `backend/testing/`; run them
from `backend/` as `python -m testing.<script>` (see `backend/testing/README.md`).
App code must never import from `backend/testing/`.
backend/testing/check_eval_judge.py is the offline judge sanity check (three fixed
cases, same Faithfulness/AnswerRelevancy metrics); run
`python -m testing.check_eval_judge` with the backend stopped. It prints numbers
only; per-claim `yes`/`no`/`idk` and per-statement verdict texts go only to the temp
debug reasons file.
check_users.py, cleanup_users.py and fix_approved_filepaths.py were removed — do not
recreate them (storage keys come from safe_object_key() only).
backend/testing/retrieval_eval.py is the offline retrieval-quality evaluation
(DeepEval Contextual Relevancy/Precision/Recall, plus the answer metrics with
--with-answer). It runs with the backend stopped, reuses the Ask retrieval and
the shared Groq judge/limiter, and only adds CSV rows, a summary file and debug
reasons; it changes no application behavior or scores. Run it from `backend/` as
`python -m testing.retrieval_eval` (see `docs/retrieval_eval.md`).

## Keeping this file current
- When the user states a new rule, changes an existing one, or makes a decision that
  should apply to every future session (a naming rule, a "never do X", a design
  choice), update this file in the same task.
- Only record rules and decisions the user stated explicitly. Do not add your own
  guesses, preferences, or task-specific details (current to-do items, file lists,
  progress notes).
- Edit the relevant section in place and remove anything the new rule makes outdated.
  Do not append duplicates or contradictory lines.
- Keep it short. If a rule is only relevant to one task, leave it out.
- At the end of your reply, say in one line what you changed in AGENTS.md and why, so
  the user can review it.


  ## Frontend work (also applies to Codex)
- The frontend is owned by the teammate: backend-only tasks must not edit frontend/.
  When a backend fix needs frontend work, record it in docs/frontend_function_map.md.
- Edit only files under frontend/. Do not modify anything in backend/. If the backend
  is missing something or has a bug, report it and stop instead of changing it.
- Backend routes and response shapes are fixed. Check the API helpers in
  frontend/js/api.js before calling or changing an endpoint, and do not invent new ones.
- Keep the design system unchanged (cream base, neomorphic raised elements, glass blur
  only on floating overlays, navy/yellow/orange palette).
- Ask Research uses a centered welcome/composer landing page and switches immediately
  to conversation layout on the first valid submission. Preserve cream/navy/yellow
  tactile styling, white surfaces and serif headings; no glassmorphism, backdrop blur
  or whole-page/nav fades. Keep role-specific navigation unchanged.
- Reuse one compact, rounded Ask composer on landing and in conversation: warm cream
  inset surface, navy text, Filter SVG button at bottom-left, character counter and
  accessible yellow circular send button at bottom-right. College/Year controls live
  in a focus-contained desktop filter panel/mobile bottom sheet, with active-filter
  count, visible selections, reset and Escape/focus restoration; use solid surfaces.
  Landing placeholder is “Ask a research question…”; conversation
  placeholder is “Ask a follow-up about this topic…”. Landing chips (“smart irrigation
  system”, “e-waste awareness in communities”, “AI in education”) fill/focus without
  submitting and hide after first submission.
- Ask memory is client-side `sessionStorage` only (`ipeek_ask_state`, versioned):
  draft, college/year filters, the last 10 exchanges (request snapshot plus
  answer/found/citations/topic_changed/resolved_query) and the scroll position,
  capped at about 200 KB. Returning to Ask (reload, Browse, My Submissions, paper
  overlay) restores that view without a new `/search/ask` request. It is never
  written to localStorage or sent anywhere; New conversation, logout, a 401 and
  the browser-closed marker clear it. Requests send the current `query`,
  `college_id`, `year` and bounded recent context. Keep the context helper text,
  500-character validation, one active request, per-answer loading/errors and manual
  retries using the original filters, query and context snapshot.
- Desktop Ask Sources follow the selected answer (new submissions select their answer);
  mobile sources expand beneath their corresponding answer. Scope citation numbers
  and source links to each answer, use returned metadata, and preserve the existing
  research detail/watermarked-reader flow. Render server text safely.
- Render the comparison table as its own field directly under the answer prose
  (paper heading with citation link then SUMMARY/GAP/RECOMMENDATION cells), with
  the disclaimer below it; a null table shows only `table_notice`. Clear the
  composer once a valid question is accepted, while retries keep their snapshot.
- New conversation clears displayed exchanges and all context, and invalidates late responses. Preserve
  keyboard/IME handling, visible focus, restrained reduced-motion-aware transitions,
  responsive composer visibility and readers' position when viewing older messages.
- Ask frontend verification: mocked browser checks pass at 1440/1024/390/360px for
  landing, successive answers, scoped citations, sources, no-results, failures/retries,
  duplicate prevention and reset during loading; compact composer counters, filter
  reset/indicators, panel focus/Escape, mobile sheet bounds and short viewports are checked.
  Physical mobile keyboards, screen-reader output and live backend behavior remain
  unverified by these frontend checks.
- Dashboard styling uses solid white raised cards, warm shared shadows, dark navy
  serif headings, blue metric numbers, and compact gold primary buttons; no blur or
  hover lift on static cards. Preserve its current layout; keep skeletons within
  cards and pending-review loading neutral until actual pending submissions exist.
- Research detail uses glass-inspired framing over mounted Browse: a translucent
  navy dim layer, 94–97% warm-white outer panel, light border, soft shadow, and
  opaque reading surfaces. No backdrop blur, screenshot backgrounds, or duplicated
  background DOM. Preserve Paper / Insights mobile tabs, Related Research inside
  the insights conversation, and transform/opacity transitions. Show the shell
  before AI requests finish; avoid unnecessary rendering behind the overlay.
- Match cursors to behavior: pointer only on actionable controls/cards, text on
  editable fields, default on static content, and not-allowed on genuinely disabled
  controls with a visible disabled state. Preserve text selection and native resize
  handles; grab/grabbing only for actual dragging. Decorative SVGs inherit the
  control cursor and never intercept clicks. No page-wide cursor overrides or images.
- Use native links, buttons and forms for keyboard activation and submission, with
  visible focus and logical Tab order. Hidden/disabled controls must not be tabbable.
  Modals contain focus and restore it on close; Escape dismisses only the topmost
  dismissible layer. Preserve native field keys; no positive tabindex or typing shortcuts.
- Site-wide focus uses a crisp 1px navy outline with a 2px offset via `:focus-visible`.
  Avoid stacked indicators, focus border changes, heavy focus shadows and layout shifts;
  preserve contrast and existing tactile styling. Composite text controls show one
  container boundary while typing; their buttons retain individual keyboard focus.
- Use the shared outline SVG set for UI icons, with consistent sizing, strokes and
  currentColor. Hide decorative SVGs from screen readers and name icon-only controls.
  Keep photographs and research content in their original formats; preserve the
  navbar's no-fade behavior and solid sliding active pill.
- Delete and Sign out controls are icon-only red SVG buttons with hover, pressed,
  visible keyboard focus, accessible labels, and hover/focus tooltips. Mobile Sign
  out stays in the header with a 44px touch target for every role, including locked
  library terminals; preserve existing confirmations and session-clearing behavior.
- A visible tab with recent activity slides the session with POST /auth/refresh about
  every 30 minutes; an idle tab is not renewed. CORS exposes Retry-After so the client
  can honour 429 backoff. Clearing the session still removes every sessionStorage key
  (including Ask memory) and the browser-session cookie.
- Context-aware Ask follow-ups are allowed; never persist conversation history
  on the server and never add a history field to the API. Do not hardcode secrets,
  URLs, or test data in application code.

Stop the backend before running bulk_ingest.py or reindex_chroma.py, and start it again afterward (local Chroma is not safe for two processes).
