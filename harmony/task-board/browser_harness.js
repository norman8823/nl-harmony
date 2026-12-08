// Loads the served page in real headless Chrome (via the DevTools protocol) with
// canned API responses, so rendered layout and native keyboard behaviour can be
// checked where jsdom cannot: it lays nothing out and has no native controls.
// Input (stdin): {chrome, static: {path: text}, responses: {path: {status, body} | {fail}}, steps: [...]}
//   or, instead of static and responses, {origin: url} to drive a running Companion, with readOnly: true to refuse
//   every non-GET request before it leaves the browser.
// Steps: {viewport: {width, height}}, {goto: hash, storage?: {key: value}}, {respond: path, with: {...}},
//        {eval: "js"} (awaited; app.js functions are page globals), {waitFor: "js", timeout?},
//        {key: "Tab" | "ArrowDown" | ..., shift?}, {tabUntil: id, max?}, {type: "text"}, {hover: "css"},
//        {click: "css"} (a real mouse click at the element's centre, so a covered control fails),
//        {snapshot: name}, {layout: name, within?: "css"}, {screenshot: file}.
// Optional downloadDir confines native downloads to a test/evidence directory.
// Output: {snapshots: {name: layout}, errors: [page exceptions and console errors], refused: ["METHOD url"]}.
// Exits 77 when Chrome itself could not start, so nothing was rendered.
// usage: node browser_harness.js < input.json   (Node 22+, for the global WebSocket)
"use strict";
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");
const { spawn } = require("child_process");

const input = JSON.parse(fs.readFileSync(0, "utf8"));
const responses = { ...input.responses };
const errors = [];
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const types = { ".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".json": "application/json" };
// Inspect reads one task (/api/board/<id>, /api/observability/<id>). Without a canned response of its own,
// the canned whole-board or whole-observability response answers it as the server would.
function scoped(key, method) {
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

const server = http.createServer((req, res) => {
  const key = req.url.split("?")[0];
  const r = responses[key + ":" + req.method] || responses[key] || scoped(key, req.method);
  if (r) {
    if (r.fail) return req.socket.destroy();
    res.writeHead(r.status || 200, { "content-type": "application/json", "cache-control": "no-store" });
    return res.end(JSON.stringify(r.body));
  }
  const name = key === "/" ? "/index.html" : key;
  const file = input.static[name];
  if (file === undefined) {
    res.writeHead(404, { "content-type": "application/json" });
    return res.end(JSON.stringify({ error: "not found" }));
  }
  res.writeHead(200, { "content-type": types[path.extname(name)] || "application/octet-stream",
    "cache-control": "no-store" });
  res.end(file);
});

function launchChrome() {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "harmony-chrome-"));
  const chrome = spawn(input.chrome, ["--headless=new", "--remote-debugging-port=0", "--user-data-dir=" + profile,
    "--no-first-run", "--no-default-browser-check", "--disable-extensions", "--hide-scrollbars", "about:blank"],
  { stdio: ["ignore", "ignore", "pipe"] });
  const closed = new Promise((resolve) => chrome.once("close", resolve));
  const url = new Promise((resolve, reject) => {
    let seen = "";
    chrome.stderr.on("data", (chunk) => {
      seen += chunk;
      const match = seen.match(/DevTools listening on (ws:\/\/\S+)/);
      if (match) resolve(match[1]);
    });
    chrome.on("error", (error) => reject(new Error("chrome did not start: " + error.message)));
    chrome.on("exit", (code, signal) => reject(new Error("chrome exited " + (signal || code) + ": " + seen.slice(-400))));
  });
  return { chrome, profile, url, closed };
}

const removeProfile = (profile) => fs.rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });

async function closedWithin(closed, timeout) {
  let timer;
  try {
    return await Promise.race([closed.then(() => true), new Promise((resolve) => {
      timer = setTimeout(() => resolve(false), timeout);
    })]);
  } finally {
    clearTimeout(timer);
  }
}

