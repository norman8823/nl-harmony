"use strict";

/* Board UI. Every value that came from a ticket is written with textContent or
 * a validated href, so ticket text can never become markup or a script. */

const companionAccessKey = "harmony-companion-access";
const launchAccess = /^#access=([A-Za-z0-9_-]{43})$/.exec(location.hash);
if (launchAccess) {
  localStorage.setItem(companionAccessKey, launchAccess[1]);
  history.replaceState(history.state, "", location.pathname + location.search);
}

async function companionFetch(path, options = {}) {
  if (new URL(path, location.origin).origin !== location.origin) {
    throw new Error("Companion requests must stay on this instance");
  }
  const headers = { ...options.headers };
  const access = localStorage.getItem(companionAccessKey);
  if (access && path.startsWith("/api/")) headers.Authorization = "Bearer " + access;
  const response = await fetch(path, { ...options, headers, redirect: "error" });
  if (response.status === 401 && !document.getElementById("companion-auth-needed")) {
    const notice = document.createElement("p");
    notice.id = "companion-auth-needed";
    notice.setAttribute("role", "status");
    notice.textContent = "Reopen Companion with the harmony command or the browser link printed by its launcher.";
    document.body.prepend(notice);
  }
  return response;
}

const STAGES = ["Next", "In Progress", "Blocked", "Done"];
// The canonical stage "Next" is shown as To Do; the stored value stays "Next".
const STAGE_LABELS = { Next: "To Do" };
// Statuses an edit may set. DONE comes only from gated completion and CANCELLED only from Cancel.
const STATUSES = ["BACKLOG", "READY", "INVESTIGATING", "IMPLEMENTING", "REVIEW", "BLOCKED"];
const REOPEN_STATUSES = ["BACKLOG", "READY"];
const UNKNOWN = "unknown";
// board.verification is a human check of the card against its ticket record and evidence, not testing.
const RECORD_TITLES = {
  verified: "Record checked: someone confirmed this card against its ticket record and evidence. " +
    "A board check only; not tests, review or software verification.",
  unknown: "Record unchecked: nobody has confirmed this card against its ticket record and evidence yet. " +
    "A board check only; not tests, review or software verification.",
};
const EXECUTION_TAGS = { running: "tag-complete", awaiting_gate: "tag-approval", awaiting_approval: "tag-approval",
  failed: "tag-gate", launch_failed: "tag-gate", review_failed: "tag-gate", recovery_required: "tag-gate",
  uncertain: "tag-gate", stopped: "tag-gate", start_interrupted: "tag-gate" };

function stageLabel(stage) {
  return STAGE_LABELS[stage] || stage;
}

const lanesEl = document.getElementById("lanes");
const statusEl = document.getElementById("status");
const dialog = document.getElementById("editor");
const errorEl = document.getElementById("editor-error");

let cards = [];
let editing = null; // {mode: "edit", card}

function say(text, kind = "ok") {
  const inspect = document.getElementById("inspect");
  const feedback = inspect.hidden ? document.getElementById("tasks-feedback") : inspect;
  if (statusEl.parentElement !== feedback) {
    feedback.insertBefore(statusEl, inspect.hidden ? null : document.getElementById("inspect-body"));
  }
  statusEl.hidden = !text;
  statusEl.textContent = text || "";
  statusEl.dataset.kind = kind;
  if (text && !inspect.hidden) statusEl.scrollIntoView?.({block: "nearest"});
}

function isUnknown(value) {
  return !value || String(value).trim().toLowerCase() === UNKNOWN;
}

function field(node, value) {
  const unknown = isUnknown(value);
  node.textContent = unknown ? "unknown" : value;
  node.classList.toggle("is-unknown", unknown);
}

const META_SOURCES = { approval_request: "from the approval request", blocker: "from the ticket blocker",
  checkpoint: "from the checkpoint handoff", graph: "from the task graph", status: "from the ticket status",
  missing: "no owner recorded" };

function metaField(node, shown, stored) {
  if (!shown) return field(node, stored);
  field(node, shown.value);
  node.classList.toggle("is-unknown", shown.source !== "board");
  node.title = META_SOURCES[shown.source] || "";
}

function tag(text, kind) {
  const span = document.createElement("span");
  span.className = "tag" + (kind ? " " + kind : "");
  span.textContent = text;
  return span;
}

/* Only http(s) ever becomes a real link. Anything else is rendered as copyable
 * text, so javascript:, data: and file: targets cannot be clicked. */
function safeHref(target) {
  try {
    const url = new URL(target, window.location.origin);
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch (_) {
    return null;
  }
}

function renderLink(link) {
  const href = link.external ? safeHref(link.target) : null;
  if (href) {
    const anchor = document.createElement("a");
    anchor.href = href;
    anchor.textContent = link.label || link.target;
    anchor.rel = "noreferrer noopener";
    anchor.target = "_blank";
    anchor.title = link.target;
    return anchor;
  }
  const span = document.createElement("span");
  span.className = "path";
  span.textContent = (link.label && link.label !== link.target ? link.label + " — " : "") + link.target;
  span.title = "Click to copy this path";
  span.addEventListener("click", () => {
    navigator.clipboard?.writeText(link.target).then(
      () => say("Copied: " + link.target),
      () => say("Could not copy; select the text instead.", "error")
    );
  });
  return span;
}

function renderDefect(defect) {
  const box = document.createElement("div");
  box.className = "defect";
  const label = "Linked defect: Issue #" + defect.id + " (" + (defect.state || UNKNOWN) + ")";
  const href = defect.url ? safeHref(defect.url) : null;
  if (href) {
    const anchor = document.createElement("a");
    anchor.href = href;
    anchor.textContent = label;
    anchor.rel = "noreferrer noopener";
    anchor.target = "_blank";
    box.append(anchor);
  } else {
    box.append(document.createTextNode(label));
  }
  const why = document.createElement("span");
  why.className = "why";
  why.textContent = (defect.title || UNKNOWN) + (defect.note ? " — " + defect.note : "");
  box.append(why);
  return box;
}

const COMPLETION_WINDOW = 24 * 60 * 60 * 1000;
let completionPayload = null;
let completionPopupKey = null;
let completionPopupTimer = null;
const completionSeenFallback = new Map();
const COMPLETIONS_COLLAPSED_KEY = "harmony.recent-completions.collapsed";
let completionsCollapsed = false;
try { completionsCollapsed = localStorage.getItem(COMPLETIONS_COLLAPSED_KEY) === "true"; } catch (_) { /* default expanded */ }
function renderCompletionPreference() {
  document.getElementById("recent-completions-list").hidden = completionsCollapsed;
  const toggle = document.getElementById("recent-completions-toggle");
  toggle.textContent = completionsCollapsed ? "Expand" : "Collapse";
  toggle.setAttribute("aria-expanded", String(!completionsCollapsed));
}
document.getElementById("recent-completions-toggle").addEventListener("click", () => {
  completionsCollapsed = !completionsCollapsed;
  try { localStorage.setItem(COMPLETIONS_COLLAPSED_KEY, String(completionsCollapsed)); } catch (_) { /* current page retains preference */ }
  renderCompletionPreference();
});
renderCompletionPreference();

function completionKey(card) {
  const closure = card.closure || {};
  // Native closure identity survives reload; reopen/recomplete gets a new cycle
  // or, for a direct/manual completion, a new closure timestamp.
  return JSON.stringify([card.id, closure.cycle || null, closure.at || null]);
}

function completionSeen(payload) {
  const key = "harmony.completions.v1:" + (payload.workflow_dir || window.location.origin);
  let seen;
  try { seen = JSON.parse(localStorage.getItem(key) || "{}"); } catch (_) { seen = null; }
  if (!seen || typeof seen !== "object" || Array.isArray(seen)) seen = completionSeenFallback.get(key) || {};
  return { key, seen };
}

// A task is not automatically a web app. Only a verified local delivery on the
// completed cycle may advertise an Open app link; arbitrary task URLs are ignored.
function completedAppLink(card) {
  if (card?.status !== "DONE" || !card?.completion?.verified || typeof card.app_url !== "string") return null;
  const href = safeHref(card.app_url);
  if (!href) return null;
  const url = new URL(href);
  if (url.protocol !== "http:" || !["127.0.0.1", "localhost", "[::1]"].includes(url.hostname)) return null;
  const link = el("a", "completed-app-link", "Open app · " + href);
  link.href = href;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  link.title = "Verified local app at completion. The local server must still be running.";
  return link;
}

function renderCompletionResults(payload = completionPayload) {
  if (!payload) return;
  completionPayload = payload;
  const now = Date.now();
  const recent = (payload.cards || []).filter(c => c.status === "DONE" && c.completion && c.closure
    && Number.isFinite(Date.parse(c.closure.at)) && Date.parse(c.closure.at) <= now
    && now - Date.parse(c.closure.at) < COMPLETION_WINDOW)
    .sort((a, b) => Date.parse(b.closure.at) - Date.parse(a.closure.at) || b.id - a.id);
  const box = document.getElementById("recent-completions");
  const list = document.getElementById("recent-completions-list");
  box.hidden = recent.length === 0;
  list.replaceChildren();
  for (const card of recent) {
    const row = el("li");
    row.dataset.task = card.id;
    row.append(el("strong", null, "#" + card.id + " · " + card.title));
    const result = (payload.queue?.results?.tasks || []).find(t => t.task_id === card.id && t.status === "completed");
    const summary = card.closure.note || result?.review?.summary;
    const detail = String(summary || (card.details || card.description
      ? "Recorded scope: " + (card.details || card.description) : "See Inspect for the recorded change.")).replace(/\s+/g, " ").trim();
    row.append(el("p", null, detail.length > 320 ? detail.slice(0, 320) + "…" : detail));
    row.append(el("p", null, card.completion.verified
      ? "Validation and independent review passed · " + card.completion.label
      : card.completion.label + " · See Inspect for verification limits."));
    const app = completedAppLink(card);
    if (app) row.append(app);
    row.append(inspectLink(el("a", null, "Inspect"), card.id));
    const change = (card.board?.links || []).find(l => l.external && /change|diff|pull request|\bpr\b/i.test(l.label || "") && safeHref(l.target));
    if (change) row.append(renderLink({ ...change, label: "View change" }));
    list.append(row);
  }
  const popup = document.getElementById("completion-popup");
  if (completionPopupKey && !recent.some(c => completionKey(c) === completionPopupKey)) {
    popup.hidden = true;
    completionPopupKey = null;
    clearTimeout(completionPopupTimer);
  }
  const { key, seen } = completionSeen(payload);
  for (const [id, at] of Object.entries(seen)) if (!Number.isFinite(at) || now - at >= COMPLETION_WINDOW) delete seen[id];
  if (!completionPopupKey) {
    const next = recent.find(c => !Object.prototype.hasOwnProperty.call(seen, completionKey(c)));
    if (next) {
      completionPopupKey = completionKey(next);
      seen[completionPopupKey] = Date.parse(next.closure.at);
      // Persist before showing: reconnect or process restart cannot re-notify
      // an event that was already delivered, even before dismissal.
      completionSeenFallback.set(key, seen);
      try { localStorage.setItem(key, JSON.stringify(seen)); } catch (_) { /* current page still deduplicates */ }
      document.getElementById("completion-popup-text").textContent = "#" + next.id + " completed · " + next.title;
      const appSlot = document.getElementById("completion-popup-app");
      const app = completedAppLink(next);
      appSlot.hidden = !app;
      if (app) {
        appSlot.href = app.href;
        appSlot.textContent = app.textContent;
        appSlot.title = app.title;
      } else {
        appSlot.removeAttribute("href");
        appSlot.textContent = "";
      }
      inspectLink(document.getElementById("completion-popup-inspect"), next.id);
      popup.hidden = false;
      completionPopupTimer = setTimeout(dismissCompletionPopup, 15000);
    }
  }
}

function dismissCompletionPopup() {
  clearTimeout(completionPopupTimer);
  document.getElementById("completion-popup").hidden = true;
  completionPopupKey = null;
  renderCompletionResults();
}
document.getElementById("completion-popup-dismiss").addEventListener("click", dismissCompletionPopup);
// Completion expiry is local. No network or model call.
setInterval(() => renderCompletionResults(), 60000);

const kanbanReviewBusy = new Set();
const kanbanReviewErrors = new Map();

function pendingExecutionApprovals(card) {
  return (card.approvals || []).filter(r => r.action === "task_execute" && r.effective_state === "pending");
}

function managedReviewCandidate(card) {
  const project = knownProjects.find(p => p.path === card.project_path);
  return !(project?.mode !== "managed" || project.execution_configured === false
      || card.execution || card.board.archived || card.cancellation?.pending
      || card.blocker_reason || card.meta?.blocker?.source === "blocker"
      || ["DONE", "CANCELLED"].includes(card.status) || !["Next", "Blocked"].includes(card.board.stage));
}

function awaitingManagedApproval(card) {
  if (card.board.archived || card.cancellation?.pending || ["DONE", "CANCELLED"].includes(card.status)) return false;
  // An existing execution decision stays visible even if there is an earlier execution record.
  if (pendingExecutionApprovals(card).some(r => r.via !== "preparation" || queuePlace(card.id))) return true;
  return false;
}

function managedRunDetails(offer, key, showChecks = true) {
  const content = el("div");
  content.append(el("p", "hint", "Repository: " + offer.project_root), roleSettings(offer));
  if (showChecks) content.append(el("p", "hint", "Checks: " + (offer.validation?.commands || []).join("; ")));
  content.append(el("p", "hint", "Corrections: " + offer.correction_ceiling
      + (offer.budget ? ". Limits: " + Object.entries(offer.budget).map(([k,v]) => k.replace(/_/g, " ") + " " + v).join("; ") : "")));
  if (workerReadinessDetails(offer)) content.append(workerReadinessDetails(offer));
  return reportDetails("Run details", key, content, "report-details managed-run-details");
}

function workerReadinessDetails(offer) {
  const validation = offer.continuation?.validation || offer.validation || {};
  if (!offer.worker_readiness && !(validation.readiness || []).length && !(validation.requires || []).length) return null;
  const content = el("div", "worker-readiness-details");
  if (offer.worker_readiness) content.append(el("p", "hint",
    "Worker readiness: model-free imports use a read-only filesystem profile with networking disabled. Each actual worker must first prove required file and command access. Readiness does not establish a test pass."));
  if ((validation.requires || []).length) content.append(el("p", "hint", "Required dependencies: " + validation.requires.join(", ")));
  (validation.readiness || []).forEach(probe => content.append(el("p", "hint",
    "Read-only readiness probe (" + probe.kind + ", cwd " + probe.cwd + "): " + JSON.stringify(probe.argv))));
  return content;
}

// Cards show an action, not an execution report. The source, history and raw failure
// remain unchanged in Inspect; shortening here never mutates task or approval state.
function compactCardField(node, kind) {
  const original = node.textContent || "";
  const plain = original.replace(/\s+/g, " ").trim();
  const deliveryFailure = /last served check failed/i.test(plain)
    && /(?:desktop: the page did not render|narrow: the page did not render|browser checks did not run|Chrome could not start)/i.test(plain);
  const summary = deliveryFailure
    ? kind === "gate" ? "Local browser verification failed"
      : "Fix desktop/phone browser verification; then select Verify served version in Inspect."
    : clipped(plain, kind === "gate" ? 95 : 155);
  if (original !== summary) {
    node.textContent = summary;
    node.title = "Full original diagnostic and action are available in Inspect.";
  }
}

function renderCard(card, showManagedReview = false) {
  const node = document.getElementById("card-template").content.firstElementChild.cloneNode(true);
  const board = card.board;
  const meta = card.meta || {};
  const completion = card.completion || null;
  // Every DONE card (automatic, manual or legacy): resolved blockers, satisfied gates and old
  // next steps are left to Inspect, not deleted; what still matters is a current canonical badge.
  const settled = Boolean(completion);
  node.dataset.id = card.id;
  node.dataset.stage = board.stage;
  node.dataset.verification = board.verification === "verified" ? "verified" : UNKNOWN;

  node.querySelector(".id").textContent = card.display;
  node.querySelector(".title").textContent = card.title || UNKNOWN;
  // To Do only: the server's one-line description of the intended change; absent text shows nothing, never a
  // placeholder. The full brief and criteria stay in Inspect.
  const todo = board.stage === "Next";
  const description = node.querySelector(".description");
  if (todo && typeof card.description === "string" && card.description.trim()) {
    description.hidden = false;
    description.textContent = card.description;
  }

  const flags = node.querySelector(".flags");
  const badge = (text, kind, title) => {
    const span = tag(text, kind);
    if (title) span.title = title;
    flags.append(span);
  };
  // The canonical status (BACKLOG, DONE, ...) is shown in Inspect, not as a card badge.
  const cancellation = card.cancellation || null;
  const cancelled = card.status === "CANCELLED";
  if (cancellation) badge(cancelled ? "Cancelled" : "Cancellation pending", cancelled ? "unknown" : "tag-gate",
    (cancellation.reason ? "Reason: " + cancellation.reason + "\n" : "") + cancellation.limitation);
  if (completion) {
    badge(completion.label, completion.verified || completion.kind === "codex" ? "tag-complete" : "unknown",
      [completion.detail].concat(completion.reasons || []).join("\n"));
    const pending = completion.pending_authorization || [];
    if (pending.length) badge(pending.join(", ") + " not authorized", "tag-gate",
      (completion.reasons || []).filter((r) => pending.some((a) => r.includes(a))).join("\n"));
  }
  // The manual record check is shown in Inspect (Manual audit), not as a card badge.
  const execution = card.execution || null;
  // One primary current phase, from the execution ledger, the recorder's live proof and the queue's worker check;
  // never from the card's stage, status, graph, queue membership or an earlier approval.
  const pendingApproval = meta.approval === "pending";
  const phase = taskPhase(card);
  if (phase && !(pendingApproval && execution && execution.state === "awaiting_approval")) {
    badge(phase.text, phase.kind, phase.title);
  }
  // Only when no workflow phase is shown: an active workflow's own badge already says no model is running.
  if (board.stage === "In Progress" && !cancelled && !(phase && phase.workflow)) {
    badge("No confirmed run", "unknown",
      "The card is In Progress, but the recorder confirms no live run of this task. In Progress is a board label only.");
  }
  if (board.intake_notice) badge("unassessed at intake", "tag-gate", "At intake: " + board.intake_notice);
  if (board.derived) flags.append(tag("no board metadata yet", "derived"));
  // Badge class is deliberately NOT "gate": the badge sits in .flags, before the
  // labelled <dd class="gate">, so a bare ".gate" lookup would select the badge
  // and write the full gate text into it, leaving the labelled field empty.
  // A To Do card whose stored gate is only a placeholder has no gate to flag.
  if (!settled && !isUnknown(board.gate) && !(todo && meta.gate?.source === "unknown")) flags.append(tag("gate", "tag-gate"));
  if ((card.definition?.proposals || []).some(p => p.state === "unreviewed")) {
    badge("Definition needs review", "unknown");
  }
  if (pendingApproval) {
    badge(meta.approval_action === "task_execute" ? "Awaiting execution approval" : "Awaiting approval",
      "tag-approval");
  } else if (meta.approval && meta.approval !== "approved"
      // A settled execution decision is history once a workflow or the queue carries the task; Inspect keeps it.
      && !(meta.approval_action === "task_execute" && phase && (phase.workflow || phase.queue))) {
    badge("Approval " + meta.approval.replace(/_/g, " "),
      meta.approval === "stale" ? "unknown" : "tag-approval");
  }

  // Unknown board fields fall back (read only) to the ticket's approval request, blocker,
  // checkpoint or graph; the source is in the tooltip and nothing is written back.
  const nextAction = node.querySelector(".next-action");
  const interrupted = startInterrupted(card);
  const next = cardNextAction(card);
  if (next.source === "execution" || next.source === "approval_request") {
    nextAction.textContent = next.text;
    nextAction.dataset.source = next.source;
    nextAction.title = next.title;
  } else {
    metaField(nextAction, meta.next_action, board.next_action);
  }
  if (next.text === NEXT_ACTION_NOT_RECORDED) {
    nextAction.textContent = NEXT_ACTION_NOT_RECORDED;
    nextAction.title = next.title;
    // A To Do card with no recorded instruction drops the row; other lanes keep saying it is missing.
    if (todo) nextAction.hidden = node.querySelector(".next-action-label").hidden = true;
  }
  if (!nextAction.hidden) compactCardField(nextAction, "next");
  metaField(node.querySelector(".owner"), meta.owner, board.owner);
  // The blocker/approval row shows only what blocks the task; recorded text is never made a structured approval.
  // A payload without meta.blocker (older frozen fixtures) shows only a recorded gate.
  let blocker = meta.blocker
    || (meta.gate && meta.gate.source && meta.gate.source !== "unknown" ? { shown: true, ...meta.gate } : { shown: false });
  if (pendingApproval && blocker.source === "approval_request") {
    const purpose = meta.approval_action === "task_execute" ? "execution of this task"
      : meta.approval_action === "workflow_complete" ? "workflow completion"
        : meta.approval_action === "commit" ? "a commit"
          : meta.approval_action === "merge" ? "a merge"
            : meta.approval_action === "publish" ? "publication" : "the requested action";
    blocker = { ...blocker, value: "Approval pending — " + purpose + " requires your decision in Inspect" };
  }
  if (interrupted && meta.approval !== "pending") {
    blocker = { shown: true, value: execution.reason, source: "execution",
      provenance: "From this task's execution ledger: the approved start of its revised cycle was interrupted." };
  }
  const gateField = node.querySelector("dd.gate");
  gateField.hidden = node.querySelector(".gate-label").hidden = !blocker.shown;
  if (blocker.shown) {
    metaField(gateField, blocker, board.gate);
    if (blocker.source === "missing" || blocker.source === "next_action_text") gateField.classList.add("is-unknown");
    if (blocker.provenance) gateField.title = blocker.provenance;
    if (blocker.source === "missing") gateField.title = "The card is Blocked, but no blocker, gate or approval request is recorded";
    gateField.dataset.source = blocker.source;
    compactCardField(gateField, "gate");
  }
  const fields = node.querySelector(".fields");
  fields.hidden = settled || cancelled || [...fields.querySelectorAll("dd")].every((dd) => dd.hidden);
  const cancelNote = node.querySelector(".cancellation");
  if (cancellation && cancellation.pending) {
    cancelNote.hidden = false;
    const reasons = cancellation.pending_reasons || [];
    cancelNote.textContent = "Cancellation pending" + (reasons.length ? ": " + reasons.join("; ") : "")
      + ". " + cancellation.limitation;
    cancelNote.title = cancellation.action || "";
  }

  // Completed Tasks only: the server sends run totals computed by the shared
  // run-record summary, and only the ones it could compute safely.
  const metrics = node.querySelector(".run-metrics");
  if (card.observability && card.observability.line) {
    metrics.hidden = false;
    metrics.textContent = "Provider runs · " + card.observability.line;
    metrics.title = card.observability.basis || "";
  }

  if (card.elapsed?.started_at) {
    const elapsed = el("p", "run-metrics task-elapsed");
    if (card.elapsed.state === "running") elapsed.dataset.elapsedStart = card.elapsed.started_at;
    showTaskElapsed(elapsed, card.elapsed.started_at, card.elapsed.ended_at);
    metrics.before(elapsed);
  }

  const links = node.querySelector(".links");
  (board.links || []).forEach((link) => links.append(renderLink(link)));
  const defects = node.querySelector(".defects");
  (board.linked_defects || []).forEach((defect) => defects.append(renderDefect(defect)));

  // One footer, one fixed order: Start · Queue · Inspect · Review approval · Move to To Do · Cancel · Reopen · Archive/Restore.
  const actions = cardActions(card);
  const managedReview = awaitingManagedApproval(card);
  if (managedReview && (showManagedReview || pendingExecutionApprovals(card).some(r => isScopeBudget(r.execution_offer?.validation_amendment)))) {
    const pending = pendingExecutionApprovals(card);
    const decision = approvalBlock(card, pending, null, true, true, true);
    const amendment = pending.find(r => isScopeBudget(r.execution_offer?.validation_amendment));
    if (decision && amendment) {
      const key = "scope-budget-panel-" + amendment.binding_token + "-" + amendment.id;
      const panel = reportDetails("Continue", key, decision);
      panel.open = sessionStorage.getItem(key) === "open";
      panel.addEventListener("toggle", () => {
        if (panel.isConnected) sessionStorage.setItem(key, panel.open ? "open" : "closed");
      });
      node.querySelector(".card-footer").before(panel);
    } else if (decision) node.querySelector(".card-footer").before(decision);
  }
  const combinedRequest = (card.approvals || []).find(r => r.id === execution?.approval_request_id
    && r.execution_offer?.validation_amendment?.additional_budget);
  const proposal = (card.definition?.proposals || []).find(p => p.rationale?.includes("Budget draft:")
    && (p.state === "unreviewed" || p.id === card.definition?.provenance?.proposal_id));
  const stoppedQueueHead = queue?.paused?.task_id === card.id && queue.paused.kind === "serial_failure";
  if ((stoppedQueueHead && execution?.continue_action === "investigate") ||
      (proposal && !pendingExecutionApprovals(card).length && (["scope_budget", "saved_scope"].includes(execution?.continue_action)
      || combinedRequest && execution?.continue_action === "activate_approved"))) {
    const timeOffer = execution?.environment_recovery?.provider_time_offer;
    const resume = el("button", "ghost small", timeOffer ? `Continue with ${timeOffer.total_minutes} minutes total` : "Continue");
    resume.type = "button";
    resume.disabled = kanbanReviewBusy.has(card.id);
    resume.addEventListener("click", async () => {
      resume.disabled = true;
      kanbanReviewBusy.add(card.id);
      try {
        const result = await api("/api/queue/decide", {method: "POST",
          body: JSON.stringify({expected_revision: queue.revision, decision: "continue", task_id: card.id, ...(timeOffer ? {provider_time_offer: timeOffer} : {})})});
        if (result.recovery && !result.recovery.dispatch && !result.recovery.approval_request && result.recovery.outcome !== "already_active")
          throw Error(result.recovery.message);
        const request = result.recovery?.approval_request;
        if (request) sessionStorage.setItem("scope-budget-panel-" + request.binding_token + "-" + request.id, "open");
        kanbanReviewErrors.delete(card.id);
      } catch (error) {
        kanbanReviewErrors.set(card.id, error.message);
      } finally {
        kanbanReviewBusy.delete(card.id);
        await load();
      }
    });
    node.querySelector(".card-footer").before(resume);
    const reason = kanbanReviewErrors.get(card.id) || (combinedRequest && execution.reason);
    if (reason) node.querySelector(".card-footer").before(el("p", "error", reason));
  }
  const isDone = card.status === "DONE";
  // Start is the one control that may launch work: To Do cards only, never Done, cancelled or archived ones.
  const startButton = node.querySelector(".start");
  startButton.hidden = Boolean(managedReview) || (!actions.start && !actions.recover);
  if (actions.recover) {
    startButton.textContent = execution.recovery.label || "Finish start";
    startButton.title = execution.next_action || "";
    startButton.setAttribute("aria-label", startButton.textContent + " for task #" + card.id + " (workflow "
      + execution.recovery.workflow_id + ")");
  }
  // A stopped workflow (shown only when its attempts are settled) is continued by Start; every other active one
  // blocks it, and the server re-checks before anything launches.
  startButton.disabled = Boolean(execution && execution.active && execution.state !== "stopped" && !actions.recover)
    || ["stopping", "stopped"].includes(queue?.orchestration?.state);
  if (["stopping", "stopped"].includes(queue?.orchestration?.state)) {
    startButton.title = "Resume orchestration explicitly before starting managed work";
  } else if (startButton.disabled && execution) {
    startButton.title = "A workflow for this task is already active (" + execution.label + ")";
  }
  startButton.addEventListener("click", () => start(card, startButton));
  // Queue runs the task after the current workflow; it is not Start, and To Do alone never queues a task.
  const queueButton = node.querySelector(".queue");
  queueButton.hidden = !actions.queue;
  queueButton.disabled = startButton.disabled;
  queueButton.addEventListener("click", () => enqueue(card, queueButton));
  const inspect = inspectLink(node.querySelector(".inspect"), card.id);
  if ((card.definition?.proposals || []).some(p => p.state === "unreviewed")) {
    inspect.href = "#inspect/" + encodeURIComponent(card.id) + "/prepare";
  }
  // A genuine, current approval request is decided in Inspect; recorded text never offers this control.
  const review = node.querySelector(".review-approval");
  review.hidden = !actions.review;
  if (pendingExecutionApprovals(card).length) review.hidden = true;
  if (actions.review) {
    const commit = currentCommitDecision(card);
    review.textContent = commit ? (commit.effective_state === "pending" ? "Review changes"
      : commit.action === "commit" ? "View commit decision" : "View review decision") : "Review";
    review.setAttribute("aria-label", "Review the pending " + String(meta.approval_action).replace(/_/g, " ")
      + " approval of task #" + card.id);
    review.title = "Open this task's decision: Approve, Request changes or Defer. Opening it decides nothing.";
    review.addEventListener("click", () => {
      inspectFrom = activeTab;
      location.hash = "#inspect/" + encodeURIComponent(card.id) + "/decision";
    });
  }
  // A stopped workflow continues only by Start on To Do; moving the card there launches nothing.
  const toTodo = node.querySelector(".to-todo");
  toTodo.hidden = !actions.toTodo;
  toTodo.title = "Move to To Do so Start can continue the stopped workflow; nothing is launched by this move";
  toTodo.addEventListener("click", () => moveToTodo(card, toTodo));
  const cancelButton = node.querySelector(".cancel");
  cancelButton.hidden = !actions.cancel;
  cancelButton.title = "Cancel this task: no further phase, dispatch or approval. Force-stop is not supported; a "
    + "running phase ends on its own and the task is archived as Cancelled once nothing runs.";
  cancelButton.addEventListener("click", () => cancelTask(card, cancelButton));
  const reopenButton = node.querySelector(".reopen");
  reopenButton.hidden = !actions.reopen;
  reopenButton.title = cancelled
    ? "Reopen this cancelled task in To Do; its cancellation stays in the history and nothing is started"
    : "Reopen in To Do as BACKLOG or READY; no grant, approval or graph change, and nothing is started";
  reopenButton.addEventListener("click", () => lifecycle(card, "reopen", reopenButton));
  // Archive is visibility only, for completed tasks; Restore shows an archived (never a cancelled) task again.
  const archiveButton = node.querySelector(".archive");
  archiveButton.hidden = !actions.archive && !actions.restore;
  archiveButton.textContent = actions.restore ? "Restore" : "Archive";
  archiveButton.title = actions.restore ? "Show this task on the board again"
    : "Hide this completed task in Archived; its ticket, id, history and approvals stay as they are";
  archiveButton.addEventListener("click", () => lifecycle(card, actions.restore ? "restore" : "archive", archiveButton));
  node.dataset.done = String(isDone);
  return node;
}

const NEXT_ACTION_NOT_RECORDED = "Next action not recorded";
// Only a recorder-confirmed role names the phase; a board status or a graph phase alone never does.
const PHASE_LABELS = { planner: "Planning", investigator: "Planning", writer: "Implementing",
  correction: "Implementing", reviewer: "Reviewing" };
// Workflow phase and provider activity are separate: a workflow can be active while no model runs.
const NO_MODEL = "No model currently running";
const NODE_WORK = { implement: "implementation", correct: "corrections", review: "review" };
// The only recorded evidence of a run's purpose: its run id naming repair or recovery (e.g. 106-local-base-repair-…).
const REPAIR_RUN_ID = /(?:^|[-_.])(?:repair|recovery)(?:[-_.]|$)/i;

function nodeWork(node) {
  const kind = Object.keys(NODE_WORK).find((k) => String(node || "").startsWith(k));
  return kind ? NODE_WORK[kind] : null;
}

function executionTitle(execution) {
  return (execution.workflow_id ? "Workflow " + execution.workflow_id : "") + (execution.reason ? "\n" + execution.reason : "")
    + (execution.ledger_problem && execution.ledger_problem !== execution.reason
      ? "\nExecution ledger: " + execution.ledger_problem : "");
}

/* The queue's own check of the task it started: verdict "running" for a launching or active workflow means its
 * worker still holds the task's worker lock. Null when the queue did not start this task. */
function queueWorker(id, execution, q) {
  const current = q && q.available ? q.current : null;
  if (!current || current.task_id !== id) return null;
  return { current, alive: current.verdict === "running" && Boolean(execution && execution.workflow_id
    && current.workflow_id === execution.workflow_id) };
}

/* One primary current phase per task, shared by the card, the queue, Observability and Inspect:
 * {text, kind, title, next?, workflow (an active workflow or live run), model ("running" | "none" | "unknown"),
 * queue (only queue membership), repair (run ids)} or null. Only the execution ledger, the recorder's live proof and
 * the queue's worker check decide it; a stage, status, graph, queue position or earlier approval never does. What
 * that data cannot prove stays a neutral transition naming the missing signal. */
function taskPhase(card, q = inspectQueue !== undefined ? inspectQueue : queue || obsQueue) {
  // Inspect uses only the queue it read together with its card (inspectQueue), never an older board or Observability
  // read: a worker that has gone since must not stay presented as alive.
  const phase = workflowPhase(card, q);
  const parked = queuePlace(card.id, q);
  // A parked entry is the queue's hold on a workflow that ended or stopped: one badge says both. A live repair is the
  // current phase by itself; the queue's panel keeps the parked entry beside it.
  if (phase && !phase.queue && !phase.repair && parked && parked.parked) {
    return { ...phase, text: "Parked — " + phase.text, title: phase.title + "\nParked in the queue: " + parked.title };
  }
  return phase;
}

function workflowPhase(card, q) {
  const execution = card.execution || null;
  const worker = queueWorker(card.id, execution, q);
  const queued = queuePlace(card.id, q);
  const fromQueue = worker ? "\nStarted from the execution queue" + (worker.current.workflow_id
    ? " as " + worker.current.workflow_id : "") + (worker.current.reason ? " (" + worker.current.reason + ")" : "") : "";
  if (!execution || !execution.active) {
    const earlier = execution ? "\nEarlier: " + (execution.workflow_id ? "workflow " + execution.workflow_id + " " : "")
      + execution.label + " (details in Inspect)" : "";
    if (worker && !(execution && worker.current.workflow_id === execution.workflow_id)) {
      return { text: "Starting from queue", kind: "unknown", queue: true, model: "none",
        title: "The queue dispatched this task; no workflow of it is confirmed yet. " + NO_MODEL + "." + fromQueue + earlier };
    }
    if (queued && !worker && !(queued.parked && execution)) {
      return { text: queued.text, kind: queued.kind, title: queued.title + earlier, queue: true };
    }
    if (!execution) return null;
    // A completed earlier execution is historical after reopen, and duplicates
    // the canonical completion badge on Done. Preserve it in Inspect.
    if (execution.state === "completed") return null;
    return { text: execution.label, kind: EXECUTION_TAGS[execution.state] || "unknown", title: executionTitle(execution) + fromQueue };
  }
  const base = executionTitle(execution) + fromQueue;
  const activity = execution.recorder_activity || [];
  const live = activity.filter((a) => a.state === "running" && a.telemetry_state?.state === "fresh");
  const quiet = activity.filter((a) => a.state === "running" && a.telemetry_state?.state !== "fresh");
  const unsure = activity.filter((a) => a.state !== "running");
  const runs = (list) => list.map((a) => a.run_id + (a.role ? " (" + a.role + ")" : "")).join(", ");
  const unsureNote = unsure.length ? "\nNot established as stopped: " + runs(unsure) : "";
  if (live.length) {
    // Without a workflow id no attempt can be told as the workflow's own by prefix, so a run whose recorded id names
    // repair or recovery is never counted as the task's own work.
    const own = live.filter((a) => execution.workflow_id
      ? !a.run_id || String(a.run_id).startsWith(execution.workflow_id + "-")
      : !REPAIR_RUN_ID.test(String(a.run_id || "")));
    const labels = (list) => Array.from(new Set(list.map((a) => PHASE_LABELS[a.role]).filter(Boolean)));
    if (own.length) {
      const named = labels(own);
      return { text: PHASE_LABELS[execution.phase_role] || (named.length === 1 ? named[0] : execution.label), kind: "tag-complete", workflow: true, model: "running",
        title: base + "\nRecorder-confirmed run " + own.map((a) => a.run_id).join(", ") + unsureNote };
    }
    // A run outside the workflow's own attempts. Being outside says nothing of its purpose: it is repair work only
    // when its recorded run id itself names repair or recovery; any other one is shown as the separate run it is.
    const outside = "outside " + (execution.workflow_id ? "workflow " + execution.workflow_id : "its workflow");
    if (live.every((a) => REPAIR_RUN_ID.test(String(a.run_id || "")))) {
      return { text: "Repairing", kind: "tag-complete", workflow: true, model: "running", repair: live.map((a) => a.run_id),
        title: "Repair or recovery work: recorder-confirmed run " + runs(live) + " is linked to this task " + outside
          + ", and its recorded run id names it a repair or recovery run. It is not this task's own implementation; no "
          + "phase of the task's workflow is running. Earlier workflow records stay in Inspect." + unsureNote,
        next: "A repair or recovery run is active for this task; await its recorded result. The task's own work has not resumed." };
    }
    const named = labels(live);
    return { text: (named.length === 1 ? named[0] : "Model running") + " — separate run", kind: "tag-complete",
      workflow: true, model: "running",
      title: base + "\nRecorder-confirmed run " + runs(live) + " is linked to this task " + outside + ". It is not one "
        + "of the workflow's own attempts, and its records do not say whether it is repair work." + unsureNote };
  }
  if (unsure.length) return { text: "Run uncertain", kind: "tag-gate", workflow: true, model: "unknown",
    title: base + "\nThe recorder cannot establish whether " + runs(unsure) + " still runs." };
  if (quiet.length) return { text: quietLabel(latestActivity(quiet.map(a => a.telemetry_state))), kind: "tag-workflow",
    workflow: true, model: "quiet", proven: true, title: "The recorder is alive. " + quietLabel(latestActivity(quiet.map(a => a.telemetry_state))) };
  const none = "\n" + NO_MODEL + ": the recorder confirms no live run of this task.";
  const last = execution.node ? "\nLast phase started: " + execution.node + (execution.run_id ? " (run " + execution.run_id + ")" : "") : "";
  if (execution.state === "between_phases") return { text: "Between phases", kind: "tag-workflow", workflow: true,
    model: "none", proven: true, title: base + none + last, next: execution.next_action };
  if (execution.state === "launching" || execution.state === "uncertain") {
    const alive = Boolean(worker && worker.alive);
    const liveness = alive ? "\nThe queue confirms this workflow's worker still holds its claim."
      : "\nMissing signal: whether this workflow's worker is alive. The board reports it only for a workflow the queue started.";
    const settled = execution.state === "uncertain"; // no recorded progress within the launch grace period
    // A validation failure is recorded as its own attempt on the review node, with no model (task_execution).
    const work = String(execution.run_id || "").includes("-validate-") ? "validation" : nodeWork(execution.node);
    // Only the queue's worker check proves such a workflow still active; without it the phase is a neutral unknown.
    const phase = (text, kind, title, next) => ({ text, kind, workflow: true, model: "none", proven: alive,
      title: base + "\n" + title + none + last + liveness, next });
    if (!execution.node) {
      if (!settled) return phase(execution.label, "unknown", "Launch requested; no phase has started yet.");
      if (alive) return phase("Starting", "tag-workflow", "The worker is preparing the first phase.",
        "The workflow's worker is preparing its first phase; await the recorder-confirmed run.");
      return phase(execution.label, "tag-gate", "No phase has started and no progress was recorded within the launch grace period.");
    }
    // Neither the worker's claim, the grace period, the last attempted phase nor a configured validation profile
    // proves that phase finished or that validation runs now: the ledger records validation only once it ends.
    const unproven = "\nMissing signal: no record says whether " + (work ? "the " + work : "that phase")
      + " finished or which step runs now. Validation is recorded only once it ends, so it is not claimed here.";
    if (alive) return phase("Between phases", "tag-workflow", "The workflow is active and no model runs; which step "
      + "it is in is not recorded." + unproven, "The workflow is between phases; await its next recorder-confirmed run.");
    if (!settled) return phase("Between phases", "unknown", "No run is confirmed yet for the next phase." + unproven);
    // An attempt already ran, so this is no launch problem; without the worker's liveness the step stays unknown.
    return phase("Phase unconfirmed", "unknown",
      "No progress was recorded within the launch grace period, so the current step cannot be told." + unproven,
      "Await the next recorded phase; if none appears, Inspect this workflow's records.");
  }
  if (execution.state === "awaiting_gate") return { text: "Review passed · final gate", kind: "tag-workflow", workflow: true,
    model: "none", proven: true, title: execution.label + "\n" + base + none };
  if (execution.state === "waiting_provider") return { text: execution.label, kind: "tag-workflow", workflow: true,
    model: "none", title: base + none, next: execution.reason };
  return { text: execution.label, kind: EXECUTION_TAGS[execution.state] || "unknown", workflow: true, model: "none",
    title: base + none };
}

// A workflow proven still moving or awaiting a decision while no model runs: by the queue's worker check or a recorded
// gate. An unconfirmed phase, an uncertain launch, or a stopped or guarded workflow is not.
function workflowStillActive(card, phase) {
  return Boolean(phase && phase.workflow && phase.model === "none" && phase.proven
    && !["stopped", "recovery_required"].includes(card.execution && card.execution.state));
}

function executionNextAction(execution, phase) {
  if (phase?.model === "quiet") return "Await the recorder’s next activity or recorded result.";
  // An interrupted reopened-cycle Start claimed nothing (not active), yet its next step is the server's own text.
  if (execution?.next_action) return execution.next_action;
  if (!execution || !execution.active) return null;
  if (phase && phase.next) return phase.next;
  if (execution.state === "running") {
    if (execution.node?.startsWith("implement")) return "Implementation is running; await its recorded result and independent review.";
    if (execution.node?.startsWith("review")) return "Independent review is running; await its recorded verdict.";
    if (execution.node?.startsWith("correct")) return "Corrections are running; await the recorded result and re-review.";
    return "A recorder-confirmed run is active; await its recorded result.";
  }
  if (execution.state === "dispatch_pending" || execution.state === "launching")
    return "Launch requested; await recorder confirmation before treating this task as Running.";
  if (execution.state === "awaiting_gate")
    return "Inspect the recorded outcome and complete any remaining human gate separately.";
  if (execution.state === "stopped")
    return "Inspect the stopped workflow's reason; use To Do and Start only when continuation is appropriate.";
  if (execution.state === "recovery_required" || execution.state === "uncertain")
    return "Investigate the recorder evidence before attempting to continue this workflow.";
  return null;
}

// An interrupted start replaces the previous cycle's leftover board text, never a recorded ticket blocker.
function startInterrupted(card) {
  const meta = card.meta || {};
  return Boolean(card.execution && card.execution.state === "start_interrupted"
    && !(meta.blocker && meta.blocker.shown && meta.blocker.source === "blocker"));
}

/* The one next action a card shows, and Inspect's summary repeats: the execution ledger's current step, else a
 * pending approval, else the recorded board/approval/blocker/checkpoint/graph text. */
function cardNextAction(card) {
  if (card.status === "DONE") return { text: "No task action remains. Publication permissions stay separate.",
    source: "status", title: "Current canonical ticket is Done. Earlier board instructions remain in the raw record." };
  const meta = card.meta || {};
  const execution = meta.approval !== "pending" && (startInterrupted(card) || !(meta.blocker && meta.blocker.shown))
    ? executionNextAction(card.execution || null, taskPhase(card)) : null;
  if (execution) return { text: execution, source: "execution",
    title: "Current action from this task's execution ledger and recorder evidence; earlier board instructions remain in its audit history." };
  if (meta.approval === "pending" && meta.next_action?.source === "approval_request") return {
    text: "Review the pending approval: select Review, then choose Approve, Request changes, or Defer.",
    source: "approval_request", title: "Current pending approval. Exact request and binding remain in Inspect." };
  if (!meta.next_action || meta.next_action.source === "unknown") return { text: NEXT_ACTION_NOT_RECORDED, source: "unknown",
    title: "No next action is recorded on the board, approval requests, blocker, checkpoint or graph" };
  return { text: isUnknown(meta.next_action.value) ? UNKNOWN : meta.next_action.value, source: meta.next_action.source,
    title: META_SOURCES[meta.next_action.source] || "" };
}

/* Which footer controls a card offers. The server enforces each one; this only decides what is shown. */
function currentCommitDecision(card) {
  const request = (card.approvals || []).filter(r => ["commit", "workflow_complete"].includes(r.action)
    && (r.content_ref || "").startsWith("local-commit-review:")).at(-1);
  return request && ["pending", "approved"].includes(request.effective_state)
    && (request.content_ref || "").startsWith("local-commit-review:")
    && request.execution?.outcome !== "succeeded" ? request : null;
}

function cardActions(card) {
  const board = card.board;
  const execution = card.execution || null;
  const pendingCancel = Boolean(card.cancellation && card.cancellation.pending);
  const cancelled = card.status === "CANCELLED";
  const done = card.status === "DONE";
  const archived = Boolean(board.archived);
  const open = !done && !cancelled && !pendingCancel && !archived;
  const meta = card.meta || {};
  const running = Boolean(execution && execution.state === "running");
  return {
    start: open && (board.stage === "Next" || managedReviewCandidate(card)),
    // Only the exact interrupted Start the server describes (its card already records that Start; only the claim
    // was lost): Finish start sends the same Start request, which re-checks everything before it claims.
    recover: open && !running && Boolean(execution && execution.state === "start_interrupted" && execution.recovery
      && ((board.stage === "In Progress" && execution.recovery.action === "finish_start")
        || (["Next", "In Progress"].includes(board.stage) && execution.recovery.action === "retry_start"))
      && (execution.recovery.action === "retry_start" || execution.recovery.revision === board.revision)),
    queue: open && board.stage === "Next" && !queuePlace(card.id) && Boolean(queue && queue.available),
    // On a To Do card, Start is what answers an execution approval; any other pending decision shows Review.
    review: open && (Boolean(currentCommitDecision(card)) || (meta.approval === "pending" && (board.stage !== "Next" || meta.approval_action !== "task_execute"))),
    toTodo: open && board.stage !== "Next" && !running && Boolean(execution && execution.state === "stopped"),
    cancel: open,
    reopen: (done || cancelled) && !pendingCancel,
    archive: done && !archived,
    restore: archived && !cancelled,
  };
}

function sortCards(list) {
  return list.slice().sort((a, b) => {
    const priority = (c) => (typeof c.board.priority === "number" ? c.board.priority : 500);
    if (priority(a) !== priority(b)) return priority(a) - priority(b);
    return a.id - b.id;
  });
}

let showArchived = false; // the Archived view inside Tasks
const projectFilter = document.getElementById("task-project");
const UNASSIGNED_PROJECT = "unassigned";
let selectedProject = "";
try { selectedProject = localStorage.getItem("harmony.task-project") || ""; } catch (_) {}
let projectOptionsKey = null;

function projectCards() {
  const available = cards.filter(card => !removedProjectPaths.has(card.project_path));
  const projects = [...new Set([...available.map(card => card.project_path), ...knownProjects.map(project => project.path)].filter(Boolean))].sort();
  const unassigned = available.some(card => !card.project_path);
  const key = JSON.stringify([projects, unassigned]);
  if (projectOptionsKey !== key) {
    projectOptionsKey = key;
    const labels = projects.map(path => path.split("/").pop() || path);
    const options = [["", "All projects"], ...projects.map((path, index) =>
      [path, labels.indexOf(labels[index]) === labels.lastIndexOf(labels[index]) ? labels[index] : path])];
    if (unassigned) options.push([UNASSIGNED_PROJECT, "Unassigned"]);
    projectFilter.replaceChildren(...options.map(([path, label]) => {
      const option = el("option", null, label);
      option.value = path;
      option.title = path.startsWith("/") ? path : "";
      return option;
    }));
    projectFilter.value = selectedProject;
    if (projectFilter.selectedIndex < 0) projectFilter.value = "";
  }
  document.getElementById("project-filter").hidden = projects.length === 0;
  const current = projectFilter.value;
  return current ? available.filter(card => (card.project_path || UNASSIGNED_PROJECT) === current) : available;
}

projectFilter.addEventListener("change", () => {
  selectedProject = projectFilter.value;
  try { localStorage.setItem("harmony.task-project", selectedProject); } catch (_) {}
  render();
});

let projectUpdateKey = null;
function renderProjectUpdate(matching) {
  const node = document.getElementById("project-run-update");
  const unavailable = updateFailures.has("/api/board");
  let card, text, title;
  if (unavailable) {
    text = "Run update unavailable";
  } else {
    const phases = matching.filter(card => !card.board.archived).map(card => ({card, phase: taskPhase(card, queue)}));
    const current = phases.find(({phase}) => phase?.model === "running")
      || phases.find(({card, phase}) => phase && (workflowStillActive(card, phase) || card.execution?.state === "waiting_provider"))
      || phases.find(({phase}) => phase?.model === "unknown");
    const last = current ? null : lastCompletedTask(matching);
    const age = last ? Date.now() - last.at : Infinity;
    if (current) {
      ({card} = current);
      text = current.phase.text;
      title = current.phase.title;
    } else if (last && age >= 0 && age < COMPLETION_WINDOW) {
      card = last.card;
      text = "Completed";
      title = new Date(last.at).toLocaleString();
    } else {
      text = "No active runs";
    }
  }
  if (card) {
    const project = !projectFilter.value
      ? Array.from(projectFilter.options).find(option => option.value === (card.project_path || UNASSIGNED_PROJECT))?.text
      : "";
    text = [project, "#" + card.id, text].filter(Boolean).join(" · ");
  }
  const key = JSON.stringify([text, card?.id, title]);
  if (key === projectUpdateKey) return;
  projectUpdateKey = key;
  const focused = node.contains(document.activeElement);
  if (card) {
    const link = inspectLink(el("a", null, text), card.id);
    link.setAttribute("aria-label", text + " · Inspect task");
    link.title = title || "";
    node.replaceChildren(link);
    if (focused) link.focus({preventScroll: true});
  } else {
    node.textContent = text;
    if (focused) projectFilter.focus({preventScroll: true});
  }
}

function render() {
  renderEmptyBoardGuidance();
  const matching = projectCards();
  renderQueue(matching);
  const waiting = new Set((queue?.entries || []).map(entry => entry.task_id));
  renderProjectUpdate(matching);
  // A waiting task's approval renders in the queue. Other approvals stay on their cards.
  const visible = matching.filter(c => Boolean(c.board.archived) === showArchived
    && !(waiting.has(c.id) && !c.execution?.active && awaitingManagedApproval(c)));
  const archivedCount = matching.filter((c) => c.board.archived).length;
  const toggle = document.getElementById("show-archived");
  toggle.textContent = showArchived ? "Back to board" : "Archived (" + archivedCount + ")";
  toggle.setAttribute("aria-pressed", String(showArchived));
  toggle.hidden = false;
  // Park the existing button before rebuilding lanes, retaining its listener.
  document.getElementById("panel-kanban").append(toggle);
  lanesEl.classList.toggle("archive-view", showArchived);
  lanesEl.replaceChildren();
  (showArchived ? ["Archived"] : STAGES).forEach((stage) => {
    const inLane = showArchived ? visible.slice().sort((a, b) => b.id - a.id)
      : sortCards(visible.filter((c) => c.board.stage === stage));
    const lane = document.createElement("section");
    lane.className = "lane";
    lane.dataset.stage = stage;
    const heading = document.createElement("h2");
    heading.textContent = stageLabel(stage);
    const count = document.createElement("span");
    count.className = "count";
    count.textContent = inLane.length;
    heading.append(count);
    const body = document.createElement("div");
    body.className = "lane-body";
    if (inLane.length === 0) {
      const empty = document.createElement("p");
      empty.className = "lane-empty";
      empty.textContent = showArchived ? "No archived tasks." : "No cards.";
      body.append(empty);
    }
    inLane.forEach((card) => body.append(renderCard(card, !waiting.has(card.id))));
    // Keep Done's card count separate from the archived-task view toggle.
    const head = document.createElement("div");
    head.className = "lane-head";
    head.append(heading);
    if (stage === "Done" || stage === "Archived") head.append(toggle);
    lane.append(head, body);
    lanesEl.append(lane);
  });
}

// Retain the reader's place when changed data replaces a view. No state store.
function preserveReading(root, renderView) {
  const x = scrollX, y = scrollY, focused = document.activeElement;
  const nodes = () => [...root.querySelectorAll("button,a,input,select,textarea,summary,[tabindex]")];
  const index = nodes().indexOf(focused);
  const details = [...root.querySelectorAll("details")].map(d => d.open);
  renderView();
  root.querySelectorAll("details").forEach((d, i) => { if (i < details.length) d.open = details[i]; });
  if (index >= 0) nodes()[index]?.focus({preventScroll:true});
  window.scrollTo(x, y);
}

// Track only reads used by automatic view refresh, never action/approval requests.
const updateFailures = new Set();
let readHealth = {}, logReadHealth = {}, sensorHealth = {};
function showReadHealth() {
  const notice = document.getElementById("observability-health");
  const counts = {...readHealth};
  Object.entries(logReadHealth).forEach(([name, count]) => { counts[name] = Math.max(counts[name] || 0, count); });
  const items = Object.entries(counts).filter(([, count]) => count > 0).map(([name, count]) => count + " " + name);
  const hints = [];
  if (items.length) hints.push("unreadable " + items.join(", "));
  if (sensorHealth.down) hints.push(sensorHealth.down + " Claude sensor" + (sensorHealth.down === 1 ? "" : "s") + " down");
  if (sensorHealth.setup_reason) hints.push("Claude sensor unavailable · " + sensorHealth.setup_reason);
  if (sensorHealth.restart_sessions) hints.push(sensorHealth.restart_sessions + " open Claude session"
    + (sensorHealth.restart_sessions === 1 ? "" : "s") + " without a heartbeat. Restart session for live usage.");
  notice.hidden = !hints.length;
  notice.textContent = hints.length ? "Observability read health · " + hints.join(" · ") : "";
}

function showCompanionBuild(status) {
  const notice = document.getElementById("companion-build");
  if (!status.build_version) return;
  const adapters = (status.adapter_versions || []).filter(version => version !== status.build_version);
  const warnings = [status.version_mismatch && "installed nlh " + status.installed_version,
    adapters.length && "connected adapter " + adapters.join(", ")].filter(Boolean);
  notice.hidden = false;
  notice.textContent = "Companion " + status.build_version + (warnings.length ? " · Version mismatch with " + warnings.join(" and ") : "");
  notice.dataset.state = warnings.length ? "warning" : "current";
}
function showUpdateHealth() {
  const notice = document.getElementById("updates-status");
  const hidden = updateFailures.size === 0 && !document.getElementById("updates-retry").disabled;
  if (notice.hidden !== hidden) notice.hidden = hidden;
}
function placeUpdateHealth(inTasks) {
  const notice = document.getElementById("updates-status");
  const slot = document.getElementById(inTasks ? "tasks-feedback" : "updates-home");
  if (notice.parentElement !== slot) slot.append(notice);
}
async function api(path, options) {
  const updateRead = (!options?.method || options.method === "GET")
    && /^\/api\/(?:board(?:\/\d+)?|observability(?:\/\d+)?|queue|inspect\/\d+|tasks\/\d+\/readiness)(?:\?|$)/.test(path);
  const deadline = /^\/api\/(?:quota|execution-log\/\d+)(?:\?|$)/.test(path) ? 10000 : updateRead ? 30000 : null;
  const controller = deadline ? new AbortController() : null;
  const timeout = controller ? setTimeout(() => controller.abort(), deadline) : null;
  try {
    const response = await companionFetch(path, {
    ...options,
    ...(controller ? {signal: controller.signal, cache: "no-store"} : {}),
    headers: { "Content-Type": "application/json", "X-Harmony-Offer-UI": "scope-budget-v1", ...(options && options.headers) },
  });
  let payload = null;
  try {
    payload = await response.json();
  } catch (_) {
    /* fall through to a status-based message */
  }
  if (!response.ok) {
    const error = new Error((payload && payload.error) || "request failed with HTTP " + response.status);
    error.payload = payload || {};
    error.status = response.status;
    throw error;
  }
  if (updateRead) { updateFailures.delete(path); showUpdateHealth(); }
  return payload;
  } catch (error) {
    if (updateRead) { updateFailures.add(path); showUpdateHealth(); }
    throw error;
  } finally {
    if (timeout !== null) clearTimeout(timeout);
  }
}

let boardContentKey = null;
let boardLoad = null;
function load({poll = false} = {}) {
  if (boardLoad) return poll ? boardLoad : boardLoad.then(() => load({poll: true}));
  boardLoad = refreshBoard().finally(() => { boardLoad = null; });
  return boardLoad;
}

function renderRefreshedBoard(payload) {
  const x = scrollX, y = scrollY;
  const focused = document.activeElement;
  const groups = ["#lanes .card[data-id]", "#exec-queue-list .exec-queue-item[data-id]", "#recent-completions-list li[data-task]"];
  const group = groups.find(selector => focused?.closest(selector));
  const owner = group && focused.closest(group);
  const disclosures = new Map([...lanesEl.querySelectorAll("details[data-detail-key]")]
    .map(node => [node.dataset.detailKey, node.open]));
  render();
  lanesEl.querySelectorAll("details[data-detail-key]").forEach(node => {
    if (disclosures.has(node.dataset.detailKey)) node.open = disclosures.get(node.dataset.detailKey);
  });
  renderCompletionResults(payload);
  if (focused && document.activeElement !== focused) {
    const target = owner && [...document.querySelectorAll(group)]
      .find(item => (item.dataset.id ?? item.dataset.task) === (owner.dataset.id ?? owner.dataset.task));
    const replacement = focused.isConnected ? focused : target && [...target.querySelectorAll(focused.localName)]
      .find(node => node.className === focused.className && node.dataset.decision === focused.dataset.decision
        && node.closest("[data-request]")?.dataset.request === focused.closest("[data-request]")?.dataset.request
        && node.getAttribute("href") === focused.getAttribute("href"));
    replacement?.focus({preventScroll: true});
  }
  window.scrollTo(x, y);
}

async function refreshBoard() {
  const loading = document.getElementById("board-loading");
  const priorFeedback = statusEl.firstChild;
  if (boardContentKey === null && !updateFailures.has("/api/board")) loading.hidden = false;
  let payload;
  try {
    payload = await api("/api/board");
  } catch (_) {
    // The shared recovery notice handles read failures and keeps the last board visible.
    renderProjectUpdate(projectCards());
    return;
  } finally {
    if (!loading.hidden) loading.hidden = true;
  }
  if (!Array.isArray(payload?.cards)) {
    updateFailures.add("/api/board");
    showUpdateHealth();
    renderProjectUpdate(projectCards());
    return;
  }
  if (inspectId === null && activeTab === "kanban") {
    readHealth = payload.read_health || {};
    sensorHealth = payload.sensor_health || {};
    logReadHealth = {};
    showReadHealth();
  }
  if (tourDialog.open || document.activeElement?.matches("#panel-kanban textarea, #panel-kanban input")) return;
  cards = payload.cards;
  queue = payload.queue || null;
  const key = JSON.stringify([cards, queue], (name, value) => name === "reading" && value?.source === "workflow coordinator"
    ? {...value, measured_at: null} : value);
  if (key !== boardContentKey) {
    renderRefreshedBoard(payload);
    boardContentKey = key;
  } else {
    renderProjectUpdate(projectCards());
    for (const node of lanesEl.querySelectorAll("[data-elapsed-start]")) showTaskElapsed(node, node.dataset.elapsedStart);
  }
  renderManagedGuide();
  if (priorFeedback && statusEl.firstChild === priorFeedback && statusEl.dataset.kind !== "busy") say("");
  const stamp = document.getElementById("board-refreshed");
  const at = new Date(Date.parse(payload.generated_at) || Date.now());
  stamp.dateTime = at.toISOString();
  const label = "Page refreshed " + at.toLocaleTimeString();
  if (stamp.textContent !== label) stamp.textContent = label;
}

/* Start: the one request that may launch a task's workflow. A network failure keeps the request id, so
 * pressing Start again retries the same request and the server never launches it twice. */
const startRequests = new Map(); // card id -> {id, revision}
function newRequestId() {
  const bytes = new Uint8Array(12);
  if (window.crypto && window.crypto.getRandomValues) window.crypto.getRandomValues(bytes);
  else bytes.forEach((_, i) => { bytes[i] = Math.floor(Math.random() * 256); });
  return "start-" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}
const START_MESSAGES = {
  dispatched: (card, r) => card.display + ": " + r.message + ".",
  awaiting_approval: (card, r) => card.display + ": " + r.message + ".",
  missing_config: (card, r) => card.display + ": " + r.message + ".",
  already_active: (card, r) => card.display + ": " + r.message + ".",
};
async function start(card, button) {
  if (!card.execution?.active && !card.execution?.recovery && card.execution?.state !== "stopped") {
    return showExecutionTerms(card, "start", button);
  }
  const known = startRequests.get(card.id);
  const recovery = card.execution && card.execution.recovery;
  const request = recovery && recovery.action === "retry_start"
    ? { id: recovery.request_id, revision: recovery.revision }
    : known && known.revision === card.board.revision ? known
    : { id: newRequestId(), revision: card.board.revision };
  startRequests.set(card.id, request);
  button.disabled = true;
  say("Starting " + card.display + "…", "busy");
  try {
    const result = await api("/api/tasks/" + card.id + "/start", {
      method: "POST",
      body: JSON.stringify({ request_id: request.id, expected_revision: request.revision }),
    });
    startRequests.delete(card.id);
    replace(result.card);
    say((START_MESSAGES[result.outcome] || ((c, r) => c.display + ": " + r.message))(card, result),
      result.outcome === "missing_config" ? "error" : "ok");
    if (result.outcome === "awaiting_approval") {
      inspectFrom = activeTab;
      location.hash = "#inspect/" + encodeURIComponent(card.id);
    } else if (result.outcome === "missing_config") {
      // What is missing is shown, with its controls, in Preparation & readiness; the raw problem list is not.
      const preparing = (result.actions || []).some((a) => a.id === "prepare");
      say(card.display + (preparing ? " needs a reviewed definition before it can run; review it in Prepare."
        : " is not ready to run; see Preparation & readiness for what is needed.") + " Nothing was started.", "error");
      if (result.preparation) prepResult = { task: card.id, ok: result.preparation.source !== "error",
        text: result.preparation.message };
      openPrepare(card.id);
    }
  } catch (error) {
    if (error.status) startRequests.delete(card.id); // answered: the next Start is a new request
    say(error.status ? error.message
      : "Start may not have reached the Companion (" + error.message + "); press Start again to retry the same request.",
      "error");
    if (error.payload && error.payload.stale) await load();
  } finally {
    button.disabled = false;
  }
}

/* Reopen / Archive / Restore write only the ticket; nothing is started, merged or published. There is no
 * manual Mark Done: a task reaches Done only through gated completion. */
const LIFECYCLE_DONE = {
  reopen: (card, updated) => card.display + " reopened in To Do as " + updated.status + "; nothing was started. Saved.",
  archive: (card) => card.display + " archived; restore it from Archived. Saved.",
  restore: (card) => card.display + " restored to the board. Saved.",
};
async function lifecycle(card, action, control) {
  control.disabled = true;
  try {
    const result = await api("/api/tasks/" + card.id + "/" + action, {
      method: "POST",
      body: JSON.stringify({ expected_revision: card.board.revision }),
    });
    replace(result.card);
    say(LIFECYCLE_DONE[action](card, result.card));
  } catch (error) {
    if (control.tagName === "SELECT") control.value = card.board.stage;
    say(error.message, "error");
    if (error.payload && error.payload.stale) await load();
  } finally {
    control.disabled = false;
  }
}

/* Cancel: the barrier is recorded at once; the task is archived as Cancelled only once nothing of it runs.
 * A network failure keeps the request id, so pressing Cancel again retries the same request. */
const cancelRequests = new Map(); // card id -> {id, revision}
async function cancelTask(card, button) {
  if (!window.confirm("Cancel " + card.display + "? No further phase, dispatch or approval will happen. "
    + "Force-stop is not supported: a phase already running ends on its own. History is kept.")) return;
  const known = cancelRequests.get(card.id);
  const request = known && known.revision === card.board.revision ? known
    : { id: newRequestId().replace(/^start-/, "cancel-"), revision: card.board.revision };
  cancelRequests.set(card.id, request);
  button.disabled = true;
  say("Cancelling " + card.display + "…", "busy");
  try {
    const result = await api("/api/tasks/" + card.id + "/cancel", {
      method: "POST",
      body: JSON.stringify({ request_id: request.id, expected_revision: request.revision }),
    });
    cancelRequests.delete(card.id);
    replace(result.card);
    say(result.outcome === "pending"
      ? card.display + ": cancellation pending — " + (result.reasons || []).join("; ") + ". " + result.limitation
      : card.display + ": " + result.message, result.outcome === "pending" ? "busy" : "ok");
  } catch (error) {
    if (error.status) cancelRequests.delete(card.id);
    say(error.status ? error.message
      : "Cancel may not have reached the Companion (" + error.message + "); press Cancel again to retry the same request.",
      "error");
    if (error.payload && error.payload.stale) await load();
  } finally {
    button.disabled = false;
  }
}

/* A stopped workflow's card goes back to To Do, where only Start continues it. The move launches nothing. */
async function moveToTodo(card, button) {
  button.disabled = true;
  try {
    const result = await api("/api/tasks/" + card.id, {
      method: "PATCH",
      body: JSON.stringify({ stage: "Next", expected_revision: card.board.revision }),
    });
    replace(result.card);
    say(card.display + " moved to To Do; press Start to continue its stopped workflow. Nothing was started. Saved.");
  } catch (error) {
    say(error.message, "error");
    if (error.payload && error.payload.stale) await load();
  } finally {
    button.disabled = false;
  }
}

function replace(updated) {
  cards = cards.map((c) => (c.id === updated.id ? updated : c));
  render();
}

/* ---- execution queue ----
 * Separate from To Do: only Queue adds a task, Remove and reordering never touch a ticket, and a queued task runs
 * only with its own execution approval, one at a time, after the current workflow. The server re-checks everything
 * at dispatch; this view only shows what it reported. */
let controllerStatus = null;
let queue = null; // the board payload's read-only queue view
const queueReviewErrors = new Map();
let obsQueue = null; // the same view from Observability's latest successful board read
let inspectQueue; // while Inspect renders: the queue read with its card (null when unread); otherwise undefined

function queuePlace(id, q = queue) {
  if (!q || !q.available) return null;
  if (q.current && q.current.task_id === id) {
    // Not a phase of its own: the card shows the started workflow's phase (taskPhase), never "running" from here.
    return { text: "From queue", kind: "unknown",
      title: "Started from the execution queue" + (q.current.workflow_id ? " as " + q.current.workflow_id : "")
        + (q.current.reason ? "\n" + q.current.reason : "") };
  }
  const entry = (q.entries || []).find((e) => e.task_id === id);
  if (!entry) return null;
  return { text: "Queued #" + entry.position, kind: entry.eligible ? "tag-approval" : "unknown",
    title: (entry.eligible ? "Approved; runs in queue order after the current workflow"
      : "Waiting for execution approval: " + entry.reason) + ". Queue order is not authorization." };
}

function queueLabel(id, title) {
  const card = cards.find((c) => c.id === id);
  return (card ? card.display : "#" + id) + " " + (title || (card && card.title) || UNKNOWN);
}

function renderQueue(matching = projectCards()) {
  const box = document.getElementById("exec-queue");
  const full = queue || {entries: [], state: "empty", available: true};
  if (full.available !== false) {
    for (const id of queueReviewErrors.keys()) {
      if (!(full.entries || []).some(entry => entry.task_id === id && !entry.eligible)) queueReviewErrors.delete(id);
    }
  }
  const scoped = Boolean(projectFilter.value);
  const ids = new Set(matching.map(card => card.id));
  const belongs = row => row && ids.has(row.task_id);
  // Keep absolute positions from the shared queue. Global actions always use its full order.
  const q = scoped ? {...full,
    entries: (full.entries || []).filter(belongs),
    blocked_entries: (full.blocked_entries || []).filter(belongs),
    current: belongs(full.current) ? full.current : null,
    paused: belongs(full.paused) ? full.paused : null,
    hold: belongs(full.hold) ? full.hold : null,
    message: "", note: ""
  } : full;
  const entries = q.entries || [];
  const blocked = q.blocked_entries || [];
  const serialHead = q.paused?.kind === "serial_failure";
  const count = entries.length + blocked.length + Number(Boolean(q.current)) + Number(serialHead);
  const hasExecution = q.available === false || count > 0 || Boolean(q.paused);
  box.hidden = !hasExecution && !scoped;
  document.getElementById("exec-queue-count").textContent = count;
  document.getElementById("exec-queue-parked").hidden = true;

  document.getElementById("exec-queue-title").firstChild.textContent = "Execution queue ";
  const state = document.getElementById("exec-queue-state");
  state.dataset.state = scoped ? (q.paused || q.hold || blocked.length ? "blocked" : q.current ? "running" : count ? "waiting" : "empty") : q.state;
  const activeCard = q.current && cards.find(c => c.id === q.current.task_id);
  const phase = activeCard ? taskPhase(activeCard, q) : null;
  const stage = phase?.text || (q.paused || q.hold || blocked.length || entries.some(entry => queueReviewErrors.has(entry.task_id)) ? "Blocked"
    : entries.some(entry => !entry.eligible && (!entry.approval || queueReviewErrors.has(entry.task_id))) ? "Approval required"
    : entries.some(entry => !entry.eligible && entry.approval) ? "Awaiting approval"
    : entries.length ? "Queued" : "");
  state.textContent = stage ? "Workflow · " + stage : scoped && q.available !== false ? "No queued tasks for this project." : "";
  state.hidden = !state.textContent;
  state.title = scoped ? stage : (q.hold && q.hold.summary) || q.message || "";
  const current = document.getElementById("exec-queue-current");
  current.hidden = !q.current;
  current.textContent = "";
  current.title = "";
  if (q.current) {
    // The same phase words as the task's card: workflow phase first, then whether a model runs.
    const card = cards.find((c) => c.id === q.current.task_id);
    const phase = card ? taskPhase(card, q) : null;
    current.textContent = "From the queue: " + queueLabel(q.current.task_id, q.current.title)
      + (q.current.workflow_id ? " · workflow " + q.current.workflow_id : "")
      + (phase ? " · " + phase.text + (phase.model === "none" && phase.workflow ? " · " + NO_MODEL : "") : "");
    if (!scoped && q.serial_run === "running" && q.current.verdict === "succeeded" && q.state === "waiting") {
      current.textContent += " · " + q.message;
    }
    current.title = phase ? phase.title : "";
  }
  const paused = document.getElementById("exec-queue-paused");
  paused.hidden = !q.paused;
  paused.querySelector(".exec-queue-reason").textContent = "";
  paused.querySelector(".exec-queue-recovery-decision")?.replaceChildren();
  paused.querySelector(".exec-queue-decisions").hidden = !q.paused;
  if (q.paused) {
    const offered = q.paused.decisions || ["retry", "skip"];
    const outside = !serialHead && offered.includes("continue");
    document.getElementById("exec-queue-retry").hidden = scoped || !offered.includes("retry");
    document.getElementById("exec-queue-skip").hidden = scoped || !offered.includes("skip");
    const pausedCard = cards.find(card => card.id === q.paused.task_id);
    const recoveryApproval = (pausedCard?.approvals || []).find(request => request.effective_state === "pending"
      && (q.paused.execution ? request.id === q.paused.execution.approval_request_id
        : ["project_profile", "saved_scope", "scope_budget"].includes(request.execution_offer?.validation_amendment?.source)));
    const resume = document.getElementById("exec-queue-continue");
    resume.hidden = (scoped && !serialHead) || !offered.includes("continue") || Boolean(recoveryApproval);
    resume.disabled = environmentChecks.has(q.paused.task_id);
    resume.textContent = resume.disabled ? "Investigating…"
      : q.paused.execution?.continue_action === "activate_approved" ? "Retry approved continuation" : "Continue";
    let decision = paused.querySelector(".exec-queue-recovery-decision");
    if (!decision) {
      decision = el("div", "exec-queue-recovery-decision");
      paused.append(decision);
    }
    decision.replaceChildren();
    if (recoveryApproval) decision.append(approvalBlock(pausedCard, [recoveryApproval], null, false, true));
    document.getElementById("exec-queue-stop").hidden = scoped || !offered.includes("stop");
    paused.querySelector(".exec-queue-reason").textContent = (serialHead && q.serial_run === "staged" ? "Stopped at " : "Paused on ")
      + queueLabel(q.paused.task_id, q.paused.title) + ": " + q.paused.reason + (recoveryApproval || scoped
        ? ""
        : serialHead
        ? ". " + (q.paused.execution?.next_action || "Continue rechecks this workflow’s recorded blocker.")
        : outside
        ? ". It was not started by the queue. Choose Continue to let the queue re-check and run its next task "
          + "(the ticket of the workflow that stopped is unchanged)."
        : ". Choose Retry to re-check and run it again, or Skip to take it out of the queue "
          + "(its ticket is unchanged).");
  }
  const advance = document.getElementById("exec-queue-advance");
  advance.hidden = scoped || !q.can_advance;
  advance.textContent = q.serial_run === "staged" ? "Start queue" : "Run next";
  advance.title = q.message || "";
  const checkpoints = document.getElementById("exec-queue-checkpoints");
  const checkpointHelp = document.getElementById("exec-queue-checkpoints-help");
  const standing = (q.checkpoints || []).filter((grant) => !grant.tasks);
  checkpoints.parentElement.hidden = scoped || q.available === false || !hasExecution;
  checkpoints.dataset.allow = standing.length ? "false" : "true";
  checkpoints.textContent = standing.length ? "Disable automatic commits" : "Allow automatic checkpoints";
  checkpointHelp.hidden = !standing.length;
  if (standing.length) {
    checkpoints.setAttribute("aria-describedby", checkpointHelp.id);
    checkpoints.removeAttribute("title");
  } else {
    checkpoints.removeAttribute("aria-describedby");
    checkpoints.title = "Commit each queued task's reviewed changes on its own branch, so the next approved task starts without a commit approval. Applies to tasks the queue starts from now on. Nothing is pushed or merged.";
  }
  const list = document.getElementById("exec-queue-list");
  const opened = new Set([...list.querySelectorAll("details[data-detail-key]")].filter(d => d.open)
    .map(d => d.dataset.detailKey)); // an expanded disclosure survives the next poll's redraw
  list.replaceChildren();
  blocked.forEach(entry => {
    const item = el("li", "exec-queue-item");
    item.dataset.id = entry.task_id;
    item.append(inspectLink(el("a", "exec-queue-name", queueLabel(entry.task_id, entry.title)), entry.task_id),
      tag("blocked", "unknown"));
    list.append(item);
  });
  entries.forEach((entry, index) => {
    const item = el("li", "exec-queue-item");
    item.dataset.id = entry.task_id;
    const name = el("a", "exec-queue-name", queueLabel(entry.task_id, entry.title));
    inspectLink(name, entry.task_id).setAttribute("aria-label", "Inspect " + name.textContent);
    const reviewError = queueReviewErrors.get(entry.task_id);
    const eligibility = tag(entry.eligible ? "approved" : reviewError ? "blocked"
      : entry.approval ? "awaiting approval" : "approval required", entry.eligible ? "tag-complete" : "unknown");
    eligibility.title = entry.reason || "";
    const controls = el("span", "exec-queue-controls");
    const button = (label, cls, aria, disabled, handler) => {
      const b = el("button", "ghost small " + cls, label);
      b.type = "button";
      b.disabled = disabled;
      b.setAttribute("aria-label", aria);
      b.addEventListener("click", () => handler(b));
      controls.append(b);
    };
    if (!scoped) {
      const order = entries.map((e) => e.task_id);
      const swap = (to) => { const next = order.slice(); [next[index], next[to]] = [next[to], next[index]]; return next; };
      button("↑", "queue-up", "Move task #" + entry.task_id + " earlier", index === 0, (b) => queueReorder(swap(index - 1), b));
      button("↓", "queue-down", "Move task #" + entry.task_id + " later", index === entries.length - 1,
        (b) => queueReorder(swap(index + 1), b));
    }
    button("Remove", "queue-remove", "Remove task #" + entry.task_id + " from the queue", false,
      (b) => queueCall("remove", { task_id: entry.task_id }, b));
    item.append(el("span", "exec-queue-pos", String(entry.position)), name, eligibility, controls);
    const card = cards.find(c => c.id === entry.task_id);
    const description = String(card?.description || card?.details || "").replace(/\s+/g, " ").trim();
    if (description) item.append(el("p", "exec-queue-description", description));
    if (!entry.eligible && card) {
      button("Review approval", "queue-review", "Review approval for task #" + entry.task_id, false,
        b => showExecutionTerms(card, "queue_review", b));
      item.append(el("p", "exec-queue-parked-reason", reviewError || entry.reason || "Review the current execution terms."));
    }
    list.append(item);
  });
  list.querySelectorAll("details[data-detail-key]").forEach(d => { d.open = opened.has(d.dataset.detailKey); });
  const parked = document.getElementById("exec-queue-parked");
  parked.hidden = true; // failed work belongs on the board; recovery evidence stays in Inspect
  document.getElementById("exec-queue-note").textContent = scoped
    ? (count || q.paused ? "Select All projects to manage the shared queue." : "")
    : [q.note, "Queue-wide controls apply to all projects."].filter(Boolean).join(" ");
}

/* The local delivery an execution approval covers, exactly as its stored offer binds it: where the reviewed
 * result is verified, the activation argv (or none) and its attempt limit, which is task_evidence.delivery_attempts:
 * the first attempt plus the offer's recovery retries. Null when the offer covers no local delivery. The argv is
 * shown as a JSON array, never joined, so argument boundaries, spaces, quotes, newlines and empty arguments stay
 * exact: ["tool", "a b"] and ["tool", "a", "b"] read differently. */
function deliveryTerms(offer, { showCommand = true } = {}) {
  const delivery = offer?.delivery;
  if (!delivery?.url) return null;
  const attempts = 1 + Number(offer.unattended?.recovery_retries || 0);
  const box = el("div", "delivery-terms");
  const terms = el("p", "hint");
  terms.append("Local delivery after independent review: target " + delivery.url + (delivery.page || "") + " · ");
  if (delivery.activate?.length) {
    if (showCommand) terms.append("activation ", el("code", "delivery-activate", JSON.stringify(delivery.activate)));
    else terms.append("runs the configured local activation command");
  } else {
    terms.append("activation ", el("span", "delivery-activate", "none (no activation command; it only verifies what already runs)"));
  }
  terms.append(" · at most " + attempts + (attempts === 1 ? " attempt" : " attempts") + ".");
  box.append(terms, el("p", "hint", "Covered by this approval when the reviewed change touches served files; "
    + "nothing is committed, merged or deployed."));
  return box;
}

let parkedShown = null; // what the parked list last drew: an unchanged poll leaves open details and focus alone

function renderParked(q) {
  const parkedList = document.getElementById("exec-queue-parked-list");
  const typing = parkedList.contains(document.activeElement) && document.activeElement.tagName === "TEXTAREA";
  // A parked task's live repair: its current phase, so a repair that starts or ends redraws the entry.
  const repairs = new Map((q.parked || []).map((entry) => {
    const card = cards.find((c) => c.id === entry.task_id);
    const phase = card ? taskPhase(card, q) : null;
    return [entry.task_id, phase && phase.repair ? phase : null];
  }));
  const shown = JSON.stringify([q.parked || [], [...repairs.values()].map((p) => p && p.repair)]);
  if (typing || (shown === parkedShown && parkedList.children.length === (q.parked || []).length)) return;
  parkedShown = shown;
  const open = new Map([...parkedList.querySelectorAll("details[data-detail-key]")]
    .map(d => [d.dataset.detailKey, d.open]));
  const focused = document.activeElement;
  const focus = parkedList.contains(focused) && focused.dataset.focusKey;
  parkedList.replaceChildren();
  (q.parked || []).forEach(entry => {
    const item = el("li", "exec-queue-item");
    item.dataset.id = entry.task_id;
    const name = el("a", "exec-queue-name", queueLabel(entry.task_id, entry.title));
    inspectLink(name, entry.task_id);
    const inspect = el("a", "card-action inspect", "Inspect & decide");
    inspectLink(inspect, entry.task_id);
    const remove = el("button", "ghost small queue-remove", "Remove");
    remove.type = "button";
    remove.setAttribute("aria-label", "Remove parked task #" + entry.task_id + " from the queue");
    remove.addEventListener("click", () => queueCall("remove", { task_id: entry.task_id }, remove));
    const repair = repairs.get(entry.task_id);
    if (repair) {
      // The same current phase as the card; the parked outcome is earlier history with no competing decision.
      const now = el("p", "exec-queue-parked-reason exec-queue-parked-now", "Now: " + phaseLine(repair).replace(/^Current phase: /, "")
        + " — " + repair.next);
      now.title = repair.title;
      item.append(name, inspect, remove, now);
      const earlier = el("div");
      earlier.append(el("p", "exec-queue-parked-reason", entry.reason),
        el("p", "exec-queue-parked-reason", "Its parked decision returns once the repair ends: " + entry.next_action));
      if (entry.outcome) earlier.append(outcomePanel(entry.task_id, entry.outcome, true, repair));
      item.append(reportDetails("Earlier: parked " + (entry.outcome?.label || "entry") + " (history, not the current state)",
        "parked-history-" + entry.task_id, earlier, "report-details outcome-history"));
      parkedList.append(item);
      return;
    }
    item.append(name, inspect, remove, el("p", "exec-queue-parked-reason", entry.reason));
    if (!entry.outcome && entry.outcome_problem) {
      item.append(el("p", "exec-queue-parked-reason is-unknown", entry.outcome_problem));
    }
    // The explicit decision stays in view beside the retained outcome, whose Recovery block names the prerequisite.
    item.append(el("p", "exec-queue-parked-reason exec-queue-parked-next", entry.next_action));
    if (entry.outcome) item.append(outcomePanel(entry.task_id, entry.outcome, true));
    parkedList.append(item);
  });
  parkedList.querySelectorAll("details[data-detail-key]").forEach(d => {
    if (open.has(d.dataset.detailKey)) d.open = open.get(d.dataset.detailKey);
  });
  if (focus) parkedList.querySelector('[data-focus-key="' + focus + '"]')?.focus({ preventScroll: true });
}

/* ---- a stopped run's account ----
 * Only what the server's account (task_outcome.py) recorded: a finding is a reviewer's own text, and a check that
 * failed, was skipped or was not collected stays visible as that. The panel's offer is the canonical task_execute
 * request; preparing grants nothing, and only its decision through the usual route can start anything. */
const evidenceTexts = new Map(); // task, workflow and item -> the fetched record; survives redraws, not a page load

function outcomeBlock(title, ...content) {
  const box = el("div", "outcome-block");
  box.append(el("h5", null, title), ...content);
  return box;
}

function outcomeFinding(round) {
  const box = el("div", "outcome-finding");
  box.dataset.node = round.node;
  box.append(el("p", "hint", round.node + " · " + (round.source === "validation" ? "validation before review" : "independent review")
    + " · " + String(round.outcome).toUpperCase() + (round.at ? " · " + round.at : "")));
  box.append(round.summary ? el("p", "outcome-finding-text", round.summary)
    : el("p", "is-unknown", "This round's findings cannot be read from its evidence."));
  return box;
}

function outcomeFindings(taskId, outcome) {
  const findings = outcome.findings;
  const box = outcomeBlock(findings.state === "none" ? "Reviewer findings" : "Outstanding reviewer findings");
  box.dataset.state = findings.state;
  if (findings.note) box.append(el("p", findings.state === "unavailable" ? "is-unknown" : "hint", findings.note));
  findings.outstanding.forEach(round => { if (round.summary) box.append(outcomeFinding(round)); });
  if (findings.earlier.length) {
    const earlier = el("div");
    findings.earlier.forEach(round => earlier.append(outcomeFinding(round)));
    box.append(reportDetails("Earlier rounds (" + findings.earlier.length + ")", "outcome-earlier-" + taskId, earlier));
  }
  return box;
}

const CHECK_STATE_LABELS = { passed: "passed", failed: "FAILED", stale: "passed only on an earlier checkout",
  missing: "NOT RUN" };

function outcomeValidation(outcome) {
  const validation = outcome.validation;
  const box = outcomeBlock("Validation", el("p", null, validation.text));
  box.dataset.state = validation.state;
  // A failed, stale or not-run check stays in view; the list of passed commands is kept one click away.
  const row = (check) => {
    const item = el("li", null, check.id + ": " + (CHECK_STATE_LABELS[check.state] || check.state)
      + (check.why ? " (" + check.why + ")" : ""));
    item.dataset.state = check.state;
    (check.skipped || []).forEach(skip => item.append(el("div", "is-unknown", "Skipped: "
      + (typeof skip === "string" ? skip : JSON.stringify(skip)))));
    return item;
  };
  const material = validation.checks.filter(check => check.state !== "passed" || (check.skipped || []).length);
  const passed = validation.checks.filter(check => !material.includes(check));
  if (material.length) {
    const rows = el("ul", "outcome-checks");
    material.forEach(check => rows.append(row(check)));
    box.append(rows);
  }
  if (passed.length) {
    const rows = el("ul", "outcome-checks");
    passed.forEach(check => rows.append(row(check)));
    box.append(reportDetails("Passed checks (" + passed.length + ")",
      "outcome-passed-" + (outcome.workflow_id || "checks"), rows, "report-details outcome-passed"));
  }
  return box;
}

function evidenceItem(taskId, outcome, item) {
  const key = taskId + ":" + outcome.workflow_id + ":" + item.id;
  const body = el("pre", "record-excerpt outcome-evidence-text", evidenceTexts.get(key) || "");
  const details = reportDetails(item.label, "outcome-evidence-" + key, body, "report-details outcome-evidence");
  details.dataset.item = item.id;
  details.querySelector("summary").addEventListener("click", async () => {
    if (evidenceTexts.has(key)) return;
    body.textContent = "Loading…";
    try {
      const found = await api("/api/tasks/" + taskId + "/evidence?item=" + encodeURIComponent(item.id));
      const text = (found.truncated ? "Showing the end of this record; earlier output is not shown.\n\n" : "") + found.text;
      evidenceTexts.set(key, text);
      body.textContent = text;
    } catch (error) {
      body.textContent = "This evidence could not be loaded: " + error.message;
    }
  });
  return details;
}

function offerRole(role) {
  if (!role) return UNKNOWN;
  return [role.provider || role.tool, role.model, role.effort || role.reasoning_effort].filter(Boolean).join(" · ") || UNKNOWN;
}

function offerTerms(offer) {
  const terms = el("dl", "outcome-terms");
  const add = (label, ...value) => {
    const text = el("dd");
    text.append(...value);
    terms.append(el("dt", null, label), text);
  };
  add("Continues after", offer.previous_workflow || UNKNOWN);
  add("Remaining scope", el("span", "outcome-scope", offer.scope || UNKNOWN));
  add("Writer", offerRole(offer.roles?.writer));
  add("Independent reviewer", offerRole(offer.roles?.reviewer));
  add("Runs", offer.runs);
  add("Corrections", "Limit " + offer.correction_ceiling + ". " + offer.retries);
  const commands = el("ul", "outcome-commands");
  (offer.validation || []).forEach(command => {
    const row = el("li");
    row.append(el("code", null, command));
    commands.append(row);
  });
  add("Required checks", commands);
  add("Time", offer.time);
  add("Spend", offer.spend);
  add("Stays as it is", offer.unchanged);
  return terms;
}

// The exact escalated review an execution approval also decides: the same words in Inspect and beside an inline one.
function resolvesDecision(resolves) {
  return el("p", "offer-resolves-decision", "Approving records your decision on the scope or permission question of "
    + resolves.workflow_id + " (" + (resolves.node ? resolves.node + ", " : "") + "run " + resolves.run_id + ").");
}

const environmentChecks = new Set();

async function continueEnvironment(taskId, offer, control) {
  if (environmentChecks.has(taskId)) return;
  environmentChecks.add(taskId);
  control.disabled = true;
  control.textContent = "Investigating…";
  try {
    const result = await api("/api/tasks/" + taskId + "/continuation/environment", {
      method: "POST", body: JSON.stringify({expected_revision: offer.expected_revision, binding: offer.binding}),
    });
    environmentChecks.delete(taskId); // Refreshed controls must not inherit the completed request's busy state.
    if (String(taskId) === inspectId) {
      if (result.outcome === "awaiting_approval") inspectFocus = "decision";
      await loadInspect();
    } else await load();
    say(result.message, result.outcome === "held" ? "error" : "ok");
  } catch (error) {
    environmentChecks.delete(taskId);
    if (error.payload?.stale && String(taskId) === inspectId) await loadInspect();
    say(error.message, "error");
  } finally {
    environmentChecks.delete(taskId);
    control.disabled = false;
    control.textContent = "Continue";
  }
}

function outcomeOffer(taskId, outcome, inline) {
  const offer = outcome.offer;
  const box = outcomeBlock("Recovery");
  box.classList.add("outcome-recovery");
  box.dataset.state = offer.state;
  if (offer.decided) box.append(el("p", offer.decided.state === "stale" ? "is-unknown" : "hint", offer.decided.text
    + (offer.decided.note ? " Your note: " + offer.decided.note : "")));
  const button = (label, focusKey, handler) => {
    const control = el("button", "small", label);
    control.type = "button";
    control.dataset.focusKey = focusKey + "-" + taskId;
    control.addEventListener("click", () => handler(control));
    return control;
  };
  if (offer.state === "environment_recovery") {
    if (!inline) {
      const resume = button("Continue", "environment-recovery", control => continueEnvironment(taskId, offer, control));
      resume.disabled = environmentChecks.has(taskId);
      if (resume.disabled) resume.textContent = "Investigating…";
      box.append(resume);
    }
  } else if (offer.state === "can_prepare") {
    box.append(el("p", "hint", "Preparing shows exactly what a continuation would run. It grants nothing and starts nothing."),
      button("Prepare continuation offer", "prepare-offer", control => prepareOffer(taskId, offer, control)));
  } else if (offer.state === "pending") {
    box.append(el("p", null, "Bounded continuation offer. Nothing has started."), offerTerms(offer));
    if (offer.resolves_decision) box.append(resolvesDecision(offer.resolves_decision)); // beside its controls
    if (offer.held) box.append(el("p", "outcome-held", "If you authorize now it waits: " + offer.held + "."));
    if (inline) { // one canonical decision: the same request, binding and route as Inspect
      const request = { id: offer.request_id, action: "task_execute", gate_id: offer.gate_id,
        binding_token: offer.binding_token, execution_offer: { continuation: {} } };
      const decision = el("div", "approval");
      decision.dataset.request = request.id;
      decision.dataset.action = request.action;
      decision.dataset.state = "pending";
      decision.append(...pendingControls({ id: taskId }, request, draftKey(request)));
      box.append(decision);
    } else {
      box.append(el("p", "hint", "Authorize continuation or defer it in the decision directly below."));
    }
  } else if (offer.state === "approved") {
    box.append(el("p", null, "You authorized this continuation; it has not started."), offerTerms(offer));
    if (offer.resolves_decision) box.append(resolvesDecision(offer.resolves_decision));
    if (offer.held) box.append(el("p", "outcome-held", "Waiting for: " + offer.held + "."));
    box.append(button("Start authorized continuation", "start-offer", control => startOffer(taskId, offer, control)));
  } else if (offer.state === "run_again") {
    box.append(el("p", "hint", offer.reason),
      button("Run again", "run-again", control => queueCall("run_again", { task_id: taskId }, control)));
  } else {
    box.append(el("p", "hint", offer.reason));
  }
  return box;
}

/* A stopped workflow's account in Inspect. While a confirmed repair or recovery run of the task is live it is earlier
 * history: collapsed and without continuation controls, so neither its headline nor Run again competes with the
 * current phase. Once that run ends the account and its controls return as they were. */
function cardOutcome(card) {
  const phase = taskPhase(card);
  if (!(phase && phase.repair)) return outcomePanel(card.id, card.outcome, false);
  return reportDetails("Earlier: " + (card.outcome.workflow_id ? "workflow " + card.outcome.workflow_id + " " : "")
    + (card.outcome.label || card.outcome.state) + " (history, not the current state)", "outcome-history-" + card.id,
  outcomePanel(card.id, card.outcome, false, phase), "report-details outcome-history");
}

function outcomePanel(taskId, outcome, inline, repair = null) {
  const panel = el(inline ? "div" : "section", "run-outcome");
  if (inline) panel.setAttribute("role", "group");
  else {
    panel.id = "outcome-" + taskId;
    panel.tabIndex = -1; // focus target of an outcome link from Codex
  }
  panel.dataset.state = outcome.state;
  panel.setAttribute("aria-label", "Stopped run outcome for task #" + taskId);
  const head = el("div", "outcome-head");
  head.append(el("h4", null, "What happened"), tag(outcome.label || outcome.state, "unknown"));
  panel.append(head, el("p", "outcome-summary", outcome.summary));
  panel.append(outcomeBlock("Why it stopped", el("p", null, outcome.why)));
  panel.append(outcomeFindings(taskId, outcome), outcomeValidation(outcome));
  if (outcome.remaining.length) {
    const remaining = el("ul");
    outcome.remaining.forEach(text => remaining.append(el("li", null, text)));
    panel.append(outcomeBlock("What remains", remaining));
  }
  if (repair) {
    panel.append(outcomeBlock("Now", el("p", "hint", "Repair run " + repair.repair.join(", ") + " is live, so no "
      + "action on this earlier workflow is offered. Its recommendation and controls return once the repair ends.")));
  } else {
    const recommended = outcomeBlock("Recommended next", el("p", null, outcome.recommended));
    recommended.classList.add("outcome-recommended");
    panel.append(recommended, outcomeOffer(taskId, outcome, inline));
  }
  if (outcome.evidence.length) {
    const evidence = el("div");
    outcome.evidence.forEach(item => evidence.append(evidenceItem(taskId, outcome, item)));
    panel.append(reportDetails("Recorded evidence (" + outcome.evidence.length + ")", "outcome-evidence-" + taskId, evidence,
      "report-details outcome-evidence-list"));
  }
  return panel;
}

async function afterOffer(message, kind = "ok") {
  parkedShown = null;
  await load();
  if (inspectId !== null) await loadInspect();
  say(message, kind);
}

async function prepareOffer(taskId, offer, control) {
  control.disabled = true;
  try {
    const result = await api("/api/tasks/" + taskId + "/continuation/prepare", {
      method: "POST", body: JSON.stringify({ expected_revision: offer.expected_revision }),
    });
    await afterOffer((result.replayed ? "This offer is already waiting" : "Offer prepared") + ": nothing has started.");
  } catch (error) {
    await afterOffer((error.payload && error.payload.stale ? "The task changed; review the current account. " : "")
      + error.message, "error");
  }
}

async function startOffer(taskId, offer, control) {
  control.disabled = true;
  try {
    const result = await api("/api/tasks/" + taskId + "/continuation/start", {
      method: "POST", body: JSON.stringify(offer.workflow_id ? { workflow_id: offer.workflow_id,
        expected_revision: offer.expected_revision } : { approval_request_id: offer.request_id }),
    });
    await afterOffer(result.message);
  } catch (error) {
    await afterOffer(error.message, "error");
  }
}

async function queueCall(action, body, control, snapshot = queue) {
  if (control) control.disabled = true;
  try {
    const result = await api("/api/queue/" + action, {
      method: "POST", body: JSON.stringify({ ...body, expected_revision: snapshot?.revision ?? null }),
    });
    await load();
    if (inspectId !== null && snapshot !== queue) await showInspect(String(inspectId));
    say([result.message, result.advanced && result.advanced.message].filter(Boolean).join(" · ") || "Queue saved.",
      result.advanced && result.advanced.error ? "error" : "ok");
  } catch (error) {
    if (error.payload && error.payload.stale) await load();
    say(error.message, "error");
  } finally {
    if (control) control.disabled = false;
  }
}

function queueReorder(order, control) {
  return queueCall("reorder", { order }, control);
}

function enqueue(card, button) {
  return showExecutionTerms(card, "queue", button);
}

async function showExecutionTerms(card, intent, button) {
  const endpoint = "/api/tasks/" + card.id + "/managed-review/";
  const proposal = card.definition?.proposals?.find(p => p.state === "unreviewed");
  const terms = {expected_revision: card.board.revision, proposal_id: proposal?.id, intent: intent || "start"};
  button.disabled = true;
  try {
    const shown = await api(endpoint + "preview", {method: "POST", body: JSON.stringify(terms)});
    const dialog = el("dialog", "execution-confirmation");
    const queueReview = intent === "queue_review";
    if (queueReview) { queueReviewErrors.delete(card.id); await load(); renderQueue(); }
    const label = queueReview ? "Approve" : intent === "queue" ? "Approve & queue" : "Approve & start";
    dialog.setAttribute("aria-label", intent ? label : "Proposed execution");
    dialog.append(el("h2", null, card.title), el("p", null, shown.offer.scope),
      el("strong", null, "Acceptance criteria"), definitionList(shown.offer.acceptance_criteria, "No criteria recorded"),
      el("strong", null, "Validation checks"), definitionList(shown.offer.validation.commands, "No checks configured"),
      managedRunDetails(shown.offer, "confirm-" + card.id, false));
    for (const [key, label] of [["in_scope", "In scope"], ["out_of_scope", "Out of scope"]]) {
      const items = shown.definition.scope?.[key];
      if (items?.length) dialog.append(el("strong", null, label), definitionList(items, ""));
    }
    if (shown.offer.activation_terms) dialog.append(el("p", "hint", shown.offer.activation_terms));
    const delivery = deliveryTerms(shown.offer);
    if (delivery) dialog.append(delivery);
    for (const [role, permission] of Object.entries(shown.offer.permissions || {})) dialog.append(el("p", "hint", role + ": " + permission));
    if (shown.offer.unattended) dialog.append(el("p", "hint", "Retry limits: " + JSON.stringify(shown.offer.unattended)));
    const minutes = shown.offer.budget?.max_minutes;
    dialog.append(el("p", null, minutes == null ? "Provider time cap: none specified" : "Provider time cap: " + minutes + " minutes"));
    const close = el("button", "ghost", intent ? "Cancel" : "Close");
    close.onclick = () => dialog.close();
    dialog.append(close);
    if (intent) {
      const confirm = el("button", "primary", label);
      dialog.append(el("p", null, queueReview ? (queue?.serial_run === "staged" ? "Keep this task’s queue position. Choose Start queue after all waiting tasks are approved." : "Keep this task’s queue position and run when eligible under the existing queue rules.")
        : intent === "queue" ? "Run when eligible, including immediately if the queue is idle." : "Start this task under the displayed terms."), confirm);
      confirm.onclick = async () => {
        confirm.disabled = true;
        try {
          const request = shown.approval_request;
          const result = await api(queueReview ? "/api/tasks/" + card.id + "/approval/decide" : endpoint + "approve",
            {method: "POST", body: JSON.stringify(queueReview
              ? {request_id: request.id, action: request.action, gate_id: request.gate_id,
                 binding: request.binding_token, decision: "approve"}
              : {...terms, review_token: shown.review_token})});
          dialog.close(); say(result.message || result.queue?.message || result.kickoff?.message || "Execution approval recorded."); await load();
        } catch (error) {
          dialog.querySelector(".error")?.remove();
          dialog.append(el("p", "error", error.message));
          confirm.disabled = false;
        }
      };
    }
    dialog.addEventListener("close", () => dialog.remove(), {once:true});
    document.body.append(dialog); dialog.showModal();
  } catch (error) {
    say(error.message, "error");
    if (intent === "queue_review") { queueReviewErrors.set(card.id, error.message); await load(); renderQueue(); }
    else if (intent) openPrepare(card.id);
  }
  finally { button.disabled = false; }
}

document.getElementById("exec-queue-advance").addEventListener("click", (event) =>
  queueCall("advance", {}, event.currentTarget));
document.getElementById("exec-queue-checkpoints").addEventListener("click", (event) =>
  queueCall("checkpoints", { allow: event.currentTarget.dataset.allow === "true" }, event.currentTarget));
document.getElementById("exec-queue-retry").addEventListener("click", (event) =>
  queueCall("decide", { decision: "retry", task_id: queue.paused.task_id }, event.currentTarget));
document.getElementById("exec-queue-skip").addEventListener("click", (event) =>
  queueCall("decide", { decision: "skip", task_id: queue.paused.task_id }, event.currentTarget));
document.getElementById("exec-queue-continue").addEventListener("click", async (event) => {
  const paused = queue?.paused;
  if (!paused || environmentChecks.has(paused.task_id)) return;
  const control = event.currentTarget;
  environmentChecks.add(paused.task_id);
  control.textContent = "Investigating…";
  try {
    await queueCall("decide", { decision: "continue", task_id: paused.task_id }, control);
  } finally {
    environmentChecks.delete(paused.task_id);
    renderQueue();
  }
});
document.getElementById("exec-queue-stop").addEventListener("click", (event) =>
  queueCall("decide", { decision: "stop", task_id: queue.paused.task_id }, event.currentTarget));

/* ---- editor ---- */

function linksToText(links) {
  return (links || []).map((link) => (link.label && link.label !== link.target ? link.label + " | " : "") + link.target).join("\n");
}

function textToLinks(text) {
  return text
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const cut = line.lastIndexOf("|");
      const label = cut > 0 ? line.slice(0, cut).trim() : "";
      const target = cut > 0 ? line.slice(cut + 1).trim() : line;
      const external = /^https?:\/\//i.test(target);
      return { label: label || target, target, kind: external ? "pr" : "evidence" };
    });
}

function openEditor(card) {
  if (!card) return; // Task creation belongs to the existing chat integration.
  editing = { mode: "edit", card };
  const board = card ? card.board : null;
  document.getElementById("editor-title").textContent = "Edit " + card.display;
  document.getElementById("editor-hint").textContent = "Title, status and details are saved on the ticket with a history entry. Authorization, blocker, approvals, review, routing and acceptance are not changed here. DONE comes only from gated completion and CANCELLED only from Cancel.";
  document.getElementById("editor-note").textContent = "Leave a board field empty to record it as unknown.";

  const title = document.getElementById("f-title");
  title.value = card ? card.title : "";
  title.disabled = false;
  title.required = true;
  const titleNote = document.getElementById("f-title-note");
  const original = card && (card.original_title || (card.board.display_title ? card.ticket_title : null));
  titleNote.hidden = !original;
  // The ticket title is edited in place; the first title is kept on the ticket and in its history.
  if (original) titleNote.textContent = "Original title: \u201c" + original + "\u201d (kept in the ticket history).";

  const status = document.getElementById("f-status");
  status.replaceChildren();
  const storedStatus = card?.canonical_status || card?.status || "BACKLOG";
  const statuses = !card ? ["BACKLOG"]
    : (STATUSES.includes(storedStatus) ? [] : [storedStatus]).concat(STATUSES);
  statuses.forEach((name) => {
    const option = document.createElement("option");
    option.value = name;
    option.textContent = name;
    option.selected = name === storedStatus;
    status.append(option);
  });
  status.disabled = !card;
  document.getElementById("f-details").value = card ? card.details || "" : "";

  const stage = document.getElementById("f-stage");
  stage.replaceChildren();
  STAGES.forEach((name) => {
    const option = document.createElement("option");
    option.value = name;
    option.textContent = stageLabel(name);
    option.selected = board ? name === board.stage : name === "Next";
    stage.append(option);
  });
  stage.disabled = !card;

  document.getElementById("f-owner").value = board && !isUnknown(board.owner) ? board.owner : "";
  document.getElementById("f-next").value = board && !isUnknown(board.next_action) ? board.next_action : "";
  document.getElementById("f-gate").value = board && !isUnknown(board.gate) ? board.gate : "";
  document.getElementById("f-gate").disabled = false;
  document.getElementById("f-notes").value = board ? board.notes || "" : "";
  const linksField = document.getElementById("f-links");
  linksField.value = board ? linksToText(board.links) : "";
  linksField.disabled = !card;
  document.getElementById("f-verified").checked = Boolean(board && board.verification === "verified");
  document.getElementById("f-verified").disabled = !card;
  errorEl.hidden = true;
  dialog.showModal();
  (card ? document.getElementById("f-next") : title).focus();
}

async function save() {
  const button = document.getElementById("editor-save");
  button.disabled = true;
  errorEl.hidden = true;
  try {
    const card = editing.card;
    const body = {
      expected_revision: card.board.revision,
      stage: document.getElementById("f-stage").value,
      owner: document.getElementById("f-owner").value.trim() || UNKNOWN,
      next_action: document.getElementById("f-next").value.trim() || UNKNOWN,
      gate: document.getElementById("f-gate").value.trim() || UNKNOWN,
      notes: document.getElementById("f-notes").value,
      links: textToLinks(document.getElementById("f-links").value),
    };
    // The stored audit value is sent only when the checkbox changed it, so a save never erases it.
    const checked = document.getElementById("f-verified").checked;
    if (checked !== (card.board.verification === "verified")) body.verification = checked ? "verified" : UNKNOWN;
    // Canonical fields are sent only when changed, so an untouched field is never rewritten.
    const title = document.getElementById("f-title").value.trim();
    if (title !== card.title) body.title = title;
    const details = document.getElementById("f-details").value.trim();
    if (details !== (card.details || "")) body.details = details;
    const status = document.getElementById("f-status").value;
    if (status !== card.status) body.status = status;
    const result = await api("/api/tasks/" + card.id, { method: "PATCH", body: JSON.stringify(body) });
    dialog.close();
    replace(result.card);
    say("Saved " + card.display + " (revision " + result.card.board.revision + ").");
  } catch (error) {
    errorEl.hidden = false;
    errorEl.textContent = error.message;
    if (error.payload && error.payload.stale) {
      errorEl.textContent += " The board has been refreshed behind this dialog.";
      await load();
    }
  } finally {
    button.disabled = false;
  }
}


document.getElementById("editor-save").addEventListener("click", save);
document.getElementById("editor-cancel").addEventListener("click", () => dialog.close());
document.getElementById("show-archived").addEventListener("click", () => { showArchived = !showArchived; render(); });

/* ---- assisted first-run setup ---- */
const setupDialog = document.getElementById("setup-wizard");
let setupCodexOnly = false;
let setupClaudeOnly = false;
let setupDismissed = false;
let setupSaving = false;
const setupLabels = { codex: "Codex CLI", claude: "Claude Code CLI", codex_connection: "Harmony connection to Codex", harmony_setup_skill: "$harmony-setup skill" };
// The two primary rows. Installed (CLI on PATH) is not Connected: Connected needs
// a CLI-reported signed-in session, which default checks deliberately do not probe.
const setupProviders = [
  { id: "codex", name: "Codex", action: ["Install Codex", "https://developers.openai.com/codex/cli/"] },
  { id: "claude", name: "Claude Code", action: ["Connect Claude Code", "https://code.claude.com/docs/en/quickstart"] },
];
/* Five manual steps, using the real views and isolated current-renderer card samples. */
const tourDialog = document.getElementById("product-tour");
const tourSteps = [
  { title: "Better Together", copy: "", diagram: true },
  { title: "Tasks", copy: "Create tasks in your coding agent’s CLI or app. Harmony groups them by repository so you can follow progress, review results and approve managed runs here. Preview the task stages below." },
  { title: "Observability", copy: "Example usage for the same task and run: processed tokens, model activity and cache reuse. These illustrative values never enter your real metrics." },
  { title: "Inspect", copy: "Inspect opens a task’s execution report. This bundled example shows the entry point without opening one of your tasks." },
  { title: "Engineering Execution Report", copy: "Example adapted from a completed run: execution history, results, verification evidence and recorded usage/timing, including planning, implementation, review and correction. Real reports offer log ZIP downloads." },
];
let tourStep = 0;
let tourPreference = null;
let tourSetupVerified = false;
let tourSaving = false;
let tourSessionActive = false;
let tourReturn = null;

function updateTourOffer() {
  const eligible = tourSetupVerified && tourPreference === "not_started" && !tourDialog.open;
  document.getElementById("tour-offer").hidden = !eligible;
  document.getElementById("setup-tour-start").hidden = !eligible;
}

async function loadTourPreference() {
  try {
    const response = await api("/api/tour");
    tourPreference = response.status;
    if (response.first_launch && !tourDialog.open && !tourSaving) {
      const saved = await api("/api/tour", {method: "POST", body: JSON.stringify({status: "started"})});
      tourPreference = saved.status;
      if (saved.claimed && !tourDialog.open && !tourSaving) openTour();
    }
    updateTourOffer();
  } catch (_) { /* Replay remains available; an unknown preference never forces an invitation. */ }
}

let tourDemoFixtures = null;
let tourFixturesLoad = null;
let tourDemoStage = 0;
function loadTourFixtures() {
  if (tourDemoFixtures) return Promise.resolve(tourDemoFixtures);
  if (!tourFixturesLoad) tourFixturesLoad = api("/tour-card-fixtures.json")
    .then(fixtures => {
      if (!fixtures.report_example) throw Error("Bundled example report is missing");
      tourDemoFixtures = fixtures;
      return fixtures;
    }).finally(() => { tourFixturesLoad = null; });
  return tourFixturesLoad;
}
// Keep normal example report disclosures usable in the same final tour step.
// All real task controls remain outside the allowed interaction surface.
function setTourReportInteractive(active) {
  if (tourDialog.hasAttribute("data-example-interactive") === active) return;
  tourDialog.toggleAttribute("data-example-interactive", active);
  tourDialog.close();
  if (active) tourDialog.show(); else tourDialog.showModal();
}
function exampleSummary(node) {
  const summary = node?.closest?.("#tour-example summary");
  return summary || null;
}
["click", "keydown"].forEach(type => document.addEventListener(type, event => {
  if (!tourDialog.open || !tourDialog.hasAttribute("data-example-interactive")) return;
  if (tourDialog.contains(event.target) || exampleSummary(event.target)) return;
  if (type === "keydown" && (event.metaKey || event.ctrlKey)) return;
  if (type === "keydown" && ["PageDown", "PageUp", "ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
  event.preventDefault(); event.stopImmediatePropagation();
}, true));

function renderTourExample(report) {
  const example = tourDemoFixtures.report_example;
  const box = document.getElementById("tour-example");
  box.hidden = false;
  document.getElementById("tour-example-title").textContent = report ? "Example report" : tourStep === 2 ? "Example · Observability" : "Example task";
  document.getElementById("panel-observability").hidden = true;
  document.getElementById("tour-example-overview").hidden = report;
  document.getElementById("tour-example-report").hidden = !report;
  if (report) {
    document.getElementById("tour-example-report").replaceChildren(
      renderExecutionReport(example.report, example.view, example.card, {example: true}));
  } else {
    const overview = document.getElementById("tour-example-overview");
    renderOverview(overview, {id: example.card.id, title: example.card.title, reason: "completed",
      card: example.card, view: example.view}, [], true);
    // A visual entry point only: never give a sample identity a real Inspect route.
    const link = overview.querySelector(".inspect-link");
    const button = el("button", "ghost small inspect-link", "Inspect example ›");
    button.type = "button"; button.disabled = true;
    link.replaceWith(button);
  }
}

// Clone the real renderer's complete DOM, dropping every attached event listener.
// Samples never enter `cards`, `#lanes`, the editor, or any lifecycle API.
function renderDemoCard(card) {
  const node = renderCard(card).cloneNode(true);
  node.tabIndex = -1;
  node.querySelectorAll("button, select").forEach(control => { control.disabled = true; });
  node.querySelectorAll("a").forEach(link => {
    link.removeAttribute("href"); link.removeAttribute("data-inspect");
    link.setAttribute("aria-disabled", "true"); link.tabIndex = -1;
  });
  return node;
}

function renderTourDemo() {
  const frame = tourDemoFixtures.report_example.stage_previews[tourDemoStage];
  const card = frame.card;
  document.getElementById("tour-demo-summary").textContent = frame.guidance;
  document.querySelectorAll("#tour-demo-controls button").forEach((b,i) => b.setAttribute("aria-pressed", String(i === tourDemoStage)));
  const lanes = document.getElementById("tour-demo-lanes");
  lanes.replaceChildren();
  STAGES.forEach(stage => {
    const lane = el("section", "lane"); lane.dataset.demoStage = stageLabel(stage); lane.dataset.stage = stage;
    const mine = card.board.stage === stage ? [card] : [];
    const heading = el("h2", null, stageLabel(stage)); heading.append(el("span", "count", mine.length));
    const body = el("div", "lane-body"); mine.forEach(c => body.append(renderDemoCard(c)));
    const head = el("div", "lane-head"); head.append(heading);
    lane.append(head, body); lanes.append(lane);
  });
}

document.querySelectorAll("#tour-demo-controls button").forEach((button, stage) => {
  button.addEventListener("click", () => {
    if (!tourDialog.open || tourStep !== 1 || !tourDemoFixtures) return;
    tourDemoStage = stage;
    renderTourDemo();
    positionTour(true);
  });
});

// Defense in depth for native defaults, path copying and future renderer controls.
["click", "change", "submit", "keydown"].forEach(type => document.getElementById("tour-demo").addEventListener(type, event => {
  event.preventDefault(); event.stopImmediatePropagation();
}, true));

let tourRenderVersion = 0;
let tourTarget = null;
let tourPositionFrame = null;
let tourRevealTarget = false;
function clearTourTarget() {
  tourTarget?.classList.remove("tour-target");
  tourTarget = null;
}

function tourAnchor() {
  if (tourStep === 1) {
    const card = document.querySelector('#tour-demo .card[data-id="9101"]');
    return card || document.getElementById("tour-demo");
  }
  if (tourStep === 2) return document.querySelector("#tour-example .usage") || document.getElementById("tour-example");
  if (tourStep === 3) return document.querySelector("#tour-example .inspect-link") || document.getElementById("tour-example");
  if (tourStep === 4) return document.querySelector("#tour-example .report-heading") || document.getElementById("tour-example");
  return document.getElementById("overview");
}

function positionTour(scroll = false) {
  if (!tourDialog.open || tourStep === 0) return;
  let target = tourAnchor();
  if (!target || target.closest("[hidden]")) {
    clearTourTarget();
    const d = tourDialog.getBoundingClientRect();
    tourDialog.style.left = Math.max(12, Math.min(d.left, window.innerWidth - d.width - 12)) + "px";
    tourDialog.style.top = Math.max(12, Math.min(d.top, window.innerHeight - d.height - 12)) + "px";
    return;
  }
  // A single complete run/usage row stays legible beside a narrow-screen tooltip.
  const narrow = window.innerWidth <= 600;
  if (target.classList.contains("execution-history")) target = target.querySelector(".execution-entry:has(.execution-narrative)") || target.querySelector(".execution-entry") || target;
  if (narrow) target = target.querySelector(".usage-row") || target;
  if (target.classList.contains("execution-entry") && target.getBoundingClientRect().height + tourDialog.getBoundingClientRect().height + 40 > window.innerHeight) {
    target = target.querySelector(".execution-heading") || target;
  }
  if (target !== tourTarget) {
    clearTourTarget(); tourTarget = target; target.classList.add("tour-target");
  }
  const before = target.getBoundingClientRect();
  if (scroll && narrow && tourStep === 1) {
    target.scrollIntoView?.({block: "start", behavior: "instant"});
    if (before.height > 0) window.scrollBy({top: target.getBoundingClientRect().top - 12, behavior: "instant"});
  } else if (scroll && (before.top < 12 || before.bottom > window.innerHeight - 12)) {
    target.scrollIntoView?.({block: "start", behavior: "instant"});
    // Keep nearby headings in view when the target needs scrolling.
    if (typeof window.scrollBy === "function" && before.height > 0) window.scrollBy({top: -100, behavior: "instant"});
  }
  let r = target.getBoundingClientRect();
  const d = tourDialog.getBoundingClientRect();
  const gap = 14, edge = 12, w = window.innerWidth, h = window.innerHeight;
  // At the document end, the heading-context offset can pull the bottom of
  // a workflow stage out of view. Reveal its full content before placement.
  if (scroll && tourStep === 4 && r.height <= h - 2 * edge) {
    const delta = r.bottom > h - edge ? r.bottom - h + edge : r.top < edge ? r.top - edge : 0;
    if (delta) { window.scrollBy?.({top: delta, behavior: "instant"}); r = target.getBoundingClientRect(); }
  }
  // A newly selected run may fit beside its tooltip vertically, but start too
  // low in the viewport. Reveal both instead of covering the recorded work.
  if (scroll && tourStep === 4 && r.height + d.height + gap + 2 * edge <= h
      && r.bottom + gap + d.height > h - edge && r.top - gap - d.height < edge) {
    window.scrollBy?.({top: r.top - edge, behavior: "instant"});
    r = target.getBoundingClientRect();
  }
  // On narrow screens a whole card and guide may exceed one viewport.
  // Keep the guide in a reserved gap after the card, so scrolling reveals
  // the full card without a floating panel covering any of its contents.
  const cardFlow = tourStep === 1 && (narrow || (w - r.right < d.width + gap + edge && r.left < d.width + gap + edge));
  tourDialog.toggleAttribute("data-card-flow", cardFlow);
  if (cardFlow) {
    let space = target.nextElementSibling;
    if (!space?.classList.contains("tour-card-space")) { space = el("div", "tour-card-space"); space.setAttribute("aria-hidden", "true"); target.after(space); }
    space.style.height = (d.height + gap + 2 * edge) + "px";
    if (scroll) { window.scrollBy?.({top: r.bottom + gap + d.height + edge - h, behavior: "instant"}); r = target.getBoundingClientRect(); }
    tourDialog.style.left = Math.max(edge, Math.min(r.left, w - d.width - edge)) + "px";
    tourDialog.style.top = (r.bottom + window.scrollY + gap) + "px";
    return;
  }
  if (tourStep === 1) document.querySelectorAll("#tour-demo .tour-card-space").forEach(space => space.remove());
  let left, top;
  if (!narrow && w - r.right >= d.width + gap + edge) {
    left = r.right + gap; top = r.top;
  } else if (!narrow && r.left >= d.width + gap + edge) {
    left = r.left - d.width - gap; top = r.top;
  } else {
    left = r.left;
    top = r.bottom + gap + d.height <= h - edge ? r.bottom + gap
      : r.top - gap - d.height >= edge ? r.top - gap - d.height : h - d.height - edge;
  }
  tourDialog.style.left = Math.max(edge, Math.min(left, w - d.width - edge)) + "px";
  tourDialog.style.top = Math.max(edge, Math.min(top, h - d.height - edge)) + "px";
}

function scheduleTourPosition(event) {
  if (!tourDialog.open || tourStep === 0 || tourPositionFrame !== null) return;
  if (event?.type === "resize") tourRevealTarget = true;
  tourPositionFrame = requestAnimationFrame(() => {
    tourPositionFrame = null; const reveal = tourRevealTarget; tourRevealTarget = false; positionTour(reveal);
  });
}
window.addEventListener("resize", scheduleTourPosition);
window.addEventListener("scroll", scheduleTourPosition, {passive: true});
// Reacquire the real element after existing live refresh replaces its contents.
const tourObserver = new MutationObserver(scheduleTourPosition);
["lanes", "overview", "inspect-body", "quota"].forEach(id => tourObserver.observe(document.getElementById(id), {childList: true, subtree: true}));
if (typeof ResizeObserver !== "undefined") new ResizeObserver(scheduleTourPosition).observe(tourDialog);

async function renderTour() {
  const version = ++tourRenderVersion, stepIndex = tourStep, step = tourSteps[stepIndex];
  clearTourTarget();
  setTourReportInteractive(stepIndex === 4);
  document.getElementById("tour-example").hidden = true;
  document.getElementById("tour-demo").hidden = stepIndex !== 1;
  document.getElementById("tour-demo-controls").hidden = stepIndex !== 1;
  document.body.classList.toggle("tour-demo-active", stepIndex === 1);
  tourDialog.removeAttribute("data-card-flow");
  tourDialog.toggleAttribute("data-contextual", stepIndex > 0);
  tourDialog.style.removeProperty("left"); tourDialog.style.removeProperty("top");
  document.getElementById("tour-title").textContent = step.title;
  document.getElementById("tour-copy").textContent = step.copy;
  document.getElementById("tour-copy").hidden = !step.copy;
  document.getElementById("tour-loading").hidden = true;
  document.getElementById("tour-count").textContent = (stepIndex + 1) + " of " + tourSteps.length;
  document.getElementById("tour-workflow").hidden = !step.diagram;
  document.getElementById("tour-caption").hidden = stepIndex > 0;
  document.getElementById("tour-back").disabled = stepIndex === 0;
  document.getElementById("tour-next").hidden = stepIndex === tourSteps.length - 1;
  const finish = document.getElementById("tour-finish");
  const alternative = document.getElementById("tour-alternative");
  alternative.hidden = true;
  finish.hidden = stepIndex !== tourSteps.length - 1;
  if (!finish.hidden) {
    finish.textContent = "Checking connections…";
    finish.disabled = true;
    api("/api/setup?check_auth=1").then(response => {
      if (version !== tourRenderVersion) return;
      const check = id => response.checks.find(item => item.id === id);
      const missing = setupProviders.filter(provider =>
        setupProviderStatus(provider, check, response.authentication?.[provider.id])[0] !== "ok");
      const primary = missing.length === setupProviders.length ? missing.shift() : null;
      finish.textContent = primary ? "Connect " + primary.name : "Go to Tasks";
      finish.dataset.destination = primary?.id || "tasks";
      if (missing.length) {
        alternative.textContent = "Connect " + missing[0].name;
        alternative.dataset.destination = missing[0].id;
        alternative.hidden = false;
      }
    }).catch(() => {
      if (version !== tourRenderVersion) return;
      finish.textContent = "Open provider settings";
      finish.dataset.destination = "settings";
    }).finally(() => { if (version === tourRenderVersion) finish.disabled = false; });
  }
  [...document.querySelectorAll("#tour-progress li")].forEach((dot, i) => {
    dot.setAttribute("aria-label", (i + 1) + ": " + tourSteps[i].title);
    if (i === stepIndex) dot.setAttribute("aria-current", "step"); else dot.removeAttribute("aria-current");
  });
  document.getElementById("tour-title").focus({preventScroll: true});
  if (stepIndex === 0) return;
  const current = () => version === tourRenderVersion && tourDialog.open;
  const loading = document.getElementById("tour-loading");
  loading.textContent = "Loading " + step.title + "…";
  loading.hidden = false;
  positionTour();
  try {
    if (stepIndex === 1) {
      // Switch immediately. The live board must not block the independent sample.
      showTab("kanban", {refresh: false});
      await loadTourFixtures();
      if (!current()) return;
      renderTourDemo();
    }
    else {
      showTab("observability", {refresh: false});
      await loadTourFixtures();
      if (!current()) return;
      renderTourExample(stepIndex === 4);
    }
  } catch (_) {
    if (!current()) return;
    document.getElementById("tour-copy").textContent = "This view could not be loaded. You can explore it later from Companion, or continue the tour.";
  }
  if (!current()) return;
  loading.hidden = true;
  positionTour(true);
  document.getElementById("tour-title").focus({preventScroll: true});
}

function openTour(event) {
  if (tourSaving || tourDialog.open) return;
  tourSessionActive = true;
  document.body.classList.add("tour-active");
  tourStep = 0;
  tourDemoStage = 0;
  tourReturn = {hash: location.hash, scroll: window.scrollY, inspectFrom, inspectReturnScroll};
  // Setup and Tour are separate dialogs; replay does not change setup state.
  if (setupDialog.open) setupDialog.close();
  tourDialog.showModal();
  updateTourOffer();
  renderTour();
}

async function dismissTour(status) {
  if (tourSaving) return;
  tourSaving = true;
  tourSessionActive = false;
  document.body.classList.remove("tour-active");
  ++tourRenderVersion; // Late fixture/report reads cannot re-enter a tour view.
  clearTourTarget();
  document.getElementById("tour-demo").hidden = true;
  document.getElementById("tour-demo-lanes").replaceChildren();
  document.getElementById("tour-demo-controls").hidden = true;
  document.body.classList.remove("tour-demo-active");
  document.getElementById("tour-example").hidden = true;
  document.getElementById("tour-example-overview").replaceChildren();
  document.getElementById("tour-example-report").replaceChildren();
  document.getElementById("tour-loading").hidden = true;
  tourPreference = status; // Respect this session's choice even if saving fails.
  tourDialog.close();
  tourDialog.removeAttribute("data-example-interactive");
  tourDialog.removeAttribute("data-card-flow");
  tourDialog.removeAttribute("data-contextual");
  tourDialog.style.removeProperty("left"); tourDialog.style.removeProperty("top");
  updateTourOffer();
  // Never write a sample selection. Restore the original route and Inspect return
  // context; normal live reads resume independently of the bundled tour.
  const previous = tourReturn;
  tourReturn = null;
  inspectFrom = previous?.inspectFrom ?? null;
  inspectReturnScroll = previous?.inspectReturnScroll ?? 0;
  history.replaceState(null, "", previous?.hash || "#observability");
  const restored = Promise.resolve(route());
  window.scrollTo?.({top: 0, left: 0, behavior: "instant"});
  try {
    const saved = await api("/api/tour", {method: "POST", body: JSON.stringify({status})});
    tourPreference = saved.status;
  } catch (_) {
    const notice = document.getElementById("tour-notice");
    notice.textContent = "Your tour choice could not be saved. You can replay the tour from Tour.";
    notice.hidden = false;
  } finally {
    // Restoring live data must not hold the tour closed while history loads.
    restored.catch(() => {});
    tourSaving = false;
    updateTourOffer();
    window.scrollTo?.({top: previous?.scroll || 0, left: 0, behavior: "instant"});
    document.getElementById("tour-open").focus({preventScroll: true});
  }
}
// Also handle a native/programmatic close without duplicating Finish/dismissal saves.
tourDialog.addEventListener("close", () => {
  if (tourSessionActive && !tourDialog.open) dismissTour("skipped");
});

document.getElementById("tour-open").addEventListener("click", openTour);
document.getElementById("tour-start").addEventListener("click", openTour);
document.getElementById("setup-tour-start").addEventListener("click", openTour);
document.getElementById("tour-not-now").addEventListener("click", () => dismissTour("skipped"));
document.getElementById("tour-close").addEventListener("click", () => dismissTour("skipped"));
async function finishTour(event) {
  if (tourSaving) return;
  const destination = event.currentTarget.dataset.destination;
  await dismissTour("completed");
  if (destination === "tasks") {
    showTab("kanban");
    document.getElementById("tab-kanban").focus();
  } else {
    document.getElementById("setup-troubleshooting").open = false;
    setupDialog.dataset.connectProvider = destination;
    await loadSetup(true);
    const row = document.querySelector('#setup-checks [data-provider="' + destination + '"]');
    row?.querySelector("a")?.focus();
  }
}
document.getElementById("tour-finish").addEventListener("click", finishTour);
document.getElementById("tour-alternative").addEventListener("click", finishTour);
document.getElementById("tour-back").addEventListener("click", () => { if (tourStep > 0) { tourStep--; renderTour(); } });
document.getElementById("tour-next").addEventListener("click", () => { if (tourStep < tourSteps.length - 1) { tourStep++; renderTour(); } });
tourDialog.addEventListener("cancel", event => { event.preventDefault(); dismissTour("skipped"); });
document.addEventListener("keydown", event => {
  if (!tourDialog.open || (!tourDialog.contains(event.target) && !exampleSummary(event.target))) return;
  if (event.key === "Tab") {
    const buttons = [...tourDialog.querySelectorAll("button, a[href]")].filter(button => !button.disabled && !button.hidden && !button.closest("[hidden]"));
    if (tourDialog.hasAttribute("data-example-interactive")) {
      buttons.push(...[...document.querySelectorAll("#tour-example summary")].filter(summary => {
        for (let p = summary.parentElement; p && p.id !== "tour-example"; p = p.parentElement) {
          if (p.hidden || (p.tagName === "DETAILS" && !p.open && p.firstElementChild !== summary)) return false;
        }
        return true;
      }));
    }
    const index = buttons.indexOf(document.activeElement);
    if (event.shiftKey && index <= 0) {
      event.preventDefault(); buttons.at(-1).focus();
    } else if (!event.shiftKey && (index < 0 || index === buttons.length - 1)) {
      event.preventDefault(); buttons[0].focus();
    }
    return;
  }
  if (event.key === "Escape") {
    event.preventDefault(); event.stopImmediatePropagation(); dismissTour("skipped");
  } else if (tourDialog.contains(event.target) && (event.key === "ArrowRight" || event.key === "ArrowLeft")) {
    event.preventDefault(); event.stopPropagation();
    document.getElementById(event.key === "ArrowRight" ? "tour-next" : "tour-back").click();
  }
});

let setupResponseKey = null;
let projectsRevision = null;
let projectsKey = null;
let projectsBusy = false;
let projectsLoading = null;
let knownProjects = [];
let removedProjectPaths = new Set();
let guidedProject = null;
let managedGuideDismissed = false;
try { managedGuideDismissed = localStorage.getItem("harmony.managed-guide-dismissed") === "true"; } catch (_) {}

function renderProjectDiscovery() {
  const banner = document.getElementById("project-discovery");
  const discovered = knownProjects.filter(project => project.chosen === false);
  banner.hidden = discovered.length === 0;
  document.getElementById("project-discovery-list").replaceChildren(...discovered.map(project => {
    const row = el("div", "project-discovery-row");
    row.dataset.project = project.path;
    row.append(el("strong", null, "New project detected · " + project.name),
      el("p", "hint", "Try Managed to see Harmony implement, validate and review a small task. Track only follows your CLI work."));
    const actions = el("div", "card-actions");
    for (const [mode, label, style] of [["managed", "Try Managed", "primary small"],
      ["track", "Track only", "ghost small"], ["off", "Not now", "ghost small"]]) {
      const control = el("button", style, label);
      control.type = "button";
      control.dataset.mode = mode;
      control.addEventListener("click", async () => {
        if (await saveProject(project, mode, false)) {
          if (mode === "managed") {
            guidedProject = project.path;
            renderManagedGuide();
            if (!document.getElementById("managed-project-guide").hidden) await loadSetup(true);
          }
        }
      });
      actions.append(control);
    }
    row.append(actions);
    return row;
  }));
}

function renderManagedGuide() {
  const guide = document.getElementById("managed-project-guide");
  if (cards.length && !managedGuideDismissed) {
    managedGuideDismissed = true;
    try { localStorage.setItem("harmony.managed-guide-dismissed", "true"); } catch (_) {}
  }
  const project = knownProjects.find(project => project.path === guidedProject && project.mode === "managed")
    || knownProjects.find(project => project.mode === "managed");
  guide.hidden = managedGuideDismissed || boardContentKey === null || !project;
  if (guide.hidden) return;
  guidedProject = project.path;
  document.getElementById("managed-guide-title").textContent = "Start your first managed workflow in " + project.name;
  document.getElementById("managed-guide-steps").replaceChildren(
    el("li", null, "Select providers below. One provider handles all workflow roles; both use Claude and Codex together."),
    el("li", null, project.execution_configured
      ? "Project execution settings are present. Each task checks its own readiness before starting."
      : "Harmony detects project checks automatically. Your coding agent can propose missing checks during task preparation."),
    el("li", null, "Create your first task in the Codex CLI. Then review its scope and checks in Harmony and use Start to approve the managed run."));
  document.getElementById("managed-guide-cli-location").textContent = "Open a terminal in " + project.path + ", run codex, and paste this prompt:";
  document.getElementById("managed-guide-prompt").textContent = "Help me define my first small Harmony task for " + project.path + ". Ask what I want to build or fix, agree the scope and acceptance criteria with me, then create the task through the connected Harmony tools. Do not implement or start a managed run yet.";
}

document.getElementById("managed-guide-tasks").addEventListener("click", () => {
  document.getElementById("managed-guide-cli").hidden = false;
});
document.getElementById("managed-guide-copy").addEventListener("click", async () => {
  const result = document.getElementById("managed-guide-copy-result");
  try {
    await navigator.clipboard.writeText(document.getElementById("managed-guide-prompt").textContent);
    result.textContent = "Copied. Paste into the Codex CLI.";
  } catch (_) { result.textContent = "Select and copy the prompt above, then paste it into the Codex CLI."; }
});
document.getElementById("managed-guide-dismiss").addEventListener("click", () => {
  managedGuideDismissed = true;
  try { localStorage.setItem("harmony.managed-guide-dismissed", "true"); } catch (_) {}
  renderManagedGuide();
});

function renderProjects(response, force = false) {
  const list = document.getElementById("settings-projects");
  const key = JSON.stringify(response);
  if (!force && (key === projectsKey || list.contains(document.activeElement)
      || document.getElementById("project-discovery").contains(document.activeElement))) return;
  projectsKey = key;
  if (setupDialog.open && document.getElementById("setup-troubleshooting").open) loadCodexToolConsent();
  projectsRevision = response.revision;
  knownProjects = response.projects;
  renderProjectDiscovery();
  renderManagedGuide();
  const removed = response.removed || [];
  removedProjectPaths = new Set(removed.map(project => project.path));
  render();
  document.getElementById("settings-removed-projects").hidden = removed.length === 0;
  document.getElementById("settings-removed-projects-list").replaceChildren(...removed.map(project => {
    const row = el("div", "settings-project-heading");
    const restore = el("button", "ghost small", "Restore");
    restore.type = "button";
    restore.addEventListener("click", () => removeProject(project, false));
    row.append(el("span", null, project.name), restore);
    return row;
  }));
  const newlyDetected = response.projects.filter(project => project.mode === "off" && project.chosen === false).length;
  document.getElementById("setup-open").textContent = newlyDetected ? "Settings · " + newlyDetected + " new" : "Settings";
  list.replaceChildren(...response.projects.map(project => {
    const row = el("div", "settings-project");
    row.dataset.project = project.path;
    const heading = el("div", "settings-project-heading");
    const name = el("strong", null, project.name);
    name.title = project.path;
    const controls = el("div", "settings-project-controls");
    const select = el("select");
    select.setAttribute("aria-label", project.name + " mode");
    for (const [value, label] of [["off", "Off"], ["track", "Track only"], ["managed", "Managed"]]) {
      const option = el("option", null, label);
      option.value = value;
      select.append(option);
    }
    select.value = project.mode;
    select.disabled = projectsBusy;
    select.addEventListener("change", () => saveProject(project, select.value, project.paused));
    controls.append(select);
    if (project.chosen === false) {
      const tryManaged = el("button", "primary small", "Try Managed");
      tryManaged.type = "button";
      tryManaged.dataset.action = "try-managed";
      tryManaged.addEventListener("click", () => saveProject(project, "managed", false));
      controls.append(tryManaged);
    }
    if (project.mode === "managed") {
      const pause = el("button", "ghost small", project.paused ? "Resume" : "Pause");
      pause.type = "button";
      pause.addEventListener("click", () => saveProject(project, "managed", !project.paused));
      pause.setAttribute("aria-label", (project.paused ? "Resume " : "Pause ") + project.name + " managed workflows");
      pause.disabled = projectsBusy;
      controls.append(pause);
    }
    const remove = el("button", "ghost small", "Remove");
    remove.type = "button";
    remove.setAttribute("aria-label", "Remove " + project.name + " from Settings");
    remove.addEventListener("click", () => removeProject(project, true));
    controls.append(remove);
    heading.append(name, controls);
    const description = project.mode === "off"
      ? "Off: no automatic CLI tracking or managed workflows for this project."
      : project.mode === "track" ? "Track only: follow CLI work and record available task and token data."
      : "Managed: run tasks through Harmony’s managed workflow. Implements, validates, reviews and corrects changes.";
    row.append(heading, el("p", "hint project-mode-description", description));
    const status = project.mode !== "managed" ? null
      : project.paused ? "Managed workflows paused · tracking continues"
      : project.setup?.state === "question" ? "Validation checks will be prepared with the task"
      : project.setup?.state === "error" ? project.setup.message
      : response.provider_problem ? response.provider_problem
      : !project.execution_configured ? "Managed setup needs attention"
      : null;
    if (status) row.append(el("p", "hint", status));
    const migration = project.setup?.state === "migration";
    if (project.mode === "managed" && migration) row.append(el("p", "hint", project.setup.message));
    if (project.mode === "managed" && project.setup?.state !== "question"
        && (!project.execution_configured || migration || ["detected", "error"].includes(project.setup?.state))) {
      const retry = el("button", "ghost small", migration ? "Update project checks" : "Set up project checks");
      retry.type = "button";
      retry.dataset.action = "retry-setup";
      retry.disabled = projectsBusy;
      retry.addEventListener("click", () => saveProject(project, "managed", project.paused, {setup_retry: true}));
      row.append(retry);
    }
    const providers = Object.entries(project.providers || {});
    if (providers.length) row.append(el("p", "hint", "Last seen · " + providers.map(([provider, at]) =>
      ({claude: "Claude Code", codex: "Codex", terminal: "Terminal"}[provider] || provider) + " " + new Date(at).toLocaleString()).join(" · ")));
    return row;
  }));
  if (!response.projects.length) list.textContent = "Open your coding CLI in a repository to see it here.";
}

async function loadCodexToolConsent() {
  const node = document.getElementById("codex-tool-consent");
  if (!node || node.contains(document.activeElement)) return;
  try {
    const state = await api("/api/codex-tool-consent");
    const button = el("button", "ghost small", state.allowed ? "Revoke routine tool consent" : "Allow these two routine tools");
    button.type = "button"; button.disabled = !state.configured;
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        await api("/api/codex-tool-consent", { method: "POST", body: JSON.stringify({
          allow: !state.allowed, expected_revision: state.revision }) });
        node.replaceChildren(el("p", null, "Preference saved. Reopen Codex to load it. Other tool policies were preserved."));
        await loadCodexToolConsent();
      } catch (error) { node.append(el("p", "is-error", error.message)); button.disabled = false; }
    });
    node.replaceChildren(el("p", null, state.terms),
      el("p", "hint", "Configuration: " + state.path + ". Persistent consent " + (state.allowed ? "enabled" : "not enabled")
        + ". Actual prompt behavior must be verified in a reopened Codex session."), button);
  } catch (error) { node.textContent = "Local tool consent unavailable: " + error.message; }
}

async function removeProject(project, removed) {
  if (projectsBusy || projectsRevision === null) return;
  projectsBusy = true;
  try {
    const response = await api("/api/projects/" + (removed ? "remove" : "restore"), {
      method: "POST", body: JSON.stringify({path: project.path, expected_revision: projectsRevision})});
    renderProjects(response, true);
    document.getElementById("settings-project-result").textContent = project.name + (removed
      ? " and its cards hidden. Task history is retained." : " and its cards restored. Choose a mode to opt in.");
  } catch (error) {
    document.getElementById("settings-project-result").textContent = error.message;
  } finally {
    projectsBusy = false;
    await loadProjects(true);
  }
}

function loadProjects(force = false) {
  if (projectsBusy) return Promise.resolve();
  if (!projectsLoading) projectsLoading = refreshProjects(force).finally(() => { projectsLoading = null; });
  return projectsLoading;
}

async function refreshProjects(force) {
  try {
    const response = await api("/api/projects");
    if (!projectsBusy && Array.isArray(response.projects)
        && (projectsRevision === null || response.revision >= projectsRevision)) renderProjects(response, force);
  } catch (_) {
    document.getElementById("settings-project-result").textContent = "Repository settings unavailable. Recheck to try again.";
  }
}

function projectRow(path) {
  return [...document.querySelectorAll("#settings-projects .settings-project")].find(row => row.dataset.project === path);
}

function projectSetupControl(row) {
  return row.querySelector("[data-action='retry-setup']")
    || row.querySelector("select");
}

async function openProjectSetup(path) {
  loadSetup(true);
  await loadProjects();
  if (!setupDialog.open) return;
  const row = projectRow(path);
  if (row) projectSetupControl(row)?.focus();
  else document.getElementById("settings-project-result").textContent =
    "Could not find " + path + " in Settings. Recheck the repository list and this task’s project assignment.";
}

async function saveProject(project, mode, paused, setup = {}) {
  if (projectsBusy || projectsRevision === null) return;
  projectsBusy = true;
  const focusSelect = document.activeElement?.tagName === "SELECT";
  const result = document.getElementById("settings-project-result");
  document.querySelectorAll("#settings-projects select, #settings-projects button, #project-discovery button").forEach(control => control.disabled = true);
  try {
    const response = await api("/api/projects", {method: "POST", body: JSON.stringify({
      path: project.path, mode, paused, expected_revision: projectsRevision, ...setup})});
    projectsBusy = false;
    if (mode === "managed" && project.mode !== "managed") guidedProject = project.path;
    renderProjects(response, true);
    const row = projectRow(project.path);
    const outcome = response.projects.find(p => p.path === project.path)?.setup;
    if (row && outcome?.state === "question") projectSetupControl(row)?.focus();
    else if (setup.setup_retry && outcome?.state === "ready" && setupDialog.open) {
      document.getElementById("setup-close").focus();
    } else row?.querySelector(focusSelect ? "select" : "button")?.focus({preventScroll: true});
    result.textContent = project.name + " saved. " + (mode === "off" ? "New tracking is off."
      : mode === "track" ? "Use your CLI normally."
      : paused ? "Managed work pauses at the next phase boundary. Tracking continues." : "Managed mode is enabled. Task approvals still apply.");
    if (mode === "managed" && ["question", "error", "migration"].includes(outcome?.state)) {
      result.textContent = project.name + ": " + outcome.message;
    } else if (setup.setup_retry && outcome?.state === "ready") {
      result.textContent = project.name + " project checks are configured."
        + (inspectId !== null ? " Close Settings to review task readiness." : "");
    }
    const notice = document.getElementById("project-discovery-result");
    notice.textContent = result.textContent;
    notice.hidden = false;
    await Promise.all([loadOrchestration(), inspectId !== null && loadInspect()]);
    return true;
  } catch (error) {
    projectsBusy = false;
    result.textContent = error.message;
    await loadProjects(true);
    return false;
  } finally { projectsBusy = false; }
}
let boardSetupReady = false;
let setupProviderRevision = null;
let savingProviderPreference = false;
const providerInputs = Object.fromEntries(setupProviders.map(({id, name}) => {
  const input = el("input");
  input.type = "checkbox";
  input.id = "setup-enable-" + id;
  input.setAttribute("aria-label", "Use this provider: " + name);
  return [id, input];
}));
const providerMode = document.getElementById("setup-provider-mode");

function renderProviderPreferences(preferences, paired, claudeTrackingInstalled = false) {
  setupProviderRevision = paired ? preferences?.revision ?? null : null;
  providerMode.hidden = setupProviderRevision === null;
  for (const [provider, input] of Object.entries(providerInputs)) {
    input.checked = !preferences?.disabled?.includes(provider);
    input.disabled = savingProviderPreference || setupProviderRevision === null;
  }
  const enabled = Object.values(providerInputs).filter(input => input.checked).length;
  providerMode.textContent = enabled === 2
    ? "Both selected: Claude and Codex work together in managed workflows. CLI tracking stays active."
    : enabled === 1
      ? "One selected: " + (providerInputs.claude.checked ? "Claude Code" : "Codex") + " handles all managed workflow roles. CLI tracking stays active."
      : "Select at least one provider for managed workflows. CLI tracking stays active.";
  providerMode.textContent += " Existing runs keep their approved assignments and wait if a required provider is unchecked.";
  if (!claudeTrackingInstalled) providerMode.textContent += " Run nlh claude install once for automatic Claude tracking.";

}

for (const [provider, input] of Object.entries(providerInputs)) {
  input.addEventListener("change", async () => {
    if (savingProviderPreference || setupProviderRevision === null) return;
    savingProviderPreference = true;
    Object.values(providerInputs).forEach((control) => { control.disabled = true; });
    let error = null;
    try {
      await api("/api/queue/providers", {method: "POST", body: JSON.stringify({
        provider, enabled: input.checked, expected_revision: setupProviderRevision,
      })});
    } catch (failure) {
      error = failure.message;
    } finally {
      savingProviderPreference = false;
      await loadSetup(false);
    }
    if (error) {
      providerMode.hidden = false;
      providerMode.textContent = error;
    }
  });
}

function renderEmptyBoardGuidance() {
  document.getElementById("board-empty-guidance").hidden = !boardSetupReady || cards.length > 0 || showArchived;
}
async function loadSetup(open = false, quiet = false) {
  const list = document.getElementById("setup-checks");
  const result = document.getElementById("setup-result");
  const next = document.getElementById("setup-next");
  const codexOnly = document.getElementById("setup-codex-only");
  const claudeOnly = document.getElementById("setup-claude-only");
  const claudeNext = document.getElementById("setup-claude-next");
  const diagnostics = document.getElementById("setup-diagnostics");
  if (!quiet) next.hidden = true;
  if (!quiet) codexOnly.hidden = true;
  if (!quiet) claudeOnly.hidden = claudeNext.hidden = true;
  if (!quiet) document.getElementById("setup-copy").textContent = "Copy";
  if (open && !setupDialog.open) setupDialog.showModal();
  if (open && document.getElementById("setup-troubleshooting").open) loadCodexToolConsent();
  loadProjects();
  if (!quiet) list.replaceChildren(el("li", null, "Checking prerequisites…"));
  try {
    const response = await api("/api/setup");
    tourSetupVerified = response.setup_status === "workflow_verified" && response.workflow?.verified === true;
    updateTourOffer();
    const key = JSON.stringify(response);
    if (quiet && key === setupResponseKey) return;
    setupResponseKey = key;
    if (response.dismissed === true) setupDismissed = true;
    const checks = Array.isArray(response.checks) ? response.checks : [];
    const check = (id) => checks.find((item) => item.id === id);
    const has = (id) => check(id)?.ok === true;
    const codexReady = ["codex", "codex_connection", "harmony_setup_skill"].every(has);
    const claudeReady = has("claude");

    renderProviderPreferences(response.provider_preferences, Boolean(response.provider_preferences), response.claude_tracking_installed);
    const claudeOnlyAvailable = claudeReady && !has("codex");
    document.getElementById("setup-title").textContent = "Settings";
    if (claudeReady) setupCodexOnly = false;
    if (!claudeOnlyAvailable) setupClaudeOnly = false;
    boardSetupReady = response.ready === true || claudeOnlyAvailable;
    document.getElementById("board-empty-guidance").textContent = claudeOnlyAvailable
      ? "Choose Track only for normal Claude Code work, or select Claude Code alone for a managed workflow."
      : "Tell Codex or Claude what you want to build or fix. Your tasks and progress will appear here.";
    renderEmptyBoardGuidance();
    list.replaceChildren(...setupProviders.map((provider) => setupRow(provider, check, response.authentication?.[provider.id])));
    diagnostics.replaceChildren(
      ...checks.map((item) => el("li", null, (setupLabels[item.id] || item.id) + ": "
        + (item.ok ? (item.update_available ? "Update available" : "Ready") : "Needs setup") + " — " + item.detail)),
      ...setupProviders.filter((provider) => response.authentication?.[provider.id]).map((provider) => {
        const auth = response.authentication[provider.id];
        return el("li", null, provider.name + " sign-in: " + String(auth.state).replace(/_/g, " ") + (auth.detail ? " — " + auth.detail : ""));
      }));
    codexOnly.hidden = !has("codex") || claudeReady || setupCodexOnly;
    claudeOnly.hidden = !claudeOnlyAvailable || setupClaudeOnly;
    claudeNext.hidden = !setupClaudeOnly;
    next.hidden = !codexReady || (!claudeReady && !setupCodexOnly);
    result.textContent = (claudeOnlyAvailable
      ? setupClaudeOnly
        ? "Claude only: track CLI work, or select Claude Code alone above to handle every managed workflow role."
        : "Continue with Claude only. Select Claude Code alone above for managed workflows, or choose Track only for normal CLI work."
      : !has("codex")
      ? "Install Codex, then choose Recheck."
      : !codexReady
        ? "Finish the Codex step above, then choose Recheck."
        : claudeReady
          ? "Both tools are installed. Choose a mode for each repository above."
          : setupCodexOnly
            ? "Codex only: track CLI work, or select Codex alone above to handle every managed workflow role."
            : "Connect Claude Code for implementation with independent Codex review, or continue with Codex only.")
      + " Harmony checks sign-in separately.";
    document.getElementById("setup-intro").textContent = "Projects are organized automatically by repository.";
    if (tourSetupVerified && !claudeOnlyAvailable) {
      result.textContent = "Harmony setup complete!";
      next.hidden = true;
      codexOnly.hidden = true;
      claudeOnly.hidden = claudeNext.hidden = true;
    } else if (response.setup_status === "setup_in_progress" && !claudeOnlyAvailable) {
      result.textContent = "Setup in progress. Finish the approved workflow in Codex; recorded runs and local checks must pass.";
      next.hidden = true;
    }
    // A dismissal saved in this page also holds if a later read loses it.
    if (!quiet && (!tourPreference || tourPreference === "not_started") && !response.dismissed && !setupDismissed && !setupDialog.open && !tourDialog.open) setupDialog.showModal();
  } catch (_) {
    if (quiet) return;
    setupResponseKey = null;
    renderProviderPreferences(null, false);
    list.replaceChildren(el("li", "setup-missing", "Readiness check unavailable. Is Companion still running?"));
    result.textContent = "Keep the Companion terminal running, then choose Recheck.";
  }
}

function setupProviderStatus(provider, check, auth) {
  const cli = check(provider.id);
  // Prerequisites Harmony itself needs before this provider can take part.
  const missing = provider.id !== "codex" ? null
    : check("codex_connection") && !check("codex_connection").ok
      ? "Harmony isn’t connected to Codex yet. Run nlh codex install, then restart Codex and approve its Harmony hook."
      : check("harmony_setup_skill") && !check("harmony_setup_skill").ok
        ? "The $harmony-setup command isn’t installed. Run nlh skill install, then restart Codex."
        : check("harmony_setup_skill")?.update_available
          ? "A newer $harmony-setup is available. Run nlh skill install, then restart Codex." : null;
  let state, status, note;
  if (!cli) {
    [state, status, note] = ["unknown", "Not checked", "Choose Recheck to look for the " + provider.name + " CLI."];
  } else if (!cli.ok) {
    [state, status, note] = ["missing", "Not installed", null];
  } else if (auth?.state === "authenticated" && !missing) {
    [state, status, note] = ["ok", "Connected", "Installed and signed in, as reported by the CLI."];
  } else {
    // Unknown or unchecked sign-in is never shown as signed out.
    [state, status, note] = ["installed", "Installed", missing || (auth?.state === "not_authenticated"
      ? "No sign-in was visible to Companion. Check in your normal terminal before signing in again."
      : null)];
  }
  return [state, status, note];
}

function setupRow(provider, check, auth) {
  const [state, status, note] = setupProviderStatus(provider, check, auth);
  const item = el("li", "setup-" + state);
  item.dataset.provider = provider.id;
  const heading = el("div", "setup-provider-heading");
  heading.append(el("strong", null, provider.name + " · " + status));
  if (setupProviderRevision !== null) {
    const label = el("label", "setup-provider-use");
    label.append(providerInputs[provider.id], "Use this provider");
    heading.append(label);
  }
  item.append(heading);
  if (note) item.append(el("span", null, note));
  if (state === "missing" || setupDialog.dataset.connectProvider === provider.id) {
    const link = el("a", "button-link small", state === "missing" ? provider.action[0] : provider.name + " setup guide");
    link.href = provider.action[1];
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    item.append(link);
  }
  item.setAttribute("aria-label", provider.name + ": " + status);
  return item;
}

// Close and Escape save the dismissal so Setup does not reopen on the
// next visit; Setup in the header always reopens it. A failed save keeps it open.
async function dismissSetup() {
  if (setupSaving) return;
  if (setupDismissed) { setupDialog.close(); return; }
  setupSaving = true;
  try {
    await api("/api/setup", { method: "POST", body: JSON.stringify({ dismissed: true }) });
    setupDismissed = true;
    setupDialog.close();
  } catch (_) {
    document.getElementById("setup-result").textContent =
      "Couldn’t save your choice, so Settings stayed open. Check that the Companion terminal is still running, then try again.";
  } finally {
    setupSaving = false;
  }
}
document.getElementById("setup-troubleshooting").addEventListener("toggle", event => {
  if (event.currentTarget.open && setupDialog.open) loadCodexToolConsent();
});
document.getElementById("setup-open").addEventListener("click", () => loadSetup(true));
document.getElementById("setup-recheck").addEventListener("click", () => loadSetup(false));
document.getElementById("setup-close").addEventListener("click", dismissSetup);
document.getElementById("setup-dismiss").addEventListener("click", dismissSetup);
setupDialog.addEventListener("close", () => { delete setupDialog.dataset.connectProvider; });
setupDialog.addEventListener("cancel", (event) => { event.preventDefault(); dismissSetup(); });
document.getElementById("setup-codex-only").addEventListener("click", async () => {
  setupCodexOnly = true;
  await loadSetup(false);
});
document.getElementById("setup-claude-only").addEventListener("click", async () => {
  setupClaudeOnly = true;
  await loadSetup(false);
});
document.getElementById("setup-copy").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  try {
    await navigator.clipboard.writeText("$harmony-setup");
    button.textContent = "Copied";
  } catch (_) {
    document.getElementById("setup-result").textContent = "Copy unavailable. Select $harmony-setup above and paste it into Codex.";
  }
});
loadTourPreference().finally(() => loadSetup(false));

/* ---- tabs: Observability (default) and Tasks (the board; tab id and #kanban route kept) ---- */

const TABS = { observability: "panel-observability", kanban: "panel-kanban" };
let activeTab = "observability";
let kanbanLoaded = false;

/* Shows a tab and returns its load. The hash follows the tab (replaced, not
 * pushed), so Back from Inspect and a reload both land on the same tab. */
function showTab(name, {refresh = true} = {}) {
  const enteringKanban = name === "kanban" && document.body.dataset.view !== "kanban";
  activeTab = name;
  closeInspectView();
  document.body.dataset.view = name;
  placeUpdateHealth(name === "kanban");
  if (location.hash !== "#" + name) history.replaceState(null, "", "#" + name);
  Object.entries(TABS).forEach(([tab, panel]) => {
    const button = document.getElementById("tab-" + tab);
    const selected = tab === name;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
    document.getElementById(panel).hidden = !selected;
  });
  if (!refresh) return Promise.resolve();
  if (name === "kanban") {
    if (enteringKanban) boardContentKey = null; // request previews only for a freshly loaded, visible Kanban
    refreshRunState();
    kanbanLoaded = true;
    return load();
  }
  if (quotaDue()) loadQuota();
  return loadObservability();
}

document.querySelectorAll('[role="tab"]').forEach((button) => {
  button.addEventListener("click", () => showTab(button.id.replace("tab-", "")));
  button.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    const next = activeTab === "observability" ? "kanban" : "observability";
    showTab(next);
    document.getElementById("tab-" + next).focus();
  });
});

/* ---- observability: measured values only; null renders as "unknown" ---- */

function fmtTokens(n) {
  if (n === null || n === undefined) return UNKNOWN;
  for (const [unit, size] of [["B", 1e9], ["M", 1e6], ["k", 1e3]]) {
    if (n >= size) return (n / size).toFixed(1) + unit;
  }
  return String(Math.round(n));
}

function fmtDuration(ms) {
  if (ms === null || ms === undefined) return UNKNOWN;
  const total = Math.round(ms / 1000);
  const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
  if (h) return h + "h " + String(m).padStart(2, "0") + "m";
  if (m) return m + "m " + String(s).padStart(2, "0") + "s";
  return s + "s";
}

function showTaskElapsed(node, start, end) {
  const duration = (end ? Date.parse(end) : Date.now()) - Date.parse(start);
  node.hidden = !Number.isFinite(duration) || duration < 0;
  const text = node.hidden ? "" : "Elapsed " + fmtDuration(duration);
  if (node.textContent !== text) node.textContent = text;
}

function fmtWhen(iso) {
  if (!iso) return "never";
  const at = new Date(iso);
  if (isNaN(at)) return iso;
  const ago = Math.max(0, Date.now() - at.getTime());
  return at.toLocaleTimeString() + " (" + fmtDuration(ago) + " ago)";
}

function el(name, className, text) {
  const node = document.createElement(name);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = text;
  return node;
}

function value(text, unknown) {
  const span = el("span", unknown ? "is-unknown" : "val", text);
  return span;
}

function kv(label, text, title) {
  const row = el("div", "kv");
  row.append(el("span", "k", label));
  const v = value(text, text === UNKNOWN || text === "never");
  if (title) v.title = title;
  row.append(v);
  return row;
}

/* The plottable points of one measure on a time axis: measured values with a
 * valid timestamp, in time order, each with its position (0..1) by elapsed
 * time. Points without a valid time are counted, not placed; fewer than two
 * distinct times give no axis (null). */
function sparkTimes(series, key) {
  const measured = (series || []).filter((p) => typeof p[key] === "number");
  const timed = measured.map((p) => ({ p, ms: Date.parse(p.t) })).filter((q) => !isNaN(q.ms))
    .sort((a, b) => a.ms - b.ms);
  if (timed.length < 2) return null;
  const t0 = timed[0].ms, span = timed[timed.length - 1].ms - t0;
  if (span <= 0) return null;
  return { points: timed.map((q) => ({ ...q.p, pos: (q.ms - t0) / span })), t0, span,
    untimed: measured.length - timed.length };
}

/* One single-series sparkline per measure (never two scales on one axis).
 * x is elapsed time between measurements, not their sequence number.
 * Each point carries a <title>, so hovering shows its time and value. */
function sparkline(series, key, label) {
  const axis = sparkTimes(series, key);
  if (!axis) return null;
  const points = axis.points;
  const svgNS = "http://www.w3.org/2000/svg";
  const width = 180, height = 36, pad = 4;
  const values = points.map((p) => p[key]);
  const lo = Math.min(...values), hi = Math.max(...values);
  const x = (i) => pad + points[i].pos * (width - 2 * pad);
  const y = (v) => height - pad - (hi === lo ? 0.5 : (v - lo) / (hi - lo)) * (height - 2 * pad);
  const svg = document.createElementNS(svgNS, "svg");
  svg.setAttribute("viewBox", "0 0 " + width + " " + height);
  svg.setAttribute("width", width);
  svg.setAttribute("height", height);
  svg.setAttribute("class", "spark");
  svg.setAttribute("role", "img");
  svg.setAttribute("aria-label", label + ": " + points.length + " measurements over " + fmtDuration(axis.span)
    + ", latest " + fmtTokens(values[values.length - 1]));
  const line = document.createElementNS(svgNS, "polyline");
  line.setAttribute("points", points.map((p, i) => x(i).toFixed(1) + "," + y(p[key]).toFixed(1)).join(" "));
  line.setAttribute("class", "spark-line");
  svg.append(line);
  points.forEach((p, i) => {
    const hit = document.createElementNS(svgNS, "circle");
    hit.setAttribute("cx", x(i).toFixed(1));
    hit.setAttribute("cy", y(p[key]).toFixed(1));
    hit.setAttribute("r", i === points.length - 1 ? "3" : "6");
    hit.setAttribute("class", i === points.length - 1 ? "spark-end" : "spark-hit");
    const title = document.createElementNS(svgNS, "title");
    title.textContent = label + " " + fmtTokens(p[key]) + " at " + new Date(p.t).toLocaleTimeString()
      + " (+" + fmtDuration(p.pos * axis.span) + ")";
    hit.append(title);
    svg.append(hit);
  });
  const figure = el("figure", "spark-figure");
  figure.append(el("figcaption", null, label + " · " + lo.toLocaleString() + "–" + hi.toLocaleString()
    + " · over " + fmtDuration(axis.span) + " from " + new Date(axis.t0).toLocaleTimeString()
    + (axis.untimed ? " · " + axis.untimed + " without a time not plotted" : "")), svg);
  return figure;
}

function telemetryBlock(t, heading) {
  const box = el("div", "telemetry");
  if (heading) box.append(el("h4", null, heading));
  if (!t) {
    box.append(el("p", "is-unknown", "No telemetry in this record (recorded before live telemetry existed)."));
    return box;
  }
  const ctx = t.context || {};
  let ctxText = UNKNOWN;
  if (ctx.tokens !== null && ctx.tokens !== undefined) {
    ctxText = fmtTokens(ctx.tokens) + " tokens";
    ctxText += ctx.window ? " of " + fmtTokens(ctx.window) + " (" + ctx.percent + "%)" : " · window unknown";
  }
  box.append(kv("Context", ctxText, ctx.basis));
  const cum = t.cumulative || {};
  let cumText = UNKNOWN;
  if (cum.processed_input !== null && cum.processed_input !== undefined || cum.output !== null && cum.output !== undefined) {
    cumText = "in " + fmtTokens(cum.processed_input) + " · out " + fmtTokens(cum.output)
      + (cum.reasoning_output != null ? " (reasoning " + fmtTokens(cum.reasoning_output) + ")" : "")
      + (cum.provisional ? " · provisional" : "");
  }
  box.append(kv("Cumulative", cumText, cum.basis));
  const raw = cum.scope_unverified;
  if (raw) {
    // Reported by the provider but not this invocation's own usage: shown apart, never as cumulative.
    box.append(kv("Reported, scope unverified", "in " + fmtTokens(raw.processed_input) + " · out " + fmtTokens(raw.output)
      + " (latest of " + raw.turns + " turn" + (raw.turns === 1 ? "" : "s") + ")", cum.basis));
  }
  if (cumText === UNKNOWN && cum.basis) box.append(el("p", "hint", cum.basis));
  box.append(kv("Last measured", fmtWhen(t.last_measured_at), t.measured_at_basis || "nothing measured yet"));
  box.append(kv("Last event", fmtWhen(t.last_event_at) + (t.phase ? " · " + t.phase : ""), (t.events || 0) + " events read"));
  if ((t.models_seen || []).length) box.append(kv("Models reported", t.models_seen.join(", ")));
  const sparks = el("div", "sparks");
  [sparkline(t.series, "context_tokens", "Context tokens"),
   sparkline(t.series, "processed_input", "Cumulative input"),
   sparkline(t.series, "output", "Cumulative output")].forEach((f) => f && sparks.append(f));
  if (sparks.childElementCount) box.append(sparks);
  return box;
}

function claudeSensorBlock(sample, {context = true} = {}) {
  if (sample?.state !== "fresh") return null;
  const value = sample.value;
  const usage = value.usage || {};
  const box = el("div", "telemetry");
  box.append(el("h4", null, "Claude sensor"), kv("Heartbeat", epochWhen(sample.measured_at), sample.source));
  if (context && usage.context) {
    const c = usage.context;
    box.append(kv("Context", fmtTokens(c.tokens) + " / " + fmtTokens(c.window)
      + (Number.isFinite(c.percent) ? " (" + c.percent + "%)" : ""), sample.source));
  }
  if (Number.isFinite(usage.cost?.usd)) box.append(kv("Session cost estimate", "$" + usage.cost.usd.toFixed(4), sample.source));
  if (value.turn_usage) {
    box.append(table(["Completed turns", "Fresh input", "Cache write", "Cache read", "Output"],
      [["Main", ...value.turn_usage.main.map(fmtTokens)], ["Subagents", ...value.turn_usage.subagents.map(fmtTokens)]]));
  }
  if (value.agents?.length) {
    box.append(table(["Subagent", "State", "Tokens", "Latest samples", "Last request"], value.agents.map(agent => [
      agent.type || UNKNOWN, agent.status || UNKNOWN, fmtTokens(agent.tokenCount),
      (agent.tokenSamples || []).map(fmtTokens).join(", ") || UNKNOWN,
      agent.lastRequest ? [agent.lastRequest.model, agent.lastRequest.effort, agent.lastRequest.cacheTtl]
        .filter(Boolean).join(" · ") : UNKNOWN])));
  }
  return box;
}

function table(headers, rows) {
  const tableEl = el("table", "obs-table");
  const head = el("tr");
  headers.forEach((h) => head.append(el("th", null, h)));
  tableEl.append(el("thead"));
  tableEl.tHead.append(head);
  const body = el("tbody");
  rows.forEach((cells) => {
    const tr = el("tr");
    cells.forEach((cell) => {
      const td = el("td", cell === UNKNOWN ? "is-unknown" : null, cell);
      tr.append(td);
    });
    body.append(tr);
  });
  tableEl.append(body);
  return tableEl;
}

function renderPhases(phases) {
  const strip = el("ol", "phases");
  if (!phases) {
    strip.append(el("li", "is-unknown", "no task graph"));
    return strip;
  }
  phases.forEach((phase) => {
    const item = el("li", "phase phase-" + (phase.state || "unknown"));
    item.append(el("strong", null, phase.id), el("span", null, " " + (phase.state || UNKNOWN)));
    const runs = (phase.runs || []).map((r) => (r.status === "quiet" ? quietLabel(r.activity) : r.status)
      + (r.total_tokens != null ? " " + fmtTokens(r.total_tokens) + " tok" : "")
      + (r.duration_ms != null ? " " + fmtDuration(r.duration_ms) : ""));
    if (runs.length) item.append(el("span", "phase-runs", " · " + runs.join(", ")));
    item.title = (phase.role || "") + (phase.model ? " · " + phase.model : "")
      + (phase.started_at ? " · started " + phase.started_at : "") + (phase.completed_at ? " · completed " + phase.completed_at : "");
    strip.append(item);
  });
  return strip;
}

function renderTaskObs(view) {
  const section = el("article", "obs-task");
  const head = el("div", "obs-head");
  head.append(el("h3", null, "Task #" + view.task_id + (view.title ? " — " + view.title : "")));
  if (view.status) head.append(tag("status " + view.status));
  section.append(head);
  if (view.graph_state !== "unreadable") section.append(renderPhases(view.phases));
  const directSensor = claudeSensorBlock(view.claude_sensor);
  if (directSensor) section.append(directSensor);

  view.live.forEach((run) => {
    const live = el("div", "live-run" + (run.state === "interrupted" ? " interrupted" : ""));
    const model = run.model_requested ? "requested " + run.model_requested : "model unknown";
    const state = isQuietRun(run) ? quietLabel(run.activity) : run.state === "running" && !isConfirmedRun(run)
      ? "Activity unconfirmed" : run.state;
    live.append(el("h4", null, (run.state === "interrupted" ? "■ " : "▶ ") + run.role_label + " · " + run.provider + " · " + model
      + " · " + state + (run.elapsed_ms != null ? " " + fmtDuration(run.elapsed_ms) : "")));
    live.title = run.state_basis + (run.active ? " · " + run.active.basis : "") + " · run " + run.run_id;
    const sensorContext = run.claude_sensor?.state === "fresh" ? run.claude_sensor.value.usage?.context : null;
    if (["fresh", "stale"].includes(run.activity?.state)) {
      const stream = run.activity.value;
      const telemetry = {...stream};
      if (sensorContext && Number.isFinite(sensorContext.tokens)) telemetry.context = {...sensorContext, basis: run.claude_sensor.source};
      const sensorTotals = run.claude_sensor?.state === "fresh" ? run.claude_sensor.value.turn_usage?.total : null;
      if (sensorTotals) telemetry.cumulative = {processed_input: sensorTotals[0] + sensorTotals[1] + sensorTotals[2],
        output: sensorTotals[3], provisional: true, basis: "Claude sensor · completed main and subagent turns"};
      live.append(telemetryBlock(telemetry));
    } else if (!sensorContext) {
      live.append(el("p", "is-unknown", run.activity?.state === "unreadable" ? "Telemetry unreadable" : "No model activity recorded"));
    }
    const sensor = claudeSensorBlock(run.claude_sensor, {context: !["fresh", "stale"].includes(run.activity?.state)});
    if (sensor) live.append(sensor);
    section.append(live);
  });

  const summary = view.summary;
  if (summary.run_count) {
    section.append(el("h4", null, "Completed runs"));
    section.append(table(
      ["Role", "Provider", "Model", "Duration", "Input", "Output", "Context at end", "Est. list cost (not a charge)",
        "Outcome"],
      summary.runs.map((run) => {
        const t = (view.telemetry || {})[run.run_id] || {};
        const ctx = t.context || {};
        const input = [run.tokens.uncached_input, run.tokens.cache_creation_input, run.tokens.cached_input];
        const processed = input.some((v) => v === null || v === undefined) ? null : input.reduce((a, b) => a + b, 0);
        return [
          run.role_label, run.provider,
          (run.model_reported && run.model_reported.length ? run.model_reported.join(" + ") : (run.model ? run.model + " (requested)" : UNKNOWN)),
          fmtDuration(run.duration_ms.value), fmtTokens(processed), fmtTokens(run.tokens.output),
          ctx.tokens != null ? fmtTokens(ctx.tokens) + (ctx.percent != null ? " (" + ctx.percent + "%)" : "") : UNKNOWN,
          typeof run.estimated_list_cost_usd === "number" ? "$" + run.estimated_list_cost_usd.toFixed(4) : UNKNOWN,
          (run.outcome_cli || UNKNOWN) + (run.outcome_review ? " / review " + run.outcome_review : "")
            + (run.breakdown?.subagent_coverage === "partial" ? " · missing subagent usage" : "")
            + (run.breakdown?.reconciliation.state === "mismatch" ? " · usage mismatch" : ""),
        ];
      })
    ));
    // Each completed run's final telemetry (context, cumulative, time series), collapsed.
    summary.runs.forEach((run) => {
      const t = (view.telemetry || {})[run.run_id];
      if (!t && !run.breakdown) return;
      const details = el("details", "run-telemetry");
      details.dataset.runId = run.run_id;
      details.append(el("summary", null, "Telemetry · " + run.role_label + " · " + run.run_id));
      if (t) details.append(telemetryBlock(t));
      if (run.breakdown) {
        const labels = ["Main", "Subagents"];
        const usage = [run.breakdown.main, run.breakdown.subagents];
        const fields = ["uncached_input", "cache_creation_input", "cached_input", "output"];
        details.append(table(["Thread", "Fresh input", "Cache write", "Cache read", "Output"],
          usage.map((row, index) => [labels[index], ...fields.map(field => fmtTokens(row[field]))])));
        const check = run.breakdown.reconciliation;
        details.append(el("p", check.state === "mismatch" ? "is-unknown" : "hint",
          "Main usage reconciliation · " + check.state + (check.different.length ? " · " + check.different.join(", ") : "")
          + (check.result_count > 1 ? " · " + check.result_count + " result events" : "")
          + (run.recomputed_at ? " · recomputed from retained stream" : "")));
      }
      section.append(details);
    });
    const attribution = summary.attribution || {};
    // Every counter, unknown ones included, as recorded per invocation.
    const counters = (g) => [fmtTokens(g.tokens.uncached_input), fmtTokens(g.tokens.cached_input),
      fmtTokens(g.tokens.cache_creation_input), fmtTokens(g.tokens.output),
      typeof g.cached_share === "number" ? fmtShare(g.cached_share) : UNKNOWN, fmtTokens(g.total)];
    const counterHeads = ["Fresh input", "Cache read", "Cache write", "Output", "Cached share", "Input + output"];
    section.append(el("h4", null, "Usage by provider and model"));
    const coveredRuns = (g) => String(g.runs.length) + (g.partial_subagent_runs
      ? " (" + g.partial_subagent_runs + " missing subagent usage)" : "");
    section.append(table(["Provider", "Model", "Runs", ...counterHeads, "Reasoning (subset of output)"],
      (attribution.by_provider_model || []).map((g) => [g.provider,
        g.model ? (g.model_name ? g.model_name + " (" + g.model + ")" : g.model)
          + (SOURCE_NOTES[g.model_source] || "") : UNKNOWN, coveredRuns(g),
        ...counters(g), g.reasoning_output != null ? fmtTokens(g.reasoning_output) : "not reported"])));
    section.append(el("h4", null, "Usage by role"));
    section.append(table(["Role", "Runs", ...counterHeads],
      (attribution.by_role || []).map((g) => [ROLE_LABELS[g.role] || g.role, coveredRuns(g), ...counters(g)])));
    const foot = el("p", "hint", "Task total: " + fmtTokens(summary.tokens.processed_input != null && summary.tokens.output != null
      ? summary.tokens.processed_input + summary.tokens.output : null) + " tokens · " + fmtDuration(summary.duration_ms.value)
      + (summary.tokens.partial_subagent_runs ? " · " + summary.tokens.partial_subagent_runs + " missing subagent usage" : "")
      + ". " + (attribution.basis || "") + (attribution.cached_share_basis ? ". Cached share: " + attribution.cached_share_basis : "")
      + (attribution.subagents ? ". Subagents: " + attribution.subagents : "")
      + "." + (summary.unknowns.length ? " Unknown: " + summary.unknowns.join(", ") + "." : ""));
    section.append(foot);
  } else if (!view.live.length) {
    section.append(el("p", "is-unknown", "No completed runs recorded."));
  }
  return section;
}

const ROLE_LABELS = { writer: "Implementer", correction: "Correction", planner: "Planner", reviewer: "Reviewer",
  investigator: "Investigator", other: "Other" };


/* ---- overview: the current task, its confirmed active runs and its usage rows ---- */

const PROVIDERS = [
  { key: "codex", name: "Codex", roles: ["planner", "reviewer"], label: "Planner / Reviewer" },
  { key: "claude", name: "Claude", roles: ["writer", "correction"], label: "Implementer / Correction" },
];
const REASONS = { recent: "Most recent activity", selected: "Chosen in the task selector",
  completed: "Latest recorded task completion; run history is separate" };

function runTime(run) {
  const ms = Date.parse(run && run.started_at);
  return isNaN(ms) ? -Infinity : ms;
}

// Newest first; entries without a valid time tie and keep their given order.
function byNewest(a, b) {
  return (b.at - a.at) || 0;
}

// A run proven in progress: its own recorder process, for this task and role (`active.confirmed`).
function isConfirmedRun(run) {
  return run.activity?.state === "fresh";
}

function isQuietRun(run) {
  return run.active?.confirmed === true && run.activity?.state !== "fresh";
}

function latestActivity(samples) {
  return samples.reduce((latest, item) => ((item?.measured_at ?? item?.quiet_since ?? 0)
    > (latest?.measured_at ?? latest?.quiet_since ?? 0) ? item : latest), null);
}

function quietLabel(activity) {
  const at = activity?.measured_at ?? activity?.quiet_since;
  return Number.isFinite(at) ? "Quiet since " + new Date(at * 1000).toLocaleTimeString() : "No model activity recorded";
}

/* Distinct tasks with a confirmed running run, newest confirmed run first,
 * then the higher id. An In Progress stage alone never puts a task here. */
function runningTasks(views) {
  const newest = new Map();
  (views || []).forEach((v) => v.live.filter(isConfirmedRun).forEach((r) => {
    const id = String(v.task_id);
    newest.set(id, Math.max(newest.has(id) ? newest.get(id) : -Infinity, runTime(r)));
  }));
  return [...newest].map(([id, at]) => ({ id, at }))
    .sort((a, b) => byNewest(a, b) || (Number(b.id) - Number(a.id)) || 0);
}

/* Task completion is a canonical lifecycle event, independent of provider runs.
 * Unknown completion times are not replaced by run activity or task numbers. */
function lastCompletedTask(cards) {
  return cards.filter(c => c.status === "DONE" && c.board?.stage === "Done").map(card => {
    const at = Date.parse(card.closure?.at);
    return Number.isFinite(at) ? {id: String(card.id), at, card} : null;
  }).filter(Boolean).sort((a,b) => byNewest(a,b) || byTaskNumber(b.id,a.id))[0] || null;
}

function renderLatestCompletion(latest, stale, cards) {
  const node = document.getElementById("latest-completed-task");
  node.replaceChildren();
  node.dataset.state = stale ? "unknown" : latest ? "completed" : "empty";
  if (stale) { node.textContent = "Latest completed task unavailable · could not refresh records."; return; }
  if (!latest) {
    node.textContent = cards.some(c => c.status === "DONE")
      ? "Latest completed task unavailable · historical completion times are not recorded."
      : "No completed tasks recorded yet.";
    return;
  }
  node.append(el("span", null, "Latest completed task: #" + latest.id + " · " + latest.card.title
    + " · " + (latest.card.completion?.label || "Done as recorded") + " · " + new Date(latest.at).toLocaleString()),
    document.createTextNode(" "), inspectLink(el("a", "inspect-link", "Inspect ›"), latest.id));
  node.title = "Ranked by recorded task completion time, including direct Codex work. Run history and usage are separate; missing completion times are not inferred.";
}

/* "Review complete · Awaiting approval" only when the graph shows it: the last
 * review passed and release is still blocked or pending, with nothing running. */
function currentPhase(view) {
  const phases = (view && view.phases) || [];
  const now = phases.find((p) => p.state === "running")
    || phases.find((p) => ["quiet", "unconfirmed"].includes(p.state))
    || phases.find((p) => p.state === "failed")
    || phases.find((p) => p.state === "blocked" && p.type !== "release");
  const reviews = phases.filter((p) => p.type === "review" && p.state === "completed");
  const release = phases.find((p) => p.type === "release");
  if (!now && reviews.length && reviews[reviews.length - 1].outcome === "pass" && release
      && (release.state === "blocked" || release.state === "pending")) return "Review complete · Awaiting approval";
  const shown = now || phases.find((p) => p.state === "blocked");
  if (shown) return "Phase " + shown.id + " · " + (shown.state === "quiet"
    ? quietLabel(latestActivity((shown.runs || []).map(run => run.activity))) : shown.state);
  const next = phases.find((p) => p.state !== "completed" && p.state !== "skipped");
  if (next) return "Next phase " + next.id;
  return phases.length ? "All phases completed" : null;
}

const PROVIDER_NAMES = { codex: "Codex", claude: "Claude" };

/* A model as reported: its readable name and its exact id; an id the provider
 * did not report (only requested) or a mixed, unsplit set says so. */
// How a usage group's model is known; reported ids need no note. Overview and Inspect share these.
const SOURCE_NOTES = { reported: "", unknown: "", requested: " (requested; not reported)", mixed: " (not split)" };

function modelLabel(group) {
  const id = group.model || UNKNOWN;
  const name = group.model_name && group.model_name !== id ? group.model_name + " · " + id : id;
  return name + (SOURCE_NOTES[group.model_source] || "");
}

function fmtShare(share) {
  return Math.round(share * 1000) / 10 + "%";
}

/* Usage parts of a row: only measured values, an unknown one is left out. */
function usageParts(group) {
  const t = group.tokens || {};
  const parts = [["fresh in", t.uncached_input], ["cache read", t.cached_input],
    ["cache write", t.cache_creation_input], ["out", t.output]]
    .filter(([, n]) => typeof n === "number").map(([label, n]) => label + " " + fmtTokens(n));
  if (typeof group.cached_share === "number") parts.push(fmtShare(group.cached_share) + " cached input");
  return parts;
}

const isCount = (n) => typeof n === "number" && Number.isFinite(n) && n >= 0;
const exact = (n) => String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ",");

/* A group's measured input: the backend's input_total, else the same provider-specific sum of
 * known counters (Claude fresh + cache write + cache read; Codex fresh + cache read); else null. */
function groupInput(group) {
  if (isCount(group.input_total)) return group.input_total;
  if (!["claude", "codex"].includes(group.provider)) return null;
  const t = group.tokens || {};
  const names = group.provider === "codex" ? ["uncached_input", "cached_input"]
    : ["uncached_input", "cache_creation_input", "cached_input"];
  const parts = names.map((name) => t[name]);
  return parts.every(isCount) ? parts.reduce((a, b) => a + b, 0) : null;
}

/* Cache reuse over the groups whose cache reads and input are both measured: summed reads over
 * summed input (weighted), never an average of per-group percentages. Cache writes only when
 * every counted group measured them. Null when no group is measurable. */
function cacheReuse(groups) {
  const counted = groups.filter((g) => isCount((g.tokens || {}).cached_input) && isCount(groupInput(g)));
  const input = counted.reduce((sum, g) => sum + groupInput(g), 0);
  if (!input) return null;
  const reads = counted.reduce((sum, g) => sum + g.tokens.cached_input, 0);
  const writes = counted.every((g) => isCount(g.tokens.cache_creation_input))
    ? counted.reduce((sum, g) => sum + g.tokens.cache_creation_input, 0) : null;
  const left = groups.length - counted.length;
  return "Cache reuse: " + fmtShare(reads / input) + " of measured input"
    + (writes !== null ? " · cache writes " + fmtTokens(writes) : "")
    + (left ? " · " + left + " group" + (left === 1 ? "" : "s") + " without measured input or cache reads excluded" : "");
}

/* The current task's per-invocation usage over its completed, measured runs: one compact row
 * per provider, exact model and role, with a bar of its share of the recorded processed tokens
 * (input + output). The denominator is the sum of the known group totals only; a group without a
 * recorded total gets no bar (never a zero one) and is named as excluded. Not allowance usage. */
function usageRows(view) {
  const groups = (view && view.summary.attribution && view.summary.attribution.by_provider_model_role) || [];
  if (!groups.length) return null;
  const box = el("section", "usage");
  box.append(el("h3", null, "Selected-task token usage"));
  const known = groups.filter((g) => isCount(g.total));
  const denominator = known.reduce((sum, g) => sum + g.total, 0);
  const excluded = groups.length - known.length;
  box.append(el("p", "usage-caption", (denominator > 0
    ? "Shares of recorded processed tokens · input + output · completed runs"
    : "No recorded processed tokens to share out yet")
    + "."
    + (excluded ? " " + excluded + " group" + (excluded === 1 ? "" : "s") + " without a recorded total "
      + (excluded === 1 ? "is" : "are") + " excluded." : "")));
  const list = el("ul", "usage-rows");
  groups.forEach((group) => {
    const row = el("li", "usage-row");
    row.dataset.provider = group.provider;
    const who = el("p", "usage-who");
    who.append(el("span", "usage-provider", (PROVIDER_NAMES[group.provider] || group.provider) + " · "
      + (group.role_label || ROLE_LABELS[group.role] || group.role)),
    el("span", "usage-model", modelLabel(group)));
    const total = el("span", "usage-total", isCount(group.total) ? fmtTokens(group.total) : "");
    who.append(total);
    row.append(who);
    if (denominator > 0 && isCount(group.total)) {
      const share = group.total / denominator;
      const bar = el("div", "usage-bar");
      bar.setAttribute("role", "img");
      bar.setAttribute("aria-label", fmtShare(share) + " share of recorded processed tokens");
      const fill = el("span", "usage-fill");
      fill.style.width = (share * 100) + "%";
      bar.append(fill);
      who.append(el("span", "usage-share", fmtShare(share)));
      row.append(bar);
    }
    const parts = usageParts(group);
    row.append(el("p", "usage-parts", [parts.length ? parts.join(" · ") : "no usage reported",
      group.partial_subagent_runs ? group.partial_subagent_runs + " missing subagent usage" : ""].filter(Boolean).join(" · ")));
    const input = groupInput(group);
    const output = (group.tokens || {}).output;
    row.title = (isCount(group.total) ? exact(group.total) + " recorded processed tokens"
      + (isCount(input) && isCount(output) ? " (input " + exact(input) + " + output " + exact(output) + ")" : "")
      : "No recorded total; excluded from the shares") + " · " + group.runs.length + " completed run"
      + (group.runs.length === 1 ? "" : "s") + " · per-invocation usage";
    list.append(row);
  });
  box.append(list);
  const cache = cacheReuse(groups);
  if (cache) box.append(el("p", "usage-cache", cache));
  return box;
}

/* Runs proven in progress for this task (the recorder process itself, for
 * this task and role), one line per provider and role. A bare pid, a stale
 * record or any other process is never shown as active. */
function activeRuns(view) {
  const runs = ((view && view.live) || []).filter(run => isConfirmedRun(run) || isQuietRun(run));
  if (!runs.length) return null;
  const seen = new Map();
  runs.forEach((run) => {
    const key = run.provider + "/" + run.role;
    if (!seen.has(key) || (isConfirmedRun(run) && !isConfirmedRun(seen.get(key)))
      || (isConfirmedRun(run) === isConfirmedRun(seen.get(key)) && runTime(run) > runTime(seen.get(key)))) seen.set(key, run);
  });
  const list = el("ul", "active-runs");
  [...seen.values()].forEach((run) => {
    const item = el("li", null, (isQuietRun(run) ? quietLabel(run.activity) : "Running") + " · " + (PROVIDER_NAMES[run.provider] || run.provider) + " "
      + (run.role_label || run.role) + (run.elapsed_ms != null ? " · " + fmtDuration(run.elapsed_ms) : ""));
    item.dataset.provider = run.provider;
    item.title = run.active.basis + " · run " + run.run_id;
    list.append(item);
  });
  return list;
}

/* ---- weekly allowance: account-wide, from official provider sources only ---- */

let quotaPayload = null;  // the last /api/quota answer
let quotaFailure = null;  // why the latest fetch failed, or null
let quotaAttemptAt = 0;   // Date.now() of the latest fetch attempt
const QUOTA_POLL_MS = 60000;

function fmtCountdown(ms) {
  const m = Math.max(0, Math.floor(ms / 60000));
  const d = Math.floor(m / 1440), h = Math.floor((m % 1440) / 60), min = m % 60;
  if (d) return d + "d " + h + "h";
  if (h) return h + "h " + min + "m";
  return min + "m";
}

function fmtPercent(n) {
  return (Math.round(n * 10) / 10).toString() + "%";
}

function epochWhen(seconds) {
  return fmtWhen(new Date(seconds * 1000).toISOString());
}

function quotaFailureNote(error) {
  if (error.status === 404) return "this companion server predates weekly allowance; restart the companion";
  if (error.status) return "the companion server answered HTTP " + error.status;
  return "the companion server could not be reached";
}

function quotaCard(provider, reading) {
  const box = el("article", "quota-card");
  box.dataset.provider = provider.key;
  box.append(el("h3", null, provider.name), el("p", "tagline", provider.label));
  const state = reading?.state || "absent";
  box.dataset.state = state;
  const note = (text) => box.append(el("p", "quiet quota-note", text));
  // What to do about the collector's failure reason (a fetch failure has its own wording).
  const action = () => {
    if (!quotaFailure && reading && reading.action) box.append(el("p", "quiet quota-action", reading.action));
  };
  if (state === "absent" && (!reading || reading.pending)) {
    note("Checking weekly allowance…");
    return box;
  }
  if (state === "absent" || state === "unreadable") {
    note("Weekly allowance unavailable · " + (quotaFailure || (reading && reading.note) || "no reading"));
    action();
    return box;
  }
  const last = reading.measured_at;
  if (reading.primary_error) note("Claude /usage refresh failed · " + reading.primary_error);
  if (state === "expired") {
    note("Weekly window has reset · a new reading is needed");
    // Why no newer reading replaced it, and when the collector tries next: attempt times, not measurements.
    const why = !reading.primary_error && reading.refresh_error;
    const next = reading.next_check_at && reading.next_check_at * 1000 > Date.now()
      ? "next check in " + fmtCountdown(reading.next_check_at * 1000 - Date.now())
        + " (" + new Date(reading.next_check_at * 1000).toLocaleTimeString() + ")" : null;
    const status = why ? "not refreshed: " + why + (next ? " · " + next : "") : next || "waiting for the next check";
    const detail = el("p", "measured", status);
    if (last) detail.title = "Previous window measured " + new Date(last * 1000).toLocaleString();
    box.append(detail);
    if (why || reading.primary_error) action();
    return box;
  }
  const remaining = reading.value;
  const big = el("p", "big-number", fmtPercent(remaining));
  big.title = fmtPercent(reading.used_percent) + " used of the weekly window · " + reading.source;
  const meter = el("div", "meter");
  meter.setAttribute("role", "meter");
  meter.setAttribute("aria-label", provider.name + " weekly allowance left"
    + (state === "stale" ? " (last measured, not current)" : ""));
  meter.setAttribute("aria-valuemin", "0");
  meter.setAttribute("aria-valuemax", "100");
  meter.setAttribute("aria-valuenow", String(remaining));
  const fill = el("span", "meter-fill");
  fill.style.width = remaining + "%";
  meter.append(fill);
  box.append(big, el("p", "caption", "Weekly allowance left" + (state === "stale" ? " · last measured" : "")), meter);
  if (reading.resets_at != null) {
    const resetMs = reading.resets_at * 1000;
    const reset = el("p", "reset", "Resets in " + fmtCountdown(resetMs - Date.now()));
    reset.title = "Resets " + new Date(resetMs).toLocaleString();
    box.append(reset);
  }
  const why = reading.refresh_error || "no newer reading";
  box.append(el("p", "measured", state === "fresh" ? "Measured " + epochWhen(last)
    : "Last measured " + epochWhen(last) + " · not refreshed: " + why));
  if (reading.primary_error || (state === "stale" && reading.refresh_error)) action();
  return box;
}

function renderQuota() {
  const providers = quotaPayload && quotaPayload.providers;
  const root = document.getElementById("quota");
  preserveReading(root, () => root.replaceChildren(
    ...PROVIDERS.map((provider) => quotaCard(provider, quotaFailure ? {state: "unreadable", note: quotaFailure}
      : providers ? providers[provider.key] : null))));
}

let quotaBusy = false;
async function loadQuota() {
  if (quotaBusy) return;
  quotaBusy = true;
  quotaAttemptAt = Date.now();
  try {
    quotaPayload = await api("/api/quota");
    quotaFailure = null;
  } catch (error) {
    // Without a server classification for this refresh, withhold the percentage.
    quotaFailure = quotaFailureNote(error);
  } finally {
    quotaBusy = false;
    renderQuota();
  }
}

// Off the 3 s tick (tab switch, page shown again, startup): ask while the server's first reading
// is still pending, otherwise only when the last ask is a minute old.
function quotaPending() {
  const providers = quotaPayload && !quotaFailure ? quotaPayload.providers || {} : {};
  return Object.values(providers).some((reading) => reading?.pending);
}
function quotaDue() {
  return quotaPending() || Date.now() - quotaAttemptAt >= QUOTA_POLL_MS;
}

/* What the run records prove about one task's execution. Only the recorder's
 * own confirmation counts as running; a board stage never does. Without
 * readable run records the state is unknown, never "not running". */
function execState(view, card, recordsRead) {
  if (!recordsRead) return { state: "unknown", text: "Execution status unknown · run records could not be read" };
  const live = (view && view.live) || [];
  const running = live.filter(isConfirmedRun).length;
  const quiet = live.filter(isQuietRun);
  const interrupted = live.filter((r) => r.state === "interrupted").length;
  const unconfirmed = live.length - running - interrupted - quiet.length;
  const plural = (n, word) => n + " " + word + (n === 1 ? "" : "s");
  if (running) return { state: "running", text: "Agent running · confirmed by its recorder"
    + (unconfirmed ? " · " + plural(unconfirmed, "other run") + " cannot be confirmed" : "") };
  if (quiet.length) return { state: "quiet", text: quietLabel(latestActivity(quiet.map(run => run.activity))) };
  if (unconfirmed) return { state: "unconfirmed", text: "Cannot confirm an agent is running · "
    + plural(unconfirmed, "run") + " without recorder confirmation" };
  if (interrupted) return { state: "interrupted", text: "Interrupted · no agent confirmed running" };
  // Provider activity, not workflow activity: an active workflow with no model running says both.
  if (card && workflowStillActive(card, taskPhase(card, obsQueue))) {
    return { state: "idle", text: NO_MODEL + " · the workflow is still active" };
  }
  const inProgress = card && card.board && card.board.stage === "In Progress";
  if (card?.status === "DONE") return {state: "idle", text: card.completion?.label || "Completion recorded"};
  if (inProgress) return {state: "unknown", text: "Live activity data unavailable"};
  if (view && view.summary && view.summary.run_count) return { state: "idle", text: "No confirmed running agent" };
  return { state: "none", text: "No recorded run" };
}

function renderOverview(box, current, notes, recordsRead = true, emptyText = null) {
  box.replaceChildren();
  notes.forEach((note) => box.append(el("p", "quiet", note)));
  if (!current) {
    // After a failed read there is no empty text: the notes already say what failed.
    if (emptyText) box.append(el("p", "quiet overview-empty", emptyText));
    return;
  }
  const view = current.view, card = current.card;
  const title = (card && card.title) || (view && view.title) || current.title;
  const status = card?.status === "CANCELLED" ? "Cancelled"
    : card?.status === "DONE" ? "Done"
    : card?.board?.stage ? stageLabel(card.board.stage)
    : (card && card.status);
  const head = el("section", "current");
  head.dataset.reason = current.reason;
  const text = el("div", "current-text");
  const h2 = el("h2", null, "Task #" + current.id + (title ? " · " + title : ""));
  h2.title = REASONS[current.reason];
  text.append(h2);
  const phaseText = card?.status === "DONE" ? null : currentPhase(view);
  if (status) text.append(el("p", phaseText ? "task-status quiet" : "phase-line", "Status " + status));
  if (phaseText) text.append(el("p", "phase-line", phaseText));
  // The task's current workflow phase in the card's own words; whether a model runs is the line below it.
  const phase = card ? taskPhase(card, obsQueue) : null;
  if (phase && (phase.workflow || phase.queue)) {
    const workflow = el("p", "workflow-phase", "Workflow phase: " + phase.text);
    workflow.title = phase.title;
    text.append(workflow);
  }
  // The last completed task's own recorded results, only from a successful read of its run records.
  if (current.reason === "completed" && recordsRead && view && view.summary.run_count) {
    const n = view.summary.run_count;
    text.append(el("p", "phase-line", "Recorded run history · " + n + " run" + (n === 1 ? "" : "s")));
  }
  if (!view && !card) {
    text.append(el("p", "phase-line", recordsRead ? "Not found on the board or in run records"
      : "Board and run records could not be read"));
  }
  const exec = execState(view, card, recordsRead);
  const execLine = el("p", "exec-status", exec.text);
  execLine.dataset.state = exec.state;
  text.append(execLine);
  head.append(text, inspectLink(el("a", "inspect-link", "Inspect ›"), current.id));
  box.append(head);
  // Without readable run records, nothing from an earlier read is shown as current activity.
  const activity = recordsRead && activeRuns(view);
  if (activity) box.append(activity);
  box.append(executionConsole(current.id));
  const usage = recordsRead && usageRows(view);
  if (usage) box.append(usage);
}

/* Read-only console: one retained DOM node, latest workflow only, no input/control. */
const executionLogChoices = new Map();
const executionLog = {task: null, workflow: null, node: null, body: null, summary: null,
  manual: null, running: false, generation: 0, pending: null, pages: [], follow: true};
function executionConsole(id) {
  id = String(id);
  if (executionLog.task !== id) {
    logReadHealth = {};
    showReadHealth();
    Object.assign(executionLog, {task:id, workflow:null, manual:null, pending:null, pages:[], follow:true, queued:null});
    executionLog.generation++;
    const node = el("details", "execution-log");
    const summary = el("summary", null, "Execution log · Loading…");
    const body = el("pre", "execution-log-output", "Live activity data unavailable");
    body.tabIndex = 0; body.setAttribute("aria-label", "Captured execution output");
    const note = el("p", "quiet execution-log-note", "Captured output · untimestamped output grouped by phase");
    node.append(summary, note, body);
    summary.addEventListener("click", event => {
      event.preventDefault(); executionLog.manual = !node.open; node.open = executionLog.manual;
      if (executionLog.workflow) executionLogChoices.set(id + ":" + executionLog.workflow, executionLog.manual);
      if (node.open && executionLog.follow) body.scrollTop = body.scrollHeight;
    });
    body.addEventListener("scroll", () => {
      const log = executionLog;
      log.follow = body.scrollHeight - body.scrollTop - body.clientHeight < 40;
      if (body.scrollTop < 80 && log.pages[0]?.older) refreshExecutionLog("older", true);
      else if (log.follow) refreshExecutionLog(log.pages.at(-1)?.newer ? "newer" : "latest", true);
    });
    Object.assign(executionLog, {node, summary, body, note});
    refreshExecutionLog();
  }
  return executionLog.node;
}
function paintExecutionLog(mode) {
  const log = executionLog, body = log.body;
  const top = body.getBoundingClientRect().top;
  const anchor = [...body.children].find(n => n.getBoundingClientRect().bottom > top);
  const anchorId = anchor?.dataset.row, anchorTop = anchor?.getBoundingClientRect().top;
  const oldTop = body.scrollTop;
  const rows = log.pages.flatMap(page => page.lines || []);
  const nodes = rows.map((line, index) => {
    const n = el("span", null, "[" + line.source + (line.capture === "commands" ? " · command log" : "") + "] " + line.text + (index < rows.length - 1 ? "\n" : ""));
    n.dataset.row = line.id || String(index); return n;
  });
  body.replaceChildren(...nodes);
  if (!rows.length) body.textContent = log.running ? "Waiting for worker output…" : "Live activity data unavailable";
  if (mode === "latest") body.scrollTop = body.scrollHeight;
  else {
    const retained = [...body.children].find(n => n.dataset.row === anchorId);
    body.scrollTop = retained ? body.scrollTop + retained.getBoundingClientRect().top - anchorTop : oldTop;
  }
}
async function refreshExecutionLog(mode = "latest", fromScroll = false) {
  const log = executionLog;
  if (!log.task) return;
  if (log.pending) { if (fromScroll) log.queued = mode; return; }
  const cursor = mode === "older" ? log.pages[0]?.older : mode === "newer" ? log.pages.at(-1)?.newer : null;
  if (mode !== "latest" && !cursor) return;
  const generation = log.generation, task = log.task;
  const request = api("/api/execution-log/" + encodeURIComponent(task) + (cursor ? "?cursor=" + encodeURIComponent(cursor) : ""));
  log.pending = request;
  try {
    const data = await request;
    if (generation !== log.generation || task !== log.task || String(data.task_id) !== task) return;
    if (inspectId === null && activeTab === "observability") {
      logReadHealth = data.read_health || {};
      showReadHealth();
    }
    if (data.reset) {
      log.pages = []; log.follow = true;
      log.note.textContent = "Captured history changed; refreshing available output…";
      return;
    }
    const changed = log.workflow !== data.workflow_id;
    if (changed) {
      log.workflow = data.workflow_id; log.manual = executionLogChoices.get(task + ":" + data.workflow_id) ?? null;
      log.pages = []; log.follow = true; mode = "latest";
    }
    log.running = data.running === true;
    log.node.hidden = !data.workflow_id;
    log.node.open = log.manual === null ? log.running : log.manual;
    const seconds = data.elapsed_seconds;
    const elapsed = Number.isFinite(seconds) ? " · " + Math.floor(seconds / 60) + "m " + seconds % 60 + "s" : "";
    const status = data.running && data.activity?.state !== "fresh" ? quietLabel(data.activity) : data.status;
    log.summary.textContent = "Execution log · " + (status || "Unknown") + elapsed;
    log.note.textContent = "Captured output · untimestamped output grouped by phase";
    // Poll status while reading, but keep the frozen history window and its scroll anchor.
    if (mode === "latest" && log.pages.length && (!log.follow || log.pages.at(-1)?.newer)) return;
    if (mode === "older") { log.pages.unshift(data); log.pages = log.pages.slice(0, 3); }
    else if (mode === "newer") { log.pages.push(data); log.pages = log.pages.slice(-3); }
    else {
      const same = JSON.stringify(log.pages[0]?.lines) === JSON.stringify(data.lines);
      log.pages = [data];
      if (same && data.lines?.length) { log.body.scrollTop = log.body.scrollHeight; return; }
    }
    paintExecutionLog(mode);
  } catch {
    if (generation === log.generation) {
      log.summary.textContent = "Execution log · Unavailable";
      log.note.textContent = "Could not refresh captured output. Retained output remains below.";
    }
  } finally {
    if (log.pending === request) {
      log.pending = null;
      const queued = log.queued; log.queued = null;
      if (queued) refreshExecutionLog(queued);
    }
  }
}

/* ---- task selection: always one specific available task; display only ---- */

const OBS_SELECTION_KEY = "harmony.observability.task";
let obsSelection = storedSelection(); // a saved choice is an explicit historical selection
let obsExplicitSelection = obsSelection !== null;
let obsManualSelection = false; // only a deliberate choice in this page pins against a new managed run
let obsManagedWorkflow = null;
let obsManagedSeen = new Set();
let obsLast = null;        // the latest data read: {views, cards, recordsRead, stale, notes}
const obsTitles = new Map(); // task id -> last known title, for labels only
let pickerSignature = "";
let pickerIds = [];        // the task ids last offered, kept available while a read fails
let obsCompleted = null;   // canonical task completion from the latest successful read
let obsLatestCompletion = null;

// The choice survives reloads in this browser; without storage it lasts for this page only.
function storedSelection() {
  try { return localStorage.getItem(OBS_SELECTION_KEY) || null; } catch { return null; }
}

function setSelection(id, explicit = true) {
  obsSelection = id === null ? null : String(id);
  obsExplicitSelection = explicit && obsSelection !== null;
  if (explicit) obsManualSelection = obsSelection !== null;
  try {
    if (!obsExplicitSelection) localStorage.removeItem(OBS_SELECTION_KEY);
    else localStorage.setItem(OBS_SELECTION_KEY, obsSelection);
  } catch { /* storage unavailable */ }
}

// Ascending task number; non-numeric ids, if any, after the numbered ones.
function byTaskNumber(a, b) {
  const x = Number(a), y = Number(b);
  if (isNaN(x) !== isNaN(y)) return isNaN(x) ? 1 : -1;
  return (x - y) || (a < b ? -1 : a > b ? 1 : 0);
}

/* Selectable tasks: every task with confirmed running activity and every In
 * Progress card (with or without run records), lowest number first. After a
 * failed read the tasks offered before, and the chosen one, stay available:
 * a task disappears only when a successful read no longer contains it. */
function selectableTasks(views, cards, stale) {
  const ids = new Set(stale ? [...pickerIds, ...(obsSelection === null ? [] : [obsSelection])] : []);
  runningTasks(views).forEach((t) => ids.add(String(t.id)));
  cards.filter((c) => c.board && c.board.stage === "In Progress").forEach((c) => ids.add(String(c.id)));
  return [...ids].sort(byTaskNumber);
}

/* None: a calm empty state. One: its number as plain text. Several: a list of
 * task numbers only. Options are replaced only when they change, so an open
 * list or keyboard focus survives refreshes. While the walkthrough previews a
 * recorded example, the picker names that example instead, so the number, name
 * and overview never disagree; the stored choice is untouched and returns after.
 * With no active task, the last completed task is named as such, never as active. */
function renderTaskPicker(ids, stale, guidedId = null, completedId = null) {
  const select = document.getElementById("task-select");
  const single = document.getElementById("task-single");
  const name = document.getElementById("task-name");
  const completed = guidedId === null && obsSelection === null && completedId !== null;
  document.getElementById("task-picker-label").textContent = guidedId !== null ? "Walkthrough example"
    : completed ? "Last completed" : "Task shown";
  pickerIds = ids;
  const signature = JSON.stringify(ids);
  if (signature !== pickerSignature) {
    pickerSignature = signature;
    select.replaceChildren(...ids.map((id) => {
      const option = el("option", null, "#" + id);
      option.value = id;
      return option;
    }));
  }
  const shown = guidedId !== null ? guidedId : completed ? completedId : obsSelection;
  const several = guidedId === null && ids.length > 1;
  // Hiding the focused list would drop keyboard focus to the page; keep it on the task shown instead.
  const focused = document.activeElement;
  const refocus = !several && focused === select;
  const focusList = several && focused === single;
  select.hidden = !several;
  single.hidden = several;
  single.dataset.state = completed ? "completed" : shown !== null ? "task" : stale ? "unknown" : "empty";
  single.textContent = shown !== null ? "#" + shown : stale ? "Active tasks unknown" : "No active tasks";
  if (several) select.value = shown;
  if (refocus) single.focus({preventScroll:true});
  if (focusList) select.focus({preventScroll:true});
  // Keep the selector's accessible description; the visible title is in the detail heading.
  name.hidden = true;
  name.textContent = shown !== null ? obsTitles.get(shown) || "Task name unknown" : "";
}

function showRunningCount(views, cards = [], progressRead = true) {
  const node = document.getElementById("running-count");
  if (!views) {
    node.dataset.state = "unknown";
    node.textContent = "Running tasks unknown · run records could not be read";
    return;
  }
  const n = runningTasks(views).length;
  const quiet = views.filter(view => view.live.some(isQuietRun) && !view.live.some(isConfirmedRun)).length;
  if (!n && !quiet && readHealth["run records"]) {
    node.dataset.state = "unknown";
    node.textContent = "Activity could not be confirmed";
    return;
  }
  if (!n && !progressRead) {
    node.dataset.state = "unknown";
    node.textContent = "Task progress unavailable · board could not be read";
    return;
  }
  const inProgress = cards.filter(card => card.board?.stage === "In Progress" && !["DONE", "CANCELLED"].includes(card.status)).length;
  node.dataset.state = n ? "running" : quiet ? "quiet" : inProgress ? "progress" : "idle";
  node.textContent = n ? n + " task" + (n === 1 ? "" : "s") + " with confirmed running activity"
    : quiet ? quiet + " task" + (quiet === 1 ? "" : "s") + " with quiet recorders"
    : inProgress ? inProgress + " task" + (inProgress === 1 ? "" : "s") + " in progress"
    : "No task currently in progress";
}

function renderObservability() {
  if (!obsLast) return;
  const { views, cards, recordsRead, stale, notes } = obsLast;
  views.forEach((v) => v.title && obsTitles.set(String(v.task_id), v.title));
  cards.forEach((c) => c.title && obsTitles.set(String(c.id), c.title));
  if (!stale) {
    const managed = cards.filter(c => c.execution?.active && c.execution?.workflow_id
      && ["running", "launching", "pending", "waiting_provider"].includes(c.execution.state));
    const identityOf = c => String(c.id) + ":" + c.execution.workflow_id;
    const current = (!obsManagedSeen.size && managed.find(c => String(c.id) === String(obsQueue?.current?.task_id)))
      || managed.find(c => !obsManagedSeen.has(identityOf(c)))
      || managed.find(c => String(c.id) === String(obsQueue?.current?.task_id))
      || managed.find(c => identityOf(c) === obsManagedWorkflow) || managed[0];
    managed.forEach(c => obsManagedSeen.add(identityOf(c)));
    const identity = current ? String(current.id) + ":" + current.execution.workflow_id : null;
    if (identity && identity !== obsManagedWorkflow && !obsManualSelection) setSelection(current.id, false);
    obsManagedWorkflow = identity;
  }
  const activeIds = selectableTasks(views, cards, stale);
  const known = new Set([...cards.map(c => String(c.id)), ...views.map(v => String(v.task_id))]);
  if (!stale && ((obsExplicitSelection && !known.has(obsSelection))
      || (!obsExplicitSelection && !activeIds.includes(obsSelection)))) {
    setSelection(activeIds.length ? activeIds[0] : null, false);
  }
  if (!stale) {
    obsLatestCompletion = lastCompletedTask(cards);
    obsCompleted = obsLatestCompletion?.id || null;
  }
  // Retained managed output stays reachable while unrelated direct work is in progress.
  const history = cards.filter(c => c.status === "DONE" && (!activeIds.length || c.execution?.workflow_id)).map(c => String(c.id));
  const ids = [...new Set([...activeIds, ...(activeIds.length || history.length > 1 ? history : []),
    ...(obsExplicitSelection && obsSelection !== null ? [obsSelection] : [])])].sort(byTaskNumber);
  renderLatestCompletion(obsLatestCompletion, stale, cards);
  const completedId = obsSelection === null ? obsCompleted : null;
  renderTaskPicker(ids, stale, null, completedId);
  showRunningCount(recordsRead ? views : null, cards, !stale);
  const pick = (id, reason) => ({ id: String(id), reason, title: obsTitles.get(String(id)),
    view: views.find((v) => String(v.task_id) === String(id)) || null,
    card: cards.find((c) => String(c.id) === String(id)) || null });
  const current = obsSelection !== null ? pick(obsSelection, "selected")
    : completedId !== null ? pick(completedId, "completed") : null;
  // After a failed read, emptiness proves nothing; the notes say what failed.
  const emptyText = stale || !recordsRead || readHealth["run records"] ? null : views.length ? "No task is running or In Progress."
    : "Nothing is running or in progress, and no runs are recorded yet.";
  renderOverview(document.getElementById("overview"), current, notes, recordsRead, emptyText);
}

// Display only: no request is sent and no task changes.
document.getElementById("task-select").addEventListener("change", (event) => {
  if (!event.target.value) return;
  setSelection(event.target.value);
  renderObservability();
});

/* System state comes from the orchestration controller, never historical run snapshots. */
function runState(views, board = null) {
  const reported = board?.queue?.orchestration || controllerStatus;
  const control = reported?.reading ? reported.reading.value : reported;
  if (!control || (reported.reading && reported.reading.state !== "fresh")) {
    return { state: "unknown", text: "Status unknown", title: "Orchestration status could not be read." };
  }
  if (control.state === "stopping") return { state: "unconfirmed", text: "Stopping…", title: "Waiting for managed workers to stop." };
  if (["paused", "stopped"].includes(control.state)) return { state: "paused", text: "Paused", title: "Automated orchestration is paused. Direct sessions remain available." };
  if (control.system_state === "running") return { state: "running", text: "Workflow active", title: "Managed coordinator or worker activity is in progress." };
  if (control.system_state === "ready") return { state: "idle", text: "Ready", title: "Orchestration is enabled." };
  return { state: "unknown", text: "Status unknown", title: "The controller has not reported its current system state." };
}

function showRunState(views, board = null) {
  const s = runState(views, board);
  const node = document.getElementById("run-state");
  node.dataset.state = s.state;
  node.title = s.title + (s.state === "paused" ? "" : " · checked " + new Date().toLocaleTimeString());
  document.getElementById("run-state-text").textContent = s.text;
}

function obsViews(obs) {
  // A scoped read (/api/observability/<id>) carries every live run, which is all the run state needs.
  if (obs.status === "fulfilled" && obs.value.available && obs.value.live) return [{ live: obs.value.live }];
  return obs.status === "fulfilled" && obs.value.available ? obs.value.tasks : null;
}

let runStateLoad = null;
function refreshRunState() {
  if (runStateLoad) return runStateLoad;
  runStateLoad = Promise.allSettled([api("/api/observability")]).then(([obs]) => {
    showRunState(obsViews(obs));
  }).finally(() => { runStateLoad = null; });
  return runStateLoad;
}

let obsContentKey = null;
let obsLoad = null;
function loadObservability() {
  if (obsLoad) return obsLoad;
  obsLoad = refreshObservability().finally(() => { obsLoad = null; });
  return obsLoad;
}
async function refreshObservability() {
  const meta = document.getElementById("obs-meta");
  const [obs, board] = await Promise.allSettled([api("/api/observability"), api("/api/board")]);
  if (tourDialog.open) return;
  if (inspectId === null && activeTab === "observability") {
    const current = obs.status === "fulfilled" ? obs.value : board.status === "fulfilled" ? board.value : null;
    if (current) {
      readHealth = current.read_health || {};
      sensorHealth = current.sensor_health || {};
    }
    showReadHealth();
  }
  showRunState(obsViews(obs), board.status === "fulfilled" ? board.value : null);
  // Keep selection through failed reads, but never retain an earlier live-activity
  // claim as current when its source could not be refreshed.
  if (obs.status === "rejected" && board.status === "rejected") {
    obsLast = { views: [], cards: [], recordsRead: false, stale: true,
      notes: ["The companion data could not be loaded."] };
    renderObservability();
    meta.textContent = "";
    return;
  }
  const notes = [];
  if (obs.status === "rejected") notes.push("Run records could not be loaded: " + obs.reason.message);
  else if (!obs.value.available) notes.push("Run records are not available in this installation.");
  if (board.status === "rejected") notes.push("The board could not be loaded: " + board.reason.message);
  renderQuota();
  if (board.status === "fulfilled") {
    obsQueue = board.value.queue || null;
    renderCompletionResults(board.value);
  }
  obsLast = { views: obsViews(obs) || [], cards: board.status === "fulfilled" ? board.value.cards : [],
    recordsRead: obsViews(obs) !== null, stale: obs.status === "rejected" || board.status === "rejected", notes };
  const key = JSON.stringify([obsLast, obsQueue, obsSelection]);
  if (key !== obsContentKey) { preserveReading(document.getElementById("overview"), renderObservability); obsContentKey = key; }
  await refreshExecutionLog();
  meta.textContent = "";
}

/* ---- Inspect Task: one task's full report, a secondary view (#inspect/<id>) ---- */

let inspectId = null;   // the task shown while the view is open
let inspectFrom = null; // the tab it was opened from
let inspectReturnScroll = 0;
let restoreInspectScroll = null;
let inspectBusy = null; // the task a read is in flight for; switching tasks starts its own read at once

function inspectLink(node, id) {
  node.href = "#inspect/" + encodeURIComponent(id);
  node.dataset.inspect = String(id);
  node.setAttribute("aria-label", "Inspect task #" + id);
  node.addEventListener("click", () => { if (inspectId === null) { inspectFrom = activeTab; inspectReturnScroll = window.scrollY; } });
  return node;
}

function closeInspectView() {
  inspectId = null;
  inspectFrom = null;
  document.getElementById("inspect").hidden = true;
}

function showInspect(id) {
  const body = document.getElementById("inspect-body");
  if (inspectId !== id) {
    window.scrollTo(0, 0);
    body.replaceChildren();
    delete body.dataset.task;
    delete body.dataset.shown;
    document.getElementById("inspect-meta").textContent = "Loading…";
  }
  inspectId = id;
  document.body.dataset.view = "inspect";
  placeUpdateHealth(false);
  Object.values(TABS).forEach((panel) => { document.getElementById(panel).hidden = true; });
  document.getElementById("inspect-back").textContent = "← Back to "
    + (inspectFrom === "observability" ? "Observability" : "Tasks");
  document.getElementById("inspect").hidden = false;
  const title = document.getElementById("inspect-title");
  title.textContent = "Inspect task #" + id;
  title.focus();
  return loadInspect();
}

function leaveInspect() {
  if (inspectId !== null) { restoreInspectScroll = inspectReturnScroll; location.hash = "#" + (inspectFrom || "kanban"); }
}

/* Open Inspect at Preparation & readiness (route() focuses it once loaded). */
let inspectFocus = null; // "prepare" | "decision": brought into view and focused after the next load
function openPrepare(id) {
  if (inspectId === null) inspectFrom = activeTab;
  const target = "#inspect/" + encodeURIComponent(id) + "/prepare";
  if (location.hash === target) {
    inspectFocus = "prepare";
    return showInspect(String(id));
  }
  location.hash = target;
}

function focusSection(selector) {
  const node = document.querySelector("#inspect-body " + selector);
  if (!node) return false;
  // A section kept in a collapsed disclosure (Preparation & readiness) is opened to be brought into view.
  for (let details = node.closest("details"); details; details = details.parentElement?.closest("details") || null) details.open = true;
  if (typeof node.scrollIntoView === "function") node.scrollIntoView({ block: "start" });
  node.focus({ preventScroll: true });
  return true;
}

function shortApprovalSummary(value) {
  const text = String(value || "Task objective was not recorded.").replace(/\s+/g, " ").trim();
  const first = text.match(/^.*?[.!?](?:\s|$)/)?.[0]?.trim() || text;
  return first.length <= 240 ? first : first.slice(0, 237).replace(/\s+\S*$/, "") + "…";
}

/* A plain-language purpose for the report's opening line, picked from the recorded brief by fixed rules (never a
 * model): queue/origin/authorization boilerplate sentences are skipped, and at most two sentences are kept. The
 * full brief stays available unchanged in the report's details. */
const BRIEF_BOILERPLATE = new RegExp("^(?:queue only|backlog\\b|to do only|origin\\b|preparation(?:/| and )specification only"
  + "|(?:no|nothing) (?:implementation|paid|model|provider|release|commit|run)|separate from\\b|preserve the existing separation"
  + "|validation commands\\b|use python3\\b|acceptance(?: criteria)?\\b)", "i");

function purposeSummary(value) {
  const text = String(value || "").replace(/\s+/g, " ").trim();
  if (!text) return shortApprovalSummary(value);
  const sentences = text.split(/(?<=[.!?])\s+/).filter(Boolean)
    // "QUEUE ONLY — origin /path. Make …": a leading label clause is boilerplate too.
    .map(s => s.replace(/^(?:queue only|backlog(?: \/ to do)?(?: only)?)\s*[—–:-]\s*/i, ""));
  const kept = [];
  for (const sentence of sentences) {
    if (BRIEF_BOILERPLATE.test(sentence) || /^\/\S+\.?$/.test(sentence)) continue;
    if (kept.length && kept.join(" ").length + sentence.length > 240) break; // a second sentence only if both are short
    kept.push(sentence);
    if (kept.length === 2) break;
  }
  if (!kept.length) return shortApprovalSummary(text);
  const purpose = kept.join(" ").replace(/[.!?]?$/, (end) => end || ".").replace(/^(.)/, (c) => c.toUpperCase());
  return purpose.length <= 320 ? purpose : purpose.slice(0, 317).replace(/\s+\S*$/, "") + "…";
}

function reportDescription(card, purpose) {
  const block = el("div");
  const path = card?.project_path;
  if (card) {
    const label = el("p", "report-project", "Project · " + (path ? path.split("/").pop() || path : "Unassigned"));
    if (path) label.title = path;
    block.append(label);
    if (card.project_options?.length) block.append(projectAssignmentForm(card));
  }
  block.append(el("p", "report-objective", purpose));
  return block;
}

function projectAssignmentForm(card) {
  const form = el("form", "project-assignment");
  const select = el("select");
  select.setAttribute("aria-label", "Assign project");
  const assigned = card.board.project_assignment;
  const placeholder = el("option", null, assigned ? "Automatic assignment" : "Choose a project");
  placeholder.value = "";
  placeholder.disabled = !assigned;
  select.append(placeholder);
  const names = card.project_options.map(path => path.split("/").pop() || path);
  card.project_options.forEach((path, index) => {
    const name = names[index];
    const option = el("option", null, names.indexOf(name) === names.lastIndexOf(name) ? name : path);
    option.value = path;
    option.title = path;
    select.append(option);
  });
  select.value = assigned || "";
  const save = el("button", "ghost small", assigned ? "Save project" : "Assign project");
  save.type = "submit";
  save.disabled = true;
  const feedback = el("span", "hint");
  feedback.setAttribute("role", "status");
  select.addEventListener("change", () => { save.disabled = select.value === (assigned || ""); });
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (save.disabled) return;
    save.disabled = true;
    select.disabled = true;
    feedback.textContent = "";
    try {
      await api("/api/tasks/" + card.id + "/project", {method: "PATCH", body: JSON.stringify({
        expected_revision: card.board.revision, project_path: select.value || null,
      })});
      await loadInspect();
      await load();
    } catch (error) {
      feedback.textContent = error.payload?.stale ? "The card changed. Reopen Inspect and try again." : error.message;
      select.disabled = false;
      save.disabled = false;
    }
  });
  form.append(select, save, feedback);
  return form;
}

function taskWithoutRuns(card, note) {
  const section = el("article", "obs-task");
  const head = el("div", "obs-head");
  head.append(el("h3", null, "Task #" + card.id + (card.title ? " — " + card.title : "")));
  if (card.status) head.append(tag("status " + card.status));
  section.append(head);
  const authorization = currentAuthorizationPanel(card);
  if (authorization && (card.approvals || []).some(r => r.effective_state === "pending")) section.append(authorization);
  section.append(reportDescription(card, purposeSummary(card.details)));
  section.append(reportSummary({runs: [], checks: [], reviews: []}, null, card, null));
  if (card.outcome?.offer?.state === "environment_recovery") section.append(cardOutcome(card));
  section.append(reportDetails("Preparation & readiness", "early-preparation", preparationPanel(card, true)));
  section.append(el("p", "quiet", note), reportDetails("Task record, approvals & history", "early-ticket", ticketRecord(card)));
  return section;
}

function shown(value) {
  if (value === null || value === undefined || value === "") return "none";
  if (typeof value === "object") return value.kind ? value.kind + " closure" : JSON.stringify(value);
  return String(value);
}

function historyLine(entry) {
  if (!entry || typeof entry !== "object") return String(entry);
  const changes = Object.entries(entry.changes || {}).map(([name, change]) =>
    name + ": " + shown(change && change.from) + " → " + shown(change && change.to));
  if ((entry.board_fields || []).length) changes.push("board " + entry.board_fields.join(", "));
  const action = entry.action === "manual_close" && entry.by === "codex-lifecycle"
    ? "Completed by Codex" : String(entry.action || "change").replace(/_/g, " ");
  return [entry.at || "time unknown", entry.by || UNKNOWN, action]
    .join(" · ") + (changes.length ? " — " + changes.join("; ") : "");
}

/* The canonical ticket as stored: details, status, closure and history. */
function ticketRecord(card) {
  const box = el("div");
  const fields = el("dl", "fields");
  const row = (label, text) => {
    const dd = el("dd");
    field(dd, text);
    fields.append(el("dt", null, label), dd);
  };
  row("Status", card.status);
  row("Details", card.details);
  const cancellation = card.cancellation;
  if (cancellation) {
    row("Cancellation", cancellation.pending
      ? "Pending since " + (cancellation.requested_at || UNKNOWN) + " (requested by " + (cancellation.requested_by || UNKNOWN)
        + "); the task stays unarchived until nothing of it runs"
      : "Cancelled at " + (cancellation.finalized_at || UNKNOWN) + "; archived. It never counts as Done");
    if (cancellation.reason) row("Cancellation reason", cancellation.reason);
    if ((cancellation.pending_reasons || []).length) row("Still pending because", cancellation.pending_reasons.join("; "));
    if (cancellation.action) row("What to do", cancellation.action);
    row("Force-stop", cancellation.limitation);
  }
  const blocker = (card.meta || {}).blocker;
  if (blocker && blocker.source === "next_action_text") row("Blocker / approval source", blocker.provenance);
  if (card.closure) row("Closure", card.closure.label);
  if (card.completion) row("Completion", card.completion.label);
  if (card.closure && card.closure.note) row("Completion summary", card.closure.note);
  if (card.completion && (card.completion.reasons || []).length) {
    row("Not supported by the records", card.completion.reasons.join("; "));
  }
  const board = card.board || {};
  if (board.intake_notice) row("At intake", board.intake_notice);
  if (board.archived) row("Board", card.status === "CANCELLED"
    ? "Archived as Cancelled; only Reopen brings it back to To Do, and nothing is started"
    : "Archived (visibility only; restore it from Archived on Tasks)");
  if (card.original_title) row("Original title", card.original_title);
  (card.relations || []).filter((r) => r.type === "follow_up_of").forEach((r) => row("Follow-up of", "Task #" + r.task_id));
  if ((card.followed_up_by || []).length) row("Followed up by", card.followed_up_by.map((id) => "Task #" + id).join(", "));
  box.append(fields);
  const execution = executionBlock(card);
  if (execution) box.append(execution);
  const approvals = approvalBlock(card, (card.approvals || []).filter((request) =>
    request.effective_state !== "pending"),
  "Approval history", false);
  if (approvals) box.append(approvals);
  box.append(manualAudit(card));
  box.append(el("h4", null, "History"));
  const history = card.history || [];
  if (!history.length) box.append(el("p", "hint", "No history recorded on this ticket."));
  else {
    const list = el("ol", "hint");
    history.forEach((entry) => list.append(el("li", null, historyLine(entry))));
    box.append(list);
  }
  return box;
}

/* The stored manual record check, read only. It was a card badge; it is not tests, review or a
 * completion, and Done never implies it. */
function manualAudit(card) {
  const board = card.board || {};
  const section = el("section", "manual-audit");
  section.setAttribute("aria-label", "Manual audit");
  section.append(el("h4", null, "Manual audit"));
  const list = el("dl", "fields");
  const value = board.verification === "verified" ? "Record checked" : isUnknown(board.verification)
    ? "Record unchecked" : "Recorded value: " + board.verification;
  const dd = el("dd", null, value);
  dd.dataset.verification = isUnknown(board.verification) ? UNKNOWN : String(board.verification);
  list.append(el("dt", null, "Record check"), dd);
  section.append(list, el("p", "hint", RECORD_TITLES[board.verification === "verified" ? "verified" : "unknown"]
    + " Done does not imply it."));
  return section;
}

/* Role settings as recorded for a Start or its approval offer, with where each value came from. */
function roleSettings(settings) {
  const list = el("ul", "hint execution-roles");
  const sources = (settings && settings.sources) || {};
  Object.entries((settings && settings.roles) || {}).forEach(([role, s]) => {
    const from = sources[role] || {};
    list.append(el("li", null, role + ": " + [s.provider, s.model, s.effort].map((v) => v || "not configured").join(" · ")
      + " (" + ["provider", "model", "effort"].map((k) => from[k] || "?").join(", ") + ")"));
  });
  if (settings && settings.correction_ceiling !== undefined) {
    list.append(el("li", null, "correction ceiling: " + settings.correction_ceiling
      + (sources.correction_ceiling ? " (" + sources.correction_ceiling + ")" : "")));
  }
  if (settings && settings.unattended) {
    list.append(el("li", null, "separate retries: validation " + settings.unattended.validation_retries
      + " · provider/worker recovery " + settings.unattended.recovery_retries));
  }
  if (settings && settings.budget) {
    list.append(el("li", null, "approved budget: " + [
      settings.budget.max_minutes !== undefined ? settings.budget.max_minutes + " provider minutes" : null,
      settings.budget.max_usd !== undefined ? "$" + settings.budget.max_usd + " estimated" : null,
    ].filter(Boolean).join(" · ") + (settings.complex ? " (complex task)" : "")));
  }
  return list;
}

/* The task's selected-task workflow, from its ledger and the recorder's proof; a stage never decides it. */
function phaseLine(phase) {
  return "Current phase: " + phase.text + (phase.model === "running" ? " · model running (recorder confirmed)"
    : phase.model === "none" && phase.workflow ? " · " + NO_MODEL : "");
}

function executionBlock(card) {
  const execution = card.execution;
  if (!execution) return null;
  const box = el("section", "execution");
  box.setAttribute("aria-label", "Execution");
  box.append(el("h4", null, "Execution"));
  // The same current phase as the card, then the ledger's own record of the workflow.
  const phase = taskPhase(card);
  if (phase) {
    const current = el("p", "execution-phase", phaseLine(phase));
    current.title = phase.title;
    box.append(current);
    if (phase.repair) box.append(el("p", "hint", "Repair run " + phase.repair.join(", ") + " is separate from this "
      + "task's own implementation. " + (execution.workflow_id ? "Workflow " + execution.workflow_id
      + " is earlier history, not the current state." : "")));
  }
  box.append(el("p", null, phase && phase.repair
    ? "Recorder-confirmed repair run " + phase.repair.join(", ")
      + (execution.workflow_id ? " · last workflow " + execution.workflow_id : "")
    : execution.label + (execution.workflow_id ? " · workflow " + execution.workflow_id : "")
      + (execution.node ? " · " + execution.node + " (" + execution.run_id + ")" : "")));
  if (execution.reason) box.append(el("p", "hint", execution.reason));
  const snapshot = inspectQueue;
  const blockedHead = snapshot?.paused?.task_id === card.id && snapshot.paused.kind === "serial_failure";
  if (blockedHead && execution.continue_action && execution.state !== "running"
      && card.outcome?.offer?.state !== "environment_recovery") {
    const resume = el("button", "ghost small", execution.continue_action === "activate_approved" ? "Retry approved continuation" : "Continue");
    resume.type = "button";
    resume.addEventListener("click", () => queueCall("decide", { decision: "continue", task_id: card.id }, resume, snapshot));
    box.append(resume);
  } else if (execution.continue_action === "activate_approved"
      || (snapshot?.available && !queuePlace(card.id, snapshot) && ["dispatch", "resume"].includes(execution.continue_action))) {
    const retry = execution.continue_action === "activate_approved";
    const resume = el("button", "ghost small", retry ? "Retry approved continuation" : "Continue");
    resume.type = "button";
    const offer = retry ? {request_id: execution.approval_request_id}
      : {workflow_id: execution.workflow_id, expected_revision: card.board.revision};
    resume.addEventListener("click", () => startOffer(card.id, offer, resume));
    box.append(resume);
  }
  if (execution.state !== "running") {
    box.append(el("p", "hint", "Only the recorder's live proof shows Running. A card's stage or status never shows "
      + "whether a process stopped."));
  }
  if (execution.settings) box.append(roleSettings(execution.settings));
  if (execution.active && execution.state === "stopped" && !execution.continue_action) {
    box.append(el("p", "hint", "Nothing of this workflow runs. To continue, use Move to To Do on the card and press "
      + "Start: unchanged work resumes this workflow; changed work needs its own authorization."));
  } else if (execution.active && ["uncertain", "recovery_required"].includes(execution.state)) {
    box.append(el("p", "hint", "The workflow stays guarded until the recorder's evidence settles it; nothing is "
      + "retried or released automatically."));
  }
  return box;
}

/* Approval requests recorded on the ticket. Only an existing, current, pending request gets
 * buttons, and a decision sends back exactly the request, task, gate, action and binding shown. */
// Request Changes feedback drafts, keyed by request id AND binding so a draft never carries over to
// another request (or a reissued one); they survive the 3 s refresh and are dropped once decided.
const approvalDrafts = {}; // key -> {open, text, error}
const checkpointChoices = {}; // explicit, unchecked-by-default consent for one execution offer
const approvalBusy = new Set(); // keys with a decision in flight: no duplicate submissions
let approvalResult = null; // {task, request, ok, headline, text}: what the last decision did and what is next
const FEEDBACK_LIMIT = 1000;
const DECIDED_HEADLINES = { approve: "Approved", request_changes: "Changes requested", defer: "Deferred",
  approved: "Approved", changes_requested: "Changes requested", deferred: "Deferred" };
const draftKey = (request) => request.id + "|" + request.binding_token;

/* What a decided request did, from its stored decision: shown on every reload, so buttons that are
 * gone are explained and feedback given with Request Changes is visible. Nothing is invented: an
 * older Request Changes without feedback says so. */
function decidedExplanation(request) {
  const d = request.decision || {};
  const box = el("div", "approval-decided");
  const who = " by " + (d.by || UNKNOWN) + (d.via ? " via " + d.via : "") + " at " + (d.at || UNKNOWN);
  box.append(el("p", null, (DECIDED_HEADLINES[request.state] || String(request.state).replace(/_/g, " ")) + who
    + ". This request is decided, so it offers no buttons."));
  if (request.state === "changes_requested") {
    box.append(d.note ? el("p", "approval-feedback-text", "Feedback: " + d.note)
      : el("p", "hint", "No feedback was supplied with this earlier decision."));
  } else if (d.note) {
    box.append(el("p", "hint", "Note: " + d.note));
  }
  if (request.next_step) box.append(el("p", "hint approval-next", "Next: " + request.next_step));
  return box;
}

function isScopeBudget(amendment) {
  return amendment?.source === "scope_budget" ||
    (amendment?.source === "saved_scope" && Object.hasOwn(amendment, "additional_budget"));
}

function amendmentProblem(amendment) {
  if (!amendment) return null;
  if (isScopeBudget(amendment)) {
    const required = [
      ["proposal_id", amendment.proposal_id, v => typeof v === "string" && v.length > 0],
      ["workflow_id", amendment.workflow_id, v => typeof v === "string" && v.length > 0],
      ["next_node", amendment.next_node, v => typeof v === "string" && v.length > 0],
      ["definition.scope.in_scope", amendment.definition?.scope?.in_scope, Array.isArray],
      ["definition.scope.out_of_scope", amendment.definition?.scope?.out_of_scope, Array.isArray],
      ["added_scope", amendment.added_scope, Array.isArray],
      ["removed_scope", amendment.removed_scope, Array.isArray],
      ["additional_budget.max_minutes", amendment.additional_budget?.max_minutes, v => Number.isFinite(v) && v >= 0],
      ["total_budget.max_minutes", amendment.total_budget?.max_minutes, v => Number.isFinite(v) && v > 0],
      ["usage.minutes", amendment.usage?.minutes, v => Number.isFinite(v) && v >= 0],
    ];
    const invalid = required.find(([, value, valid]) => !valid(value));
    if (invalid) return "Missing or invalid offer field: " + invalid[0];
  } else if (amendment.source !== "saved_scope" && amendment.source !== "project_profile") {
    if (amendment.source) return "Unsupported amendment type: " + amendment.source;
    if (!amendment.excluded || typeof amendment.excluded !== "object" || Array.isArray(amendment.excluded))
      return "Missing or invalid offer field: excluded";
  }
  return null;
}

function approvalBlock(card, requests = card.approvals || [], heading = "Approval requests",
  showResult = true, controlsFirst = false, onCard = false, stagedQueue = false) {
  if (!requests.length && !(showResult && approvalResult?.task === card.id)) return null;
  const box = el("div", "approvals");
  if (heading) box.append(el("h4", null, heading));
  if (showResult && approvalResult && approvalResult.task === card.id) {
    const result = el("div", "approval-result" + (approvalResult.ok ? "" : " is-error"));
    result.setAttribute("role", approvalResult.ok ? "status" : "alert");
    if (approvalResult.headline) result.append(el("strong", null, approvalResult.headline));
    result.append(el("p", null, approvalResult.text));
    box.append(result);
  }
  requests.slice().reverse().forEach((request) => {
    const key = draftKey(request);
    const item = el("div", "approval");
    item.dataset.request = request.id;
    item.dataset.action = request.action;
    item.dataset.state = request.effective_state;
    const problem = amendmentProblem(request.execution_offer?.validation_amendment);
    if (request.effective_state === "pending" && problem) {
      const notice = el("p", "error", problem + ". Reload the card to review the complete offer.");
      notice.setAttribute("role", "alert");
      item.append(notice);
      box.append(item);
      return;
    }
    if (request.via === "preparation" && request.effective_state === "pending" && !queuePlace(card.id, inspectQueue !== undefined ? inspectQueue : queue)) {
      item.append(el("p", null, request.summary), el("p", "hint", "Choose Start or Queue on the task to confirm these terms."));
      if (request.execution_offer) {
        item.append(managedRunDetails(request.execution_offer, "prepared-" + card.id));
        const delivery = deliveryTerms(request.execution_offer);
        if (delivery) item.append(delivery);
      }
      box.append(item);
      return;
    }
    const prominent = controlsFirst && request.effective_state === "pending";
    if (prominent && card.correction && request.execution_offer?.continuation?.kind === "return_for_corrections") {
      item.append(correctionForm(card, request)); box.append(item); return;
    }
    const supporting = prominent ? el("details", "approval-supporting") : item;
    if (prominent) {
      const execution = request.action === "task_execute";
      const continuation = execution && request.execution_offer?.continuation;
      const amendment = execution && request.execution_offer?.validation_amendment;
      const projectProfile = amendment?.source === "project_profile";
      const combined = isScopeBudget(amendment);
      const savedScope = amendment?.source === "saved_scope";
      const returned = continuation?.kind === "return_for_corrections";
      const queued = execution && stagedQueue;
      // A request from Preparation is request-only: approving it never continues a Start.
      const requestOnly = execution && request.via === "preparation";
      item.append(el("strong", "approval-decision", request.action === "workflow_complete"
        ? (card.correction_result ? "Awaiting your approval" : "Complete this workflow?") : combined ? (amendment.additional_budget.max_minutes ? "Approve scope and additional provider time?" : "Approve scope at the existing provider cap?") : savedScope ? "Authorize execution of the saved scope?"
          : projectProfile ? "Use the updated project validation profile?"
          : amendment ? "Approve task-only validation exceptions?"
          : returned ? "Return this passed workflow for corrections?"
          : queued ? "Approve this task for the queue?"
          : continuation ? "Start this bounded continuation?"
          : requestOnly ? "Approve execution of this task?"
            : execution ? "Start this execution?" : request.action === "commit" ? "Approve local commit?" : "Approve " + request.action.replace(/_/g, " ") + "?"));
      item.append(el("p", "approval-summary", shortApprovalSummary(request.summary)));
      if (returned) {
        item.append(el("strong", null, "Correction scope to approve"),
          el("p", "correction-scope", continuation.scope));
      }
      if (onCard && request.execution_offer) {
        const offer = request.execution_offer;
        item.append(definitionList(offer.acceptance_criteria, "No criteria recorded"),
          managedRunDetails(offer, "execution-run-" + request.id));
      }
      if (combined) {
        item.append(el("strong", null, amendment.proposal_id),
          el("p", null, amendment.additional_budget.max_minutes + " additional provider minutes · "
            + amendment.total_budget.max_minutes + "-minute total cap with prior usage counted ("
            + amendment.usage.minutes + " minutes used)."),
          el("strong", null, "Scope changes"), definitionList(amendment.added_scope, ""));
        if (amendment.removed_scope?.length) item.append(el("strong", null, "Removed from scope"),
          definitionList(amendment.removed_scope, ""));
        item.append(reportDetails("Full amended scope", "amended-scope-" + request.id,
          definitionList([...amendment.definition.scope.in_scope, ...amendment.definition.scope.out_of_scope], "")));
      } else if (savedScope) {
        if (amendment.added_scope.length) item.append(definitionList(amendment.added_scope, ""));
        if (amendment.removed_scope.length) item.append(el("p", "hint", "Removed scope"),
          definitionList(amendment.removed_scope, ""));
      } else if (projectProfile) {
        item.append(el("p", "hint", "The project changed " + amendment.changes.length
          + " generated checks since this workflow was approved. Harmony verified the replacement check files."
          + (amendment.readiness_changed ? " The updated profile also changes readiness probe commands." : "")),
          reportDetails("Changed checks", "validation-amendment-" + request.id,
            definitionList(amendment.changes.map(check => check.previous_command.join(" ") + " → "
              + check.current_command.join(" ")), "")));
      } else if (amendment) {
        const tests = Object.values(amendment.excluded).flat();
        item.append(el("p", "hint", tests.length + " baseline-confirmed cases on " + amendment.baseline.slice(0, 12)),
          reportDetails("Excluded test cases", "validation-amendment-" + request.id, definitionList(tests, "")));
      }
      item.append(el("p", "approval-consequence", request.action === "workflow_complete"
        ? "Approval completes the workflow gate and closes the task if all other gates pass. It does not authorize commit, merge, or publication."
        : combined ? "Approval continues " + amendment.workflow_id + " at " + amendment.next_node + "."
        : savedScope ? "Approval restores " + amendment.workflow_id
          + " at " + (amendment.next_node || "independent review") + ". Prior work, evidence and the existing budget are retained."
          : projectProfile ? "Approval runs the updated checks for " + amendment.workflow_id
          + " and proceeds to independent review if they pass. Existing implementation and queue order are retained."
        : amendment ? "Approval resumes " + amendment.workflow_id + " at validation and independent review. The exceptions apply only to this task."
        : returned ? (queued ? "After Start queue, this execution supersedes the passed workflow and its completion offers, then runs a new bounded correction, validation and independent review. The passed review stays on record, no grant or budget is reset, and the result needs your final review again."
          : "Approval supersedes the passed workflow and its completion offers, and starts a new bounded correction, validation and independent review. The passed review stays on record, no grant or budget is reset, and the result needs your final review again.")
          : queued ? "Approval authorizes this task in the queue. Choose Start queue after all waiting tasks are approved."
          : requestOnly ? "Approval requests this execution. It runs when eligible, or remains queued until its prerequisites are satisfied."
          : execution ? "Approval authorizes the bound scope and requests launch after dispatch checks. Running is confirmed separately by the recorder."
            : request.scope));
      const delivery = execution && deliveryTerms(request.execution_offer);
      if (delivery) item.append(delivery); // what approving also lets it activate, before the decision
      if (request.execution_offer?.activation_terms) item.append(el("p", "hint", request.execution_offer.activation_terms));
      const resolves = request.execution_offer?.resolves_decision || request.execution_offer?.continuation?.resolves_decision;
      if (resolves) item.append(resolvesDecision(resolves));
      item.append(...pendingControls(card, request, key));
      supporting.dataset.detailKey = "approval-" + request.id;
      supporting.append(el("summary", null, "Scope, evidence & request details"));
      item.append(supporting);
    }
    supporting.append(el("p", null, request.id + " · " + request.effective_state.replace(/_/g, " ") + " · "
      + request.action + " at gate " + request.gate_id + " · binding " + request.binding_token));
    supporting.append(el("p", "hint", "Scope: " + request.scope));
    supporting.append(el("p", "hint", "Summary: " + request.summary
      + (request.evidence && request.evidence.length ? " · Evidence: " + request.evidence.join(", ") : "")));
    const offer = request.execution_offer;
    if (offer) { // what a task_execute approval covers, exactly as offered
      const details = el("div", "execution-offer");
      if (!prominent && offer.activation_terms) details.append(el("p", "hint", offer.activation_terms));
      details.append(el("p", "hint", "Workflow: " + offer.workflow + " · offer " + offer.execution_sha));
      details.append(el("p", "hint", "Task scope: " + (offer.scope || UNKNOWN)));
      if (offer.project_root) details.append(el("p", "hint", "Execution repository: " + offer.project_root));
      const resolves = offer.resolves_decision || offer.continuation?.resolves_decision;
      if (resolves && !prominent) details.append(resolvesDecision(resolves));
      if (offer.continuation) {
        const continuation = offer.continuation;
        details.append(el("p", "hint", continuation.kind === "return_for_corrections"
          ? "Returns " + continuation.previous_workflow + " for corrections. Its passed review ("
            + continuation.passed_review?.run_id + ") and graph are preserved. Initial graph correction rounds: " + offer.correction_ceiling + "."
          : "New bounded continuation after " + continuation.previous_workflow
            + ". The previous graph, approval and validation/review evidence are preserved. Initial graph correction rounds: " + offer.correction_ceiling + "."));
        details.append(el("p", "hint", "Remaining scope: " + continuation.scope));
        if (offer.budget_terms) details.append(el("p", "hint", "Additional allowance from activation: "
          + Object.entries(offer.budget_terms.additional_allowance || {}).map(([k,v]) => k.replace(/_/g, " ") + " " + v).join("; ")
          + ". Lifetime history is preserved, including unknown measurements. " + offer.budget_terms.admission));
        details.append(el("p", "hint", "Validation permissions: reviewer source read-only, temporary files writable, "
          + "loopback network only. Implementer may run these exact test commands; global settings remain unchanged."));
        (continuation.validation?.test_suites || []).forEach((suite) => details.append(el("p", "hint",
          "python3 -B -m unittest discover -s " + suite.directory + " -p " + suite.pattern)));
        if (continuation.validation?.jsdom_path) details.append(el("p", "hint", "jsdom: " + continuation.validation.jsdom_path));
      } else if (offer.validation) {
        if (offer.validation.scope) details.append(el("p", "hint", "Checks for this change: " + offer.validation.scope.summary));
        details.append(el("p", "hint", "Validation the workflow may run (exact commands; global settings unchanged):"));
        (offer.validation.commands || []).forEach((command) => details.append(el("p", "hint", command)));
        if (offer.validation.jsdom_path) details.append(el("p", "hint", "jsdom: " + offer.validation.jsdom_path));
      }
      if (workerReadinessDetails(offer)) details.append(workerReadinessDetails(offer));
      // Missing verification infrastructure no implementation supplies, apart from proof the implementation creates:
      // shown for a continuation offer exactly as for a first one.
      const evidence = offer.validation?.evidence;
      (evidence?.infrastructure || []).forEach((gap) => details.append(el("p", "check-fail",
        "Missing verification infrastructure: " + gap)));
      (evidence?.implementation_tests || []).forEach((item) => details.append(el("p", "hint",
        "Proof the implementation must create for " + item.criterion + ": " + (item.tests || []).join(", ")
        + " (" + item.check + "); it must exist and pass before completion.")));
      const delivery = !prominent && deliveryTerms(offer);
      if (delivery) details.append(delivery);
      Object.entries(offer.permissions || {}).forEach(([role, summary]) =>
        details.append(el("p", "hint", "Permissions · " + role + ": " + summary)));
      const criteria = el("ol", "hint");
      (offer.acceptance_criteria || []).forEach((c) => criteria.append(el("li", null, c)));
      details.append(el("p", "hint", "Acceptance criteria:"), criteria, roleSettings(offer));
      supporting.append(details);
    }
    if (request.effective_state !== "pending") delete approvalDrafts[key]; // no feedback UI left behind
    if (request.decision) item.append(decidedExplanation(request));
    if (request.effective_state === "stale") {
      item.append(el("p", "is-unknown", "Stale: the task or graph changed since this was requested, so it cannot be decided. "
        + (request.action === "workflow_complete" ? "A current request replaces it automatically once the task is eligible." : "Reissue it.")));
    }
    if (!controlsFirst && request.effective_state === "pending") item.append(...pendingControls(card, request, key));
    if (["commit", "workflow_complete"].includes(request.action) &&
        ((request.content_ref || "").startsWith("local-commit-review:") || (request.content_ref || "").startsWith("checkpoint "))) {
      const review = el("section", "local-commit-review");
      if (prominent) item.insertBefore(review, supporting);
      else item.append(review);
      loadLocalCommitReview(card, request, review, item);
    }
    box.append(item);
  });
  return box;
}

/* The live authorization is a current decision, separate from the recorded execution timeline and
 * the historical ticket details. No text or board status creates an approval; only the backend's
 * current pending request supplies decision controls. */
// The existing request/decision owns consent; this is its read-only, content-bound review view.
async function loadLocalCommitReview(card, request, node, item) {
  const approve = item.querySelector('[data-decision="approve"]');
  if (approve) approve.disabled = true;
  node.append(el("p", "hint", "Loading reviewed changes…"));
  try {
    const data = await api("/api/tasks/" + card.id + "/approval/" + encodeURIComponent(request.id) + "/review");
    const r = data.review;
    node.replaceChildren(el("h4", null, "Review changes"), el("p", null, r.summary),
      el("p", "hint", request.action === "commit"
        ? "One local commit on " + r.branch + " from " + r.base_commit + ". Message: " + r.message
        : "Accept the completed direct implementation on " + r.branch + ". This approval performs no Git operation or managed execution."));
    node.append(el("p", "hint", request.action === "commit"
      ? "Only the listed files and exact contents are authorized; no integration, merge, push, publication, runtime activation or orchestration."
      : "Only this reviewed task result is accepted; no commit, push, integration, merge, publication, runtime activation or orchestration is authorized."));
    const files = el("ul", "summary-list");
    r.files.forEach(file => files.append(el("li", null, file.path)));
    node.append(files);
    const diff = el("details", "report-details"); diff.dataset.detailKey = "commit-diff-" + request.id;
    diff.append(el("summary", null, "Changed-file diff (" + r.files.length + " files)"), el("pre", null, r.diff));
    node.append(diff, el("h4", null, "Verification for these changes"));
    (r.verification || []).forEach(check => node.append(el("p", "hint", check)));
    node.append(el("h4", null, "Remaining limitations"));
    (r.limitations || []).forEach(limit => node.append(el("p", "hint", limit)));
    node.append(el("p", "hint", data.handoff));
    if (!data.current) node.append(el("p", "check-fail", "Review is stale: " + data.problems.join("; ") + ". A fresh request is required."));
    if (approve) approve.disabled = !data.current || approvalBusy.has(draftKey(request));
  } catch (error) {
    node.replaceChildren(el("p", "check-fail", "Cannot load the bound changes: " + error.message + ". Approval stays disabled."));
  }
}

function currentAuthorizationPanel(card) {
  const pending = (card.approvals || []).filter((request) => request.effective_state === "pending");
  const commit = currentCommitDecision(card);
  const current = pending.length ? pending : commit ? [commit] : [];
  const result = approvalResult?.task === card.id ? approvalResult : null;
  const review = card.final_review && card.final_review.state !== "pending" ? card.final_review : null;
  const checkpoint = card.local_checkpoint;
  if (!current.length && !result && !review && !checkpoint) return null;
  if (!current.length && !result && review && !review.can_offer && !review.verify_served && !checkpoint) return null;
  const heading = pending.length ? "Decision needed" : result || commit ? "Decision recorded" : "Final review";
  const section = el("section", "current-authorization");
  section.id = "decision-" + card.id;
  section.tabIndex = -1; // focus target after Review, or after an execution approval is requested from Preparation
  section.setAttribute("aria-label", heading);
  section.append(el("h4", null, heading));
  if (checkpoint) {
    section.append(el("p", "checkpoint-state", checkpoint.label));
    if (checkpoint.sha) section.append(el("code", null, checkpoint.sha));
    if (checkpoint.paths?.length) section.append(el("p", "hint", "Reviewed paths: " + checkpoint.paths.join(", ")));
    if (checkpoint.problem) section.append(el("p", "is-error", checkpoint.problem));
    if (!checkpoint.ready) {
      const finalizing = checkpoint.state === "awaiting_finalization";
      const paths = el("textarea"); paths.rows = 3;
      if (!checkpoint.paths?.length && !finalizing) {
        const label = el("label", null, "Exact reviewed paths, one per line (legacy recovery)");
        label.append(paths); section.append(label);
      }
      const retry = el("button", "ghost small checkpoint-retry",
        finalizing ? "Finish workflow finalization" : "Retry checkpoint / prepare commit decision");
      const refresh = el("button", "ghost small checkpoint-refresh", "Review current changes again");
      const revalidate = el("button", "ghost small checkpoint-revalidate", "Recheck approved tests and retry checkpoint");
      const actions = finalizing ? [[retry, false, false]]
        : [[retry, false, false], [refresh, true, false], [revalidate, false, true]];
      for (const [button, renewed, checked] of actions) {
        button.type = "button";
        button.addEventListener("click", async () => {
          button.disabled = true;
          try {
            const result = await api("/api/tasks/" + card.id + "/finalize", { method: "POST",
              body: JSON.stringify({ expected_revision: card.board.revision, refresh: renewed, revalidate: checked,
                ...(paths.value.trim() ? { paths: paths.value.trim().split(/\r?\n/).map(p => p.trim()).filter(Boolean) } : {}) }) });
            approvalResult = { task: card.id, ok: true, headline: "Checkpoint checked",
              text: result.finalization?.problem || result.finalization?.label || "No reviewed checkpoint is due." };
          } catch (error) { approvalResult = { task: card.id, ok: false, headline: "Checkpoint held", text: error.message }; }
          await loadInspect();
        });
        section.append(button);
      }
    }
  }
  if (current.length) {
    section.append(approvalBlock(card, current, null, false, true));
  } else if (review) {
    section.append(finalReviewStatus(card, review));
  }
  if (result) {
    const state = card.execution?.state;
    const status = !result.ok ? "The decision was not recorded; no execution was started by it."
      : result.kickoffOutcome === "dispatched" && state === "running"
        ? "Execution is running; the recorder confirms a live run."
        : result.kickoffOutcome === "dispatched"
          ? "A launch was requested. Running is not confirmed until the recorder reports a live run."
          : "No execution was started by this decision.";
    const feedback = el("div", "approval-result" + (result.ok ? "" : " is-error"));
    feedback.setAttribute("role", result.ok ? "status" : "alert");
    feedback.append(el("strong", null, result.headline), el("p", null, result.text || "Decision result not recorded."));
    section.append(feedback, el("p", "authorization-status", status));
  }
  return section;
}

/* A passed review with no current request: what stands in the way, or an explicit offer. Offering only asks. */
function finalReviewStatus(card, review) {
  const box = el("div", "final-review-status");
  box.dataset.state = review.state;
  box.append(el("p", null, review.next_action));
  if (review.state === "changes_requested") {
    const request = (card.approvals || []).find(r => r.id === review.request_id);
    if (request?.decision?.note && card.correction) box.append(correctionForm(card, request));
  }
  if (review.problems.length > 1) {
    const unmet = el("ul");
    review.problems.forEach((problem) => unmet.append(el("li", null, problem)));
    box.append(unmet);
  }
  if (review.can_offer && !(review.state === "changes_requested" && card.correction)) {
    const label = review.state === "ready" ? "Offer final review" : "Offer review again";
    const offer = el("button", "ghost small offer-review", label);
    offer.type = "button";
    offer.setAttribute("aria-label", label + " for task #" + card.id);
    offer.title = "Prepare a current request for your decision. Nothing is approved, closed or started by this.";
    offer.addEventListener("click", () => offerFinalReview(card, offer));
    box.append(offer);
  }
  if (review.verify_served) {
    const verify = el("button", "ghost small verify-served", "Verify served version");
    verify.type = "button";
    verify.setAttribute("aria-label", "Verify served version of task #" + card.id);
    verify.title = "Check, read only, that the local runtime runs and serves the reviewed result at desktop and "
      + "narrow widths. Nothing is activated, approved or started by this.";
    verify.addEventListener("click", () => verifyServed(card, verify));
    box.append(verify);
  }
  return box;
}

const correctionDrafts = {};
function correctionForm(card, request, cancel) {
  const form = el("div", "correction-preparation");
  const key = String(card.id);
  const draft = correctionDrafts[key] ||= { text: request.execution_offer?.continuation?.scope || request.decision?.note || "" };
  const terms = card.correction;
  const offer = terms.offer;
  const provider = name => ({ claude: "Claude", codex: "Codex" }[name] || name);
  const writer = provider(offer.roles.writer.provider), reviewer = provider(offer.roles.reviewer.provider);
  const label = el("label", null, "Correction scope (editable, at most " + FEEDBACK_LIMIT + " characters)");
  const area = el("textarea", "prep-input correction-input");
  area.rows = 6; area.value = draft.text; // no maxlength: pasting must never silently lose the tail
  area.disabled = !!draft.busy;
  area.addEventListener("input", () => { draft.text = area.value; });
  label.append(area);
  const error = el("p", "is-error", draft.error || ""); error.setAttribute("role", "alert");
  const send = el("button", "small send-correction", "Send to " + writer + " for correction");
  send.type = "button"; send.disabled = !!draft.busy;
  send.addEventListener("click", async () => {
    if (draft.busy) return;
    const scope = area.value.trim();
    if (!scope || scope.length > FEEDBACK_LIMIT) {
      error.textContent = !scope ? "Enter the correction scope." : "Feedback exceeds " + FEEDBACK_LIMIT + " characters. Nothing was sent; shorten it without losing the required instructions.";
      area.focus(); return;
    }
    if (scope !== area.value) {
      area.value = draft.text = scope;
      error.textContent = "Leading and trailing whitespace was removed. Review the exact scope, then send again.";
      area.focus(); return;
    }
    draft.busy = true; send.disabled = true; area.disabled = true;
    try {
      let approval = (card.approvals || []).find(r => ["pending", "approved"].includes(r.effective_state)
        && r.execution_offer?.continuation?.kind === "return_for_corrections"
        && r.execution_offer.continuation.scope === scope
        && r.execution_offer.continuation.base_settings_sha === terms.settings_sha);
      let revision = card.board.revision;
      if (!approval) {
        const prepared = await api("/api/tasks/" + card.id + "/return-for-corrections", {
          method: "POST", body: JSON.stringify({ request_id: "return-" + card.id + "-" + revision,
            expected_revision: revision, remaining_scope: scope, expected_settings_sha: terms.settings_sha }),
        });
        approval = prepared.approval_request;
        revision = approval.binding.task_revision;
      }
      const result = await api("/api/tasks/" + card.id + "/approval/decide", { method: "POST",
        body: JSON.stringify({ request_id: approval.id, action: approval.action, gate_id: approval.gate_id,
          binding: approval.binding_token, expected_revision: revision, decision: "approve" }) });
      delete correctionDrafts[key];
      approvalResult = { task: card.id, correction: true, ok: true, headline: "Correction authorized",
        kickoffOutcome: result.kickoff?.outcome,
        text: result.kickoff?.message || "Authorization recorded. Check the task's execution status before retrying." };
    } catch (problem) {
      draft.error = problem.message + " Review the current terms below before sending again. If the response was interrupted, the saved approval will be reused.";
    } finally {
      draft.busy = false;
      if (document.activeElement?.blur) document.activeElement.blur();
      await loadInspect();
    }
  });
  const discard = el("button", "ghost small cancel-correction", "Cancel"); discard.type = "button";
  discard.disabled = !!draft.busy;
  discard.addEventListener("click", () => { delete correctionDrafts[key]; if (cancel) cancel(); else { area.value = request.decision?.note || request.execution_offer?.continuation?.scope || ""; draft.text = area.value; } });
  form.append(label, el("p", "hint", writer + " will make only this correction. Required validation will run, then "
    + reviewer + " will independently review it. You decide whether to accept the corrected result."),
    definitionList(offer.validation?.commands || [], "No validation checks configured"),
    managedRunDetails(offer, "correction-terms-" + card.id),
    el("p", "hint", "Sending authorizes this scope with the displayed models, checks and existing limits. Existing permission checks still apply. Global dispatch is never resumed by this action."),
    error, send, discard);
  return form;
}

async function verifyServed(card, button) {
  button.disabled = true;
  try {
    const { served } = await api("/api/tasks/" + card.id + "/served/verify", { method: "POST", body: "{}" });
    approvalResult = served.state === "verified"
      ? { task: card.id, ok: true, headline: "Served version verified",
        text: "Runtime " + served.runtime_version + " runs the reviewed result and renders at desktop and narrow "
          + "widths; your final review is offered next." }
      : { task: card.id, ok: false, headline: "Served version not verified", text: served.problems.join("; ") };
    inspectFocus = "decision";
  } catch (error) {
    approvalResult = { task: card.id, ok: false, headline: "Not verified", text: error.message };
  } finally {
    await loadInspect();
  }
}

async function offerFinalReview(card, button) {
  button.disabled = true;
  try {
    await api("/api/tasks/" + card.id + "/approval/final-review", { method: "POST", body: "{}" });
    inspectFocus = "decision";
  } catch (error) {
    approvalResult = { task: card.id, ok: false, headline: "Not offered", text: error.message };
  } finally {
    await loadInspect();
  }
}

/* Approve and Defer decide at once; Request Changes first opens a required feedback field and
 * decides only on Submit changes with 1-1000 characters of feedback. */
function pendingControls(card, request, key, { showDefer = true } = {}) {
  const busy = approvalBusy.has(key);
  const draft = approvalDrafts[key];
  const actions = el("div", "card-actions");
  const consent = el("label", "checkpoint-consent");
  if (request.action === "task_execute" && request.execution_offer?.checkpoint_option) {
    const input = el("input"); input.type = "checkbox";
    input.checked = checkpointChoices[key] === true;
    input.disabled = busy;
    input.addEventListener("change", () => { checkpointChoices[key] = input.checked; });
    consent.append(input, document.createTextNode(" Also authorize a local checkpoint of this workflow's reviewed result"),
      el("p", "hint", request.execution_offer.checkpoint_option.scope));
  }
  const holder = el("div", "approval-feedback-holder");
  const continuation = request.execution_offer?.continuation;
  const recoveryDecision = ["project_profile", "saved_scope", "scope_budget"].includes(request.execution_offer?.validation_amendment?.source);
  const buttons = recoveryDecision ? [["approve", "Approve & continue"], ["defer", "Reject"]]
    : [["approve", continuation && !continuation.kind ? "Authorize continuation"
      : request.action === "task_execute" ? "Approve & run" : request.action === "commit" ? "Approve local commit" : "Approve"],
    ["request_changes", "Request changes"]];
  if (showDefer && !recoveryDecision) buttons.push(["defer", "Defer"]);
  buttons.forEach(([decision, label]) => {
    const button = el("button", "ghost small decide", label);
    button.type = "button";
    button.dataset.decision = decision;
    button.disabled = busy;
    if (decision === "request_changes") {
      button.setAttribute("aria-expanded", draft && draft.open ? "true" : "false");
      // Opens the required feedback field in place; nothing is sent.
      button.addEventListener("click", () => {
        approvalDrafts[key] = { open: true, text: (approvalDrafts[key] || {}).text || "", error: null };
        button.setAttribute("aria-expanded", "true");
        const form = feedbackForm(card, request, key, approvalBusy.has(key), button);
        holder.replaceChildren(form);
        form.querySelector("textarea").focus();
      });
    } else {
      button.addEventListener("click", () => decide(card, request, decision, key));
    }
    actions.append(button);
  });
  const form = feedbackForm(card, request, key, busy, actions.querySelector('[data-decision="request_changes"]'));
  if (form) holder.append(form);
  return consent.childNodes.length ? [consent, actions, holder] : [actions, holder];
}

function feedbackForm(card, request, key, busy, opener) {
  const draft = approvalDrafts[key];
  if (!draft || !draft.open) return null;
  if (request.action === "workflow_complete" && card.correction) {
    return correctionForm(card, request, () => { delete approvalDrafts[key]; loadInspect(); });
  }
  const form = el("div", "approval-feedback");
  const id = "feedback-" + request.id.replace(/[^A-Za-z0-9_-]/g, "_");
  const label = el("label", null, "What must change (required, at most " + FEEDBACK_LIMIT + " characters)");
  label.htmlFor = id;
  const area = el("textarea", "approval-note");
  area.id = id;
  area.rows = 4;
  area.required = true;
  area.maxLength = FEEDBACK_LIMIT;
  area.value = draft.text;
  const count = el("p", "hint approval-count", draft.text.length + " / " + FEEDBACK_LIMIT);
  const error = el("p", "approval-error is-error", draft.error || "");
  error.id = id + "-error";
  error.setAttribute("role", "alert");
  error.hidden = !draft.error;
  area.setAttribute("aria-describedby", error.id);
  area.addEventListener("input", () => {
    draft.text = area.value;
    count.textContent = area.value.length + " / " + FEEDBACK_LIMIT;
  });
  const submit = el("button", "small submit-changes", "Submit changes");
  submit.type = "button";
  submit.disabled = busy;
  submit.addEventListener("click", () => {
    const text = area.value.trim();
    draft.error = !text ? "Feedback is required: say what must change. Nothing was decided."
      : text.length > FEEDBACK_LIMIT ? "Feedback is too long (at most " + FEEDBACK_LIMIT + " characters). Nothing was decided."
        : null;
    if (draft.error) {
      error.textContent = draft.error;
      error.hidden = false;
      area.focus();
      return;
    }
    decide(card, request, "request_changes", key, text);
  });
  const cancel = el("button", "ghost small cancel-changes", "Cancel");
  cancel.type = "button";
  cancel.disabled = busy;
  cancel.addEventListener("click", () => {
    delete approvalDrafts[key];
    form.remove();
    if (opener) {
      opener.setAttribute("aria-expanded", "false");
      opener.focus();
    }
  });
  const buttons = el("div", "card-actions");
  buttons.append(submit, cancel);
  form.append(label, area, count, error, buttons);
  return form;
}

async function decide(card, request, decision, key, note) {
  if (approvalBusy.has(key)) return;
  approvalBusy.add(key);
  document.querySelectorAll(".approval").forEach((node) => {
    if (node.dataset.request === request.id) node.querySelectorAll("button").forEach((b) => { b.disabled = true; });
  });
  // Exactly the request, task, gate, action and binding shown; feedback only with Request Changes.
  const body = { request_id: request.id, action: request.action, gate_id: request.gate_id,
    binding: request.binding_token, decision };
  if (decision === "approve" && request.action === "task_execute" && request.execution_offer?.checkpoint_option)
    body.local_checkpoint = checkpointChoices[key] === true;
  if (decision === "request_changes") body.note = note;
  try {
    const result = await api("/api/tasks/" + card.id + "/approval/decide", { method: "POST", body: JSON.stringify(body) });
    delete approvalDrafts[key];
    // A retried decision the server already recorded reconciles to that decision, never "Not decided".
    approvalResult = { task: card.id, request: request.id, ok: true,
      headline: DECIDED_HEADLINES[decision] + (result.already_recorded ? " (already recorded)" : ""),
      kickoffOutcome: result.kickoff?.outcome,
      text: result.kickoff ? result.kickoff.message : result.next_step };
  } catch (error) {
    approvalResult = { task: card.id, request: request.id, ok: false, headline: "Not decided", text: error.message };
  } finally {
    approvalBusy.delete(key);
    if (inspectId === null && request.execution_offer?.validation_amendment?.additional_budget) render();
    if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
    if (inspectId === null) { // decided from the queue panel: the panel itself shows the new state
      const told = approvalResult;
      await afterOffer((told.headline ? told.headline + ". " : "") + (told.text || ""), told.ok ? "ok" : "error");
    } else {
      await loadInspect();
    }
  }
}

// Inspect is an execution report. Usage and raw diagnostics remain secondary.
function reportDetails(label, key, content, className = "report-details") {
  const details = el("details", className);
  details.dataset.detailKey = key;
  details.append(el("summary", null, label), content);
  return details;
}

function evidenceRef(source) {
  const node = el("p", "evidence-ref");
  node.append(el("span", null, "Evidence · "), el("code", null,
    source ? source.path + (source.line ? ":" + source.line : "") : "not recorded"));
  return node;
}

function reportRun(run, index, lastReviewId, metrics) {
  const item = el("li", "execution-entry");
  item.dataset.runId = run.run_id;
  item.dataset.role = run.role || "unknown";
  const review = run.outcome?.review?.value;
  const issues = run.issues || [];
  const changes = (run.actions || []).filter(a => ["edit", "write"].includes(a.kind));
  const denied = changes.some(a => a.status === "denied");
  const applied = changes.some(a => a.status === "tool_confirmed");
  const toolErrors = (run.actions || []).some(a => ["failed", "denied"].includes(a.status));
  const failed = denied || issues.length > 0 || review === "fail" || (run.checks || []).some(c => c.result === "fail");
  item.dataset.result = failed ? "problem" : review === "pass" ? "pass" : "recorded";
  const heading = el("div", "execution-heading");
  const names = { planner: "Plan", writer: "Implementation", reviewer: "Review", correction: "Correction", validation: "Validation", activation: "Activation", closeout: "Closeout" };
  heading.append(el("h4", null, (index + 1) + ". " + (names[run.phase || run.role] || ROLE_LABELS[run.role] || "Run")),
    el("span", "execution-verdict", denied ? "Edit denied" : review ? "Review " + review.toUpperCase()
      : failed ? "Problems recorded" : applied ? "Edit confirmed" : "Recorded"));
  const requested = run.model?.requested?.value;
  const reported = run.model?.reported?.value;
  const identity = run.is_graph_handoff ? "No managed model-run measurement recorded for this handoff" : reported && reported.length ? (Array.isArray(reported) ? reported.join(", ") : reported) + " (reported)"
    : requested ? requested + " (requested only)" : "model identity not recorded";
  item.dataset.identity = (run.provider || "provider unknown") + " · " + identity;
  const recordedTime = run.started_at || run.recorded_at || run.ended_at;
  const stamp = recordedTime ? (run.started_at ? "" : "Recorded ") + new Date(recordedTime).toLocaleString() : "Time not recorded";
  // The run's place in the chronology stays in view; provider and model identity are in its details.
  item.append(heading, el("p", "execution-meta", stamp));
  const resource = el("p", "execution-resources");
  const count = metrics?.processed_tokens;
  resource.dataset.processedTokens = isCount(count) ? String(count) : "unknown";
  resource.dataset.durationMs = metrics?.duration_ms?.value ?? "unknown";
  const status = (run.recorded_detail ? "Recorded " : "CLI ") + (run.outcome?.cli?.value || "unknown")
    + (denied ? "; edit denied" : toolErrors ? "; tool errors" : "")
    + ((run.checks || []).some(c => c.result === "fail") ? "; tests failed" : "")
    + (review ? "; review " + review.toUpperCase() : "");
  resource.append(el("span", null, "Duration " + (isCount(metrics?.duration_ms?.value) ? fmtDuration(metrics.duration_ms.value) : "Not recorded")),
    el("span", null, "Processed tokens " + (isCount(count) ? exact(count) : "Not recorded")),
    el("span", null, "Outcome: " + status));
  resource.title = "Observability accounting for exact run ID " + run.run_id
    + ". Duration " + (metrics?.duration_ms?.value ?? "unknown") + " ms (" + (metrics?.duration_ms?.basis || "basis unknown")
    + "). CLI success alone does not verify implementation.";
  item.append(resource);
  if (run.phase === "validation" && run.role === "reviewer") item.append(el("p", "hint", "Validation result only; no independent review verdict is recorded for this step."));
  const structured = run.step_summary || run.review_evidence?.summary;
  if (structured) {
    item.append(el("p", "execution-narrative", concernText(structured, 250, "Technical execution details are available in Run details.")));
    if (run.review_evidence?.validation_pending?.length) item.append(el("p", "hint", review === "pass"
      ? "Code review passed; required live verification was still pending at this step."
      : review === "fail" ? "Review requested changes; verification also remained pending."
        : "Verification was pending; an independent review verdict is not established for this step."));
  } else if (run.narrative?.text) {
    // Only the first meaningful paragraph is the primary agent-reported summary.
    // The unchanged original public response is available separately, on request.
    const paragraphs = run.narrative.text.split(/\n\s*\n/);
    const paragraph = paragraphs.find(p => !/^(?:\*\*)?(?:PASS|FAIL)(?:\*\*)?(?:[ —–.:!-]*no findings[.!]?)?$/i.test(p.trim())) || paragraphs[0];
    const lines = paragraph.split("\n");
    const preview = lines.slice(0, 3).join("\n").replace(/`|\*\*/g, "");
    item.append(el("p", "execution-narrative", "Agent report: " + (/^\s*[\[{]/.test(preview) ? "The full structured response is retained in Run details." : concernText(preview, 220, "Technical execution details are available in Run details."))));
  } else item.append(el("p", "hint", "No captured public response. The record alone does not describe the work."));
  if (run.role === "planner" && run.narrative?.text.includes("Acceptance criteria:")) {
    const criteria = run.narrative.text.split("Acceptance criteria:")[1].split("\n").filter(line => /^- /.test(line));
    if (criteria.length) {
      const list = el("ul", "execution-criteria");
      criteria.forEach(line => list.append(el("li", null, line.replace(/^- |`/g, ""))));
      item.append(reportDetails("Acceptance criteria", "criteria-" + run.run_id, list));
    }
  }
  const supporting = el("div", "execution-support");
  if (run.recorded_detail || run.review_evidence) supporting.append(el("pre", "record-excerpt", JSON.stringify(run.recorded_detail || run.review_evidence, null, 2)));
  supporting.append(el("p", "hint", (run.is_graph_handoff ? "Graph step · " : "Run · ") + run.run_id),
    el("p", "hint execution-identity", (run.provider || "provider unknown") + " · " + identity));
  supporting.append(el("p", "hint", "CLI execution result: " + (run.outcome?.cli?.value || "unknown")
    + " · exit " + (run.outcome?.cli?.exit_code ?? "not recorded")
    + (review ? " · review verdict: " + review + " (" + (run.outcome.review.source || "source unknown") + ")" : " · no review verdict on this run")));
  if (run.permission_change) supporting.append(el("p", "hint", "Recorded file permission scope changed: " + run.permission_change.after.join(", ")));
  (run.actions || []).forEach(action => {
    supporting.append(el("h5", null, action.kind + " · " + (action.command || action.file || "details unavailable")),
      el("p", "hint", "Result: " + action.status + (action.exit_code != null ? " · exit " + action.exit_code : "")));
    if (action.kind === "edit") supporting.append(el("pre", "record-excerpt",
      "− " + (action.before || "not recorded") + "\n+ " + (action.after || "not recorded")));
    if (action.output) supporting.append(el("pre", "record-excerpt", action.output));
    supporting.append(evidenceRef(action.result_source || action.source));
  });
  issues.filter(issue => !(run.actions || []).some(action => {
    const source = action.result_source || action.source;
    return source?.path === issue.source?.path && source?.line === issue.source?.line;
  })).forEach(issue => supporting.append(el("p", "check-fail", issue.text), evidenceRef(issue.source)));
  if ((run.permission_rules || []).length) {
    supporting.append(el("h5", null, "Recorded file permission rules"), el("pre", "record-excerpt", run.permission_rules.join("\n")));
  }
  (run.evidence || []).forEach(ref => supporting.append(evidenceRef(ref)));
  (run.gaps || []).forEach(gap => supporting.append(el("p", "is-unknown", gap)));
  if (run.narrative) {
    const original = el("div");
    const messages = (run.messages || []).length ? run.messages : [run.narrative];
    messages.forEach((message, index) => {
      if (index && message.text === messages[index - 1].text) return; // duplicate final provider envelope; raw events stay in ZIP
      original.append(el("pre", "record-excerpt original-agent-output", message.text), evidenceRef(message.source));
    });
    supporting.append(reportDetails("View original agent output", "original-" + run.run_id, original));
  }
  item.append(reportDetails("Run details", "run-" + run.run_id, supporting, "report-details execution-supporting"));
  return item;
}

/* What a reader needs first, from the records alone (no model call): where the task stands, what validation
 * recorded, what needs attention and the next step. Nothing here infers success, completion or approval from a
 * status or a narrative; every line's evidence stays in the records below. */
function runProblems(run) {
  const problems = [];
  if ((run.actions || []).some(a => ["edit", "write"].includes(a.kind) && a.status === "denied")) problems.push("an edit was denied");
  (run.issues || []).forEach(issue => problems.push(issue.text));
  return problems;
}

// Failed captured checks with no later passing check of the same recorded command, in report (run) order.
function unresolvedFailures(checks) {
  return checks.filter((check, index) => check.result !== "pass" && !(check.command
    && checks.slice(index + 1).some(later => later.result === "pass" && later.command === check.command)));
}

// Tests the runner itself reported as skipped (unittest "skipped=N", pytest "N skipped"). A skip is not a pass.
function skippedTests(check) {
  let count = 0;
  for (const m of String(check.summary || "").matchAll(/\bskipped=(\d+)|\b(\d+) skipped\b/g)) count += Number(m[1] || m[2]);
  return count;
}

// Passing checks that skipped tests, with no later skip-free passing check of the same recorded command.
function unresolvedSkips(checks) {
  return checks.filter((check, index) => check.result === "pass" && skippedTests(check) && !(check.command
    && checks.slice(index + 1).some(later => later.result === "pass" && !skippedTests(later) && later.command === check.command)));
}

/* A "Command failed: …" run problem is resolved only by a later recorded run of that same command that exited 0
 * (later in the same run, or in a later run). Any other problem has no resolution record. */
function commandFailureRecovered(problem, runs, runIndex) {
  const match = /^Command failed(?: \(exit -?\d+\))?: ([\s\S]+)$/.exec(String(problem));
  if (!match) return false;
  const command = match[1].replace(/\n\[Excerpt truncated\]$/, ""); // a long command is recorded clipped
  const truncated = command !== match[1];
  const same = (action) => action.kind === "command" && typeof action.command === "string"
    && (truncated ? action.command.startsWith(command) : action.command === command);
  const ok = (action) => same(action) && action.exit_code === 0 && action.status !== "failed";
  const actions = runs[runIndex].actions || [];
  const failedAt = actions.findLastIndex(a => same(a) && !ok(a));
  return actions.slice(failedAt + 1).some(ok) || runs.slice(runIndex + 1).some(run => (run.actions || []).some(ok));
}

// A summary line with the control that opens the collapsed Preparation & readiness at its definition.
function prepPrompt(card, kind, text, label) {
  const item = el("li", kind, text + " ");
  const button = el("button", "ghost small summary-prep", label);
  button.type = "button";
  button.addEventListener("click", () => focusSection("#prepare-" + card.id));
  item.append(button);
  return item;
}

function clipped(text, limit = 220) {
  const value = String(text || "").replace(/\s+/g, " ").trim();
  return value.length <= limit ? value : value.slice(0, limit - 1).replace(/\s+\S*$/, "") + "…";
}

function reportSummary(report, view, card, lastReview) {
  const box = el("section", "report-summary");
  box.setAttribute("aria-label", "Summary");
  const block = (title, text, kind = null) => {
    const part = el("div", "summary-block");
    part.append(el("h4", null, title), el("p", kind, text)); box.append(part);
  };
  const current = card?.execution;
  const completion = card?.completion || report.completion;
  if (report.verification) lastReview = report.verification.independent_review
    || (report.reviews || []).filter(review => review.evidence?.state === "recorded"
      && review.evidence?.applicability === "prior_definition").at(-1);
  const phase = current ? taskPhase(card) : null;
  const live = view?.live || [];
  const previousDefinition = (report.reviews || []).length > 0
    && (report.reviews || []).every(r => r.evidence?.applicability === "prior_definition");
  let state;
  if (completion) state = completion.label + ".";
  else if (card?.status === "CANCELLED") state = "Cancelled. Previous execution remains in history.";
  else if (phase && (phase.workflow || phase.queue)) state = phaseLine(phase);
  else if (live.length) state = live.some(isConfirmedRun) ? "Execution is running, confirmed by the recorder."
    : live.some(isQuietRun) ? quietLabel(latestActivity(live.filter(isQuietRun).map(run => run.activity)))
      : "Execution liveness is uncertain; no new result is established.";
  else if (current?.active) state = current.label + ".";
  else if (card?.board?.stage === "In Progress") state = "In progress; no model run is currently confirmed.";
  else if (!(report.runs || []).length || previousDefinition) state = "Not started for the current definition. Earlier recorded work, if any, remains below.";
  else state = "No current model run is confirmed. Recorded outcomes are grouped by cycle below.";
  block("Where it stands", state, phase && (phase.workflow || phase.queue) ? "summary-phase" : null);
  const prior = lastReview?.evidence?.applicability === "prior_definition";
  const uncertainScope = lastReview?.evidence?.applicability === "scope_time_unverified";
  const review = lastReview?.verdict ? "Recorded independent review: " + lastReview.verdict.toUpperCase()
    + (prior ? " for an earlier definition; this scope has not been reviewed." : uncertainScope ? "; applicability to this definition is unverified." : ". See cycle evidence for its scope and verification limits.")
    : lastReview?.evidence?.state === "unverified" ? "Review evidence is retained; its cycle or stream association is unverified." : "No captured independent review verdict is recorded for this scope.";
  const validation = card?.outcome?.validation?.text;
  const reported = report.verification?.reported;
  const recordedValidation = report.verification?.recorded_validation || [];
  block("Review & verification", review + (validation ? " " + clipped(validation, 130)
    : recordedValidation.length ? " Workflow validation results are recorded in their execution cycles."
    : (report.checks || []).length ? " Captured checks remain in their recorded cycles."
      : reported ? " Checks were reported in the direct Codex completion; captured test verification is unavailable."
      : " Captured verification has not been recorded."));
  if (reported?.text) box.append(reportDetails("Reported completion checks", "reported-completion",
    el("p", "hint", reported.text)));
  const references = report.verification?.references || [];
  if (references.length) {
    const body = el("div");
    body.append(el("p", "hint", "Referenced evidence files — availability only. Their contents have not been verified or imported as captured test or review results."));
    const list = el("ul", "summary-list");
    references.forEach(ref => list.append(el("li", null, ref.ref + " · " + ref.status)));
    body.append(list);
    box.append(reportDetails("Referenced evidence (" + references.length + "; not captured verification)", "referenced-evidence", body));
  }
  let next = completion ? "No task action remains. Publication permissions stay separate."
    : card?.status === "CANCELLED" ? "Reopen explicitly if more work is needed."
    : card ? cardNextAction(card).text : NEXT_ACTION_NOT_RECORDED;
  // Commands and internal paths belong to evidence, never the opening paragraph.
  next = concernText(next, 240);
  if (card?.definition && !card.definition.complete && !card?.completion) next = "Scope and acceptance criteria are not fully recorded. Define them before implementation.";
  block("Next step", next);
  const app = completedAppLink(card);
  if (app) box.lastElementChild.append(app);
  if (card?.definition && !card.definition.complete && !card?.completion) {
    const button = el("button", "ghost small summary-prep", "Define scope & criteria");
    button.type = "button"; button.addEventListener("click", () => focusSection("#prepare-" + card.id));
    box.lastElementChild.append(button);
  }
  return box;
}

function concernText(value, limit = 180, technical = "A recorded requirement remains unresolved. Open the supporting evidence for its details and recovery action.") {
  const raw = String(value || "");
  if (/python\d?\s|\b(?:git|node|nlh)\s+(?:-\w|checkout|task|run)|--[a-z-]+/.test(raw))
    return technical;
  return clipped(raw.replace(/(?:\/Users\/|\/private\/|\/tmp\/|\.workflow\/|\.direct-runs\/)\S+/g, "linked evidence"), limit);
}

function reportConcerns(report, card) {
  // The existing outcome interpreter supplies current findings and required verification.
  // Historical command failures/skips alone never become a current product defect.
  const concerns = [];
  const add = (text) => { const value = concernText(text); if (value && !concerns.includes(value)) concerns.push(value); };
  if (card?.blocker_reason) add(card.blocker_reason);
  if (card?.meta?.blocker?.shown) add(card.meta.blocker.value);
  (card?.outcome?.remaining || []).forEach(add);
  (card?.final_review?.problems || []).forEach(add);
  const section = el("section", "report-concerns");
  if (concerns.length) {
    section.append(el("h4", null, "Current concerns"));
    const preview = el("ul", "summary-list");
    concerns.slice(0, 3).forEach(c => preview.append(el("li", "check-fail", c)));
    section.append(preview);
    if (concerns.length > 3) {
      const all = el("ul", "summary-list"); concerns.forEach(c => all.append(el("li", null, c)));
      section.append(reportDetails("View all " + concerns.length + " current concerns", "all-current-concerns", all));
    }
  }
  const events = (report.checks || []).some(c => c.result !== "pass" || skippedTests(c)) || (report.runs || []).some(r => (r.issues || []).length || (r.checks || []).some(c => c.result !== "pass" || skippedTests(c)));
  if (events) section.append(reportDetails("Earlier execution contains failures or skipped checks whose current relevance is unverified.",
    "historical-events", el("p", "hint", "These events are retained in their original cycle and Run details. A failed command is not automatically a product defect; a later review does not resolve every earlier event.")));
  return section.childElementCount ? section : null;
}

function cycleMetrics(metrics) {
  const m = metrics || {};
  const duration = n => isCount(n) ? fmtDuration(n) : "Not recorded";
  return "Wall-clock " + duration(m.wall_ms) + " · Recorded model-run duration " + duration(m.model_duration_ms)
    + " · Processed tokens " + (isCount(m.processed_tokens) ? exact(m.processed_tokens) : "Not recorded")
    + " (includes cached input) · " + (m.model_runs ?? "Not recorded") + " recorded model runs"
    + (m.partial_subagent_runs ? " · " + m.partial_subagent_runs + " missing subagent usage" : "")
    + (m.measured_duration_runs < m.model_runs || m.measured_token_runs < m.model_runs ? " · Some measurements not recorded" : "");
}

const reportDownloadsBusy = new Set();
const reportDownloadResults = new Map();
function saveReportBlob(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url; a.download = filename; a.hidden = true;
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
function reportDownloads(report, card) {
  const id = String(card?.id || report.task_id);
  const group = el("div", "report-downloads"); group.dataset.task = id;
  const feedback = el("span", "download-feedback", reportDownloadResults.get(id) || "");
  feedback.setAttribute("role", "status");
  const logs = el("button", "ghost small download-logs", "Download logs");
  logs.type = "button"; logs.disabled = reportDownloadsBusy.has(id);
  const raw = el("button", "ghost small download-evidence", "Download with raw evidence");
  raw.type = "button"; raw.disabled = logs.disabled;
  raw.title = "Includes task-owned private logs and screenshots. Review before sharing.";
  async function download(expanded) {
    if (reportDownloadsBusy.has(id)) return;
    reportDownloadsBusy.add(id); logs.disabled = raw.disabled = true;
    feedback.textContent = "Preparing evidence ZIP…";
    let message;
    try {
      const response = await companionFetch("/api/inspect/" + encodeURIComponent(id) + "/logs.zip"
        + (expanded ? "?include_evidence=1" : ""));
      if (!response.ok) throw new Error("Server returned " + response.status);
      const blob = await response.blob();
      if (!blob.size || !response.headers.get("content-type")?.includes("application/zip")) throw new Error("No usable ZIP returned");
      saveReportBlob(blob, "Harmony-Task-" + id + (expanded ? "-raw-evidence.zip" : "-logs.zip"));
      const missing = Number(response.headers.get("X-Harmony-Unavailable-Records") || 0);
      message = "Logs download ready." + (expanded ? " Review private evidence before sharing." : " Raw evidence excluded.")
        + (missing ? " The manifest lists " + missing + " unavailable records." : "");
    } catch (error) { message = "Download failed: " + error.message + ". Retry; no workflow action was taken."; }
    finally {
      reportDownloadsBusy.delete(id); reportDownloadResults.set(id, message); logs.disabled = raw.disabled = false;
      document.querySelectorAll('.report-downloads[data-task="' + id + '"] .download-feedback').forEach(n => { n.textContent = message; });
    }
  }
  logs.addEventListener("click", () => download(false));
  raw.addEventListener("click", () => download(true));
  const copy = el("button", "ghost small copy-report", "Copy full report"); copy.type = "button";
  copy.title = "Includes collapsed private report details. Review before sharing.";
  copy.addEventListener("click", async () => {
    const clone = group.closest(".execution-report")?.cloneNode(true);
    clone?.querySelectorAll("button, .download-feedback").forEach(n => n.remove());
    clone?.querySelectorAll("h3, h4, h5, p, li, pre, summary").forEach(n => n.append(document.createTextNode("\n")));
    const snapshot = (clone?.textContent || "").replace(/\n{3,}/g, "\n\n");
    try { await navigator.clipboard.writeText(snapshot); feedback.textContent = "Report copied, including collapsed content. Review before sharing."; }
    catch (_) { feedback.textContent = "Copy failed. Use Download logs for a summary."; }
  });
  group.append(logs, raw, copy, feedback); return group;
}

function renderExecutionReport(report, view, card, {example = false} = {}) {
  const section = el("article", "execution-report");
  section.append(el("p", "eyebrow", "ENGINEERING EXECUTION REPORT"));
  const header = el("div", "report-heading");
  header.append(el("h3", null, "Task #" + (card?.id || view?.task_id || report.task_id)
    + (card?.title || view?.title ? " — " + (card?.title || view?.title) : "")),
    tag(card?.status || view?.status || "status unknown"));
  const pending = !example && card && (card.approvals || []).some(r => r.effective_state === "pending");
  const authorization = !example && card ? currentAuthorizationPanel(card) : null;
  if (pending && authorization) section.append(authorization);
  if (example) {
    const logs = el("button", "ghost small download-logs", "Download logs");
    logs.type = "button"; logs.disabled = true;
    logs.title = "Example only. Real task reports provide a ZIP of their recorded logs.";
    const actions = el("div", "report-downloads");
    actions.append(logs); header.append(actions);
  } else header.append(reportDownloads(report, card));
  section.append(header);
  const objective = report.objective || card?.details;
  const purpose = purposeSummary(report.purpose || objective);
  section.append(reportDescription(example ? null : card, purpose));
  const lastReview = (report.reviews || []).at(-1);
  section.append(reportSummary(report, view, card, lastReview));
  const environmentRecovery = !example && card?.outcome?.offer?.state === "environment_recovery";
  if (environmentRecovery) section.append(cardOutcome(card));
  const concerns = reportConcerns(report, card);
  if (concerns) section.append(concerns);
  if (!pending && authorization && (!(approvalResult?.task === card?.id) || approvalResult.correction)) section.append(authorization);
  if (card && !example) {
    // Preparation is the current work only before anything has run; afterwards its checklist is one click away.
    const open = !["DONE", "CANCELLED"].includes(card.status);
    const preparing = open && !(report.runs || []).length && !(view?.live || []).length && !card.execution;
    const readiness = readinessState?.task === card.id ? readinessState.report : null;
    const conditional = card.status === "DONE" && (card.completion || report.completion)?.kind === "codex";
    const content = el("div");
    if (conditional) content.append(el("p", "hint", "Only if you choose to start a new managed run. These prerequisites do not change this completed direct task or invalidate its reported checks. No managed run is needed to complete direct work."));
    content.append(preparationPanel(card, true));
    const prep = reportDetails((conditional ? "If starting a new managed run · prerequisites" : "Preparation & readiness") + (preparing && readiness ? (readiness.ready ? " · ready" : " · not ready") : ""),
      "preparation", content, "report-details preparation-details");
    // Collapsed by default: the summary names any definition decision or readiness problem with a control that
    // opens it. It opens itself only while the reader is editing here or has just acted here.
    prep.open = Boolean(prepDrafts[card.id]) || prepResult?.task === card.id;
    section.append(prep);
  }
  section.append(el("h3", "report-section-title", "Execution history"),
    el("p", "hint", "Recorded runs in start-time order. Each run's tools, edits, identity and original output are in its Run details."));
  const history = el("ol", "execution-history");
  let stepIndex = 0;
  const runById = new Map((report.runs || []).map(run => [run.run_id, run]));
  const cycles = report.cycles?.length ? report.cycles : [{workflow_id: "Recorded execution", steps: report.runs || []}];
  const cycleId = c => c.cycle_id || c.workflow_id;
  const latestCycle = cycleId(cycles.filter(c => c.workflow_id !== "unassociated").at(-1) || {workflow_id:"unassociated"});
  cycles.forEach((cycle, n) => {
    const list = el("ol", "cycle-steps");
    (cycle.steps || []).forEach(step => {
      const run = step.reference ? runById.get(step.run_id) : step;
      if (run) list.append(reportRun(run, stepIndex++, lastReview?.run_id, run.metrics || report.accounting?.runs?.[run.run_id]));
    });
    const content = el("div", "cycle-content");
    if (cycle.metrics) {
      const stats = el("p", "cycle-metrics", cycleMetrics(cycle.metrics));
      stats.title = cycle.metrics.wall_basis + "; model duration is summed recorded run time, not wall-clock time.";
      content.append(stats);
    }
    content.append(list);
    const entry = el("li", "workflow-cycle");
    const details = reportDetails((cycle.workflow_id === "unassociated" ? "Unassociated recorded runs" : cycle.label || cycle.workflow_id) + " · " + (cycle.outcome || "recorded") + " · "
      + (cycle.steps || []).length + " steps", "cycle-" + cycleId(cycle), content, "report-details cycle-history");
    details.open = cycleId(cycle) === latestCycle;
    entry.append(details); history.append(entry);
  });
  section.append(history);
  if (!(report.runs || []).length) section.append(el("p", "hint", "No model-run record is available. This does not imply a failed test or review."));
  const total = report.accounting?.task_processed_tokens;
  const reconciled = el("p", "hint report-accounting", "Recorded task usage: " + (isCount(total) ? exact(total) : "Not recorded")
    + " processed tokens"
    + (report.accounting?.partial_subagent_runs ? " · " + report.accounting.partial_subagent_runs + " missing subagent usage" : "")
    + " · Observability attribution, grouped by exact run ID. Missing measurements remain unknown.");
  reconciled.dataset.processedTokens = isCount(total) ? String(total) : "unknown";
  section.append(reconciled);
  const totals = el("p", "cycle-metrics", cycleMetrics({...report.accounting, processed_tokens:total, measured_token_runs:report.accounting?.model_runs}));
  totals.title = report.accounting?.wall_basis || "Recorded timestamps; missing bounds remain Not recorded.";
  section.append(totals);
  // Everything below is the retained record, unchanged and collapsed: nothing is deleted by being out of view.
  section.append(el("h3", "report-section-title", "Detailed records"));
  if (objective && objective !== purpose) {
    section.append(reportDetails("Full task objective", "objective", el("p", "report-brief", objective)));
  }
  if (report.acceptance_criteria) {
    const list = el("ul", "report-criteria");
    (Array.isArray(report.acceptance_criteria) ? report.acceptance_criteria : [report.acceptance_criteria])
      .forEach(c => list.append(el("li", null, typeof c === "string" ? c : JSON.stringify(c))));
    section.append(reportDetails("Acceptance criteria", "criteria", list));
  }
  const verification = el("div");
  verification.append(el("p", "hint", "Results below come from captured command output and recorded workflow validation. Inspect has not rerun these checks."));
  const checks = el("ul", "verification-list");
  const recordedValidation = report.verification?.recorded_validation || [];
  recordedValidation.forEach(record => {
    const item = el("li");
    item.append(el("strong", record.outcome === "passed" ? "check-pass" : "check-fail",
      "Workflow validation: " + record.outcome),
      el("p", "hint", record.workflow_id + " · " + (record.at || "time not recorded")
        + " · " + (record.tests_executed == null ? "test count not recorded" : record.tests_executed + " tests executed")
        + ". Historical coordinator record; current applicability is checked separately."));
    checks.append(item);
  });
  (report.checks || []).forEach(check => {
    const item = el("li");
    item.append(el("strong", check.result === "pass" ? "check-pass" : "check-fail", check.summary),
      el("p", "hint", (ROLE_LABELS[check.role] || check.role) + " · " + check.run_id + " · " + check.basis), evidenceRef(check.source));
    checks.append(item);
  });
  if (!checks.childElementCount) checks.append(el("li", "is-unknown", "No recognized test results in captured command output."));
  verification.append(checks);
  (report.reviews || []).forEach(review => verification.append(el("p", "review-record",
    (review.run_id ? "Reviewer · " + review.run_id : "Recorded graph review · " + review.step_id) + " · " + (review.verdict || "no verdict recorded")
      + " · verdict basis: " + (review.basis || "not recorded"))));
  if ((report.changes || []).length) {
    const change = report.changes.at(-1);
    verification.append(el("p", "report-technical", "Last tool-confirmed change: " + change.file.split("/").at(-1)
      + (change.kind === "edit" ? " · " + change.before.trim() + " → " + change.after.trim() : " · file written") + "."));
  }
  verification.append(el("p", "hint", report.basis || "Execution evidence is unavailable. Metadata alone does not verify changes or test results."));
  section.append(reportDetails("Captured verification records (" + (report.checks || []).length + " test results, "
    + recordedValidation.length + " workflow validations, "
    + (report.reviews || []).length + " reviews)", "verification", verification));
  const coverage = el("div");
  (report.gaps || []).forEach(gap => coverage.append(el("p", "hint", gap)));
  section.append(reportDetails("Evidence coverage & limitations (" + (report.gaps || []).length + ")", "coverage", coverage));
  if (view) section.append(reportDetails("Telemetry, token breakdowns & run metadata", "telemetry", renderTaskObs(view)));
  if (card) {
    const ticketBody = ticketRecord(card);
    if (!pending && approvalResult?.task === card.id && !approvalResult.correction && authorization) ticketBody.prepend(authorization);
    if (card.outcome && !environmentRecovery) ticketBody.prepend(cardOutcome(card));
    if (report.records?.ticket?.data) {
      const raw = el("div");
      raw.append(el("p", "hint", "Current canonical ticket. Older board instructions and history are retained verbatim; Done tasks have no current implementation action."),
        el("pre", "record-excerpt", JSON.stringify(report.records.ticket.data, null, 2)), evidenceRef(report.records.ticket));
      ticketBody.append(reportDetails("Current canonical ticket · raw record", "raw-ticket", raw));
    }
    const ticket = reportDetails("Task record, approvals & history", "ticket", ticketBody);
    section.append(ticket);
  }
  if ((report.skipped_records || []).length) {
    const skipped = el("pre", "record-excerpt", JSON.stringify(report.skipped_records, null, 2));
    section.append(reportDetails("Incomplete run record references", "incomplete-runs", skipped));
  }
  for (const name of ["checkpoint", "graph"]) {
    const record = report.records?.[name];
    const body = el("div");
    if (name === "checkpoint" && record?.data) {
      if (record.metadata_problem) body.append(el("p", "hint", record.metadata_problem));
      const snapshot = record.snapshot || {revision: record.data.revision, at: record.data.updated_at, status: record.data.ticket?.status};
      body.append(el("p", "hint", "Historical checkpoint snapshot · revision " + (snapshot.revision ?? "unknown")
        + " · " + (snapshot.at || "time not recorded") + " · historical status " + (snapshot.status || "unknown")
        + ". Current canonical status: " + (report.current?.status || card?.status || "unknown") + ". Snapshot fields do not override the current ticket."));
    }
    body.append(el("pre", "record-excerpt", record?.data ? JSON.stringify(record.data, null, 2) : "No readable " + name + " recorded."));
    if (record) body.append(evidenceRef(record));
    section.append(reportDetails(name === "graph" ? "Task graph" : "Historical checkpoint snapshot", name, body));
  }
  return section;
}

/* Task preparation and readiness (harmony/task_readiness.py). Saving changes only the definition: it never
 * starts work, records a launch or grants execution; Start still asks for (or checks) the execution approval.
 * Drafts survive the refresh, keyed by task, and are dropped once saved. */
let readinessState = null; // {task, report, error}: the last read-only readiness report for the inspected task
const prepDrafts = {}; // task id -> {summary, criteria, proposal}
const prepBusy = new Set();
let prepResult = null; // {task, ok, text}

function provenanceLine(provenance) {
  if (!provenance || typeof provenance !== "object") return "Not recorded (an older task): review it before Start.";
  const who = " by " + (provenance.by || UNKNOWN) + " at " + (provenance.at || UNKNOWN);
  const copied = provenance.criteria_source === "labelled_details" ? ", criteria copied from the details' labelled list" : "";
  if (provenance.origin === "agent_intake") return "Stated at agent intake" + who + copied + "; not reviewed by a human yet.";
  if (provenance.origin === "board_intake") return "Added on the board" + who + copied + "; not reviewed yet.";
  if (provenance.origin === "preparation") {
    return "Saved by a human" + who + (provenance.via ? " via " + provenance.via : "")
      + (provenance.proposal_id ? " from proposal " + provenance.proposal_id + (provenance.edited ? " (edited)" : "") : "")
      + (provenance.original_brief ? ". Original brief kept: " + provenance.original_brief : ".");
  }
  return String(provenance.origin || UNKNOWN) + who;
}

function definitionList(items, empty) {
  if (!Array.isArray(items) || !items.length) return el("p", "is-unknown", empty);
  const list = el("ol", "hint");
  items.forEach((item) => list.append(el("li", null, item)));
  return list;
}

async function prepAction(card, action, payload) {
  const key = card.id + ":" + action;
  if (prepBusy.has(key)) return;
  prepBusy.add(key);
  try {
    const result = await api("/api/tasks/" + card.id + "/definition/" + action, {
      method: "POST", body: JSON.stringify({ expected_revision: card.board.revision, ...payload }),
    });
    if (action === "save") delete prepDrafts[card.id];
    prepResult = { task: card.id, ok: true, text: result.message };
  } catch (error) {
    prepResult = { task: card.id, ok: false, text: (error.payload?.stale
      ? "The task changed since it was loaded; review the current definition. " : "") + error.message
      + " Nothing was saved." };
  } finally {
    prepBusy.delete(key);
  }
  return loadInspect();
}

function scopeDraft(scope) {
  return { summary: scope.summary || "", in_scope: (scope.in_scope || []).join("\n"),
    out_of_scope: (scope.out_of_scope || []).join("\n") };
}

function prepEditor(card, draft) {
  const form = el("div", "prep-editor");
  const summaryId = "prep-summary-" + card.id;
  const criteriaId = "prep-criteria-" + card.id;
  const summaryLabel = el("label", null, "Scope summary");
  summaryLabel.htmlFor = summaryId;
  const summary = el("textarea", "prep-input");
  summary.id = summaryId;
  summary.rows = 3;
  summary.maxLength = 4000;
  summary.value = draft.summary;
  summary.addEventListener("input", () => { draft.summary = summary.value; });
  const criteriaLabel = el("label", null, "Acceptance criteria (one per line; only what was stated or agreed)");
  criteriaLabel.htmlFor = criteriaId;
  const criteria = el("textarea", "prep-input");
  criteria.id = criteriaId;
  criteria.rows = 5;
  criteria.value = draft.criteria;
  criteria.addEventListener("input", () => { draft.criteria = criteria.value; });
  // The scope boundaries come from the draft (a proposal's own, else the stored ones), so editing one field
  // never drops or replaces the others.
  const boundary = (key, text) => {
    const id = "prep-" + key.replace(/_/g, "-") + "-" + card.id;
    const label = el("label", null, text);
    label.htmlFor = id;
    const input = el("textarea", "prep-input prep-" + key.replace(/_/g, "-"));
    input.id = id;
    input.rows = 3;
    input.value = draft[key];
    input.addEventListener("input", () => { draft[key] = input.value; });
    return [label, input];
  };
  const lines = (text) => text.split("\n").map((line) => line.trim()).filter(Boolean);
  const actions = el("div", "card-actions");
  const save = el("button", "small prep-save", draft.proposal ? "Save edited proposal" : "Save definition");
  save.type = "button";
  save.disabled = prepBusy.has(card.id + ":save");
  save.addEventListener("click", () => {
    const payload = { acceptance_criteria: lines(draft.criteria) };
    if (draft.summary.trim()) {
      payload.scope = { summary: draft.summary.trim(), in_scope: lines(draft.in_scope),
        out_of_scope: lines(draft.out_of_scope) };
    }
    if (draft.proposal) payload.proposal_id = draft.proposal;
    prepAction(card, "save", payload);
  });
  const cancel = el("button", "ghost small", "Cancel");
  cancel.type = "button";
  cancel.addEventListener("click", () => { delete prepDrafts[card.id]; loadInspect(); });
  actions.append(save, cancel);
  form.append(summaryLabel, summary, ...boundary("in_scope", "In scope (one per line)"),
    ...boundary("out_of_scope", "Out of scope (one per line)"), criteriaLabel, criteria, actions,
    el("p", "hint", "Saving changes only the definition. Nothing starts and no execution is authorized."));
  return form;
}

// A readiness detail short enough to read in place: a long one ends at its first list separator ("; "), so a
// permission or command list starts under Technical detail rather than mid-command.
function briefDetail(detail, limit = 180) {
  const text = clipped(detail, Infinity);
  if (text.length <= limit) return text;
  const cut = text.indexOf("; ");
  return cut >= 30 && cut < limit ? text.slice(0, cut) + "…" : clipped(text, limit);
}

function showPreparationResult(section, result) {
  if (!section) return;
  const message = el("p", "approval-result" + (result.ok ? "" : " is-error"), result.text);
  message.setAttribute("role", result.ok ? "status" : "alert");
  const previous = section.querySelector(".approval-result");
  if (previous) previous.replaceWith(message);
  else section.prepend(message);
}

function preparationPanel(card, nested = false) {
  const definition = card.definition || {};
  const section = el("section", "preparation");
  section.id = "prepare-" + card.id;
  section.tabIndex = -1; // Start brings this into view when the task needs preparation
  section.setAttribute("aria-label", "Preparation and readiness");
  if (!nested) section.append(el("h4", null, "Preparation & readiness")); // nested: its disclosure names it
  if (prepResult?.task === card.id) showPreparationResult(section, prepResult);
  const fields = el("dl", "fields");
  const row = (label, node) => { const dd = el("dd"); dd.append(node); fields.append(el("dt", null, label), dd); };
  const scope = definition.scope || {};
  row("Scope", el("p", scope.summary ? null : "is-unknown", scope.summary || "Not defined"));
  if ((scope.in_scope || []).length) row("In scope", definitionList(scope.in_scope, ""));
  if ((scope.out_of_scope || []).length) row("Out of scope", definitionList(scope.out_of_scope, ""));
  row("Acceptance criteria", definitionList(definition.acceptance_criteria, "None recorded; nothing is invented."));
  row("Provenance", el("p", "hint", provenanceLine(definition.provenance)));
  section.append(fields);
  if (definition.next_step) section.append(el("p", "hint prep-next", definition.next_step));
  const open = !["DONE", "CANCELLED"].includes(card.status);
  (definition.proposals || []).filter((p) => ["unreviewed", "stale"].includes(p.state)).forEach((proposal) => {
    const box = el("div", "prep-proposal");
    box.dataset.proposal = proposal.id;
    box.dataset.state = proposal.state;
    box.append(el("strong", null, proposal.label + " · " + proposal.id),
      el("p", "hint", "Proposed by " + (proposal.proposed_by || UNKNOWN) + " at " + (proposal.proposed_at || UNKNOWN)
        + (proposal.rationale ? " · " + proposal.rationale : "")));
    const proposed = proposal.proposed || {};
    if (proposed.scope) {
      box.append(el("p", null, "Scope: " + proposed.scope.summary));
      // Every proposed boundary is shown before "Save as proposed" saves it.
      if ((proposed.scope.in_scope || []).length) {
        box.append(el("p", "hint", "In scope:"), definitionList(proposed.scope.in_scope, ""));
      }
      if ((proposed.scope.out_of_scope || []).length) {
        box.append(el("p", "hint", "Out of scope:"), definitionList(proposed.scope.out_of_scope, ""));
      }
    }
    if (proposed.acceptance_criteria) box.append(el("p", "hint", "Acceptance criteria:"),
      definitionList(proposed.acceptance_criteria, ""));
    if (proposal.state === "unreviewed" && open) {
      const actions = el("div", "card-actions");
      const accept = el("button", "small prep-accept", "Save as proposed");
      accept.type = "button";
      accept.disabled = prepBusy.has(card.id + ":save");
      accept.addEventListener("click", () => prepAction(card, "save", { proposal_id: proposal.id }));
      const edit = el("button", "ghost small prep-edit", "Edit, then save");
      edit.type = "button";
      edit.addEventListener("click", () => {
        prepDrafts[card.id] = { proposal: proposal.id, ...scopeDraft(proposed.scope || scope),
          criteria: (proposed.acceptance_criteria || definition.acceptance_criteria || []).join("\n") };
        loadInspect();
      });
      const reject = el("button", "ghost small prep-reject", "Reject");
      reject.type = "button";
      reject.disabled = prepBusy.has(card.id + ":reject");
      reject.addEventListener("click", () => prepAction(card, "reject", { proposal_id: proposal.id }));
      actions.append(accept, edit, reject);
      box.append(actions);
    } else if (proposal.state === "stale") {
      box.append(el("p", "is-unknown", "The definition changed since this was proposed; it cannot be saved."));
    }
    section.append(box);
  });
  const draft = prepDrafts[card.id];
  const reviewing = (definition.proposals || []).some((p) => p.state === "unreviewed");
  if (!draft && open && !definition.complete && !reviewing) {
    // Copies only a labelled "Acceptance criteria" list from the brief, as an unreviewed proposal.
    const find = el("button", "ghost small prep-find", "Find labelled criteria in the brief");
    find.type = "button";
    find.disabled = prepBusy.has(card.id + ":prepare");
    find.addEventListener("click", () => prepAction(card, "prepare", {}));
    section.append(find);
  }
  if (draft) section.append(prepEditor(card, draft));
  else if (open) {
    const edit = el("button", "ghost small prep-open", definition.complete ? "Edit definition" : "Define scope & criteria");
    edit.type = "button";
    edit.addEventListener("click", () => {
      prepDrafts[card.id] = { proposal: null, ...scopeDraft(scope),
        criteria: (definition.acceptance_criteria || []).join("\n") };
      loadInspect();
    });
    section.append(edit);
  }
  const state = readinessState && readinessState.task === card.id ? readinessState : null;
  const checks = el("ul", "readiness-checks");
  if (!state) checks.append(el("li", "is-unknown", "Readiness not checked yet."));
  else if (!state.report) checks.append(el("li", "is-unknown", "Readiness could not be checked: " + state.error));
  else if (!open) {
    // A completed or cancelled task is not waiting for a run: its checks say what a new run would need after
    // Reopen (a restart preflight), never an execution failure. They stay retained, collapsed and neutral.
    const preflight = el("ul", "readiness-checks");
    const blocking = state.report.checks.filter((check) => check.state !== "ok").length;
    state.report.checks.forEach((check) => {
      const item = el("li", check.state === "ok" ? "readiness-ok" : "readiness-preflight");
      item.dataset.check = check.id;
      item.append(el("strong", null, (check.state === "ok" ? "OK" : "Before a new run") + " · " + check.label),
        el("p", "hint", check.detail));
      if (check.remedy && check.state !== "ok") item.append(el("p", "hint", "Remedy: " + check.remedy));
      preflight.append(item);
    });
    section.append(el("p", "hint readiness-closed", "This task is " + (card.status === "DONE" ? "recorded as DONE"
      : "cancelled") + "; no run is waiting. Readiness only describes what a new run would need after Reopen."));
    const row = el("li", "readiness-preflight-summary");
    row.append(reportDetails("Restart preflight · " + state.report.checks.length + " checks"
      + (blocking ? ", " + blocking + " to resolve before a new run" : ""), "readiness-preflight-" + card.id,
      preflight, "readiness-remedy"));
    checks.append(row);
  } else {
    const pausedOffer = !state.report.ready && state.report.actions?.some(a => a.kind === "request_execution")
      && state.report.checks.some(c => c.id === "repository_mode" && c.action === "request_execution");
    section.append(el("p", state.report.ready ? "check-pass" : pausedOffer ? "hint" : "check-fail", state.report.ready
      ? "Ready: review the execution approval as a separate step; only Start runs the task."
      : pausedOffer ? "Review a task-only execution offer while this repository stays paused."
      : "Not ready for a paid run."));
    // A passed check is named; its diagnostic (versions, paths) is one click away. Anything else is named with a
    // short detail; a long one (command, permission or path lists) and the remedy are under Technical detail.
    const passed = el("ul", "readiness-checks");
    const ok = state.report.checks.filter((check) => check.state === "ok");
    if (ok.length) {
      const row = el("li", "readiness-ok readiness-passed");
      row.append(reportDetails("OK · " + ok.map((check) => check.label).join(", "), "readiness-passed-" + card.id,
        passed, "readiness-remedy"));
      checks.append(row);
    }
    state.report.checks.forEach((check) => {
      const item = el("li", "readiness-" + check.state);
      item.dataset.check = check.id;
      const short = check.state === "ok" ? check.detail : briefDetail(check.detail);
      item.append(el("strong", null, check.state.toUpperCase() + " · " + check.label), el("p", "hint", short));
      const full = check.state !== "ok" && short !== clipped(check.detail, Infinity);
      if ((check.remedy || full) && check.state !== "ok") { // retained, not in the reader's way
        const remedy = el("details", "readiness-remedy");
        remedy.dataset.detailKey = "remedy-" + card.id + "-" + check.id;
        remedy.append(el("summary", null, "Technical detail"));
        if (full) remedy.append(el("p", "hint readiness-full-detail", check.detail));
        if (check.remedy) remedy.append(el("p", "hint", check.remedy));
        item.append(remedy);
      }
      (check.state === "ok" ? passed : checks).append(item);
    });
  }
  section.append(checks);
  if (state?.report && open) section.append(readinessActions(card, state.report));
  section.append(el("p", "hint", "Readiness is read-only: it never starts work, authorizes or calls a model."));
  return section;
}

/* The shared service's next steps as controls. Requesting the execution approval is separate from saving and
 * from Start: it only records a request, and approving that request starts nothing. */
function readinessActions(card, report) {
  const box = el("div", "readiness-actions");
  if (report.revision != null && report.revision !== card.board.revision) {
    const refresh = el("button", "ghost small", "Check readiness again");
    refresh.type = "button";
    refresh.addEventListener("click", () => loadInspect());
    box.append(el("p", "hint", "The task changed while readiness was loading. Refresh before choosing an action."), refresh);
    return box;
  }
  const pending = (card.approvals || []).some((r) => r.action === "task_execute" && r.effective_state === "pending");
  (report.actions || []).forEach((action) => {
    if (action.kind === "navigate") return; // Prepare is this panel
    if (action.kind === "guidance") {
      box.append(el("p", "hint prep-guidance", action.label + ": " + action.detail));
      return;
    }
    const button = el("button", "ghost small prep-action-" + action.id,
      action.kind === "request_execution" ? "Inspect execution terms" : action.label);
    button.type = "button";
    button.dataset.action = action.id;
    if (action.kind === "request_execution") {
      button.addEventListener("click", () => showExecutionTerms(card, null, button));
    } else if (action.kind === "setup") {
      button.addEventListener("click", () => loadSetup(true));
    } else if (action.kind === "configure_project") {
      button.addEventListener("click", () => openProjectSetup(action.project_path));
    } else if (action.kind === "reopen_pre_run") {
      const key = card.id + ":reopen_pre_run";
      button.disabled = prepBusy.has(key);
      button.addEventListener("click", async () => {
        if (prepBusy.has(key)) return;
        prepBusy.add(key);
        button.disabled = true;
        try {
          await api("/api/tasks/" + card.id + "/reopen-pre-run", {
            method: "POST", body: JSON.stringify({expected_revision: report.revision}),
          });
          prepResult = {task: card.id, ok: true, text: "Returned to To Do. Review the current readiness checks."};
        } catch (error) {
          prepResult = {task: card.id, ok: false, text: "Could not return task to To Do: " + error.message};
          button.disabled = error.status === 409;
        } finally { prepBusy.delete(key); }
        showPreparationResult(document.getElementById("prepare-" + card.id), prepResult);
        await Promise.all([load(), loadInspect()]);
      });
    } else {
      button.addEventListener("click", () => loadInspect());
    }
    box.append(button);
    if (action.detail) box.append(el("p", "hint", action.detail));
  });
  return box;
}


let inspectAgain = null;
const inspectPollKeys = new Map();

function typingInInspect() {
  const node = document.activeElement;
  return !!node && (node.classList.contains("approval-note") || node.classList.contains("prep-input")
    || node.matches(".project-assignment select:not(:disabled)"));
}

async function loadInspect({ poll = false } = {}) {
  if (inspectId === null) return;
  // Do not redraw under someone typing an approval note or a task definition; refresh when they leave the field.
  if (typingInInspect()) {
    inspectAgain = inspectId;
    return;
  }
  // Polls never queue behind a read in flight (that read is already current); anything else reads again after it.
  if (inspectBusy === inspectId) {
    if (!poll) inspectAgain = inspectId;
    return;
  }
  const id = inspectId;
  inspectBusy = id;
  inspectAgain = null;
  const body = document.getElementById("inspect-body");
  const meta = document.getElementById("inspect-meta");
  const path = encodeURIComponent(id);
  try {
    const cardRead = api("/api/board/" + path);
    const obsRead = api("/api/observability/" + path);
    const probe = Promise.all([cardRead, obsRead]).then(([b, o]) => {
      if (id === inspectId && !tourDialog.open) {
        readHealth = o.read_health || {};
        sensorHealth = o.sensor_health || {};
        showReadHealth();
      }
      return JSON.stringify([b.card, o.task, o.live, o.read_health]);
    }).catch(() => null);
    // Historical reports are loaded once; only changed card/run metadata requests fresh evidence.
    if (poll && body.dataset.task === id) {
      const key = await probe.catch(() => null);
      if (id !== inspectId || tourDialog.open) return;
      if (key !== null && body.dataset.execution === "loaded" && inspectPollKeys.get(id) === key) return;
    }
    // Only the selected task is read: its card, its run records (plus every live run, for the header's run
    // state), its evidence and its readiness. Nothing waits for the whole board or other tasks' records.
    if (body.dataset.shown !== id) {
      // First display: the task, its approvals and its preparation show as soon as the card arrives; run
      // records and evidence fill in when they have loaded.
      cardRead.then(({ card }) => {
        if (id !== inspectId || tourDialog.open || body.dataset.shown === id) return;
        // The queue is not read yet: no worker liveness is claimed until it is.
        inspectQueue = null;
        try {
          body.replaceChildren(taskWithoutRuns(card, "Loading run records and execution evidence…"));
        } finally {
          inspectQueue = undefined;
        }
        body.dataset.shown = id;
        meta.textContent = "Loading run records and execution evidence…";
      }, () => {});
    }
    // The queue is read with the card, so its worker check is never older than the task it is shown with.
    const [obs, board, execution, ready, queueRead] = await Promise.allSettled([obsRead,
      cardRead, api("/api/inspect/" + path), api("/api/tasks/" + path + "/readiness"), api("/api/queue?read_only=1")]);
    if (id !== inspectId || tourDialog.open) return;
    logReadHealth = execution.status === "fulfilled" ? execution.value.report?.read_health || {} : {};
    showReadHealth();
    const pollKey = await probe.catch(() => null);
    const completeRead = [obs, board, execution, ready, queueRead].every(result => result.status === "fulfilled");
    // A failed dependency invalidates the unchanged-content shortcut: reconnect
    // must retry the whole selected report even when its card did not change.
    if (!completeRead) inspectPollKeys.delete(id);
    // The task changed (or someone is typing) since this read began: keep what is shown and read again.
    if ((inspectAgain === id || typingInInspect()) && body.dataset.shown === id) {
      inspectAgain = id;
      return;
    }
    readinessState = ready.status === "fulfilled" ? { task: Number(id), report: ready.value.readiness, error: null }
      : { task: Number(id), report: null, error: ready.reason?.message || "unavailable" };
    showRunState(obsViews(obs));
    if (obs.status === "rejected" && body.dataset.task === id) {
      meta.textContent = "Could not refresh (" + obs.reason.message + "); showing the last loaded report.";
      return;
    }
    // A card that could not refresh never drops the approvals and controls already shown.
    if (board.status === "rejected" && board.reason.status !== 404 && body.dataset.task === id) {
      meta.textContent = "Could not refresh the task (" + board.reason.message + "); showing the last loaded report.";
      return;
    }
    const view = obs.status === "fulfilled" && obs.value.available ? obs.value.task || null : null;
    const card = board.status === "fulfilled" ? board.value.card || null : null;
    if (execution.status === "rejected" && body.dataset.task === id && body.dataset.execution === "loaded") {
      meta.textContent = "Execution evidence could not refresh; showing the last loaded report.";
      return;
    }
    const readingScroll = [scrollX, scrollY];
    const activeIndex = [...body.querySelectorAll("button,a,input,select,textarea,summary,[tabindex]")].indexOf(document.activeElement);
    const detailState = new Map([...body.querySelectorAll("details[data-detail-key]")].map(d => [d.dataset.detailKey, d.open]));
    const focused = document.activeElement;
    const approvalFocus = focused?.dataset?.decision ? {
      request: focused.closest(".approval")?.dataset.request, decision: focused.dataset.decision,
    } : null;
    const focusKey = focused?.tagName === "SUMMARY" ? focused.parentElement.dataset.detailKey || focused.parentElement.dataset.runId : null;
    // The decision section Review focused stays focused when a refresh redraws it.
    const sectionFocus = focused?.classList?.contains("current-authorization") && body.contains(focused) ? focused.id : null;
    // Keep opened run telemetry open across polls (matched by run id).
    const open = new Set([...body.querySelectorAll("details.run-telemetry[open]")].map((d) => d.dataset.runId));
    inspectQueue = queueRead.status === "fulfilled" ? queueRead.value.queue || null : null;
    body.replaceChildren();
    delete body.dataset.task;
    body.dataset.shown = id;
    const failure = board.status === "rejected" && board.reason.status !== 404 ? board.reason
      : obs.status === "rejected" ? obs.reason : null;
    if (view || (card && execution.status === "fulfilled")) {
      const report = execution.status === "fulfilled" ? execution.value.report : {
        task_id: id, runs: [], gaps: ["Execution evidence could not be loaded. Metadata alone does not verify the work."],
      };
      body.append(renderExecutionReport(report, view, card));
      body.dataset.task = id;
      body.dataset.execution = execution.status === "fulfilled" ? "loaded" : "unavailable";
    } else if (card) {
      body.append(taskWithoutRuns(card, obs.status === "rejected" ? "Run records could not be loaded: " + obs.reason.message
        : obs.value.available ? "No runs recorded for this task yet." : "Run records are not available in this installation."));
    } else if (failure) {
      body.append(inspectFailure("Could not load this task: " + failure.message));
      delete body.dataset.shown; // the next read shows the task as soon as its card arrives
    } else {
      body.append(el("p", "quiet", "Task #" + id + " was not found on the board or in run records."));
    }
    body.querySelectorAll("details.run-telemetry").forEach((d) => { d.open = open.has(d.dataset.runId); });
    if (approvalFocus) body.querySelectorAll(".approval button[data-decision]").forEach(button => {
      if (button.closest(".approval").dataset.request === approvalFocus.request
          && button.dataset.decision === approvalFocus.decision) button.focus({ preventScroll: true });
    });
    body.querySelectorAll("details[data-detail-key]").forEach(d => {
      if (detailState.has(d.dataset.detailKey)) d.open = detailState.get(d.dataset.detailKey);
      if (focusKey === d.dataset.detailKey) d.querySelector("summary").focus({ preventScroll: true });
    });
    if (focusKey) body.querySelectorAll("details.run-telemetry").forEach(d => {
      if (d.dataset.runId === focusKey) d.querySelector("summary").focus({ preventScroll: true });
    });
    if (sectionFocus) document.getElementById(sectionFocus)?.focus({ preventScroll: true });
    if (poll) {
      if (activeIndex >= 0 && document.activeElement === document.body) body.querySelectorAll("button,a,input,select,textarea,summary,[tabindex]")[activeIndex]?.focus({preventScroll:true});
      window.scrollTo(...readingScroll);
    }
    if (inspectFocus && (focusSection(inspectFocus === "decision" ? ".current-authorization"
      : inspectFocus === "outcome" ? ".run-outcome" : ".preparation")
        || inspectFocus === "decision" || inspectFocus === "outcome")) {
      inspectFocus = null; // once per navigation; polling never moves the reader
    }
    if (pollKey !== null && completeRead) inspectPollKeys.set(id, pollKey);
    meta.textContent = "Page refreshed " + new Date().toLocaleTimeString();
  } finally {
    inspectQueue = undefined;
    if (inspectBusy === id) inspectBusy = null;
    if (inspectAgain === id && inspectId === id && !typingInInspect()) loadInspect();
  }
}

// Leaving a note or definition field runs the refresh it held back.
document.getElementById("inspect-body").addEventListener("focusout", () => setTimeout(() => {
  if (inspectAgain !== null && inspectAgain === inspectId && inspectBusy === null && !typingInInspect()) loadInspect();
}));

/* Nothing of the task could be read: say so, and offer to read it again (live refresh also retries). */
function inspectFailure(text) {
  const box = el("div", "inspect-failure");
  box.setAttribute("role", "alert");
  const retry = el("button", "ghost small inspect-retry", "Try again");
  retry.type = "button";
  retry.addEventListener("click", () => {
    document.getElementById("inspect-meta").textContent = "Loading…";
    loadInspect();
  });
  box.append(el("p", "quiet", text), retry);
  return box;
}

document.getElementById("inspect-back").addEventListener("click", leaveInspect);
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !event.defaultPrevented && inspectId !== null && !dialog.open && !tourDialog.open && !setupDialog.open) {
    event.preventDefault();
    leaveInspect();
  }
});

/* #inspect/<id> opens Inspect; #kanban the board; anything else Observability.
 * Leaving Inspect puts focus back on the link that opened it, else the tab. */
function route() {
  // An operator handoff can open the existing confirmation directly. Never follow
  // a Start/Finish-start handler from a link: only an explicit click can dispatch.
  const preview = /^#kanban\/start\/(\d+)$/.exec(location.hash);
  if (preview) return showTab("kanban").then(() => {
    const id = Number(preview[1]);
    const card = cards.find(c => c.id === id);
    const button = lanesEl.querySelector('.card[data-id="' + id + '"] .start');
    if (activeTab !== "kanban" || inspectId !== null) return;
    if (!card || !button || button.hidden || button.disabled || card.execution?.active || card.execution?.recovery) {
      say("Start is unavailable for task #" + id + ". Inspect its current state.", "error");
      return;
    }
    return showExecutionTerms(card, "start", button);
  });
  const match = /^#inspect\/([A-Za-z0-9._-]+?)(?:\/(prepare|decision|outcome))?$/.exec(location.hash);
  if (match) {
    inspectFocus = match[2] || null; // these bring that section into view, also after a refresh
    return showInspect(match[1]);
  }
  const left = inspectId;
  const tab = location.hash === "#kanban" ? "kanban" : "observability";
  return Promise.resolve(showTab(tab)).then(() => {
    if (left === null) return;
    const panel = document.getElementById(TABS[tab]);
    (panel.querySelector('[data-inspect="' + left + '"]') || document.getElementById("tab-" + tab)).focus({preventScroll:true});
    if (restoreInspectScroll !== null) { window.scrollTo(0, restoreInspectScroll); restoreInspectScroll = null; }
  });
}

let mcpBusy = false;
async function loadMcpStatus() {
  if (mcpBusy) return;
  mcpBusy = true;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 4000);
  const node = document.getElementById("mcp-state");
  const label = document.getElementById("mcp-state-text");
  try {
    const response = await companionFetch("/api/mcp-status", { signal: controller.signal, cache: "no-store" });
    if (!response.ok) throw new Error("MCP status unavailable");
    const status = await response.json();
    showCompanionBuild(status);
    if (status.heartbeat?.state === "expired") status.state = "disconnected";
    const labels = { connected: "MCP connected", disconnected: "MCP disconnected", unverified: "MCP not verified" };
    if (!labels[status.state]) throw new Error("Invalid MCP status");
    node.dataset.state = status.state;
    label.textContent = labels[status.state];
    node.title = status.state === "connected"
      ? status.clients + " coding agent connection(s) to this Companion; heartbeat checked every 5 seconds."
      : status.state === "disconnected"
        ? "No active MCP heartbeat. Reconnect or restart your coding agent."
        : "No MCP heartbeat received yet. Open or restart Codex with Harmony MCP enabled to verify the connection.";
  } catch (_) {
    node.dataset.state = "unknown";
    label.textContent = "MCP status unavailable";
    node.title = "Cannot reach the Companion to check MCP connectivity.";
  } finally {
    clearTimeout(timeout);
    mcpBusy = false;
  }
}

// Read-only aggregate status. Repository modes and pauses govern execution.
let orchestrationLoad = null;
function loadOrchestration() {
  if (orchestrationLoad) return orchestrationLoad;
  orchestrationLoad = api("/api/queue").then(response => {
    controllerStatus = response.queue?.orchestration || null;
    showRunState(null);
  }).catch(() => {
    controllerStatus = null;
    showRunState(null);
  }).finally(() => { orchestrationLoad = null; });
  return orchestrationLoad;
}
document.getElementById("updates-retry").addEventListener("click", async event => {
  const button = event.currentTarget;
  if (button.disabled || document.hidden || tourDialog.open) return;
  button.disabled = true;
  try {
    // Retry failed reads once, including a previous view's failure, then reconcile the current view.
    await Promise.allSettled([...updateFailures].map(path => api(path)));
    await refreshLive(true);
  } finally {
    button.disabled = false;
    showUpdateHealth();
    if (!updateFailures.size && document.activeElement === button)
      document.getElementById("tab-" + activeTab).focus({preventScroll: true});
  }
});

// Automatic read-only updates. Hidden tabs and bundled tour mode never poll live data.
let liveRefresh = null;
function refreshLive(retry = false) {
  if (document.hidden || tourDialog.open) return Promise.resolve();
  if (liveRefresh) return liveRefresh;
  liveRefresh = refreshLiveViews(retry).finally(() => { liveRefresh = null; });
  return liveRefresh;
}
async function refreshLiveViews(retry) {
  loadProjects();
  // A failed read is a health signal, not a latch disabling future polls.
  // The existing interval retries current views after transport/server recovery.
  const pending = [loadOrchestration()];
  loadMcpStatus();
  loadSetup(false, true);
  loadQuota();
  if (inspectId !== null) pending.push(loadInspect({ poll: true }));
  else if (activeTab === "observability") pending.push(loadObservability());
  else if (activeTab === "kanban" && kanbanLoaded) {
    pending.push(refreshRunState());
    pending.push(load({poll: true}));
  }
  await Promise.allSettled(pending);
}
setInterval(() => refreshLive(), 3000);

// Observability is the default view; #kanban opens the board, #inspect/<id> a task.
window.addEventListener("hashchange", route);
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) refreshLive(true);
});
route();
loadProjects();
loadOrchestration();
loadMcpStatus();
if (quotaDue()) loadQuota(); // at startup on any view, Tasks included
