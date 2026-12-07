(() => {
/** Research reader. The right-hand panel shows the view-only page reader. */
let activePaper = null;
let readerView = "paper";
let readerEventsBound = false;
let pageReader = null;
let readerRevision = 0;
let pdfReaderPromise = null;
let imradAbort = null;
let imradSlowTimer = null;
let imradCountdown = null;
const byId = id => document.getElementById(id);
const currentSource = () => new URLSearchParams(window.location.search).get("id");
const isCurrent = context => context === activePaper && context.source === currentSource();

const IMRAD_SECTIONS = [
  ["introduction", "Introduction"],
  ["methods", "Methods"],
  ["results", "Results"],
  ["discussion", "Discussion"],
];
const IMRAD_EMPTY = "Not stated in the paper.";
const IMRAD_RETRY_REASONS = new Set(["ai_timeout", "ai_unavailable"]);

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function readable(value) {
  return value == null || /^(unknown|untitled|\?)$/i.test(String(value).trim()) ? "" : String(value).trim();
}
function renderPaperInfo(paper) {
  byId("paperTitle").textContent = paper.title || paper.source || "Untitled";
  byId("paperMeta").textContent = readable(paper.authors) || "Authors not provided.";
  byId("metaChips").replaceChildren();
  [paper.college_ref?.name || paper.department, paper.year, paper.status].map(readable).filter(Boolean).forEach(label => byId("metaChips").appendChild(element("span", "meta-chip", label)));
  byId("abstractText").textContent = paper.abstract || "No abstract provided.";
}
function syncReaderViews() {
  const mobile = window.matchMedia("(max-width: 768px)").matches;
  document.querySelector(".reader-tabs").hidden = !mobile;
  for (const view of ["paper", "insights"]) {
    const active = readerView === view;
    const tab = byId(`${view}Tab`);
    const panel = byId(`${view}Panel`);
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    panel.hidden = mobile && !active;
    if (mobile) { panel.setAttribute("role", "tabpanel"); panel.setAttribute("aria-labelledby", tab.id); panel.tabIndex = 0; }
    else { panel.removeAttribute("role"); panel.removeAttribute("tabindex"); panel.setAttribute("aria-labelledby", view === "paper" ? "paperTitle" : "insightsHeading"); }
  }
}
function bindReaderEvents() {
  if (readerEventsBound) return;
  readerEventsBound = true;
  const views = ["paper", "insights"];
  for (const view of views) {
    byId(`${view}Tab`).addEventListener("click", () => { readerView = view; syncReaderViews(); });
    byId(`${view}Tab`).addEventListener("keydown", event => {
      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      readerView = event.key === "Home" ? views[0] : event.key === "End" ? views.at(-1) : views[(views.indexOf(view) + (event.key === "ArrowRight" ? 1 : views.length - 1)) % views.length];
      syncReaderViews(); byId(`${readerView}Tab`).focus();
    });
  }
  window.matchMedia("(max-width: 768px)").addEventListener("change", syncReaderViews);
}

// Browse and Ask load the modal template, so the reader script is fetched once here.
function loadPdfReader() {
  if (typeof window.createPdfReader === "function") return Promise.resolve(window.createPdfReader);
  if (!pdfReaderPromise) {
    pdfReaderPromise = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "js/pdf-reader.js";
      script.onload = () => typeof window.createPdfReader === "function"
        ? resolve(window.createPdfReader)
        : reject(new Error("Reader unavailable."));
      script.onerror = () => { pdfReaderPromise = null; reject(new Error("Reader unavailable.")); };
      document.head.appendChild(script);
    });
  }
  return pdfReaderPromise;
}

function showConsent(message) {
  const notice = byId("consentNotice");
  notice.textContent = message;
  notice.hidden = false;
}

function clearImradTimers() {
  if (imradSlowTimer) { clearTimeout(imradSlowTimer); imradSlowTimer = null; }
  if (imradCountdown) { clearInterval(imradCountdown); imradCountdown = null; }
}

function abortImrad() {
  if (imradAbort) { imradAbort.abort(); imradAbort = null; }
  clearImradTimers();
}

