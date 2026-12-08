const MAX_BYTES = 256 * 1024;
const ID = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;

function measurements(usage) {
  return { startedAt: usage.startedAt,
    context: { tokens: usage.context.tokens, window: usage.context.window, percent: usage.context.percent },
    rateLimits: usage.rateLimits.slice(0, 8).map(({kind, percentUsed, resetsAt}) => ({kind, percentUsed, resetsAt})),
    cost: usage.cost, promptCache: usage.promptCache && {
      isWarm: usage.promptCache.isWarm, expiresAt: usage.promptCache.expiresAt,
      ttl: usage.promptCache.ttl, recacheTokens: usage.promptCache.recacheTokens } };
}

function turnUsage(u) {
  if (!u) return null;
  const {input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens,
    ephemeral_5m_input_tokens, ephemeral_1h_input_tokens, model} = u;
  return {input_tokens, output_tokens, cache_creation_input_tokens, cache_read_input_tokens,
    ephemeral_5m_input_tokens, ephemeral_1h_input_tokens, model};
}

function agentRows(rows) {
  return rows.slice(0, 20).map(({id, status, type, tokenCount, tokenSamples, lastRequest}) => ({
    id, status, type: String(type).slice(0, 64), tokenCount, tokenSamples: tokenSamples?.slice(-20),
    lastRequest: lastRequest && {at: lastRequest.at, model: lastRequest.model,
      effort: lastRequest.effort, cacheTtl: lastRequest.cacheTtl} }));
}

export function register(on) {
  let sessionId, path, timer, lastSent = 0;
  let previousRow, quotaKey, quotaMeasuredAt;
  const turns = new Set();
  let pending = Promise.resolve();

  function send(event, turn, io) {
    if (!path) return Promise.resolve();
    const destination = path;
    const session = sessionId;
    const running = turns.size > 0;
    pending = pending.catch(() => {}).then(async () => {
      let row;
      if (event === "end" && previousRow) {
        row = {...previousRow, measured_at: await io.now(), event, running: false, turn: null};
      } else {
        const [measured_at, usage, agents] = await io.snapshot();
        const snapshot = measurements(usage);
        const key = JSON.stringify(snapshot.rateLimits);
        if (key !== quotaKey) {
          quotaKey = key;
          quotaMeasuredAt = measured_at;
        }
        row = {version: 1, session_id: session, measured_at, event, running,
          usage: snapshot, agents: agentRows(agents), rate_limits_measured_at: quotaMeasuredAt, turn};
      }
      const line = JSON.stringify(row).replace(/[^\x00-\x7F]/g, ch =>
        "\\u" + ch.charCodeAt(0).toString(16).padStart(4, "0")) + "\n";
      if (line.length > MAX_BYTES) return;
      const prior = await io.read(destination);
      const complete = prior.slice(0, prior.lastIndexOf("\n") + 1).split("\n").slice(0, -1);
      let latestHeartbeat = "";
      const durable = complete.filter(entry => {
        if (JSON.parse(entry).event !== "heartbeat") return true;
        latestHeartbeat = entry + "\n";
        return false;
      }).map(entry => entry + "\n").join("");
      const suffix = event === "heartbeat" ? line : latestHeartbeat + line;
      let content = durable + suffix;
      if (content.length > MAX_BYTES && durable) {
        // Archive before replacing the current journal. An interrupted rotation
        // can leave duplicate rows, which the reader collapses across segments.
        const segment = destination.slice(0, -6) + "." + Math.random().toString(36).slice(2) + ".jsonl";
        await io.replace(segment + ".tmp", segment, durable);
        content = suffix;
      }
      const temporary = destination + "." + Math.random().toString(36).slice(2) + ".tmp";
      await io.replace(temporary, destination, content);
      previousRow = row;
      lastSent = row.measured_at;
    }).catch(() => {}); // An unavailable sensor never changes the agent's turn.
    return pending;
  }

  let emit = () => Promise.resolve();
  on("session.start", async ($, e, next) => {
    const home = await $.env.get("HOME");
    sessionId = await $.session.id();
    previousRow = quotaKey = quotaMeasuredAt = undefined;
    if (home?.startsWith("/") && ID.test(sessionId)) {
      const directory = home + "/.harmony/telemetry/claude";
      const own = await $.fs.stat(directory, {resolve: true}).catch(() => undefined);
      if (own?.kind === "dir" && !own.isLink && own.realPath === directory) {
        path = directory + "/" + sessionId + ".jsonl";
        const io = {
          now: () => $.clock.now(),
          snapshot: () => Promise.all([$.clock.now(), $.session.usage(), $.agent.list()]),
          read: async (target) => {
            const info = await $.fs.stat(target).catch(error => {
              if (/ENOENT$/.test(error.message)) return null;
              throw error;
            });
            if (!info) return "";
            if (info.isLink || info.kind !== "file" || info.size > 2 * MAX_BYTES) throw Error("Invalid telemetry file");
            return $.fs.read(target);
          },
          replace: async (temporary, target, content) => {
            await $.fs.write(temporary, content, {ifVersion: 0});
            try { await $.fs.rename(temporary, target); }
            catch (error) { await $.fs.remove(temporary).catch(() => {}); throw error; }
          }
        };
        emit = (event, turn) => send(event, turn, io);
        await emit("start");
        timer = $.clock.every(5000, async () => {
          const now = await $.clock.now();
          if (turns.size || now - lastSent >= 60000) await emit("heartbeat");
        });
      }
    }
    return next(e);
  });
  on("turn.start", async ($, e, next) => {
    turns.add(e.turnId);
    await emit("heartbeat");
    return next(e);
  });
  on("turn.complete", async ($, e, next) => {
    turns.delete(e.turnId);
    await emit("turn", {id: e.turnId, agentId: e.agentId ?? null, usage: turnUsage(e.usage)});
    return next(e);
  });
  on("session.end", async ($, e, next) => {
    turns.clear();
    await emit("end");
    timer?.cancel();
    return next(e);
  });
}