async function stopChrome({ chrome, profile, closed }) {
  // SIGTERM is asynchronous. Cache writers may still own the profile after a
  // fixed delay; wait for this child and its streams before removing its files.
  chrome.kill();
  if (!(await closedWithin(closed, 5000))) {
    chrome.kill("SIGKILL");
    if (!(await closedWithin(closed, 5000))) {
      throw new Error("Owned Chrome did not close; temporary profile retained: " + profile);
    }
  }
  removeProfile(profile);
}

// Chrome dying before DevTools opens says nothing about the page, which never loaded: retried once, then reported
// as UNAVAILABLE so the caller can tell a machine that cannot run a browser from a page that failed.
const UNAVAILABLE = 77;
async function startChrome() {
  let failure;
  for (let attempt = 0; attempt < 2; attempt++) {
    const started = launchChrome();
    try {
      return { ...started, url: await started.url };
    } catch (error) {
      failure = error;
      await stopChrome(started);
    }
  }
  failure.unavailable = true;
  throw failure;
}

function connect(url) {
  const ws = new WebSocket(url);
  let next = 0;
  const pending = new Map();
  const listeners = [];
  ws.onmessage = (event) => {
    const msg = JSON.parse(event.data);
    if (msg.id !== undefined && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      msg.error ? reject(new Error(JSON.stringify(msg.error))) : resolve(msg.result);
    } else listeners.forEach((fn) => fn(msg));
  };
  const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
    const id = ++next;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params, sessionId }));
  });
  return new Promise((resolve) => { ws.onopen = () => resolve({ ws, send, on: (fn) => listeners.push(fn) }); });
}

// What a user sees of the task selector, measured from the rendered page.
const MEASURE = `(() => {
  const ids = ["task-picker", "task-picker-label", "task-select", "task-single", "task-name", "running-count", "current-heading"];
  const box = (id) => {
    const node = id === "current-heading" ? document.querySelector("#overview .current h2") : document.getElementById(id);
    if (!node) return {shown:false,left:0,right:0,top:0,bottom:0,width:0,height:0,text:"",lines:0};
    const r = node.getBoundingClientRect();
    const style = getComputedStyle(node);
    return { shown: style.display !== "none" && style.visibility !== "hidden" && r.width > 0 && r.height > 0,
      left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height,
      text: node.textContent.replace(/\\s+/g, " ").trim(), lines: Math.round(r.height / parseFloat(style.lineHeight || 0)) };
  };
  const select = document.getElementById("task-select");
  const active = document.activeElement;
  const focusStyle = getComputedStyle(active);
  return {
    viewport: { width: innerWidth, height: innerHeight },
    pageScrollWidth: document.documentElement.scrollWidth,
    boxes: Object.fromEntries(ids.map((id) => [id, box(id)])),
    options: [...select.options].map((o) => [o.value, o.textContent]),
    value: select.value,
    stored: localStorage.getItem("harmony.observability.task"),
    current: (document.querySelector("#overview .current h2")?.textContent || "").replace(/\\s+/g, " ").trim() || null,
    focus: { id: active && active.id || null, tag: active && active.tagName.toLowerCase(),
      focusVisible: !!(active && active.matches(":focus-visible")),
      outline: focusStyle.outlineStyle !== "none" && parseFloat(focusStyle.outlineWidth) > 0
        || focusStyle.boxShadow !== "none" },
  };
})()`;

const KEYS = { Tab: { code: "Tab", keyCode: 9 }, ArrowDown: { code: "ArrowDown", keyCode: 40 },
  ArrowUp: { code: "ArrowUp", keyCode: 38 }, Enter: { code: "Enter", keyCode: 13, text: "\r" },
  Space: { key: " ", code: "Space", keyCode: 32, text: " " },
  Escape: { code: "Escape", keyCode: 27 }, Home: { code: "Home", keyCode: 36 }, End: { code: "End", keyCode: 35 } };

