# Frontend wiring: librarian Ask evaluation

Backend reference for the opt-in, librarian-only AI evaluation of an Ask answer.
All routes are relative to the API base already used by `frontend/js/api.js`.
Do not add a new endpoint or send question/answer/excerpt text from the client.

## 1. What is new on `POST /search/ask`

Students are unchanged: the response is exactly the existing `AskOut` shape and
**never** contains eval fields.

Librarians receive the same old fields plus, only when `status` is `answered` or
`partial` and evaluation is enabled:

```json
{
  "answer": "…",
  "message": "…",
  "found": true,
  "citations": [],
  "status": "answered",
  "search_queries": [],
  "resolved_query": "…",
  "topic_changed": false,
  "table": null,
  "table_notice": null,
  "disclaimer": "…",
  "eval_token": "opaque-short-lived-handle",
  "eval_available": true
}
```

- `eval_token` — opaque, single-response handle. Valid for 15 minutes
  (`ASK_EVAL_TTL_SECONDS`) and kept only in server memory. A server restart
  invalidates it. Treat it as an in-memory value: do not put it in
  `localStorage` or a URL.
- `eval_available` — `true` only when the backend will accept an evaluation for
  this response.
- Neither field is present on `no_relevant_research` or
  `insufficient_evidence`, is present on `partial`, and is absent for students.

## 2. When to call evaluate

Call `POST /search/ask/evaluate` only when **all** are true:

1. the signed-in role is `librarian`;
2. the answer response has `eval_available === true` and a non-empty
   `eval_token`;
3. the response status is `answered` or `partial`;
4. the librarian explicitly clicks an **Evaluate with AI** control.

Do not evaluate automatically. Do not call it for students even if a token is
somehow present.

Request:

```http
POST /search/ask/evaluate
Content-Type: application/json

{ "eval_token": "opaque-short-lived-handle" }
```

There is no other body field. `eval_token` must be 1–200 characters.

## 3. Success responses

### Fully evaluated — HTTP 200

```json
{
  "status": "evaluated",
  "faithfulness": 0.87,
  "answer_relevancy": 0.79,
  "judge": "AI-judged",
  "model": "openai/gpt-oss-120b",
  "evaluated_at": "2026-11-22T10:15:30.123456+00:00"
}
```

### Partially evaluated — HTTP 200

One metric failed but the other succeeded. The failed metric is `null`:

```json
{
  "status": "partial",
  "faithfulness": 0.87,
  "answer_relevancy": null,
  "judge": "AI-judged",
  "model": "openai/gpt-oss-120b",
  "evaluated_at": "2026-11-22T10:15:30.123456+00:00"
}
```

Scores are `0.0`–`1.0` (higher is better). They are AI judgments, not a
probability of correctness. Show `judge` and `model` next to them.

Repeated calls with the same token return the cached result **without** another
Groq call until the token expires.

## 4. Error contract

Every failure except body-validation uses the shared shape:

```json
{
  "detail": "Human-readable message safe to show.",
  "reason": "machine_reason_code",
  "retryable": false,
  "retry_after_seconds": null
}
```

When `retry_after_seconds` is set, the same value is sent in the `Retry-After`
response header.

| HTTP | `reason` | Meaning | UI action |
|---:|---|---|---|
| 401 | (auth) | Missing/expired session | Standard sign-in flow |
| 403 | `forbidden_role` | Caller is not a librarian | Hide the evaluation control; do not retry |
| 404 | `eval_expired` | Token expired, server restarted, or entry evicted | Show "Evaluation expired — ask the question again"; disable the control for that answer |
| 409 | `eval_in_progress` | Another evaluation is already running (process-wide) | Keep "Evaluating…" if already waiting; otherwise wait `retry_after_seconds` (5 s) and retry once |
| 409 | `eval_cancelled` | The client disconnected or a newer Ask from this librarian started; no partial scores were stored | Drop the pending result; offer Evaluate again for the current answer |
| 422 | (FastAPI list) | Body validation failed (missing/oversized token) | Programming error; fix the request, do not retry |
| 429 | `user_rate_limited` | Double-click guard; wait before another evaluation | Wait `retry_after_seconds` then allow retry |
| 503 | `eval_unavailable` | Evaluation disabled, DeepEval unavailable, or both metrics failed | Show "AI evaluation is temporarily unavailable"; allow retry later |
| 503 | `ai_rate_limited` | Judge hit the provider rate limit | Wait `retry_after_seconds` (or the `Retry-After` header) |
| 503 | `ai_daily_limit` | Judge hit the provider daily token limit | Show "AI evaluation limit reached"; retry tomorrow |
| 504 | `ai_timeout` | Evaluation exceeded `ASK_EVAL_TIMEOUT_SECONDS` (180 s) | Show "Evaluation timed out"; offer retry later |
| 502 | `ai_unavailable` | Judge/provider connection or generation failure | Show unavailable; offer retry later |
| 500 | `internal_error` | Unexpected server failure | Show a generic failure; offer retry later |

