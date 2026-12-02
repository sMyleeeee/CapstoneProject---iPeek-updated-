# Ask token cost per question

Planning estimate for `POST /search/ask`, recorded for the 200,000-token-per-day
budget. The input side is measured from the real prompts; the output and
reasoning side are planning assumptions until live usage is read from the
server logs. No Groq request is made by this document or its test.

## What is measured

The representative question is a first-turn question with:

- `ASK_MAX_PAPERS = 5` papers,
- 3 excerpts per paper (the server's excerpt cap),
- 800-character chunks (the indexing `CHUNK_SIZE`),
- the current answer system prompt and human prompt.

Measured locally:

| Prompt part | Characters | Approx. tokens (chars / 4) |
|---|---:|---:|
| Answer system prompt | 2,668 | 667 |
| Answer human prompt (5 papers × 3 × 800-char excerpts + headings + question) | 11,684 | 2,921 |
| **Answer call input** | **14,352** | **3,588** |
| Rewrite call input (prompt + question, on by default) | 536 | 134 |

The answer call input dominates. It grows roughly linearly with
`ASK_MAX_PAPERS`, excerpts per paper and `CHUNK_SIZE`.

## Assumptions for output and reasoning

These are planning assumptions, not measurements from Groq:

- Non-reasoning answer output: **550 tokens** (about 150 for the prose answer
  plus about 400 for five table rows).
- Rewrite call output on by default: **60 tokens**.
- Reasoning tokens: `low` = **200**, `medium` = **800**, `high` = **2,000**.
- `ASK_MAX_COMPLETION_TOKENS` is **4,096**, so a single answer call's
  completion (answer prose + table + reasoning) is capped at 4,096 tokens.

Replace these assumptions with the live numbers from the server's
`Repository Q&A answer usage (input=... output=... total=...)` and
`Repository Q&A query rewrite usage (...)` log lines. The logger records token
counts only — never question text, answers, excerpts or reasoning.

## Estimate per question

`ASK_QUERY_REWRITE` is on by default; `ASK_REASONING_EFFORT` defaults to `low`.
A first-turn question now normally costs two Groq calls: one small rewrite call
and one answer call. Disabling rewriting goes back to one answer call. A table
retry adds a second answer call (the retry resends the excerpts).

| `ASK_QUERY_REWRITE` | `ASK_REASONING_EFFORT` | Input / question | Output / question | Total / question | Questions in 200k/day |
|---|---|---:|---:|---:|---:|
| false (opt out) | low | 3,588 | 750 | 4,338 | 46 |
| false (opt out) | medium | 3,588 | 1,350 | 4,938 | 40 |
| false (opt out) | high | 3,588 | 2,550 | 6,138 | 32 |
| true | low **(default)** | 3,722 | 810 | **4,532** | **44** |
| true | medium | 3,722 | 1,410 | 5,132 | 38 |
| true | high | 3,722 | 2,610 | 6,332 | 31 |

`Questions in 200k/day = floor(200,000 / total)`. Fewer papers or shorter
excerpts reduce the input and increase the number of questions. Live Ask usage
is about **3,000–4,000 tokens** per question; the table above keeps the older
worst-shape planning estimate.

## AI evaluation cost (librarian-only, opt-in)

`POST /search/ask/evaluate` runs DeepEval `FaithfulnessMetric` and
`AnswerRelevancyMetric` against a Groq judge. It is opt-in per answer and
librarian-only, so it never changes a student's Ask cost.

**Measured on a live evaluation:** **5 judge calls**, **6,104 total tokens**
(about 1,221 tokens per call), **~60–70 seconds**. The log line
`Ask evaluation judge usage (calls=N usage_calls=N total_tokens=N)` records
these numbers per evaluation; read it after any later run to confirm.

### Ambiguous-claim scoring

`ASK_EVAL_PENALIZE_AMBIGUOUS` (default `true`) is passed to
`FaithfulnessMetric(penalize_ambiguous_claims=...)` for both the app evaluation
and `python -m testing.check_eval_judge`. When true, the judge's `idk` claim verdicts count as
unfaithful, so an invented or unsupported claim the judge is unsure about
lowers faithfulness instead of being counted as supported. This changes scoring
only: prompts, judge call count and token use are unchanged, so the measured
5-call / 6,104-token baseline still applies.

The earlier two-case check returned faithfulness **1.0** for both the supported
and unsupported answers because the default `penalize_ambiguous_claims=False`
treated the judge's non-`no` verdicts as faithful. `python -m testing.check_eval_judge` now
runs a third case (a correct answer written as a summary of the excerpts) and
prints per case the `yes`/`no`/`idk` claim counts and the
`yes`/`no`/`idk` statement counts. Console output stays numbers only; the
question, answers, claim/statement texts and judge reasons are written only to
the temp debug reasons file.

The earlier default `ASK_EVAL_RESERVE_TOKENS=5000` plus the largest judge-call
estimate made evaluation impossible inside `ASK_EVAL_TPM_BUDGET=6500`: the
judge waited the full 180 s with `calls=0`. With the reserve set to 1,500 the
same run completed (5 calls / 6,104 tokens). The reserve is now clamped and the
default is safe:

| Setting | Default | Meaning |
|---|---:|---|
| `ASK_EVAL_TPM_BUDGET` | 6,500 | shared 60 s token window |
| `ASK_EVAL_MAX_CALL_TOKENS` | 4,800 | largest single judge/IMRaD-retry call estimate |
| `ASK_EVAL_RESERVE_TOKENS` | 2,500 | Ask room; clamped to ≤ budget − max call |
| Clamp result | 1,700 | admissible call in an empty window = 4,800 |

At startup one numbers-only WARNING is logged if the configured values still
make evaluation impossible (for example a budget smaller than the largest
judge call).

| Component | Tokens | Basis |
|---|---:|---|
| Judge calls, measured | 6,104 | 5 calls, live run |
| Judge calls, per call | ~1,221 | 6,104 / 5 |
| Ask, typical | ~3,000–4,000 | live log range |

### Duration with the shared limiter (Ask has priority)

The judge shares the in-process 60-second token window with the Ask rewrite,
resolver and answer calls (`ASK_EVAL_TPM_BUDGET`, default 6,500 tokens/minute).
Ask registers every call with the limiter. The judge may reserve only when no
Ask is in flight and its reservation still leaves `ASK_EVAL_RESERVE_TOKENS`
of room for a full Ask. Ask never waits behind evaluation.

A measured evaluation needs **~60–70 seconds**. It can take longer if the
librarian keeps asking questions: later judge calls wait for older tokens to
age out, and the whole run is hard-capped by `ASK_EVAL_TIMEOUT_SECONDS`
(default 180 s → 504 `ai_timeout`). The frontend should show "Evaluating..."
for the whole wait and must not retry aggressively (a second concurrent request
is 409 `eval_in_progress`). A client disconnect or a newer Ask from the same
user now stops a *waiting* judge within about one second, not at the deadline.

Ask-side pacing: after a cache miss, Ask waits up to
`ASK_PACING_MAX_WAIT_SECONDS` (default 20 s) for a full-Ask slot. If none opens
it returns 503 `ai_rate_limited` with `retry_after_seconds` instead of calling
Groq and failing into `no_relevant_research`. A Groq-backed rewrite failure
that would otherwise end in `no_relevant_research` retries the rewrite once
after the provider wait (capped at 20 s) and then returns the same typed error.
An evaluation whose client disconnected, or for which a newer Ask from the same
user exists, stops between judge calls (409 `eval_cancelled`) and stores
nothing.

### Ask + evaluation per question

A typical Ask is about **3,000–4,000 tokens** per question (live log range).
Adding one opt-in evaluation (measured **6,104 tokens**):

| Case | Ask | Evaluation | Total / question | Questions in 200k/day |
|---|---:|---:|---:|---:|
| Ask only, low | 3,000 | 0 | **3,000** | **66** |
| Ask only, high | 4,000 | 0 | **4,000** | **50** |
| Ask + evaluation, low Ask | 3,000 | 6,104 | **9,104** | **21** |
| Ask + evaluation, high Ask | 4,000 | 6,104 | **10,104** | **19** |

`Questions in 200k/day = floor(200,000 / total)`, assuming every question is
evaluated. Evaluations are opt-in, so a librarian who evaluates only some
answers gets a proportionally higher question count.

Worst case with the full Ask completion cap (7,818) plus the measured
evaluation (6,104) is ~13,922 tokens → **14 questions/day**.

## Worst case

If a question uses the full `ASK_MAX_COMPLETION_TOKENS` completion cap:

| `ASK_QUERY_REWRITE` | Max input / question | Max total / question | Questions in 200k/day |
|---|---:|---:|---:|
| false (opt out) | 3,588 | 7,684 | 26 |
| true (default) | 3,722 | 7,818 | 25 |

The hard ceiling is therefore about **25–26 questions per 200,000-token day**
for a five-paper answer, even with high reasoning effort. Typical low-effort
usage is about **50–66 questions/day** (live Ask 3,000–4,000 tokens).

## Notes

- A same-topic follow-up pins retrieval to the latest context papers: it skips
  the rewrite call, uses the answer-only prompt (no table) and keeps up to 3
  chunks per pinned paper within the same excerpt budget, so it is normally one
  answer call and cheaper than a first-turn question. A new topic, an explicit
  compare, or an empty/invalid context keeps the normal rewrite + table path.
- `no_relevant_research` makes no answer call. With rewriting on (default) it
  still costs the small rewrite call; with rewriting off it costs retrieval only.
- `insufficient_evidence` and `partial` are not cached, so repeating the same
  question can cost another call.
- A successful answer is cached per user/question/filters/context for
  `SEARCH_CACHE_TTL_SECONDS` (default 600 s), so repeated identical questions
  can cost zero tokens inside that window.
- AI evaluation is librarian-only and opt-in per answer; it is never part of a
  student's Ask cost. The measured baseline is 5 judge calls / 6,104 tokens;
  check the `Ask evaluation judge usage (...)` log line after later runs.
- `ASK_EVAL_PENALIZE_AMBIGUOUS` does not add calls or tokens. It only makes
  `idk` claim verdicts count against faithfulness.
- Training/paper ingestion costs are separate from Ask.
