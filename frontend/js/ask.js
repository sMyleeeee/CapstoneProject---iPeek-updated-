/* Page-only exchanges with bounded context; retries keep their original snapshot. */
(() => {
  const el = id => document.getElementById(id);
  const mobile = matchMedia('(max-width: 768px)');
  let busy = false, filtersLoading = false, filtersReady = false;
  let generation = 0, nextId = 0, selected = null, exchanges = [];
  /* Librarian-only AI evaluation. The eval token stays in memory: it is never
     saved, logged or placed in the URL, and its request is cancelled with the
     answer it belongs to. */
  let currentRole = null, metricsEl = null, metricsTicker = 0, activeEval = null;
  const EVAL_TIMEOUT_MS = 240000;
  const METRIC_INFO = {
    faithfulness: 'Faithfulness estimates how much of the answer is supported by the retrieved excerpts.',
    answer_relevancy: 'Answer relevancy estimates how directly the answer addresses your question.',
  };
  /* Ask memory lives only in this tab's sessionStorage: draft, filters, the
     exchanges already shown and the scroll position. Nothing reaches the
     backend except the one POST /search/ask per question. */
  const ASK_STATE_KEY = 'ipeek_ask_state';
  const ASK_STATE_VERSION = 1;
  const ASK_STATE_MAX_BYTES = 200 * 1024;
  const ASK_STATE_MAX_EXCHANGES = 10;
  const ASK_STATE_MAX_ANSWER = 4000;
  const ASK_STATE_MAX_SNIPPET = 300;
  const ASK_STATE_MAX_CONTEXT = 200;
  const ASK_STATE_MAX_TABLE_ROWS = 8;
  const ASK_STATE_MAX_TABLE_CELL = 500;
  let saveTimer = 0, restoredFilters = null;
  const landingPlaceholder = el('askQuery').placeholder;
  function updateCount() { el('askCount').textContent = el('askQuery').value.length + ' / 500'; }
  function updateFilters() {
    const count = [el('askCollege').value, el('askYear').value].filter(Boolean).length;
    el('filterIndicator').hidden = !count;
    el('filterIndicator').textContent = count;
    el('filterToggle').setAttribute('aria-label', count ? 'Filter, ' + count + ' active filters' : 'Filter');
  }
  function positionFilters() {
    const panel = el('askFilters');
    if (!panel.open || mobile.matches) return;
    const anchor = el('filterToggle').getBoundingClientRect();
    panel.style.left = Math.max(12, Math.min(anchor.left, innerWidth - panel.offsetWidth - 12)) + 'px';
    panel.style.top = Math.max(12, Math.min(anchor.top - panel.offsetHeight - 12, innerHeight - panel.offsetHeight - 12)) + 'px';
  }
  function node(tag, text = '', className) {
    const value = document.createElement(tag);
    value.textContent = text;
    if (className) value.className = className;
    return value;
  }
  function announce(text) { el('askAnnouncement').textContent = text; }
  function setConversationLayout(on) {
    el('askMain').classList.toggle('is-conversation', on);
    el('askQuery').placeholder = on ? 'Ask a follow-up about this topic…' : landingPlaceholder;
    el('askWelcome').hidden = on; el('askSuggestions').hidden = on;
    el('conversationHeader').hidden = !on; el('messages').hidden = !on; el('sourcesPanel').hidden = !on;
  }
  /* ── Ask memory (sessionStorage only) ────────────────────────────────── */
  function clipped(value, limit) { return typeof value === 'string' ? value.slice(0, limit) : ''; }
  function savedRequest(request) {
    return {
      query: clipped(request?.query, 500),
      college_id: typeof request?.college_id === 'number' ? request.college_id : null,
      year: typeof request?.year === 'number' ? request.year : null,
      // The retry snapshot keeps the shape the API accepts, with long text clipped.
      context: (Array.isArray(request?.context) ? request.context : []).slice(-4).map(item => ({
        query: clipped(item?.query, ASK_STATE_MAX_CONTEXT),
        answer: clipped(item?.answer, ASK_STATE_MAX_CONTEXT),
        research_ids: Array.isArray(item?.research_ids) ? item.research_ids.slice(0, 12) : [],
      })),
    };
  }
  function savedTable(table) {
    if (!table || !Array.isArray(table.rows)) return null;
    const rows = table.rows.filter(row => row && typeof row === 'object')
      .slice(0, ASK_STATE_MAX_TABLE_ROWS).map(row => ({
        research_id: Number.isFinite(row.research_id) ? row.research_id : null,
        citation_n: Number.isFinite(row.citation_n) ? row.citation_n : null,
        title: clipped(row.title, 255), authors: clipped(row.authors, 255),
        year: typeof row.year === 'number' ? row.year : null,
        college: clipped(row.college, 120),
        score: Number.isFinite(row.score) ? row.score : null,
        summary: clipped(row.summary, ASK_STATE_MAX_TABLE_CELL),
        gap: clipped(row.gap, ASK_STATE_MAX_TABLE_CELL),
        recommendation: clipped(row.recommendation, ASK_STATE_MAX_TABLE_CELL),
      }));
    if (!rows.length) return null;
    return {columns: ['summary', 'gap', 'recommendation'], rows};
  }
  function savedEval(evaluation) {
    if (!evaluation || (evaluation.state !== 'evaluated' && evaluation.state !== 'partial')) return null;
    const score = value => typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1
      ? value : null;
    const faithfulness = score(evaluation.faithfulness);
    const answerRelevancy = score(evaluation.answer_relevancy);
    if (faithfulness === null && answerRelevancy === null) return null;
    return {
      state: faithfulness === null || answerRelevancy === null ? 'partial' : 'evaluated',
      faithfulness, answer_relevancy: answerRelevancy,
      judge: clipped(evaluation.judge, 40), model: clipped(evaluation.model, 80),
      evaluated_at: clipped(evaluation.evaluated_at, 40),
    };
  }
  function savedResult(result) {
    if (!result || typeof result.answer !== 'string' || typeof result.found !== 'boolean'
      || !Array.isArray(result.citations)) return null;
    return {
      answer: result.answer.slice(0, ASK_STATE_MAX_ANSWER),
      found: result.found,
      citations: result.citations.filter(c => c && typeof c.n === 'number' && c.research_id != null).map(c => ({
        n: c.n, research_id: c.research_id,
        title: clipped(c.title, 255), authors: clipped(c.authors, 255),
        year: typeof c.year === 'number' ? c.year : null,
        college: clipped(c.college, 120),
        pages: Array.isArray(c.pages) ? c.pages.filter(p => typeof p === 'number').slice(0, 20) : [],
        snippet: clipped(c.snippet, ASK_STATE_MAX_SNIPPET),
      })),
      topic_changed: result.topic_changed === true,
      resolved_query: clipped(result.resolved_query, 500),
      table: savedTable(result.table),
      table_notice: clipped(result.table_notice, 300),
      disclaimer: clipped(result.disclaimer, 400),
    };
  }
  function savedState() {
    return {
      v: ASK_STATE_VERSION,
      draft: clipped(el('askQuery').value, 500),
      filters: { college_id: clipped(el('askCollege').value, 10), year: clipped(el('askYear').value, 10) },
      selected: selected ? selected.id : null,
      scroll: Math.max(0, Math.round(el('messages').scrollTop || 0)),
      exchanges: exchanges.filter(exchange => exchange.result).slice(-ASK_STATE_MAX_EXCHANGES)
        .map(exchange => {
          const result = savedResult(exchange.result);
          // Scores only, and only for librarians: the eval token never leaves
          // this page's memory and students store no evaluation fields.
          return {
            request: savedRequest(exchange.request),
            result: currentRole === 'librarian'
              ? { ...result, evaluation: savedEval(exchange.evaluation) }
              : result,
          };
        }),
    };
  }
  function saveState() {
    clearTimeout(saveTimer); saveTimer = 0;
    // A cleared session must never write Ask memory back into storage.
    if (typeof _getToken !== 'function' || !_getToken()) return;
    try {
      const state = savedState();
      // Filters alone are not worth a key: New conversation must stay cleared.
      if (!state.exchanges.length && !state.draft) {
        sessionStorage.removeItem(ASK_STATE_KEY); return;
      }
      const json = JSON.stringify(state);
      // Too large: skip the write instead of failing, and never trim silently.
      if (new TextEncoder().encode(json).length > ASK_STATE_MAX_BYTES) return;
      sessionStorage.setItem(ASK_STATE_KEY, json);
    } catch { /* Storage blocked, over quota or stale: Ask keeps working. */ }
  }
  // Debounced so typing and scrolling do not serialise the whole conversation.
  function scheduleSave() {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(saveState, 300);
  }
  function clearAskState() {
    clearTimeout(saveTimer); saveTimer = 0;
    restoredFilters = null;
    try { sessionStorage.removeItem(ASK_STATE_KEY); } catch { /* Nothing to clear. */ }
  }
  function readSavedState() {
    let raw;
    try { raw = sessionStorage.getItem(ASK_STATE_KEY); } catch { return null; }
    if (!raw) return null;
    let state;
    try { state = JSON.parse(raw); } catch { state = null; }
    if (!state || state.v !== ASK_STATE_VERSION || !Array.isArray(state.exchanges)
      || !state.filters || typeof state.filters !== 'object') { clearAskState(); return null; }
    const entries = [];
    state.exchanges.forEach(item => {
      const request = item?.request, result = savedResult(item?.result);
      if (!result || typeof request?.query !== 'string' || !request.query.trim()) return;
      // A restored exchange shows the stored scores without a new request.
      result.evaluation = currentRole === 'librarian' ? savedEval(item?.result?.evaluation) : null;
      entries.push({ request: savedRequest(request), result });
    });
    return {
      exchanges: entries.slice(-ASK_STATE_MAX_EXCHANGES),
      draft: clipped(state.draft, 500),
      filters: { college_id: clipped(state.filters.college_id, 10), year: clipped(state.filters.year, 10) },
      selected: typeof state.selected === 'number' ? state.selected : null,
      scroll: Number.isFinite(state.scroll) ? Math.max(0, Math.round(state.scroll)) : 0,
    };
  }
  // Learned filter values are applied once the select options exist.
  function applySavedFilters() {
    if (!restoredFilters || !filtersReady) return;
    const saved = restoredFilters; restoredFilters = null;
    [['askCollege', saved.college_id], ['askYear', saved.year]].forEach(([id, value]) => {
      const control = el(id);
      control.value = !value || [...control.options].some(option => option.value === value) ? value : '';
    });
    updateFilters();
  }
  function restoreAskState() {
    if (exchanges.length) return;
    const saved = readSavedState();
    if (!saved) return;
    // Replay the saved view only: no /search/ask request is made here.
    saved.exchanges.forEach(item => {
      const exchange = createExchange(Object.freeze(item.request));
      exchange.result = item.result;
      exchange.evaluation = item.result.evaluation || null;
      if (exchange.evaluation) ensureMetrics();
      renderAnswer(exchange, item.result);
    });
    if (metricsEl) renderLatestMetrics();
    if (saved.draft) { el('askQuery').value = saved.draft; updateCount(); }
    restoredFilters = saved.filters;
    applySavedFilters();
    if (!exchanges.length) return;
    setConversationLayout(true);
    selectAnswer(exchanges.find(exchange => exchange.id === saved.selected) || exchanges.at(-1));
    requestAnimationFrame(() => { el('messages').scrollTop = saved.scroll; });
  }
  function controls() {
    el('askButton').disabled = busy;
    el('askCollege').disabled = busy || !filtersReady;
    el('askYear').disabled = busy || !filtersReady;
    el('filterRetry').disabled = busy;
    el('filterReset').disabled = busy || !filtersReady;
    exchanges.forEach(exchange => { exchange.retry.disabled = busy; });
  }
  async function loadFilters() {
    if (filtersLoading) return;
    filtersLoading = true;
    el('filterRetry').hidden = true;
    el('filterStatus').textContent = 'Loading college and year filters…';
    try {
      const data = await apiRepositoryFilters();
      el('askCollege').replaceChildren(new Option('All colleges', ''));
      data.colleges.forEach(c => el('askCollege').add(new Option(c.code + ' — ' + c.name + ' (' + c.count + ')', c.id)));
      el('askCollege').value = data.user_college?.id || '';
      el('askYear').replaceChildren(new Option('All years', ''));
      data.years.forEach(year => el('askYear').add(new Option(year, year)));
      el('filterStatus').textContent = data.years.length ? '' : 'No approved research years are available yet.';
      filtersReady = true;
      applySavedFilters();
    } catch (error) {
      el('filterStatus').textContent = error.message + ' You can still ask across all colleges and years.';
      el('filterRetry').hidden = false;
    } finally { filtersLoading = false; controls(); updateFilters(); positionFilters(); }
  }
  function nearBottom() {
    const box = el('messages');
    return box.scrollHeight - box.scrollTop - box.clientHeight < 90;
  }
  function followEnd() { el('messages').scrollTop = el('messages').scrollHeight; }
  // Move each source list between its mobile disclosure and the desktop sidebar.
  // One list per answer means IDs remain unique even when resizing.
  function placeSources() {
    exchanges.forEach(exchange => {
      const inSidebar = !mobile.matches && exchange === selected;
      const host = inSidebar ? el('sourceCards') : exchange.details;
      // Re-appending an already placed list would discard keyboard focus.
      if (exchange.sources.parentElement !== host) host.appendChild(exchange.sources);
      exchange.sources.hidden = !mobile.matches && !inSidebar;
      exchange.select.setAttribute('aria-pressed', String(exchange === selected));
    });
    el('selectedAnswer').textContent = selected
      ? 'Answer ' + selected.id + ': ' + selected.request.query : '';
  }
  function selectAnswer(exchange) { selected = exchange; placeSources(); scheduleSave(); }
  /* ── Librarian-only AI evaluation strip ─────────────────────────────── */
  function latestExchange() { return exchanges.at(-1) || null; }
  function clearMetricsTicker() {
    if (metricsTicker) { clearInterval(metricsTicker); metricsTicker = 0; }
  }
  function ensureMetrics() {
    if (currentRole !== 'librarian' || !el('conversationHeader')) return null;
    if (!metricsEl) {
      const strip = node('div', '', 'ask-metrics');
      strip.id = 'askMetrics';
      strip.setAttribute('role', 'group');
      strip.setAttribute('aria-label', 'AI answer evaluation');
      // Created only after the server confirms a librarian and returns a token.
      el('conversationHeader').insertBefore(strip, el('newConversation'));
      metricsEl = strip;
    }
    return metricsEl;
  }
  function removeMetrics() {
    cancelEvaluation();
    if (metricsEl) metricsEl.remove();
    metricsEl = null;
  }
  function cancelEvaluation() {
    clearMetricsTicker();
    if (!activeEval) return;
    const {exchange, controller} = activeEval;
    activeEval = null;
    try { controller.abort(); } catch { /* Already settled. */ }
    if (exchange) {
      exchange.evalRunning = false; exchange.evalAbort = null;
      if (exchange.evaluation?.state === 'evaluating') exchange.evaluation = null;
    }
  }
  function metricPercent(value) {
    return typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1
      ? Math.round(value * 100) + '%' : 'Not evaluated';
  }
  function metricItem(key, label, value) {
    const item = node('span', '', 'ask-metrics-item');
    const name = node('span', label, 'ask-metrics-name');
    const info = node('button', 'i', 'ask-metrics-info');
    info.type = 'button';
    info.title = METRIC_INFO[key];
    info.setAttribute('aria-label', label + ': ' + METRIC_INFO[key]);
    name.append(info);
    item.append(name, node('span', value, 'ask-metrics-value'));
    return item;
  }
  function retryButton() {
    const retry = node('button', 'Retry', 'btn btn-ghost btn-sm ask-metrics-retry');
    retry.type = 'button';
    retry.addEventListener('click', () => {
      const exchange = latestExchange();
      if (!exchange || !exchange.evalToken || exchange.evalRunning) return;
      if (currentRole !== 'librarian') return;
      runEvaluation(exchange, exchange.evalToken);
    });
    return retry;
  }
  function renderLatestMetrics() {
    if (!metricsEl) return;
    clearMetricsTicker();
    metricsEl.replaceChildren();
    const evaluation = latestExchange()?.evaluation || null;
    const state = evaluation?.state || 'idle';
    metricsEl.append(node('span', 'AI-judged', 'ask-metrics-judge'));
    if (state === 'evaluating') {
      metricsEl.append(
        metricItem('faithfulness', 'Faithfulness', '…'),
        metricItem('answer_relevancy', 'Answer relevancy', '…'),
      );
      const note = node('p', 'Evaluating...', 'ask-metrics-note');
      metricsEl.append(note);
      const startedAt = Number.isFinite(evaluation.startedAt) ? evaluation.startedAt : Date.now();
      const tick = () => {
        const seconds = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
        // The elapsed hint only appears after 10 s; the note sets expectations.
        note.textContent = seconds >= 10
          ? 'Evaluating... ' + seconds + 's elapsed. This can take a minute or two.'
          : 'Evaluating...';
      };
      tick();
      metricsTicker = setInterval(tick, 1000);
      return;
    }
    if (state === 'evaluated' || state === 'partial') {
      metricsEl.append(
        metricItem('faithfulness', 'Faithfulness', metricPercent(evaluation.faithfulness)),
        metricItem('answer_relevancy', 'Answer relevancy', metricPercent(evaluation.answer_relevancy)),
      );
      const details = [evaluation.judge || 'AI-judged', evaluation.model].filter(Boolean).join(' · ');
      if (details) {
        const note = node('p', details, 'ask-metrics-note');
        note.title = 'AI evaluation scores are judgments, not probabilities of correctness.';
        metricsEl.append(note);
      }
      return;
    }
    if (state === 'countdown') {
      const note = node('p', '', 'ask-metrics-note ask-metrics-message');
      const retry = retryButton();
      metricsEl.append(note, retry);
      const target = Number.isFinite(evaluation.retryAt) ? evaluation.retryAt : Date.now();
      const tick = () => {
        const seconds = Math.max(0, Math.ceil((target - Date.now()) / 1000));
        note.textContent = (evaluation.message || 'Please wait before retrying.') +
          (seconds > 0 ? ' Retry in ' + seconds + 's.' : ' You can retry now.');
        retry.disabled = seconds > 0;
      };
      tick();
      metricsTicker = setInterval(tick, 1000);
      return;
    }
    if (state === 'failure') {
      metricsEl.append(node('p', evaluation.message || 'Evaluation failed. Please try again.',
        'ask-metrics-note ask-metrics-message'));
      if (evaluation.retry) metricsEl.append(retryButton());
      return;
    }
    metricsEl.append(node('p', 'Not evaluated', 'ask-metrics-note'));
  }
  function evaluationFailure(error, controller) {
    const reason = error?.reason || '';
    const message = clipped(typeof error?.message === 'string' && error.message
      ? error.message : 'Evaluation failed. Please try again.', 160);
    if (reason === 'eval_expired') {
      return {state: 'failure', message: 'Evaluation expired, ask again', retry: false};
    }
    if (reason === 'forbidden_role') {
      return {state: 'failure', message: 'Evaluation is only available to librarians.', retry: false};
    }
    if (reason === 'eval_unavailable') {
      return {state: 'failure', message: 'AI evaluation is temporarily unavailable.', retry: false};
    }
    if (reason === 'ai_daily_limit') {
      return {state: 'failure', message: 'AI evaluation limit reached. Try again tomorrow.', retry: false};
    }
    const seconds = Number(
      error?.retryAfterSeconds ?? error?.retryAfter ?? error?.retry_after_seconds,
    );
    if ((reason === 'ai_rate_limited' || reason === 'eval_in_progress' || reason === 'user_rate_limited')
      && Number.isFinite(seconds) && seconds > 0) {
      return {
        state: 'countdown', message, retry: true,
        retryAt: Date.now() + Math.round(seconds * 1000),
      };
    }
    if (reason === 'ai_timeout' || controller?.didTimeout) {
      return {state: 'failure', message: 'Evaluation timed out. Please try again later.', retry: true};
    }
    if (reason === 'ai_unavailable') {
      return {state: 'failure', message: 'AI evaluation is temporarily unavailable. Please try again.', retry: true};
    }
    return {state: 'failure', message, retry: true};
  }
  function runEvaluation(exchange, token) {
    if (currentRole !== 'librarian' || !exchange || !token || exchange.evalRunning) return;
    if (!ensureMetrics()) return;
    if (activeEval) cancelEvaluation();
    exchange.evalRunning = true;
    exchange.evalToken = token;
    exchange.evaluation = {state: 'evaluating', startedAt: Date.now()};
    if (exchange === latestExchange()) renderLatestMetrics();
    const controller = new AbortController();
    exchange.evalAbort = controller;
    activeEval = {exchange, controller};
    const timeout = setTimeout(() => {
      controller.didTimeout = true;
      controller.abort();
    }, EVAL_TIMEOUT_MS);
    apiAskEvaluate(token, controller.signal).then(data => {
      if (controller.signal.aborted || currentRole !== 'librarian') return;
      const score = value => typeof value === 'number' && Number.isFinite(value) && value >= 0 && value <= 1
        ? value : null;
      const faithfulness = score(data?.faithfulness);
      const answerRelevancy = score(data?.answer_relevancy);
      if (faithfulness === null && answerRelevancy === null) {
        const error = new Error('The AI evaluation returned no scores.');
        error.reason = 'ai_unavailable'; throw error;
      }
      exchange.evaluation = {
        state: faithfulness === null || answerRelevancy === null ? 'partial' : 'evaluated',
        faithfulness, answer_relevancy: answerRelevancy,
        judge: typeof data?.judge === 'string' ? data.judge : 'AI-judged',
        model: typeof data?.model === 'string' ? data.model : '',
        evaluated_at: typeof data?.evaluated_at === 'string' ? data.evaluated_at : '',
      };
      if (exchange === latestExchange()) renderLatestMetrics();
      saveState();
      announce('AI evaluation ready for answer ' + exchange.id + '.');
    }).catch(error => {
      // Cancelled for a new question/conversation: leave no late result.
      if (controller.signal.aborted && !controller.didTimeout) return;
      if (currentRole !== 'librarian') return;
      if (error?.status === 401) { removeMetrics(); return; }
      const input = controller.didTimeout
        ? {reason: 'ai_timeout', message: 'Evaluation timed out. Please try again later.'}
        : error;
      exchange.evaluation = evaluationFailure(input, controller);
      if (exchange === latestExchange()) renderLatestMetrics();
      saveState();
      announce('AI evaluation could not be completed.');
    }).finally(() => {
      clearTimeout(timeout);
      exchange.evalRunning = false;
      exchange.evalAbort = null;
      if (activeEval?.controller === controller) activeEval = null;
    });
  }
  function startEvaluation(exchange, data) {
    if (currentRole !== 'librarian') return;
    const token = typeof data?.eval_token === 'string' ? data.eval_token : '';
    if (!token || data.eval_available !== true) {
      if (metricsEl && exchange === latestExchange()) {
        exchange.evaluation = null;
        renderLatestMetrics();
      }
      return;
    }
    if (!ensureMetrics()) return;
    exchange.evalToken = token;
    if (exchange.evalStarted) return;
    exchange.evalStarted = true;
    runEvaluation(exchange, token);
  }

  function sourceId(exchange, number) { return 'answer-' + exchange.id + '-source-' + number; }
  function cite(exchange, number) {
    selectAnswer(exchange);
    if (mobile.matches) exchange.details.open = true;
    const card = document.getElementById(sourceId(exchange, number));
    document.querySelectorAll('.ask-source.is-highlighted').forEach(item => item.classList.remove('is-highlighted'));
    if (card) {
      card.classList.add('is-highlighted');
      card.focus({preventScroll: true});
      card.scrollIntoView({block: 'nearest', behavior: 'instant'});
    }
  }
  function appendInline(target, text, exchange, known) {
    let offset = 0;
    for (const match of text.matchAll(/\[(\d+)\]/g)) {
      target.append(document.createTextNode(text.slice(offset, match.index)));
      const number = Number(match[1]);
      if (known.has(number)) {
        const link = node('a', match[0], 'ask-citation');
        link.href = '#' + sourceId(exchange, number);
        link.setAttribute('aria-label', 'Source ' + number + ' for answer ' + exchange.id);
        link.addEventListener('click', event => { event.preventDefault(); cite(exchange, number); });
        target.append(link);
      } else target.append(document.createTextNode(match[0]));
      offset = match.index + match[0].length;
    }
    target.append(document.createTextNode(text.slice(offset)));
  }
  function renderTable(exchange, data) {
    const host = exchange.table;
    host.replaceChildren();
    const notice = typeof data.table_notice === 'string' ? data.table_notice.trim() : '';
    const rows = data.table && Array.isArray(data.table.rows) ? data.table.rows : [];
    if (!rows.length) {
      // A missing table is a normal partial result: only the server notice shows.
      if (notice) host.append(node('p', notice, 'ask-note ask-table-notice'));
      return;
    }
    const table = node('table', '', 'ask-table');
    table.append(node('caption', 'Summary, gap and recommendation for each retrieved paper.', 'ask-sr-only'));
    const head = node('thead'), headRow = node('tr');
    ['Summary', 'Gap', 'Recommendation'].forEach(label => {
      const cell = node('th', label);
      cell.scope = 'col';
      headRow.append(cell);
    });
    head.append(headRow); table.append(head);
    rows.forEach(row => {
      if (!row || typeof row !== 'object') return;
      const body = node('tbody');
      const paperRow = node('tr', '', 'ask-table-paper');
      const paper = node('th', '', 'ask-table-paper-cell');
      paper.colSpan = 3; paper.scope = 'colgroup';
      const number = Number.isFinite(row.citation_n) ? row.citation_n : null;
      const title = typeof row.title === 'string' && row.title.trim() ? row.title : 'Untitled research';
      const label = number == null ? title : '[' + number + '] ' + title;
      const link = node('a', label);
      if (Number.isFinite(row.research_id)) {
        link.href = 'detail.html?id=' + encodeURIComponent(row.research_id);
      }
      const meta = [row.authors, row.year, row.college].filter(value => value != null && value !== '').join(' · ');
      paper.append(link);
      if (meta) paper.append(node('span', meta, 'ask-table-meta'));
      paperRow.append(paper); body.append(paperRow);
      const cellsRow = node('tr');
      [row.summary, row.gap, row.recommendation].forEach(value => {
        const text = typeof value === 'string' && value.trim() ? value : 'Not stated in the retrieved excerpts.';
        cellsRow.append(node('td', text));
      });
      body.append(cellsRow); table.append(body);
    });
    const scroll = node('div', '', 'ask-table-scroll');
    scroll.tabIndex = 0; scroll.setAttribute('role', 'region');
    scroll.setAttribute('aria-label', 'Research comparison table');
    scroll.append(table);
    host.append(node('h3', 'Research comparison', 'ask-table-title'), scroll);
    if (typeof data.disclaimer === 'string' && data.disclaimer.trim()) {
      host.append(node('p', data.disclaimer.trim(), 'ask-table-disclaimer'));
    }
  }
  function renderAnswer(exchange, data) {
    const citations = data.found ? data.citations : [];
    const known = new Set(citations.map(c => c.n));
    exchange.prose.replaceChildren();
    // Build only paragraph/list structure and known citation links; server HTML
    // remains inert text, never interpreted as markup.
    let block = null, listType = null;
    for (const line of data.answer.split(/\r?\n/)) {
      if (!line.trim()) { block = null; listType = null; continue; }
      const item = line.match(/^\s*(?:([-*•])|\d+[.)])\s+(.+)$/);
      if (item) {
        const type = item[1] ? 'ul' : 'ol';
        if (listType !== type) {
          block = node(type);
          if (type === 'ol') block.start = parseInt(line.trim(), 10);
          exchange.prose.append(block); listType = type;
        }
        const li = node('li'); appendInline(li, item[2], exchange, known); block.append(li);
      } else {
        if (!block || listType) { block = node('p'); exchange.prose.append(block); }
        else block.append(document.createTextNode('\n'));
        listType = null;
        appendInline(block, line, exchange, known);
      }
    }
    exchange.sources.replaceChildren();
    if (!citations.length) exchange.sources.append(node('p', 'No sources for this answer.', 'ask-note'));
    citations.forEach(c => {
      const card = node('article', '', 'ask-source');
      card.id = sourceId(exchange, c.n); card.tabIndex = -1;
      const heading = node('h3');
      const link = node('a', '[' + c.n + '] ' + c.title);
      link.href = 'detail.html?id=' + encodeURIComponent(c.research_id);
      heading.append(link);
      card.append(heading, node('p', c.authors || 'Authors unavailable'),
        node('p', (c.year ?? 'Year unavailable') + ' · ' + (c.college || 'College unavailable')),
        node('p', c.pages?.length ? 'Pages ' + c.pages.join(', ') : 'Pages unavailable'),
        node('p', c.snippet || 'No excerpt available.', 'source-snippet'));
      exchange.sources.append(card);
    });
    renderTable(exchange, data);
  }
  function createExchange(request) {
    const id = ++nextId;
    const wrapper = node('article', '', 'ask-exchange');
    wrapper.setAttribute('aria-label', 'Question and answer ' + id);
    const question = node('p', request.query, 'ask-question');
    const answer = node('section', '', 'ask-answer');
    answer.setAttribute('aria-label', 'iPeek answer ' + id);
    const header = node('div', '', 'ask-answer-header');
    const select = node('button', 'Sources for answer ' + id, 'ask-select');
    select.type = 'button';
    header.append(node('span', 'iPeek', 'ask-label'), select);
    const prose = node('div', '', 'ask-prose');
    // The comparison table is its own answer field, directly under the prose.
    const table = node('div', '', 'ask-table-host');
    const retry = node('button', 'Retry this question', 'btn btn-ghost btn-sm');
    retry.type = 'button'; retry.hidden = true;
    const details = node('details', '', 'ask-mobile-sources');
    details.append(node('summary', 'Sources for answer ' + id));
    const sources = node('div', '', 'ask-source-list');
    details.append(sources);
    answer.append(header, prose, table, retry, details); wrapper.append(question, answer);
    const exchange = {id, request, wrapper, answer, prose, table, retry, select, details, sources};
    select.addEventListener('click', () => selectAnswer(exchange));
    details.addEventListener('toggle', () => { if (details.open) selectAnswer(exchange); });
    retry.addEventListener('click', () => ask(exchange));
    exchanges.push(exchange); el('messages').append(wrapper);
    return exchange;
  }
  async function ask(exchange) {
    if (busy) return;
    busy = true;
    const revision = generation;
    cancelEvaluation();
    exchange.evalStarted = false; exchange.evalToken = null; exchange.evaluation = null;
    exchange.retry.hidden = true;
    exchange.answer.setAttribute('aria-busy', 'true');
    exchange.prose.replaceChildren(node('p', 'Searching approved research…', 'ask-loading'));
    exchange.table.replaceChildren();
    exchange.sources.replaceChildren(node('p', 'Sources will appear with the answer.', 'ask-note'));
    selectAnswer(exchange); controls(); announce('Finding answer ' + exchange.id + '.');
    if (exchange === latestExchange()) renderLatestMetrics();
    try {
      const data = await apiAskRepository(exchange.request);
      if (revision !== generation) return;
      if (typeof data.answer !== 'string' || typeof data.found !== 'boolean' || !Array.isArray(data.citations)) {
        throw new Error('The answer service returned an unexpected response. Please try again.');
      }
      const follow = nearBottom();
      exchange.result = data;
      renderAnswer(exchange, data); placeSources();
      startEvaluation(exchange, data);
      if (follow) followEnd();
      announce('Answer ' + exchange.id + ' ready. ' + data.citations.length + ' sources.');
    } catch (error) {
      if (revision !== generation) return;
      const follow = nearBottom();
      exchange.evaluation = null;
      exchange.prose.replaceChildren(node('p', error.status === 500
        ? 'The repository could not answer right now. Please try again. If this continues, report POST /search/ask to the repository maintainer.'
        : error.message, 'ask-error'));
      exchange.sources.replaceChildren(node('p', 'Sources are unavailable because this request failed.', 'ask-note'));
      exchange.retry.hidden = error.status === 401 || error.status === 422;
      if (exchange === latestExchange()) renderLatestMetrics();
      if (follow) followEnd();
      announce('Answer ' + exchange.id + ' could not be completed.');
    } finally {
      // Reset invalidates the response but retains the network lock until it
      // settles, so resetting cannot cause overlapping requests.
      busy = false;
      exchange.answer.setAttribute('aria-busy', 'false'); controls();
      saveState();
      if (revision !== generation) announce('Ready for a new question.');
    }
  }
  el('askForm').addEventListener('submit', event => {
    event.preventDefault();
    if (busy) return;
    const query = el('askQuery').value.trim();
    if (!query || query.length > 500) {
      el('askQuery').setCustomValidity('Enter a question between 1 and 500 characters.');
      el('askQuery').reportValidity(); return;
    }
    const follow = !exchanges.length || nearBottom();
    setConversationLayout(true);
    // A new question owns the strip: the previous evaluation is cancelled.
    cancelEvaluation();
    let context = [];
    exchanges.forEach(previous => {
      if (!previous.result) return;
      if (previous.result.topic_changed) context = [];
      context.push({query: (previous.result.resolved_query || previous.request.query).slice(0, 1500),
        answer: previous.result.answer.slice(0, 2000),
        research_ids: previous.result.citations.map(c => c.research_id).slice(0, 12)});
    });
    const exchange = createExchange(Object.freeze({query, context: context.slice(-4),
      college_id: el('askCollege').value ? Number(el('askCollege').value) : null,
      year: el('askYear').value ? Number(el('askYear').value) : null}));
    // The request has its own snapshot, so clear the composer for the next question.
    el('askQuery').value = ''; el('askQuery').setCustomValidity(''); updateCount(); scheduleSave();
    ask(exchange);
    if (follow) followEnd();
  });
  el('askQuery').addEventListener('input', () => { el('askQuery').setCustomValidity(''); updateCount(); scheduleSave(); });
  el('askQuery').addEventListener('keydown', event => {
    if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault(); el('askForm').requestSubmit();
    }
  });
  el('newConversation').addEventListener('click', () => {
    removeMetrics();
    clearAskState();
    generation++; exchanges = []; selected = null; nextId = 0;
    el('messages').replaceChildren(); el('sourceCards').replaceChildren();
    el('selectedAnswer').textContent = '';
    setConversationLayout(false);
    el('askQuery').value = ''; el('askQuery').setCustomValidity(''); el('askQuery').focus();
    updateCount();
    announce(busy ? 'Conversation cleared. Waiting for the previous request to finish.' : 'Conversation cleared.');
  });
  document.querySelectorAll('[data-starter]').forEach(button => {
    button.addEventListener('click', () => {
      el('askQuery').value = button.dataset.starter; el('askQuery').setCustomValidity(''); el('askQuery').focus();
      updateCount(); scheduleSave();
    });
  });
  el('messages').addEventListener('scroll', scheduleSave);
  mobile.addEventListener('change', placeSources);
  // Native modal dialog contains focus and makes the rest of the page inert.
  // The same controls form an anchored panel on desktop and a sheet on mobile.
  el('filterToggle').prepend(createUiIcon('filter'));
  el('filterClose').append(createUiIcon('close'));
  el('filterToggle').addEventListener('click', () => {
    el('askFilters').showModal();
    el('filterToggle').setAttribute('aria-expanded', 'true');
    positionFilters();
  });
  ['filterClose', 'filterDone'].forEach(id => el(id).addEventListener('click', () => el('askFilters').close()));
  el('askFilters').addEventListener('close', () => {
    el('filterToggle').setAttribute('aria-expanded', 'false');
    el('filterToggle').focus({preventScroll: true});
  });
  el('askFilters').addEventListener('keydown', event => {
    if (event.key !== 'Tab') return;
    const controls = [...el('askFilters').querySelectorAll('button, select')]
      .filter(control => !control.disabled && control.getClientRects().length);
    const first = controls[0], last = controls.at(-1);
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault(); last?.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault(); first?.focus();
    }
  });
  el('filterReset').addEventListener('click', () => {
    el('askCollege').value = ''; el('askYear').value = ''; updateFilters(); scheduleSave();
  });
  ['askCollege', 'askYear'].forEach(id => el(id).addEventListener('change', () => { updateFilters(); scheduleSave(); }));
  window.addEventListener('resize', positionFilters);
  // Flush a pending debounced write before the page is left. The key itself dies
  // with the tab, so there is no pagehide clear (that would break reload restore).
  addEventListener('pagehide', saveState);
  // A cancelled page or ended session must not leave an eval request running.
  addEventListener('pagehide', cancelEvaluation);
  window.addEventListener('ipeek:session-ended', removeMetrics);
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') saveState(); });
  el('askButton').append(createUiIcon('arrow-right'));
  el('filterRetry').addEventListener('click', loadFilters);
  function showUser(me) {
    const name = (me.full_name || '').trim().split(/\s+/)[0];
    el('welcomeHeading').textContent = name ? 'Welcome back, ' + name : 'Welcome back';
    el('avatarEl').textContent = (me.full_name || me.username || '').slice(0, 2).toUpperCase();
    el('rolePill').textContent = me.role === 'librarian' ? 'Librarian' : 'Student';
    currentRole = me.role === 'librarian' ? 'librarian' : 'student';
    // Students never see the strip and never keep evaluation data.
    if (currentRole !== 'librarian') removeMetrics();
    applyNav(me.role);
  }
  async function init() {
    if (!_getToken()) { apiLoginRedirect(); return; }
    el('sessionRetry').hidden = true;
    // The cached user paints at once; the status line only covers a slow check.
    const timer = apiCachedUser() ? null : setTimeout(() => {
      if (el('askForm').hidden) el('askSession').textContent = 'Checking your session…';
    }, 300);
    try {
      await apiSessionUser(showUser);
      if (timer) clearTimeout(timer);
      el('askSession').textContent = '';
      el('askForm').hidden = false; el('askSuggestions').hidden = false;
      // Restore the tab's saved view before filters load; it replays no request.
      restoreAskState();
      // Filters are not needed to show the composer, so they load in parallel.
      loadFilters();
    } catch (error) {
      if (timer) clearTimeout(timer);
      el('askSession').textContent = error.message; el('sessionRetry').hidden = false;
    }
  }
  el('sessionRetry').addEventListener('click', init);
  init();
})();