function resetImrad() {
  abortImrad();
  const card = byId("imradViewerCard");
  if (card) card.hidden = true;
  const note = byId("imradContextNote");
  if (note) note.hidden = true;
  byId("imradBox")?.replaceChildren();
}

/* Consent-blocked paper: the reader is replaced by the summary in the same panel. */
function showImradPanel() {
  byId("readerNote").hidden = true;
  byId("consentNotice").hidden = true;
  byId("readerPages").replaceChildren();
  byId("imradContextNote").hidden = false;
  byId("imradViewerCard").hidden = false;
}

function imradLoading(slow) {
  const status = element("p", "insight-loading");
  status.setAttribute("aria-live", "polite");
  const spinner = element("span", "spinner");
  spinner.setAttribute("aria-hidden", "true");
  status.append(spinner, document.createTextNode("Preparing the summary…"));
  const box = byId("imradBox");
  box.replaceChildren(status);
  if (slow) box.appendChild(element("p", "insight-note imrad-hint", "Preparing the summary. The first time can take up to a minute."));
}

function renderImradSummary(summary) {
  const box = byId("imradBox");
  const sections = summary && summary.status === "ready" ? summary.imrad : null;
  box.replaceChildren();
  if (!sections || typeof sections !== "object") {
    box.appendChild(element("p", "insight-empty", "A summary could not be generated for this paper."));
    return;
  }
  const valueOf = key => typeof sections[key] === "string" ? sections[key].trim() : "";
  if (IMRAD_SECTIONS.every(([key]) => { const value = valueOf(key); return !value || value === IMRAD_EMPTY; })) {
    box.appendChild(element("p", "insight-empty", "A summary could not be generated for this paper."));
    return;
  }
  for (const [key, label] of IMRAD_SECTIONS) {
    const section = element("section", "imrad-section");
    section.appendChild(element("h3", "imrad-section-label", label));
    const value = valueOf(key);
    const empty = !value || value === IMRAD_EMPTY;
    section.appendChild(element("p", empty ? "imrad-text text-muted" : "imrad-text", empty ? IMRAD_EMPTY : value));
    box.appendChild(section);
  }
}

function imradErrorMessage(error) {
  if (error.reason === "ai_rate_limited") return "The summary service is busy. Please wait a moment and try again.";
  if (error.reason === "ai_daily_limit") return "The summary service has reached its daily limit. Please try again later.";
  if (error.reason === "ai_timeout") return "Preparing the summary took too long. Please try again.";
  if (error.reason === "ai_unavailable") return "The summary service is unavailable right now. Please try again.";
  if (error.reason === "search_unavailable") return "The paper text could not be searched right now. Please try again.";
  if (error.status === 404) return "A summary is not available for this paper.";
  if (error.status === 403) return "Reading this paper is not available for your account.";
  return "The summary could not be loaded. Please try again.";
}

function showImradError(context, error) {
  const box = byId("imradBox");
  box.replaceChildren();
  const state = element("div", "imrad-state");
  const message = element("p", "analysis-error", imradErrorMessage(error));
  message.setAttribute("role", "alert");
  state.appendChild(message);
  const retry = element("button", "btn btn-ghost btn-sm", "Retry");
  retry.type = "button";
  retry.addEventListener("click", () => { if (isCurrent(context)) loadImrad(context); });
  const rawWait = Number.isFinite(error.retryAfterSeconds)
    ? error.retryAfterSeconds : Number(error.retryAfter || 0);
  const waitSeconds = Number.isFinite(rawWait) ? Math.ceil(rawWait) : 0;
  if (error.reason === "ai_rate_limited" && waitSeconds > 0) {
    retry.disabled = true;
    retry.textContent = `Retry in ${waitSeconds} s`;
    let remaining = waitSeconds;
    imradCountdown = setInterval(() => {
      remaining -= 1;
      if (remaining > 0) { retry.textContent = `Retry in ${remaining} s`; return; }
      clearInterval(imradCountdown);
      imradCountdown = null;
      retry.disabled = false;
      retry.textContent = "Retry";
    }, 1000);
    state.appendChild(retry);
  } else if (error.reason === "ai_rate_limited" || IMRAD_RETRY_REASONS.has(error.reason)) {
    state.appendChild(retry);
  }
  box.appendChild(state);
}