## 5. Duration and states

A measured evaluation takes **about 60–70 seconds** (5 judge calls / 6,104
tokens). It can take longer under heavy librarian use because judge calls share
the server's 60-second token budget (`ASK_EVAL_TPM_BUDGET`, default 6,500) with
Ask itself. Ask has priority: the judge only runs between Ask requests and never
consumes the full-Ask reserve. The reserve is clamped so one judge call always
fits an empty window (`ASK_EVAL_RESERVE_TOKENS` default 2,500,
`ASK_EVAL_MAX_CALL_TOKENS` 4,800); impossible settings log one numbers-only
startup warning instead of silently waiting 180 s. This wait is normal, not a
hang. If the librarian starts a new question while an evaluation is running, the
backend stops the old evaluation (409 `eval_cancelled`) and stores no partial
scores. A client disconnect or newer Ask now stops a *waiting* judge within
about one second rather than at the 180 s deadline.

Required UI states per answer:

- **Not evaluated** — default. Show the Evaluate button when eligible.
- **Evaluating…** — immediately on click. Disable the button and prevent a
  second request for the same answer. Keep the answer readable; do not block
  the page. A spinner plus elapsed time is fine; do not show a countdown that
  implies a guaranteed finish time.
- **Evaluated** — show both scores, `judge` and `model`.
- **Partial** — show the available score and explicitly show
  **"Not evaluated"** for the `null` metric (never `0`).
- **Expired** — token no longer valid; offer asking the question again.
- **Failed** — use the message from `detail`, with retry only when the error is
  retryable or the frontend policy above allows it. Do not auto-retry 403/404.

If the request is still pending when the librarian starts a new conversation or
navigates away, ignore the late result (same stale-response rule as Ask).

## 6. Optional dashboard summary

`GET /admin/ask-evaluation/summary?start=<ISO8601>&end=<ISO8601>` is
librarian-only. Both bounds are optional and inclusive. Response:

```json
{
  "count": 12,
  "faithfulness": { "mean": 0.84, "min": 0.61, "max": 0.97 },
  "answer_relevancy": { "mean": 0.78, "min": null, "max": null }
}
```

`mean`/`min`/`max` ignore `null` scores from partial evaluations. If no scored
values exist they are `null`; `count` is the number of evaluation rows in the
range. No question, answer, excerpt or judge reason is available anywhere.

## 7. Security and privacy

- Students never receive `eval_token`, `eval_available`, or evaluation results.
- The server stores only the two scores plus `judge`, `model` and
  `evaluated_at`. It does not store or return the question, answer, excerpts or
  judge reasons.
- Do not log or persist the token; keep it with the in-memory answer view.
- Render `detail` as plain text, never as HTML.

## 8. Checklist

- [ ] New eval fields are read only for librarians; student responses are not
      modified.
- [ ] Evaluate control appears only for `answered`/`partial` with
      `eval_available` and a token.
- [ ] Click sends only `{ "eval_token": "..." }` to `POST /search/ask/evaluate`.
- [ ] Button disables during the request; a second evaluation cannot start.
- [ ] "Evaluating…" stays visible for up to 3 minutes without looking frozen.
- [ ] 200 `evaluated` shows both scores, judge and model.
- [ ] 200 `partial` shows the available score and "Not evaluated" for the null.
- [ ] 404 `eval_expired` disables evaluation and asks the librarian to re-ask.
- [ ] 409 `eval_in_progress` waits and retries once.
- [ ] 409 `eval_cancelled` drops the pending result and allows a fresh Evaluate.
- [ ] 429/503 `ai_rate_limited` honour `retry_after_seconds`/`Retry-After`.
- [ ] 503 `eval_unavailable`, 504 `ai_timeout`, 502 `ai_unavailable` show a
      clear failure and a later-retry path.
- [ ] Late responses are ignored after a new conversation/navigation.
- [ ] Token is not written to `localStorage`, a URL, or a log.
- [ ] Dashboard summary (if wired) uses the documented query params and null
      handling.
