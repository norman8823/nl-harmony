// Runs the served index.html + app.js in jsdom with canned API responses, then
// performs steps and prints snapshots of what a user would see, as JSON.
// Input (stdin): {html, script, hash, responses: {path: {status, body, delay?} | {fail}}, steps: [...]}
// An optional fixturePort sends page requests to the disposable loopback Companion serving that fixture.
// Steps: {wait}, {click: selector}, {key: "Escape"}, {eval: "js" (window.__app has the loaders)},
//        {respond: path, with: {...}}, {open: selector}, {type: selector, text},
//        {select: selector, value}, {snapshot: name}.
// usage: NODE_PATH=<dir containing jsdom> node dom_harness.js < input.json
"use strict";
const { JSDOM, VirtualConsole } = require("jsdom");

const input = JSON.parse(require("fs").readFileSync(0, "utf8"));
const errors = [];
const virtualConsole = new VirtualConsole();
virtualConsole.on("jsdomError", (e) => errors.push(String(e && e.message || e)));
virtualConsole.on("error", (e) => errors.push(String(e)));

const html = input.html.replace(/<script[^>]*src="\/app\.js"[^>]*><\/script>/, "");
const origin = "http://127.0.0.1:" + (input.fixturePort || 8765);
const dom = new JSDOM(html, { url: origin + "/" + (input.hash || ""), runScripts: "outside-only",
  pretendToBeVisual: true, virtualConsole });
const { window } = dom;
if (input.fixturePort) window.AbortController = AbortController; // Node fetch expects its own AbortSignal.
const responses = input.responses;
let clipboardText = null;
Object.defineProperty(window.navigator, "clipboard", { value: { writeText: async (value) => {
  if (input.clipboardFails) throw new Error("clipboard blocked");
  clipboardText = value;
} } });

// Inspect reads one task (/api/board/<id>, /api/observability/<id>). Without a canned response of its own,
// the canned whole-board or whole-observability response answers it as the server would.
function scoped(key, method) {
  if (/^\/api\/execution-log\/\d+$/.test(key)) return {body: {task_id: key.split("/").pop(), workflow_id: null, lines: [], running: false}};
  if (key === "/api/projects" && method === "GET") return { body: { revision: 0, projects: [] } };
  // /api/queue answers the same queue view the canned whole board carries.
  if (key === "/api/queue" && method === "GET") {
    const whole = responses["/api/board:GET"] || responses["/api/board"];
    if (!whole || whole.fail || (whole.status || 200) >= 400) return whole;
    return { body: { ok: true, queue: (whole.body || {}).queue || null } };
  }
  const match = /^\/api\/(board|observability)\/(\d+)$/.exec(key);
  if (!match || method !== "GET") return undefined;
  const whole = responses["/api/" + match[1] + ":GET"] || responses["/api/" + match[1]];
  if (!whole || whole.fail || (whole.status || 200) >= 400) return whole;
  const body = whole.body || {};
  if (match[1] === "board") {
    const card = (body.cards || []).find((c) => String(c.id) === match[2]);
    return card ? { body: { ok: true, card } } : { status: 404, body: { ok: false, error: "Task #" + match[2] + " does not exist" } };
  }
  const { tasks = [], ...rest } = body;
  return { body: { ...rest, task: tasks.find((v) => String(v.task_id) === match[2]) || null,
    live: tasks.flatMap((v) => v.live || []) } };
}