async function loadImrad(context) {
  const card = byId("imradViewerCard");
  if (!card) return;
  abortImrad();
  const controller = new AbortController();
  imradAbort = controller;
  card.hidden = false;
  imradLoading(false);
  imradSlowTimer = setTimeout(() => {
    if (imradAbort === controller && isCurrent(context)) imradLoading(true);
  }, 5000);
  try {
    const summary = await apiImrad(context.id, controller.signal);
    if (controller.signal.aborted || !isCurrent(context)) return;
    clearImradTimers();
    renderImradSummary(summary);
  } catch (error) {
    if (controller.signal.aborted || error.name === "AbortError" || !isCurrent(context)) return;
    clearImradTimers();
    if (error.status === 401) return;
    showImradError(context, error);
  } finally {
    if (imradAbort === controller) imradAbort = null;
  }
}

async function initPage() {
  bindReaderEvents();
  const revision = ++readerRevision;
  pageReader?.destroy();
  pageReader = null;
  const context = { source: currentSource(), id: null };
  activePaper = context;
  readerView = "paper";
  syncReaderViews();
  byId("readerPages").replaceChildren();
  byId("consentNotice").hidden = true;
  byId("consentNotice").textContent = "Reader access is unavailable.";
  byId("readerNote").hidden = false;
  resetImrad();
  renderPaperInfo({ title: "Loading research…", abstract: "Loading…" });
  const showIdentity = me => {
    if (!document.getElementById("grid") && !document.getElementById("askMain")) applyNav(me.role);
    const avatar = byId("avatarEl");
    const role = byId("rolePill");
    if (avatar) avatar.textContent = (me.full_name || me.username || "User").substring(0, 2).toUpperCase();
    if (role) role.textContent = me.role.charAt(0).toUpperCase() + me.role.slice(1);
  };
  const auth = apiSessionUser(showIdentity).catch(() => null);
  const paper = /^[1-9]\d*$/.test(context.source || "") ? apiDocumentById(context.source) : Promise.reject(new Error("No document ID specified."));
  const [identity, documentResult] = await Promise.allSettled([auth, paper]);
  if (revision !== readerRevision || !isCurrent(context)) return;
  const me = identity.value;
  if (!me) { apiLoginRedirect(); return; }
  document.body.style.visibility = "visible";
  if (documentResult.status === "rejected") {
    renderPaperInfo({ title: "Unable to load research", abstract: documentResult.reason.message });
    showConsent("The reader is unavailable because the paper could not be loaded.");
    const retry = element("button", "btn btn-ghost btn-sm", "Retry research details");
    retry.type = "button";
    retry.addEventListener("click", initPage);
    byId("abstractText").appendChild(retry);
    return;
  }
  const paperData = documentResult.value;
  context.id = paperData.id;
  renderPaperInfo(paperData);
  const consentBlocked = paperData.status === "approved" && paperData.pdf_block_reason === "not_consented";
  if (consentBlocked) {
    showImradPanel();
    loadImrad(context);
  } else if (paperData.can_view_pdf !== true) {
    const messages = {
      not_approved: "This paper is not available yet.",
      not_consented: "The author has not allowed online reading of this paper.",
    };
    showConsent(messages[paperData.pdf_block_reason] || "Reader access is unavailable. Please reopen this paper to try again.");
  } else {
    try {
      const createReader = await loadPdfReader();
      if (revision !== readerRevision || !isCurrent(context)) return;
      pageReader = createReader({
        container: byId("readerPages"),
        researchId: context.id,
        onSessionExpired: () => { pageReader?.destroy(); pageReader = null; },
      });
      pageReader.mount();
    } catch {
      showConsent("The reader could not be loaded. Please reopen this paper and try again.");
    }
  }
}

window.addEventListener("pagehide", () => { abortImrad(); pageReader?.destroy(); });
// A browser back/forward-cache restore needs fresh Blob URLs after pagehide cleanup.
window.addEventListener("pageshow", event => {
  if (event.persisted && activePaper) initPage();
});

window.iPeekDetail = {
  open: initPage,
  exitReaderFullscreen() { return pageReader?.exitFullscreen?.() === true; },
  close() { activePaper = null; abortImrad(); pageReader?.destroy(); pageReader = null; },
};
})();