// A step's generic page layout: anything wider than the viewport, and the text a reader sees.
const LAYOUT = (within) => `(() => {
  const root = document.querySelector(${JSON.stringify(within || "body")});
  const inside = root ? [root, ...root.querySelectorAll("*")] : [];
  const overflowing = inside.filter((node) => {
    const r = node.getBoundingClientRect();
    return r.width > 0 && getComputedStyle(node).visibility !== "hidden"
      && (r.left < -0.5 || r.right > innerWidth + 0.5) && !node.closest("pre, .table-scroll");
  }).map((node) => node.tagName.toLowerCase() + (node.id ? "#" + node.id : "") + (node.className ? "." + node.className : ""));
  return { viewport: { width: innerWidth, height: innerHeight }, pageScrollWidth: document.documentElement.scrollWidth,
    found: !!root, overflowing, text: root ? root.innerText : "" };
})()`;

async function main() {
  let origin = input.origin;
  if (!origin) {
    await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
    origin = "http://127.0.0.1:" + server.address().port;
  }
  const started = await startChrome();
  const { url } = started;
  const snapshots = {};
  const refused = [];
  try {
    const cdp = await connect(url);
    const { targetId } = await cdp.send("Target.createTarget", { url: "about:blank" });
    const { sessionId } = await cdp.send("Target.attachToTarget", { targetId, flatten: true });
    const page = (method, params) => cdp.send(method, params, sessionId);
    cdp.on((msg) => {
      if (msg.sessionId !== sessionId) return;
      if (msg.method === "Fetch.requestPaused") {
        const { requestId, request } = msg.params;
        if (request.method === "GET") page("Fetch.continueRequest", { requestId }).catch(() => {});
        else {
          refused.push(request.method + " " + request.url);
          page("Fetch.failRequest", { requestId, errorReason: "BlockedByClient" }).catch(() => {});
        }
      }
      if (msg.method === "Runtime.exceptionThrown") errors.push(msg.params.exceptionDetails.exception?.description
        || msg.params.exceptionDetails.text);
      if (msg.method === "Runtime.consoleAPICalled" && msg.params.type === "error") {
        errors.push(msg.params.args.map((a) => a.value ?? a.description).join(" "));
      }
    });
    if (input.readOnly) await page("Fetch.enable", { patterns: [{ urlPattern: "*" }] });
    await page("Runtime.enable");
    await page("Page.enable");
    if (input.downloadDir) {
      fs.mkdirSync(input.downloadDir, { recursive: true });
      await page("Page.setDownloadBehavior", { behavior: "allow", downloadPath: path.resolve(input.downloadDir) });
    }
    const evaluate = async (expression) => {
      const out = await page("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
      if (out.exceptionDetails) throw new Error(expression + ": " + (out.exceptionDetails.exception?.description
        || out.exceptionDetails.text));
      return out.result.value;
    };
    const waitFor = async (expression, timeout = 5000) => {
      const end = Date.now() + timeout;
      while (!(await evaluate(expression))) {
        if (Date.now() > end) {
          const at = await evaluate("location.href + ' (' + document.readyState + ')'");
          throw new Error("timed out waiting for " + expression + " at " + at);
        }
        await sleep(25);
      }
    };
    const pressKey = async (name, shift) => {
      const key = KEYS[name];
      const modifiers = shift ? 8 : 0;
      await page("Input.dispatchKeyEvent", { type: key.text ? "keyDown" : "rawKeyDown", key: key.key || name,
        code: key.code, windowsVirtualKeyCode: key.keyCode, text: key.text, modifiers });
      await page("Input.dispatchKeyEvent", { type: "keyUp", key: key.key || name, code: key.code,
        windowsVirtualKeyCode: key.keyCode, modifiers });
      await sleep(30);
    };
    for (const step of input.steps) {
      if (step.viewport) {
        await page("Emulation.setDeviceMetricsOverride", { width: step.viewport.width, height: step.viewport.height,
          deviceScaleFactor: 1, mobile: false });
        await sleep(50);
      } else if ("goto" in step) {
        // Storage is seeded from a same-origin page without the app, as an earlier visit would leave it.
        // Compared by path: the app may rewrite the hash as it routes.
        const loaded = (p) => `location.origin === ${JSON.stringify(origin)} && location.pathname === ${JSON.stringify(p)}`
          + " && document.readyState === 'complete'";
        await page("Page.navigate", { url: origin + "/__seed" });
        await waitFor(loaded("/__seed"));
        await evaluate("localStorage.clear()");
        await evaluate(`Object.entries(${JSON.stringify(step.storage || {})}).forEach(([k, v]) => localStorage.setItem(k, v))`);
        if (input.operatorAccess) {
          await evaluate(`localStorage.setItem("harmony-companion-access", ${JSON.stringify(input.operatorAccess)})`);
        }
        // A delivery page can be "/" (not only a hash like "#kanban").
        // origin + "/" + "/" navigated to // and made loaded("/") time out on a healthy app.
        const destination = new URL(step.goto || "/", origin + "/");
        if (destination.origin !== origin || destination.pathname !== "/") {
          throw new Error("browser steps must navigate within the approved origin's root page");
        }
        const nav = await page("Page.navigate", { url: destination.href });
        if (nav.errorText) throw new Error("navigation failed: " + nav.errorText);
        await waitFor(loaded("/"));
        // Canned runs start on Observability; a running Companion's steps wait for what they need on their own tab.
        if (!input.origin) await waitFor("document.getElementById('task-single').dataset.state !== 'unknown'"
          + " || !document.getElementById('task-select').hidden");
      } else if (step.respond) {
        responses[step.respond] = step.with;
      } else if (step.eval) {
        await evaluate(step.eval);
      } else if (step.waitFor) {
        await waitFor(step.waitFor, step.timeout);
      } else if (step.tabUntil) {
        // Real Tab presses, at most step.max, until the element with this id has focus.
        let presses = 0;
        while (!(await evaluate(`document.activeElement?.id === ${JSON.stringify(step.tabUntil)}`))) {
          if (++presses > (step.max || 40)) throw new Error("Tab never reached #" + step.tabUntil);
          await pressKey("Tab", false);
        }
      } else if (step.key) {
        await pressKey(step.key, step.shift);
      } else if (step.type) {
        for (const ch of step.type) await page("Input.dispatchKeyEvent", { type: "char", text: ch });
        await sleep(30);
      } else if (step.click || step.hover) {
        const selector = step.click || step.hover;
        const at = await evaluate(`(() => {
          const node = document.querySelector(${JSON.stringify(selector)});
          if (!node) return null;
          node.scrollIntoView({ block: "center", behavior: "instant" });
          const r = node.getBoundingClientRect();
          return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
        })()`);
        if (!at) throw new Error("element missing: " + selector);
        const top = `document.elementFromPoint(${at.x}, ${at.y})`;
        if (!(await evaluate(`!!${top}?.closest(${JSON.stringify(selector)})`))) {
          throw new Error(selector + " is covered by " + await evaluate(`${top}?.outerHTML.slice(0, 200)`));
        }
        if (step.hover) {
          await page("Input.dispatchMouseEvent", { type: "mouseMoved", x: at.x, y: at.y });
        } else {
          for (const type of ["mousePressed", "mouseReleased"]) {
            await page("Input.dispatchMouseEvent", { type, x: at.x, y: at.y, button: "left", clickCount: 1 });
          }
        }
        await sleep(30);
      } else if (step.layout) {
        snapshots[step.layout] = await evaluate(LAYOUT(step.within));
      } else if (step.snapshot) {
        snapshots[step.snapshot] = await evaluate(MEASURE);
      } else if (step.screenshot) {
        const shot = await page("Page.captureScreenshot", { format: "png", captureBeyondViewport: false });
        fs.mkdirSync(path.dirname(step.screenshot), { recursive: true });
        fs.writeFileSync(step.screenshot, Buffer.from(shot.data, "base64"));
      } else {
        throw new Error("unknown step " + JSON.stringify(step));
      }
    }
    cdp.ws.close();
  } finally {
    server.close();
    await stopChrome(started);
  }
  process.stdout.write(JSON.stringify({ snapshots, errors, refused }));
}

main().catch((error) => {
  process.stderr.write(String(error && error.stack || error));
  process.exit(error && error.unavailable ? UNAVAILABLE : 1);
});