window.fetch = async (path, options = {}) => {
  if (input.fixturePort) {
    const url = new URL(path, origin);
    if (url.origin !== origin) throw new Error("Request outside the fixture Companion");
    return fetch(url, {...options, redirect: "error"});
  }
  const key = String(path).split("?")[0];
  const r = responses[String(path) + ":" + (options.method || "GET")] || responses[String(path)] || responses[key + ":" + (options.method || "GET")] || responses[key] || scoped(key, options.method || "GET");
  if (r && r.delay) await new Promise((resolve) => setTimeout(resolve, r.delay)); // a slow endpoint
  if (!r || r.fail) throw new window.TypeError("Failed to fetch");
  return { ok: r.status === undefined || r.status < 400, status: r.status || 200, json: async () => r.body };
};
// With input.fakeTimers, page intervals never run on their own: {eval: "__tick(3000)"} runs one tick
// and {eval: "__clock(ms)"} moves the page's Date.now() forward.
const fetches = {};
const requests = []; // every non-GET request: {path, method, body}
const realFetch = window.fetch;
window.fetch = (path, options) => {
  const key = String(path).split("?")[0];
  fetches[key] = (fetches[key] || 0) + 1;
  if (options && options.method && options.method !== "GET") {
    requests.push({ path: key, method: options.method, body: options.body ? JSON.parse(options.body) : null });
  }
  return realFetch(path, options);
};
if (input.fakeTimers) {
  const intervals = {};
  let offset = 0;
  const realNow = window.Date.now.bind(window.Date);
  window.setInterval = (fn, ms) => { intervals[ms] = fn; return 0; };
  window.Date.now = () => realNow() + offset;
  window.__tick = (ms) => intervals[ms]();
  window.__clock = (ms) => { offset += ms; };
}
window.HTMLDialogElement.prototype.showModal ||= function () { this.open = true; };
window.HTMLDialogElement.prototype.show ||= function () { this.open = true; };
window.HTMLDialogElement.prototype.close ||= function () { if (!this.open) return; this.open = false; window.setTimeout(() => this.dispatchEvent(new window.Event("close")), 0); };
// input.storage seeds localStorage as an earlier visit in this browser would have left it (a reload).
Object.entries(input.storage || {}).forEach(([key, value]) => window.localStorage.setItem(key, value));
window.scrollTo = () => {};
window.scrollBy = () => {};
// Confirmation dialogs (Cancel) are answered by input.confirm (default yes) and recorded.
const confirms = [];
window.confirm = (message) => { confirms.push(String(message)); return input.confirm !== false; };

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const text = (node) => (node ? node.textContent.replace(/\s+/g, " ").trim() : null);
const shownText = (node) => (node && !node.hidden ? text(node) : null);
const visible = (id) => !window.document.getElementById(id).hidden;

// Native details are not laid out in jsdom; mirror their visible text semantics.
function disclosedText(node) {
  if (node.nodeType === 3) return node.nodeValue;
  if (node.nodeType !== 1 || node.hidden) return "";
  if (node.tagName === "DETAILS" && !node.open) return disclosedText(node.querySelector(":scope > summary"));
  return [...node.childNodes].map(disclosedText).join(" ");
}

