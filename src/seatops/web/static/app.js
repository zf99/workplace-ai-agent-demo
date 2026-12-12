// SeatOps approval console. No build step: plain ES modules, fetch, and string templates.
// Every dynamic value goes through esc() before it reaches innerHTML.

const $ = (selector) => document.querySelector(selector);
const esc = (value) =>
  String(value ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const state = {
  meta: null,
  user: localStorage.getItem("seatops.user"),
  model: localStorage.getItem("seatops.model"),
  runs: [],
  selected: null,
  detail: null,
  detailLoadedAt: 0,
  drift: {},
  tab: "request",
  space: null,
  audit: [],
  verify: null,
  openDetails: new Set(),
  rendered: {},
};

const STATUS = {
  queued: ["Queued", "blue live"],
  running: ["Agent working", "blue live"],
  needs_input: ["Needs an answer", "amber"],
  awaiting_approval: ["Awaiting approval", "amber"],
  pending_approval: ["Awaiting approval", "amber"],
  approved: ["Approved", "blue live"],
  applying: ["Applying", "blue live"],
  applied: ["Applied", "green"],
  partially_applied: ["Halted mid-apply", "red"],
  rolled_back: ["Rolled back", ""],
  rejected: ["Rejected", "red"],
  stale: ["Out of date", "red"],
  superseded: ["Superseded", ""],
  closed: ["Closed, no change", ""],
  failed: ["Failed", "red"],
};
const CLOSE_LABEL = {
  no_change_needed: "No change needed",
  out_of_scope: "Out of scope",
  not_possible: "Not possible",
  policy: "Against policy",
};

const pill = (status) => {
  const [label, tone] = STATUS[status] || [status, ""];
  return `<span class="pill ${tone}">${esc(label)}</span>`;
};
const clock = (ts) => new Date(ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
const seat = (id, cls = "") => `<span class="seat ${cls}">${esc(id || "no seat")}</span>`;
const me = () => state.meta.users.find((u) => u.id === state.user);
const approvers = () => state.meta.users.filter((u) => u.roles.includes("approver"));

// ----- transport -----

async function api(path, { method = "GET", body } = {}) {
  const headers = { "Content-Type": "application/json" };
  if (state.user) headers["X-Acting-As"] = state.user;
  const response = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(data.detail) ? data.detail.map((d) => d.msg).join("; ") : data.detail;
    const error = new Error(data.error?.message || detail || `Request failed (${response.status})`);
    error.issues = data.error?.issues || [];
    throw error;
  }
  return data;
}

let toastTimer;
function toast(message, isError = false) {
  const el = $("#toast");
  el.textContent = message;
  el.className = `toast show${isError ? " error" : ""}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.className = "toast"), isError ? 7000 : 3500);
}

async function attempt(work, done) {
  try {
    await work();
    if (done) toast(done);
  } catch (error) {
    const issues = (error.issues || []).map((i) => i.message).join(" ");
    toast(issues ? `${error.message} ${issues}` : error.message, true);
  }
  await refresh(true);
}

// Re-render a region only when its data changed, so typing in an input is never interrupted.
function paint(key, selector, html) {
  if (state.rendered[key] === html) return;
  state.rendered[key] = html;
  // Replacing a region must not move the reader: keep the scroll offset across the swap.
  const y = window.scrollY;
  $(selector).innerHTML = html;
  if (window.scrollY !== y) window.scrollTo({ top: y, behavior: "instant" });
}

// ----- loading -----

async function loadMeta() {
  state.meta = await api("/api/meta");
  if (!state.meta.users.some((u) => u.id === state.user)) state.user = "E1007";
  const available = state.meta.models.filter((m) => m.available).map((m) => m.id);
  if (!available.includes(state.model)) {
    state.model = available.includes(state.meta.default_model) ? state.meta.default_model : "offline";
  }
}

async function loadRuns() {
  state.runs = (await api("/api/runs")).runs;
  if (!state.selected && state.runs.length) state.selected = state.runs[0].id;
}

async function loadRun() {
  if (!state.selected) {
    state.detail = null;
    return;
  }
  const detail = await api(`/api/runs/${state.selected}`);
  const pending = detail.change_sets.find((cs) => cs.status === "pending_approval");
  if (pending) state.drift[pending.id] = (await api(`/api/change-sets/${pending.id}`)).drift;
  if (detail.run.id === state.selected) {
    state.detail = detail;
    state.detailLoadedAt = Date.now();
  }
}

// The request list is polled all the time. The open request is re-read when it is in
// motion, when the list shows that someone else acted on it (another approver, a
// rollback), and at a slower pace while a plan waits for a decision, so that a plan
// overtaken by live seat changes is flagged before anyone approves it.
const DRIFT_RECHECK_MS = 8000;

const isLive = () => {
  const d = state.detail;
  if (!d) return false;
  return ["queued", "running"].includes(d.run.status) || d.change_sets.some((cs) => ["approved", "applying"].includes(cs.status));
};

const changedElsewhere = () => {
  const row = state.runs.find((r) => r.id === state.selected);
  const run = state.detail?.run;
  return Boolean(row && run && (row.display_status !== run.display_status || row.updated_at !== run.updated_at));
};

const driftCheckDue = () =>
  Boolean(state.detail?.change_sets.some((cs) => cs.status === "pending_approval")) &&
  Date.now() - state.detailLoadedAt > DRIFT_RECHECK_MS;

async function refresh(force = false) {
  await loadRuns();
  const reload = force || isLive() || changedElsewhere() || driftCheckDue() || state.detail?.run.id !== state.selected;
  if (reload) await loadRun();
  if (state.tab === "map") state.space = await api("/api/space");
  if (state.tab === "audit") state.audit = (await api("/api/audit?limit=300")).entries;
  render();
}

// ----- top bar and sidebar -----

function renderChrome() {
  const groups = {};
  for (const u of state.meta.users) {
    const group = u.roles.includes("approver") ? "Approvers" : u.team;
    (groups[group] ||= []).push(u);
  }
  const order = ["Approvers", ...Object.keys(groups).filter((g) => g !== "Approvers").sort()];
  paint("users", "#user", order.map((g) => `<optgroup label="${esc(g)}">${groups[g]
    .map((u) => `<option value="${esc(u.id)}" ${u.id === state.user ? "selected" : ""}>${esc(u.name)} · ${esc(u.title)}</option>`)
    .join("")}</optgroup>`).join(""));

  paint("models", "#model", state.meta.models.map((m) =>
    `<option value="${esc(m.id)}" ${m.id === state.model ? "selected" : ""} ${m.available ? "" : "disabled"}>${esc(m.label)}${m.available ? "" : " (no key)"}</option>`).join(""));

  const user = me();
  const role = $("#role");
  role.textContent = user.roles.includes("approver") ? "Approver" : "Employee";
  role.className = `pill ${user.roles.includes("approver") ? "green" : ""}`;
  $("#composer-who").textContent = `Sent as ${user.name}`;

  paint("samples", "#samples", state.meta.samples.map((s) =>
    `<button type="button" class="chip" data-sample="${esc(s)}" title="${esc(s)}">${esc(s)}</button>`).join(""));
}

function renderRunList() {
  const html = state.runs.length
    ? state.runs.map((r) => `
      <li><button type="button" class="run-item" data-run="${esc(r.id)}" aria-current="${r.id === state.selected}">
        <div class="run-item-top"><span class="mono muted">${esc(r.id)}</span>${pill(r.display_status)}</div>
        <div class="run-item-text">${esc(r.request_text)}</div>
        <div class="run-item-meta">${esc(r.requester_name)} · ${clock(r.created_at)}</div>
      </button></li>`).join("")
    : `<li class="empty">No requests yet. Pick a sample above or write your own.</li>`;
  paint("runs", "#run-list", html);
}

// ----- request panel -----

function outcomeCallout(run) {
  const o = run.outcome || {};
  if (run.status === "needs_input") {
    const mine = run.requester_id === state.user;
    return `<div class="callout amber"><strong>The agent needs an answer from ${esc(run.requester_name)}</strong>${esc(o.question)}
      ${mine
        ? `<form class="inline-form" data-form="answer"><input type="text" name="text" required aria-label="Your answer" placeholder="Type your answer"><button class="btn primary">Send answer</button></form>`
        : `<p class="muted" style="margin-top:6px">Switch “Acting as” to ${esc(run.requester_name)} to answer.</p>`}</div>`;
  }
  if (run.status === "closed") {
    return `<div class="callout"><strong>Closed without changes · ${esc(CLOSE_LABEL[o.category] || o.category)}</strong>${esc(o.reason)}</div>`;
  }
  if (run.status === "failed") {
    return `<div class="callout red"><strong>The run failed (${esc(o.error)})</strong>${esc(o.message)}<p class="muted" style="margin-top:4px">Nothing was staged or changed.</p></div>`;
  }
  return "";
}

function decisionArea(cs) {
  const user = me();
  if (!user.roles.includes("approver")) {
    return `<p class="muted" style="margin-top:12px">Only approvers can decide. Switch “Acting as” to ${esc(approvers().map((a) => a.name).join(" or "))}.</p>`;
  }
  if (cs.requester_id === user.id) {
    return `<p class="muted" style="margin-top:12px">Separation of duties: you made this request, so another approver has to decide.</p>`;
  }
  return `<div class="actions">
      <input type="text" id="comment-${esc(cs.id)}" aria-label="Comment" placeholder="Comment (required to request changes)">
      <button type="button" class="btn ok" data-action="approve" data-cs="${esc(cs.id)}" data-hash="${esc(cs.plan_hash)}">Approve and apply</button>
      <button type="button" class="btn" data-action="revise" data-cs="${esc(cs.id)}">Request changes</button>
      <button type="button" class="btn danger" data-action="reject" data-cs="${esc(cs.id)}">Reject</button>
    </div>`;
}

function executionArea(cs) {
  const touched = cs.steps.some((s) => s.status !== "pending");
  const outOfDate = cs.status === "stale"
    ? `<div class="callout red"><strong>This plan is out of date</strong>${esc(cs.error)}<p style="margin-top:4px">Nothing was written. Send a new request to plan against current seats.</p></div>`
    : "";
  // A plan refused before it ran has no execution to show, only the reason.
  if (!touched && !["approved", "applying", "applied"].includes(cs.status)) return outOfDate;
  const mark = { applied: "✓", failed: "✕", unknown: "?", pending: "·" };
  const steps = cs.steps.map((s) => `
    <li><span class="step-mark ${esc(s.status)}" title="${esc(s.status)}">${mark[s.status] || "·"}</span>
      <span>${esc(s.name)}</span> ${seat(s.from_seat)} <span class="arrow">→</span> ${seat(s.to_seat)}
      ${s.status === "applied" ? `<span class="muted">version ${esc(s.applied_version)}${s.replayed ? " · replayed, not repeated" : ""}</span>` : ""}
      ${s.error ? `<span class="muted">${esc(s.error)}</span>` : ""}</li>`).join("");
  const canAct = me().roles.includes("approver");
  let controls = "";
  if (cs.status === "partially_applied") {
    const done = cs.steps.filter((s) => s.status === "applied").length;
    controls = `<div class="callout red"><strong>Stopped after ${done} of ${cs.steps.length} steps</strong>${esc(cs.error)}
      <p style="margin-top:6px">Seats already written stay as they are until an approver chooses. Resuming replays the remaining steps with the same idempotency keys; rolling back restores the original seats.</p>
      ${canAct ? `<div class="actions"><button type="button" class="btn primary" data-action="resume" data-cs="${esc(cs.id)}">Resume apply</button>${cs.reverts ? "" : `<button type="button" class="btn danger" data-action="rollback" data-cs="${esc(cs.id)}">Roll back</button>`}</div>` : ""}</div>`;
  } else if (cs.status === "applied" && !cs.reverts && canAct) {
    controls = `<div class="actions"><input type="text" id="comment-${esc(cs.id)}" aria-label="Rollback reason" placeholder="Reason for rolling back (optional)">
      <button type="button" class="btn danger" data-action="rollback" data-cs="${esc(cs.id)}">Roll back</button></div>`;
  } else if (outOfDate) {
    controls = outOfDate;
  }
  return `<div class="section-label">Execution</div><ul class="steps">${steps}</ul>${controls}`;
}

function changeSetCard(cs) {
  const flags = [...(cs.risk.flags || []), ...(cs.risk.warnings || [])];
  const drift = cs.status === "pending_approval" ? state.drift[cs.id] || [] : [];
  const rows = cs.moves.map((m) => `
    <tr><td>${esc(m.name)} <span class="muted mono">${esc(m.employee_id)}</span></td><td>${esc(m.team)}</td>
      <td>${seat(m.from_seat)}</td><td class="arrow">→</td><td>${seat(m.to_seat, "to")}</td></tr>`).join("");
  const decisions = cs.approvals.map((a) =>
    `<div class="muted">${a.decision === "approved" ? "Approved" : "Rejected"} by ${esc(a.actor_name)} at ${clock(a.ts)}${a.comment ? ` · “${esc(a.comment)}”` : ""}</div>`).join("");
  const riskTone = { low: "green", medium: "amber", high: "red" }[cs.risk.level] || "";

  return `<article class="card" aria-label="Change set ${esc(cs.id)}">
    <div class="card-head">
      <h3><span class="mono">${esc(cs.id)}</span>${pill(cs.status)}${cs.reverts ? `<span class="pill">Rollback of ${esc(cs.reverts)}</span>` : `<span class="pill ${riskTone}">${esc(cs.risk.level)} risk</span>`}</h3>
      <span class="muted">Proposed by ${esc(cs.proposed_by)} · ${clock(cs.created_at)}</span>
    </div>
    ${cs.reverts ? "" : `<div class="agent-text"><div class="who">Agent's summary (written by the model)</div>${esc(cs.summary)}
      ${cs.rationale ? `<details ${state.openDetails.has(`why-${cs.id}`) ? "open" : ""} data-details="why-${esc(cs.id)}"><summary>Rationale</summary><p style="margin-top:4px">${esc(cs.rationale)}</p></details>` : ""}</div>`}
    <div class="section-label">What will change (computed by the server from live data)</div>
    <div class="table-wrap"><table><thead><tr><th>Person</th><th>Team</th><th>From</th><th></th><th>To</th></tr></thead><tbody>${rows}</tbody></table></div>
    ${flags.length ? `<div class="callout ${riskTone}"><strong>Things to check</strong><ul>${flags.map((f) => `<li>${esc(f.message)}</li>`).join("")}</ul></div>` : ""}
    ${drift.length ? `<div class="callout red"><strong>Seats changed since this plan was made</strong><ul>${drift.map((i) => `<li>${esc(i.message)}</li>`).join("")}</ul>Approving will be refused.</div>` : ""}
    ${cs.status === "pending_approval" ? decisionArea(cs) : ""}
    ${decisions ? `<div style="margin-top:10px">${decisions}</div>` : ""}
    ${executionArea(cs)}
    ${cs.reverted_by ? `<p class="muted" style="margin-top:10px">Rolled back by ${esc(cs.reverted_by.id)} (${esc(cs.reverted_by.status)}).</p>` : ""}
    <div class="hash" title="${esc(cs.plan_hash)}">Plan hash <span class="mono">${esc(cs.plan_hash.slice(0, 16))}…</span> · an approval is bound to this exact plan</div>
  </article>`;
}

const short = (value, max = 90) => {
  const text = typeof value === "string" ? value : JSON.stringify(value);
  return text.length > max ? `${text.slice(0, max)}…` : text;
};

function describe(ev) {
  const p = ev.payload || {};
  const kind = ev.actor.split(":")[0];
  const tone = { agent: "agent", human: "human", ops: "agent" }[kind] || "system";
  switch (ev.action) {
    case "run.created": return [tone, "Request submitted"];
    case "run.started": return [tone, `Agent started on ${p.model}${p.withheld_tools?.length ? ` · withheld by policy: ${p.withheld_tools.join(", ")}` : ""}`];
    case "agent.model_turn": {
      const calls = (p.tool_calls || []).map((c) => c.name).join(", ");
      return [tone, `${calls ? `Model chose ${calls}` : "Model replied without a tool call"} · ${p.latency_ms} ms${p.input_tokens ? ` · ${p.input_tokens}+${p.output_tokens} tokens` : ""}`];
    }
    case "agent.tool_result": {
      const out = p.output || {};
      let result = "ok";
      if (p.blocked) result = "blocked by the router";
      else if (p.is_error) result = `error: ${short(out.message || out, 120)}`;
      else if (p.tool === "propose_change_set") result = out.ok ? `staged ${out.change_set_id}` : `rejected: ${(out.errors || []).map((e) => e.code).join(", ")}`;
      else if (out.employees) result = `${out.employees.length} of ${out.total} people`;
      else if (out.seats) result = `${out.seats.length} of ${out.total_available} free seats`;
      else if (out.name) result = out.name;
      return [p.blocked ? "bad" : p.is_error || out.ok === false ? "warn" : tone, `${p.tool}(${short(p.arguments, 70)}) → ${result}`];
    }
    case "policy.blocked_tool_call": return ["bad", `Policy block: the model called ${p.tool}, which it is not allowed to use`];
    case "run.answered": return [tone, `Requester answered: “${short(p.answer, 140)}”`];
    case "run.revision_requested": return [tone, `Approver asked for changes: “${short(p.feedback, 140)}”`];
    case "run.needs_input": return [tone, "Waiting for the requester's answer"];
    case "run.awaiting_approval": return [tone, `Waiting for an approver (${p.change_set_id})`];
    case "run.closed": return [tone, `Closed without changes (${CLOSE_LABEL[p.category] || p.category})`];
    case "run.failed": return ["bad", `Run failed: ${short(p.message, 160)}`];
    case "changeset.proposed": return [tone, `Change set staged: ${p.moves.length} move(s), ${p.risk.level} risk`];
    case "changeset.proposal_rejected": return ["warn", `Server rejected a proposal: ${p.errors.map((e) => e.code).join(", ")}`];
    case "changeset.approved": return [tone, `Approved${p.comment ? `: “${short(p.comment, 120)}”` : ""}`];
    case "changeset.rejected": return [tone, `Rejected${p.comment ? `: “${short(p.comment, 120)}”` : ""}`];
    case "changeset.stale": return ["bad", "Plan out of date: seats changed since it was made"];
    case "changeset.apply_started": return [tone, p.resuming ? "Apply resumed" : "Apply started"];
    case "changeset.apply_refused": return ["bad", "Apply refused: no human approval on record"];
    case "changeset.resume_requested": return [tone, "Resume requested"];
    case "changeset.step_applied": return [tone, `Step ${p.step + 1}: ${p.employee_id} ${p.from_seat || "no seat"} → ${p.to_seat || "no seat"}${p.replayed ? " (replayed)" : ""}`];
    case "changeset.partially_applied": return ["bad", `Apply halted at step ${p.failed_step + 1} of ${p.steps_total}: ${short(p.error, 140)}`];
    case "changeset.applied": return [tone, `Applied (${p.steps} step(s))`];
    case "changeset.rollback_requested": return [tone, `Rollback requested → ${p.revert_change_set}`];
    case "changeset.rollback_blocked": return ["bad", "Rollback blocked: seats changed afterwards"];
    case "changeset.rolled_back": return [tone, "Rolled back"];
    case "vendor.request": {
      const retry = p.retry_in_ms !== undefined ? ` · retry in ${p.retry_in_ms} ms` : "";
      const bad = !p.status || p.status >= 400;
      return [bad ? "warn" : tone, `${p.method} ${p.path} → ${p.status || p.error} (attempt ${p.attempt}${retry}${p.replayed ? " · idempotent replay" : ""}${p.note ? ` · ${p.note}` : ""})`];
    }
    default: return [tone, ev.action];
  }
}

function timeline(events) {
  const items = events.filter((ev) => ev.action !== "mcp.tool_call").map((ev) => {
    const [tone, title] = describe(ev);
    const key = `ev-${ev.id}`;
    return `<li><time>${clock(ev.ts)}</time><span class="dot ${tone}" aria-hidden="true"></span>
      <div><div class="event-title">${esc(title)} <span class="event-actor">${esc(ev.actor)}</span></div>
        <details data-details="${key}" ${state.openDetails.has(key) ? "open" : ""}><summary>${esc(ev.action)} · #${ev.id}</summary><pre>${esc(JSON.stringify(ev.payload, null, 2))}</pre></details>
      </div></li>`;
  }).join("");
  return `<article class="card"><h3 class="card-title">Timeline</h3><ol class="timeline">${items}</ol></article>`;
}

function renderRequest() {
  const d = state.detail;
  if (!d) {
    paint("request", "#panel-request", `<div class="card empty">Send a request to see the agent plan it, then approve, apply and roll it back.</div>`);
    return;
  }
  const { run, change_sets: sets, events } = d;
  const s = run.stats || {};
  const stats = s.turns ? `${s.turns} model turns · ${s.tool_calls} tool calls${s.input_tokens ? ` · ${s.input_tokens + s.output_tokens} tokens` : ""}${s.blocked_calls ? ` · ${s.blocked_calls} blocked` : ""}` : "";
  paint("request", "#panel-request", `
    <article class="card">
      <div class="card-head"><h3><span class="mono">${esc(run.id)}</span>${pill(run.display_status)}</h3><span class="muted">${clock(run.created_at)}</span></div>
      <p class="request-quote">“${esc(run.request_text)}”</p>
      <div class="meta-row"><span>From ${esc(run.requester_name)}</span><span>Model ${esc(run.model)}</span>${stats ? `<span>${esc(stats)}</span>` : ""}</div>
      ${outcomeCallout(run)}
    </article>
    ${sets.map(changeSetCard).join("")}
    ${timeline(events)}`);
}

// ----- floor map -----

function renderMap() {
  if (!state.space) return;
  const from = new Set();
  const to = new Set();
  const live = state.detail?.change_sets.find((cs) => ["pending_approval", "approved", "applying", "partially_applied"].includes(cs.status));
  for (const m of live?.moves || []) {
    if (m.from_seat) from.add(m.from_seat);
    if (m.to_seat) to.add(m.to_seat);
  }
  const tile = (s) => {
    const who = s.occupant ? s.occupant.name.replace(/^(\S+)\s+(\S).*$/, "$1 $2.") : "";
    const tags = [s.window && "W", s.accessible && "♿", s.standing && "S"].filter(Boolean).join(" ");
    const cls = [s.occupant ? "taken" : "free", to.has(s.id) ? "to" : from.has(s.id) ? "from" : ""].join(" ");
    const title = [s.id, s.occupant ? `${s.occupant.name} (${s.occupant.team})` : "free", s.window && "window", s.accessible && "accessible", s.standing && "standing desk", s.notes].filter(Boolean).join(" · ");
    return `<div class="seat-tile ${cls}" title="${esc(title)}"><div class="num"><span>${esc(s.id.slice(-2))}</span><span>${esc(tags)}</span></div><div class="who">${esc(who)}</div></div>`;
  };
  const floors = state.space.floors.map((f) => `
    <article class="card floor"><h3>${esc(f.name)} <span class="muted">· ${f.seats_available} of ${f.seats_total} seats free</span></h3>
      <div class="zones">${f.zones.map((z) => `
        <div class="zone"><div class="zone-head"><span><span class="mono">${esc(z.id)}</span> ${esc(z.name)}</span>${z.restricted ? `<span class="pill red">Clearance</span>` : ""}</div>
          <div class="seat-grid">${z.seats.map(tile).join("")}</div></div>`).join("")}</div></article>`).join("");
  paint("map", "#panel-map", `
    <div class="legend"><span><span class="swatch taken"></span>Occupied</span><span><span class="swatch free"></span>Free</span>
      <span><span class="swatch from"></span>Leaving (selected request)</span><span><span class="swatch to"></span>Arriving (selected request)</span>
      <span>W window · ♿ accessible · S standing desk</span></div>${floors}`);
}

// ----- audit -----

function renderAudit() {
  const v = state.verify;
  const verdict = !v ? "" : v.ok
    ? `<span class="pill green">Chain intact · ${v.entries} entries · head ${esc(v.head.slice(0, 12))}…</span>`
    : `<span class="pill red">Chain broken at entry #${v.broken_at}</span>`;
  const rows = state.audit.map((e) => {
    const key = `au-${e.id}`;
    return `<tr><td class="mono">${e.id}</td><td class="mono">${clock(e.ts)}</td><td class="actor">${esc(e.actor)}</td>
      <td><details data-details="${key}" ${state.openDetails.has(key) ? "open" : ""}><summary>${esc(e.action)}</summary><pre>${esc(JSON.stringify(e.payload, null, 2))}</pre></details></td>
      <td class="mono">${esc(e.run_id || "")}</td><td class="mono">${esc(e.change_set_id || "")}</td><td class="hashcell" title="${esc(e.hash)}">${esc(e.hash.slice(0, 10))}</td></tr>`;
  }).join("");
  paint("audit", "#panel-audit", `
    <article class="card"><div class="audit-head">
        <button type="button" class="btn" data-action="verify">Verify hash chain</button>${verdict}
        <span class="muted">Append-only. Each entry's hash covers the previous entry's hash, so an edit or a deletion is detectable.</span></div>
      <div class="table-wrap"><table class="audit-table"><thead><tr><th>#</th><th>Time</th><th>Actor</th><th>Action</th><th>Run</th><th>Change set</th><th>Hash</th></tr></thead>
      <tbody>${rows || `<tr><td colspan="7" class="empty">Nothing recorded yet.</td></tr>`}</tbody></table></div></article>`);
}

function render() {
  renderChrome();
  renderRunList();
  for (const tab of ["request", "map", "audit"]) {
    $(`#panel-${tab}`).hidden = state.tab !== tab;
    document.querySelector(`[data-tab="${tab}"]`).setAttribute("aria-selected", String(state.tab === tab));
  }
  if (state.tab === "request") renderRequest();
  if (state.tab === "map") renderMap();
  if (state.tab === "audit") renderAudit();
}

// ----- actions -----

const commentFor = (cs) => document.getElementById(`comment-${cs}`)?.value.trim() || "";

const actions = {
  approve: (el) => attempt(() => api(`/api/change-sets/${el.dataset.cs}/approve`, { method: "POST", body: { plan_hash: el.dataset.hash, comment: commentFor(el.dataset.cs) } }), "Approved. Applying now."),
  reject: (el) => attempt(() => api(`/api/change-sets/${el.dataset.cs}/reject`, { method: "POST", body: { comment: commentFor(el.dataset.cs), revise: false } }), "Rejected."),
  revise: (el) => attempt(() => api(`/api/change-sets/${el.dataset.cs}/reject`, { method: "POST", body: { comment: commentFor(el.dataset.cs), revise: true } }), "Sent back to the agent."),
  resume: (el) => attempt(() => api(`/api/change-sets/${el.dataset.cs}/resume`, { method: "POST" }), "Resuming."),
  rollback: (el) => attempt(() => api(`/api/change-sets/${el.dataset.cs}/rollback`, { method: "POST", body: { comment: commentFor(el.dataset.cs) } }), "Rollback finished."),
  verify: () => attempt(async () => { state.verify = await api("/api/audit/verify"); }),
  reset: () => {
    if (!confirm("Reset the demo? This restores the original seats and clears all requests and the audit log.")) return;
    attempt(async () => {
      await api("/api/reset", { method: "POST" });
      Object.assign(state, { selected: null, detail: null, drift: {}, verify: null });
    }, "Demo reset.");
  },
  "open-chaos": async () => {
    const chaos = await api("/api/chaos");
    for (const [name, value] of Object.entries(chaos)) $(`#chaos-form [name="${name}"]`).value = value ?? "";
    $("#chaos").showModal();
  },
  "close-chaos": () => $("#chaos").close(),
  "save-chaos": () => {
    const form = new FormData($("#chaos-form"));
    const number = (name) => (form.get(name) === "" ? null : Number(form.get(name)));
    const body = { error_rate: number("error_rate") ?? 0, lost_response_rate: number("lost_response_rate") ?? 0, writes_until_outage: number("writes_until_outage"), latency_ms: number("latency_ms") ?? 0 };
    $("#chaos").close();
    attempt(() => api("/api/chaos", { method: "PUT", body }), "Fault injection updated.");
  },
};

const PRESETS = {
  off: { error_rate: 0, lost_response_rate: 0, writes_until_outage: "", latency_ms: 0 },
  flaky: { error_rate: 0.3, lost_response_rate: 0.2, writes_until_outage: "", latency_ms: 150 },
  outage: { error_rate: 0, lost_response_rate: 0, writes_until_outage: 2, latency_ms: 150 },
};

document.addEventListener("click", (event) => {
  const el = event.target.closest("[data-action], [data-run], [data-tab], [data-sample], [data-preset]");
  if (!el) return;
  if (el.dataset.action) actions[el.dataset.action]?.(el);
  else if (el.dataset.run) {
    state.selected = el.dataset.run;
    state.tab = "request";
    refresh(true);
  } else if (el.dataset.tab) {
    state.tab = el.dataset.tab;
    refresh();
  } else if (el.dataset.sample) {
    $("#request-text").value = el.dataset.sample;
    $("#request-text").focus();
  } else if (el.dataset.preset) {
    for (const [name, value] of Object.entries(PRESETS[el.dataset.preset])) $(`#chaos-form [name="${name}"]`).value = value;
  }
});

document.addEventListener("toggle", (event) => {
  const key = event.target.dataset?.details;
  if (!key) return;
  if (event.target.open) state.openDetails.add(key);
  else state.openDetails.delete(key);
}, true);

document.addEventListener("submit", (event) => {
  if (event.target.id === "composer") {
    event.preventDefault();
    const text = $("#request-text").value.trim();
    if (!text) return;
    attempt(async () => {
      const { run } = await api("/api/runs", { method: "POST", body: { text, model: state.model } });
      state.selected = run.id;
      state.tab = "request";
      $("#request-text").value = "";
    });
  } else if (event.target.dataset.form === "answer") {
    event.preventDefault();
    const text = new FormData(event.target).get("text");
    attempt(() => api(`/api/runs/${state.selected}/answer`, { method: "POST", body: { text } }));
  }
});

$("#user").addEventListener("change", (event) => {
  state.user = event.target.value;
  localStorage.setItem("seatops.user", state.user);
  refresh(true);
});
$("#model").addEventListener("change", (event) => {
  state.model = event.target.value;
  localStorage.setItem("seatops.model", state.model);
});

// The top bar wraps on narrow windows; the sticky sidebar sits right below whatever height it has.
new ResizeObserver(([entry]) => {
  document.documentElement.style.setProperty("--topbar-h", `${Math.ceil(entry.target.getBoundingClientRect().height) + 18}px`);
}).observe($(".topbar"));

async function poll() {
  try {
    await refresh();
  } catch (error) {
    console.warn("refresh failed", error);
  }
  setTimeout(poll, 1500);
}

await loadMeta();
await poll();
