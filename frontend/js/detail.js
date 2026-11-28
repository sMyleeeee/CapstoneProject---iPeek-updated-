(() => {
/** Research reader. The right-hand panel shows the view-only page reader. */
let activePaper = null;
let readerView = "paper";
let readerEventsBound = false;
let pageReader = null;
let readerRevision = 0;
let pdfReaderPromise = null;
const byId = id => document.getElementById(id);
const currentSource = () => new URLSearchParams(window.location.search).get("id");
const isCurrent = context => context === activePaper && context.source === currentSource();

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
  byId("imradViewerCard").hidden = true;
  byId("imradBox").replaceChildren();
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
  if (paperData.can_view_pdf !== true) {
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

window.addEventListener("pagehide", () => pageReader?.destroy());
// A browser back/forward-cache restore needs fresh Blob URLs after pagehide cleanup.
window.addEventListener("pageshow", event => {
  if (event.persisted && activePaper) initPage();
});

window.iPeekDetail = {
  open: initPage,
  exitReaderFullscreen() { return pageReader?.exitFullscreen?.() === true; },
  close() { activePaper = null; pageReader?.destroy(); pageReader = null; },
};
})();