function snapshot() {
  const doc = window.document;
  const overview = doc.getElementById("overview");
  const inspect = doc.getElementById("inspect-body");
  const active = doc.activeElement;
  return {
    hash: window.location.hash,
    fetches: { ...fetches },
    visible: { observability: visible("panel-observability"), kanban: visible("panel-kanban"), inspect: visible("inspect") },
    selected: [...doc.querySelectorAll('[role="tab"]')].filter((t) => t.getAttribute("aria-selected") === "true").map((t) => t.id),
    tabs: doc.querySelectorAll('[role="tab"]').length,
    tabLabels: [...doc.querySelectorAll('[role="tab"]')].map((t) => text(t)),
    current: text(overview.querySelector(".current h2")),
    execStatus: (() => { const n = overview.querySelector(".current .exec-status");
      return n ? { state: n.dataset.state, text: text(n) } : null; })(),
    picker: (() => { const s = doc.getElementById("task-select");
      return { value: s.value, label: text(doc.querySelector('label[for="task-select"]')),
        options: [...s.options].map((o) => [o.value, text(o)]), focused: active === s,
        dropdown: !s.hidden, single: shownText(doc.getElementById("task-single")),
        singleState: doc.getElementById("task-single").dataset.state,
        name: text(doc.getElementById("task-name")) || null, // selector's accessible description
        nameVisible: !doc.getElementById("task-name").hidden,
        stored: (() => { try { return window.localStorage.getItem("harmony.observability.task"); } catch { return null; } })(),
        count: text(doc.getElementById("running-count")), countState: doc.getElementById("running-count").dataset.state }; })(),
    quotaScope: text(doc.getElementById(doc.getElementById("quota").getAttribute("aria-labelledby") || "")),
    executionLog: (() => {const n=overview.querySelector('.execution-log'); return n ? {
      open:n.open, hidden:n.hidden, text:text(n.querySelector('pre')), scrollTop:n.querySelector('pre').scrollTop, rows:n.querySelector('pre').children.length, note:text(n.querySelector('.execution-log-note')), summary:text(n.querySelector('summary')),
      beforeUsage: !!(n.compareDocumentPosition(overview.querySelector('.usage') || n) & 4)} : null;})(),
    usageHeading: text(overview.querySelector(".usage h3")),
    phase: text(overview.querySelector(".phase-line")),
    overviewInspectHref: overview.querySelector("a[data-inspect]")?.getAttribute("href") || null,
    overviewInspectText: text(overview.querySelector("a[data-inspect]")),
    overview: text(overview),
    order: ["quota", ...[...overview.children].filter(n => !n.hidden).map((n) => n.className)],
    overviewCharts: overview.querySelectorAll("svg").length,
    overviewTables: overview.querySelectorAll("table, details:not(.execution-log), ol.phases, dl").length,
    quota: Object.fromEntries([...doc.querySelectorAll("#quota .quota-card")].map((c) => [c.dataset.provider, {
      state: c.dataset.state, text: text(c), big: text(c.querySelector(".big-number")),
      meter: c.querySelector('[role="meter"]')?.getAttribute("aria-valuenow") ?? null,
      reset: text(c.querySelector(".reset")), measured: text(c.querySelector(".measured")),
      note: text(c.querySelector(".quota-note")),
    }])),
    quotaOrder: [...doc.querySelectorAll("#quota .quota-card")].map((c) => c.dataset.provider),
    chart: (() => {
      const fig = overview.querySelector("figure.chart");
      if (!fig) return null;
      return {
        title: text(fig.querySelector(".chart-head")),
        legend: [...fig.querySelectorAll(".legend li")].map((li) => [li.dataset.provider, text(li)]),
        series: Object.fromEntries([...fig.querySelectorAll("g.series")].map((g) => [g.dataset.provider,
          [...g.querySelectorAll("circle")].map((c) => [Number(c.getAttribute("cx")), Number(c.getAttribute("cy"))])])),
        xTicks: [...fig.querySelectorAll(".x-tick")].map((t) => [text(t), Number(t.getAttribute("x"))]),
        yTicks: [...fig.querySelectorAll(".y-tick")].map((t) => text(t)),
        scope: text(fig.querySelector(".chart-scope")),
        label: fig.querySelector("svg").getAttribute("aria-label"),
        viewBox: fig.querySelector("svg").getAttribute("viewBox"),
      };
    })(),
    usage: [...overview.querySelectorAll(".usage-row")].map((r) => ({ provider: r.dataset.provider,
      who: text(r.querySelector(".usage-provider")), model: text(r.querySelector(".usage-model")),
      total: text(r.querySelector(".usage-total")), parts: text(r.querySelector(".usage-parts")) })),
    usageCaption: text(overview.querySelector(".usage-caption")),
    usageCache: text(overview.querySelector(".usage-cache")),
    usageBars: [...overview.querySelectorAll(".usage-row")].map((r) => ({
      share: text(r.querySelector(".usage-share")), width: r.querySelector(".usage-fill")?.style.width ?? null,
      label: r.querySelector(".usage-bar")?.getAttribute("aria-label") ?? null, title: r.title })),
    active: [...overview.querySelectorAll(".active-runs li")].map((li) => text(li)),
    runState: { state: doc.getElementById("run-state").dataset.state, text: text(doc.getElementById("run-state-text")) },
    mcpState: { state: doc.getElementById("mcp-state").dataset.state, text: text(doc.getElementById("mcp-state-text")),
      title: doc.getElementById("mcp-state").title },
    autoRefresh: text(doc.querySelector("label.toggle")),
    tour: { exampleVisible: !doc.getElementById("tour-example").hidden, exampleCurrent: text(doc.querySelector("#tour-example-overview .current h2")), runGuide: {highlightedRuns: [...doc.querySelectorAll(".tour-target")].map(n=>n.closest(".execution-entry")?.dataset.runId).filter(Boolean), duplicateStages: doc.querySelectorAll(".workflow-stage, .workflow-stages").length, heading: text(doc.getElementById("tour-run-heading")), stages: [...doc.querySelectorAll('#tour-run-stages button')].map(text), selected: doc.querySelector('#tour-run-stages [aria-pressed="true"]')?.dataset.runId, guidance: text(doc.getElementById('tour-run-summary')), approval: text(doc.getElementById('tour-approval-status')), disclosure: doc.getElementById('product-tour').hasAttribute('data-disclosure')}, diagram: !doc.getElementById("tour-workflow").hidden, screenshot: !!doc.querySelector("#tour-frame"), demo: !doc.getElementById("tour-demo").hidden, demoHeading: text(doc.getElementById("tour-demo-heading")), demoCopy: text(doc.getElementById("tour-demo-summary")), demoStages: [...doc.querySelectorAll("#tour-demo [data-demo-stage]")].map(n=>n.dataset.demoStage), demoSafe: [...doc.querySelectorAll("#tour-demo button, #tour-demo select")].every(n=>n.disabled) && !doc.querySelector("#tour-demo a[href]"), sample: (()=>{const n=doc.querySelector('#tour-demo .card[data-id="9101"]');return n?{stage:n.dataset.stage,move:n.querySelector(".move-select")?n.querySelector(".move-select").value:null,start:n.querySelector(".start")?{hidden:n.querySelector(".start").hidden,disabled:n.querySelector(".start").disabled}:null,next:text(n.querySelector(".next-action")),gate:text(n.querySelector("dd.gate")),metrics:text(n.querySelector(".run-metrics")),flags:text(n.querySelector(".flags")),fieldsHidden:n.querySelector(".fields").hidden,lifecycle:shownText(n.querySelector(".reopen")),actions:[...n.querySelectorAll(".card-footer > *")].filter(c=>!c.hidden).map(text)}:null})(), demoControls: doc.querySelectorAll("#tour-demo button, #tour-demo a, #tour-demo select, #tour-demo [data-inspect]").length, demoActive: doc.body.classList.contains("tour-demo-active"), liveTitles: [...doc.querySelectorAll("#lanes .card .title")].map(text), nodes: [...doc.querySelectorAll(".workflow-node")].map(n => [...n.querySelectorAll(".workflow-provider, strong")].map(text).join(" ")), highlight: !!doc.getElementById("tour-highlight"), open: doc.getElementById("product-tour").open,
      title: text(doc.getElementById("tour-title")), copy: text(doc.getElementById("tour-copy")),
      count: text(doc.getElementById("tour-count")), contextual: doc.getElementById("product-tour").hasAttribute("data-contextual"), target: doc.querySelector(".tour-target")?.className || null, targetHref: doc.querySelector(".tour-target")?.getAttribute("href") || null, image: doc.querySelector("#product-tour img")?.getAttribute("src") || null,
      dots: doc.querySelectorAll("#tour-progress li").length,
      current: doc.querySelector('#tour-progress [aria-current="step"]')?.getAttribute("aria-label"),
      offer: !doc.getElementById("tour-offer").hidden, backDisabled: doc.getElementById("tour-back").disabled,
      next: !doc.getElementById("tour-next").hidden, finish: !doc.getElementById("tour-finish").hidden,
      notice: !doc.getElementById("tour-notice").hidden ? text(doc.getElementById("tour-notice")) : null },
    setup: { open: doc.getElementById("setup-wizard").open,
      title: text(doc.getElementById("setup-title")),
      brand: text(doc.querySelector("#setup-wizard .setup-brand")),
      checks: [...doc.querySelectorAll("#setup-checks li")].map((li) => text(li)),
      rows: Object.fromEntries([...doc.querySelectorAll("#setup-checks li[data-provider]")].map((li) =>
        [li.dataset.provider, { status: text(li.querySelector("strong")), state: li.className, note: text(li.querySelector("span")) }])),
      primary: disclosedText(doc.querySelector("#setup-wizard .setup-content")).replace(/\s+/g, " ").trim(),
      help: (() => { const a = doc.getElementById("setup-help"); return a ? { text: text(a), href: a.getAttribute("href"), target: a.target } : null; })(),
      command: !doc.getElementById("setup-next").hidden ? text(doc.getElementById("setup-next")) : null,
      result: text(doc.getElementById("setup-result")),
      next: !doc.getElementById("setup-next").hidden,
      codexOnly: !doc.getElementById("setup-codex-only").hidden,
      claudeOnly: !doc.getElementById("setup-claude-only").hidden,
      claudeNext: !doc.getElementById("setup-claude-next").hidden,
      diagnostics: text(doc.getElementById("setup-diagnostics")),
      diagnosticsOpen: doc.getElementById("setup-troubleshooting").open,
      links: [...doc.querySelectorAll("#setup-checks a")].map((a) => a.href),
      clipboard: clipboardText, copyLabel: text(doc.getElementById("setup-copy")) },
    obsMeta: text(doc.getElementById("obs-meta")),
    back: text(doc.getElementById("inspect-back")),
    inspectMeta: text(doc.getElementById("inspect-meta")),
    inspect: text(inspect),
    visibleReport: disclosedText(inspect).replace(/\s+/g, " ").trim(),
    // Exact, un-normalized activation terms: whitespace inside an argument is part of what is bound.
    deliveryActivate: { inspect: [...inspect.querySelectorAll(".delivery-activate")].map((n) => n.textContent),
      queue: [...doc.querySelectorAll("#exec-queue .delivery-activate")].map((n) => n.textContent) },
    executionRuns: [...inspect.querySelectorAll(".execution-entry")].map(run => ({
      id: run.dataset.runId, summary: text(run.querySelector(".execution-narrative")),
      resources: text(run.querySelector(".execution-resources")),
      tokens: run.querySelector(".execution-resources")?.dataset.processedTokens,
      duration: run.querySelector(".execution-resources")?.dataset.durationMs,
      original: text(run.querySelector(".original-agent-output")),
      originalNested: Boolean(run.querySelector(".execution-supporting details .original-agent-output")),
      visible: disclosedText(run).replace(/\s+/g, " ").trim(),
    })),
    reportDetails: Object.fromEntries([...inspect.querySelectorAll("details[data-detail-key]")].map(d => [d.dataset.detailKey, d.open])),
    reportFocus: active?.parentElement?.dataset?.detailKey || null,
    inspectTables: inspect.querySelectorAll("table").length,
    approvals: [...inspect.querySelectorAll(".approval")].map((a) => ({ id: a.dataset.request, state: a.dataset.state,
      buttons: [...a.querySelectorAll("button.decide")].map((b) => text(b)) })),
    approvalPanels: [...inspect.querySelectorAll(".approval")].map((a) => {
      const area = a.querySelector(".approval-feedback textarea");
      const error = a.querySelector(".approval-error");
      return { id: a.dataset.request, state: a.dataset.state, text: text(a),
        feedback: area ? { value: area.value, required: area.required, maxLength: area.maxLength,
          label: text(a.querySelector(`label[for="${area.id}"]`)) } : null,
        error: error && !error.hidden ? text(error) : null,
        disabled: [...a.querySelectorAll("button")].filter((b) => b.disabled).map((b) => text(b)),
        decided: text(a.querySelector(".approval-decided")) };
    }),
    approvalResult: (() => {
      const r = inspect.querySelector(".approval-result");
      return r ? { role: r.getAttribute("role"), text: text(r) } : null;
    })(),
    inspectDetails: [...inspect.querySelectorAll("details.run-telemetry")].map((d) => ({ id: d.dataset.runId, open: d.open })),
    inspectSparks: inspect.querySelectorAll("svg").length,
    focus: { id: active?.id || null, inspect: active?.dataset?.inspect || null, tag: active?.tagName || null,
      inPanel: active?.closest?.(".panel")?.id || null },
    status: (() => {
      const node = doc.getElementById("status");
      let hidden = false;
      for (let n = node; n; n = n.parentElement) hidden ||= n.hidden;
      return { count: doc.querySelectorAll("#status, .status").length, inPanel: node.closest(".panel")?.id || null,
        text: text(node), hidden };
    })(),
    kanban: { cards: doc.querySelectorAll("#lanes .card").length, inspectLinks: doc.querySelectorAll("#lanes a[data-inspect]").length,
      projectUpdate: { text: text(doc.getElementById("project-run-update")),
        href: doc.querySelector("#project-run-update a")?.getAttribute("href") || null },
      edit: doc.querySelectorAll("#lanes .edit").length, move: doc.querySelectorAll("#lanes .move-select, #lanes .move").length,
      start: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id,
        c.querySelector(".start") && !c.querySelector(".start").hidden
          ? { text: text(c.querySelector(".start")), disabled: c.querySelector(".start").disabled } : null])),
      laneHeads: [...doc.querySelectorAll("#lanes .lane")].map((l) => ({ stage: l.dataset.stage,
        head: Boolean(l.firstElementChild && l.firstElementChild.classList.contains("lane-head")),
        archiveInHead: Boolean(l.querySelector(".lane-head #show-archived")) })),
      filters: Boolean(doc.getElementById("only-verified") && doc.getElementById("verified-first")),
      lifecycle: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id, shownText(c.querySelector(".reopen"))])),
      // Every visible footer control in order, and the shared footer/action classes.
      actions: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id,
        [...c.querySelectorAll(".card-footer > *")].filter((n) => !n.hidden).map(text)])),
      footer: [...doc.querySelectorAll("#lanes .card")].every((c) => c.querySelectorAll(".card-footer").length === 1
        && [...c.querySelector(".card-footer").children].every((n) => n.classList.contains("card-action"))),
      cancellation: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id,
        shownText(c.querySelector(".cancellation"))])),
      blocker: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id,
        c.querySelector("dd.gate").hidden ? null : { text: text(c.querySelector("dd.gate")),
          source: c.querySelector("dd.gate").dataset.source || null, title: c.querySelector("dd.gate").title,
          labelHidden: c.querySelector(".gate-label").hidden }])),
      approvalButtons: doc.querySelectorAll("#lanes .card button.approve, #lanes .card [data-decision]").length,
      lanes: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id, c.closest(".lane").dataset.stage])),
      laneTitles: [...doc.querySelectorAll("#lanes .lane > .lane-head > h2")].map((h) => h.firstChild.textContent),
      flags: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id, text(c.querySelector(".flags"))])),
      flagTitles: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id,
        Object.fromEntries([...c.querySelectorAll(".flags .tag")].map((t) => [text(t), t.title]))])),
      fieldsHidden: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id, c.querySelector(".fields").hidden])),
      archive: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id,
        shownText(c.querySelector(".archive"))])),
      archivedToggle: text(doc.getElementById("show-archived")),
      bulk: doc.getElementById("archive-done") ? { hidden: doc.getElementById("archive-done").hidden, disabled: doc.getElementById("archive-done").disabled } : null,
      bulkLane: doc.getElementById("archive-done")?.closest(".lane")?.dataset.stage || null,
      fields: Object.fromEntries([...doc.querySelectorAll("#lanes .card")].map((c) => [c.dataset.id, {
        owner: text(c.querySelector(".owner")), next: text(c.querySelector(".next-action")),
        gate: text(c.querySelector("dd.gate")), nextSource: c.querySelector(".next-action").title,
        nextHidden: c.querySelector(".next-action").hidden && c.querySelector(".next-action-label").hidden,
        description: c.querySelector(".description").hidden ? null : text(c.querySelector(".description")) }])),
      addTask: { text: text(doc.getElementById("new-card")), disabled: doc.getElementById("new-card")?.disabled ?? null } },
    editor: (() => {
      const status = doc.getElementById("f-status");
      return { open: doc.getElementById("editor").open, title: doc.getElementById("f-title").value,
        status: status.value, statusOptions: [...status.options].map((o) => o.value), statusDisabled: status.disabled,
        stage: doc.getElementById("f-stage").value, details: doc.getElementById("f-details").value,
        titleNote: doc.getElementById("f-title-note").hidden ? null : text(doc.getElementById("f-title-note")),
        error: doc.getElementById("editor-error").hidden ? null : text(doc.getElementById("editor-error")) };
    })(),
    queue: (() => {
      const box = doc.getElementById("exec-queue");
      if (!box) return null;
      return { hidden: box.hidden, state: doc.getElementById("exec-queue-state").dataset.state,
        message: text(doc.getElementById("exec-queue-state")), current: shownText(doc.getElementById("exec-queue-current")),
        paused: doc.getElementById("exec-queue-paused").hidden ? null
          : text(doc.querySelector("#exec-queue-paused .exec-queue-reason")),
        parked: shownText(doc.getElementById("exec-queue-parked")),
        text: text(box), shown: disclosedText(box).replace(/\s+/g, " ").trim(), sections: [...box.querySelectorAll("section")].map((s) => s.id),
        decisions: [...doc.querySelectorAll("#exec-queue-paused .exec-queue-decisions button")].filter((b) => !b.hidden)
          .map((b) => text(b)),
        advance: !doc.getElementById("exec-queue-advance").hidden,
        items: [...doc.querySelectorAll("#exec-queue-list > li")].map((li) => ({ id: li.dataset.id,
          text: text(li.querySelector(".exec-queue-name")), tag: text(li.querySelector(".tag")),
          disabled: [...li.querySelectorAll("button")].filter((b) => b.disabled).map((b) => b.className.split(" ").pop()) })),
        beforeLanes: Boolean(box.compareDocumentPosition(doc.getElementById("lanes")) & 4) };
    })(),
    requests: requests.slice(),
    confirms: confirms.slice(),
  };
}

(async () => {
  const out = { snapshots: {}, errors };
  try {
    // app.js is strict, so its functions stay inside this eval; expose the loaders for {eval} steps.
    window.eval(input.script + "\n;window.__app = { api, refreshExecutionLog, load, refreshLive, loadOrchestration, loadInspect, loadObservability, loadQuota, quotaReset: () => { quotaAttemptAt = 0; } };");
    await sleep(60);
    for (const step of input.steps || []) {
      if (step.waitFor) {
        const end = Date.now() + 5000;
        while (!window.eval(step.waitFor)) {
          if (Date.now() > end) throw new Error("Timed out waiting for " + step.waitFor);
          await sleep(20);
        }
      }
      if (step.wait) await sleep(step.wait);
      if (step.respond) responses[step.respond] = step.with;
      if (step.click) {
        const node = window.document.querySelector(step.click);
        if (!node) throw new Error("no element for " + step.click);
        node.focus();
        node.click();
        await sleep(60);
      }
      if (step.type) {
        const node = window.document.querySelector(step.type);
        if (!node) throw new Error("no element for " + step.type);
        node.focus();
        node.value = step.text;
        node.dispatchEvent(new window.Event("input", { bubbles: true }));
        await sleep(30);
      }
      if (step.select) {
        // A user choosing an option: focus, set the value, fire change.
        const node = window.document.querySelector(step.select);
        if (!node) throw new Error("no element for " + step.select);
        node.focus();
        node.value = step.value;
        node.dispatchEvent(new window.Event("change", { bubbles: true }));
        await sleep(30);
      }
      if (step.open) {
        window.document.querySelector(step.open).open = true;
      }
      if (step.key) {
        const target = window.document.activeElement || window.document.body;
        target.dispatchEvent(new window.KeyboardEvent("keydown", { key: step.key, bubbles: true }));
        await sleep(60);
      }
      if (step.eval) {
        await window.eval(step.eval);
        await sleep(30);
      }
      if (step.snapshot) out.snapshots[step.snapshot] = snapshot();
    }
  } catch (error) {
    errors.push(String(error && error.stack || error));
  }
  process.stdout.write(JSON.stringify(out));
  window.close();
})();
