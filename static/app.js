/* Drill console for the dual-uplink graceful-restart page. */

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const PRESETS = [
  {
    id: "basic",
    name: "A 重启 → 逐条重报 → 报齐",
    hint: "观察旧通告沿用，然后 A-only 前缀在 EOR 时被整批撤下",
    steps: [
      { label: "重启 A", action: { type: "restart", side: "A" } },
      { label: "推进 10s", action: { type: "advance", seconds: 10 } },
      { label: "A 重连", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 203.0.113.0/24", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24" } },
      { label: "A 报齐", action: { type: "complete", side: "A" } },
    ],
  },
  {
    id: "batch",
    name: "报齐时整批撤下未重报前缀",
    hint: "重报 2 条后报齐，其余未重报前缀在一次批量撤下后重新选路",
    steps: [
      { label: "重启 A", action: { type: "restart", side: "A" } },
      { label: "A 重连", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 198.51.100.0/24", action: { type: "readvertise", side: "A", prefix: "198.51.100.0/24" } },
      { label: "A 重报 192.0.2.0/24", action: { type: "readvertise", side: "A", prefix: "192.0.2.0/24" } },
      { label: "A 报齐", action: { type: "complete", side: "A" } },
    ],
  },
  {
    id: "redrop",
    name: "宽限期内再次掉线 + 迟到消息",
    hint: "第二次掉线会让上一会话通告重新变旧；计时仍从首次重启算起",
    steps: [
      { label: "重启 A", action: { type: "restart", side: "A" } },
      { label: "推进 8s", action: { type: "advance", seconds: 8 } },
      { label: "A 重连", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 203.0.113.0/24（会话 2）", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24" } },
      { label: "推进 8s", action: { type: "advance", seconds: 8 } },
      { label: "A 再次掉线", action: { type: "drop", side: "A" } },
      { label: "迟到消息（旧会话 2）", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24", session_id: 2 } },
      { label: "A 第三次重连", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 203.0.113.0/24", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24" } },
      { label: "A 报齐", action: { type: "complete", side: "A" } },
    ],
  },
  {
    id: "expiry",
    name: "宽限期到期（未报齐）",
    hint: "到期时整批撤下全部旧通告，仅重选受影响前缀",
    steps: [
      { label: "重启 A", action: { type: "restart", side: "A" } },
      { label: "推进 20s", action: { type: "advance", seconds: 20 } },
      { label: "A 重连", action: { type: "reconnect", side: "A" } },
      { label: "A 重报 203.0.113.0/24", action: { type: "readvertise", side: "A", prefix: "203.0.113.0/24" } },
      { label: "推进 10s（到期）", action: { type: "advance", seconds: 10 } },
    ],
  },
  {
    id: "otherside",
    name: "重启 A 期间改 B 的通告",
    hint: "B 侧通告立即生效；A 侧旧通告继续沿用",
    steps: [
      { label: "重启 A", action: { type: "restart", side: "A" } },
      { label: "B 将 203.0.113.0/24 提到 900", action: { type: "advertise", side: "B", prefix: "203.0.113.0/24", priority: 900 } },
      { label: "B 新增 192.0.2.0/24=140", action: { type: "advertise", side: "B", prefix: "192.0.2.0/24", priority: 140 } },
      { label: "A 重连", action: { type: "reconnect", side: "A" } },
      { label: "A 报齐", action: { type: "complete", side: "A" } },
    ],
  },
];

const state = {
  snapshot: null,
  busy: false,
  lastSeq: null,
  timeline: [],
  timelineKeys: new Set(),
  preset: null,
};

function fmtTime(seconds) {
  const sign = seconds < 0 ? "-" : "";
  const s = Math.abs(seconds);
  const m = Math.floor(s / 60);
  const rest = s % 60;
  return `${sign}T+${m > 0 ? `${m}m` : ""}${rest}s`;
}

async function api(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    cache: "no-store",
    ...options,
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(body.error || `HTTP ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return body;
}

async function sendAction(action) {
  if (state.busy) return;
  state.busy = true;
  setBusy(true);
  try {
    const body = await api("/api/action", { method: "POST", body: JSON.stringify(action) });
    applySnapshot(body.state);
    setFlash(`已执行：${describeAction(action)}`, "ok");
  } catch (err) {
    if (err.status === 409) {
      setFlash(`被拒绝：${err.message}`, "warn");
    } else {
      setFlash(`失败：${err.message}`, "error");
    }
    await refresh();
  } finally {
    state.busy = false;
    setBusy(false);
  }
}

function describeAction(action) {
  switch (action.type) {
    case "restart": return `${action.side} 侧重启`;
    case "reconnect": return `${action.side} 侧重连`;
    case "drop": return `${action.side} 侧再次掉线`;
    case "readvertise": return `${action.side} 重报 ${action.prefix}`;
    case "complete": return `${action.side} 侧报齐`;
    case "advertise": return `${action.side} 侧更新 ${action.prefix}`;
    case "set_cap": return action.limit == null ? "取消 B 接收上限" : `设置 B 接收上限 ${action.limit}`;
    case "advance": return `时钟推进 ${action.seconds}s`;
    case "reset": return "重置演练";
    default: return action.type;
  }
}

async function refresh() {
  try {
    const snap = await api("/api/state");
    applySnapshot(snap);
  } catch (err) {
    setFlash(`无法读取状态：${err.message}`, "error");
  }
}

function applySnapshot(snap) {
  state.snapshot = snap;
  render(snap);
}

let flashTimer = null;
function setFlash(message, kind = "ok") {
  const el = $("#flash");
  el.textContent = message;
  el.className = `flash ${kind}`;
  el.hidden = false;
  clearTimeout(flashTimer);
  flashTimer = setTimeout(() => { el.hidden = true; }, 6000);
}

function setBusy(busy) {
  $$("main button").forEach((b) => {
    if (b.id === "btn-reset") return;
    b.disabled = busy;
  });
  if (!busy && state.snapshot) renderSides(state.snapshot);
}

/* ------------------------------------------------------------------ render */

function render(snap) {
  $("#clock").textContent = fmtTime(snap.now);
  $("#grace-len").textContent = `${snap.grace_seconds}s`;
  $("#publish-seq").textContent = `#${snap.publish_seq}`;
  $("#event-total").textContent = snap.event_total;

  renderSides(snap);
  renderPrefixes(snap);
  renderCap(snap);
  renderYard(snap);
  renderEvents(snap);
  renderMetrics(snap);
  renderTimeline(snap);
}

function badge(text, kind) {
  const span = document.createElement("span");
  span.className = `badge ${kind}`;
  span.textContent = text;
  return span;
}

function stateLabel(st, short = false) {
  if (st.state === "GRACE") {
    return short ? `宽限期 ${st.grace_remaining}s` : `宽限期，剩余 ${st.grace_remaining}s`;
  }
  if (st.state === "DOWN") return short ? "已超时" : "宽限期已过，离线";
  return short ? "正常" : "会话正常";
}

function renderSides(snap) {
  for (const name of ["A", "B"]) {
    const st = snap.sides[name];
    const card = $(`#side-${name}`);
    card.dataset.state = st.state;
    const kind = st.state === "UP" ? "up" : st.state === "GRACE" ? "grace" : "down";
    const session = st.session_up ? st.session_id : "—";
    const ended = st.last_ended_session_id ?? "—";
    const remaining = st.state === "GRACE" ? `${st.grace_remaining}s` : "—";

    $(".side-state", card).replaceChildren(badge(stateLabel(st, true), kind));
    $(".side-detail", card).innerHTML = `
      <dl>
        <dt>当前会话</dt><dd>${session}</dd>
        <dt>上次结束会话</dt><dd>${ended}</dd>
        <dt>旧通告</dt><dd>${st.stale_count} 条</dd>
        <dt>宽限剩余</dt><dd>${remaining}</dd>
      </dl>
      <div class="counts">
        <span>重启 ${st.counts.restart}</span>
        <span>重连 ${st.counts.reconnect}</span>
        <span>掉线 ${st.counts.drop}</span>
        <span>重报 ${st.counts.readvertise}</span>
        <span>报齐 ${st.counts.eor}</span>
        <span>过期 ${st.counts.grace_expiry}</span>
        <span>迟到丢弃 ${st.counts.stale_ignored}</span>
      </div>`;
    if (st.state === "GRACE") {
      const pct = Math.max(0, Math.min(100, (st.grace_remaining / snap.grace_seconds) * 100));
      $(".grace-bar", card).hidden = false;
      $(".grace-fill", card).style.width = `${pct}%`;
    } else {
      $(".grace-bar", card).hidden = true;
    }
  }

  // Guard buttons against invalid states so the UI teaches the state machine.
  const a = snap.sides.A;
  toggleDisabled($('#btn-restart'), a.state !== "UP");
  toggleDisabled($('#btn-down'), a.state !== "GRACE" || !a.session_up);
  toggleDisabled($('#btn-connect'), a.session_up);
  toggleDisabled($('#btn-eor'), a.state !== "GRACE" || !a.session_up);
  toggleDisabled($('#btn-readv'), !a.session_up);

  const b = snap.sides.B;
  toggleDisabled($('#btn-b-drop'), b.state !== "GRACE" || !b.session_up);
  toggleDisabled($('#btn-b-connect'), b.session_up);
  toggleDisabled($('#btn-b-restart'), b.state !== "UP");
  toggleDisabled($('#btn-b-eor'), b.state !== "GRACE" || !b.session_up);
  toggleDisabled($('#btn-b-adv'), !b.session_up);
}

function toggleDisabled(el, disabled) {
  if (el) el.disabled = disabled;
}

function renderPrefixes(snap) {
  const tbody = $("#prefix-body");
  const rows = [];
  for (const row of snap.prefixes) {
    const sel = row.selected;
    const a = row.routes.A;
    const b = row.routes.B;
    const tr = document.createElement("tr");
    tr.dataset.egress = sel.egress || "none";

    const egressCell = document.createElement("td");
    if (sel.egress) {
      const e = document.createElement("span");
      e.className = `egress ${sel.egress.toLowerCase()} ${sel.via_stale ? "stale" : ""}`;
      e.textContent = `出口 ${sel.egress}`;
      egressCell.appendChild(e);
      if (sel.via_stale) egressCell.appendChild(badge("旧通告", "stale"));
      if (sel.tie_break) egressCell.appendChild(badge("并列取 A", "tie"));
    } else {
      const e = document.createElement("span");
      e.className = "egress none";
      e.textContent = "不可达";
      egressCell.appendChild(e);
    }
    tr.appendChild(cell(row.prefix));

    const builtin = document.createElement("td");
    const aBuiltin = row.builtin.A ?? "—";
    const bBuiltin = row.builtin.B ?? "—";
    builtin.textContent = `A ${aBuiltin} / B ${bBuiltin}`;
    tr.appendChild(builtin);

    tr.appendChild(routeCell(a, "A"));
    tr.appendChild(routeCell(b, "B", row.b_waitlist_rank));
    tr.appendChild(egressCell);

    const gen = document.createElement("td");
    gen.className = "num";
    gen.textContent = row.generation;
    tr.appendChild(gen);

    rows.push(tr);
  }
  tbody.replaceChildren(...rows);
}

function cell(text) {
  const td = document.createElement("td");
  td.textContent = text;
  return td;
}

function renderCap(snap) {
  const cap = snap.cap;
  const summary = $("#cap-summary");
  const input = $("#cap-limit");
  if (cap.limited) {
    summary.innerHTML = `上限 <b>${cap.limit}</b> · 已用名额 <b>${cap.occupied}</b> · 剩余 <b>${cap.available}</b>`;
    summary.classList.toggle("full", cap.available === 0);
    if (document.activeElement !== input && input.value === "") input.placeholder = `当前上限 ${cap.limit}`;
  } else {
    summary.textContent = "未设上限，B 侧不限额。";
    summary.classList.remove("full");
  }

  const list = $("#cap-waitlist");
  if (!cap.waitlist.length) {
    list.replaceChildren();
    const li = document.createElement("li");
    li.className = "muted";
    li.textContent = "暂无候补";
    list.appendChild(li);
    return;
  }
  list.replaceChildren(
    ...cap.waitlist.map((w) => {
      const li = document.createElement("li");
      li.dataset.seq = String(w.seq);
      li.innerHTML = `<span class="wl-rank">#${w.rank}</span>
        <span class="wl-prefix">${w.prefix}</span>
        <span class="muted">优先级 ${w.priority} · 会话 ${w.session_id} · T+${w.enqueued_at}s 到达</span>`;
      return li;
    })
  );
}

function routeCell(route, side, waitlistRank) {
  const td = document.createElement("td");
  td.className = "route";
  if (!route) {
    if (side === "B" && waitlistRank) {
      td.innerHTML = `<span class="route-pill waiting">候补第 ${waitlistRank} 位 · 暂不参与选路</span>`;
      return td;
    }
    td.innerHTML = `<span class="muted">未通告</span>`;
    return td;
  }
  const bits = [`优先级 ${route.priority}`];
  if (route.fresh) {
    bits.push(`正常 · 会话 ${route.session_id}`);
  } else {
    bits.push(`旧通告 ${route.stale_age ?? 0}s · 会话 ${route.session_id}`);
  }
  const div = document.createElement("div");
  div.className = `route-pill ${route.fresh ? "fresh" : "stale"}`;
  div.innerHTML = `<strong>${side}</strong> ${bits.join(" · ")}`;
  td.appendChild(div);
  return td;
}

function renderYard(snap) {
  $("#yard-now").textContent = fmtTime(snap.now);
  const maxDeadline = Math.max(
    snap.grace_seconds,
    ...["A", "B"].map((s) => snap.sides[s].grace_deadline ?? 0)
  );
  const span = maxDeadline + 10;
  $("#yard-scale").textContent = `刻度 0 → ${span}s`;

  for (const name of ["A", "B"]) {
    const st = snap.sides[name];
    const lane = $(`.lane[data-side="${name}"]`);
    const bar = $(".lane-bar", lane);
    if (st.grace_deadline === null) {
      bar.hidden = true;
    } else {
      bar.hidden = false;
      const start = st.first_restart_at ?? 0;
      bar.style.left = `${(start / span) * 100}%`;
      bar.style.width = `${((st.grace_deadline - start) / span) * 100}%`;
    }
    const marker = $(".lane-marker", lane);
    marker.style.left = `${(Math.min(snap.now, span) / span) * 100}%`;
    $(".lane-state", lane).textContent = stateLabel(st, true);
  }
  $("#yard-now-line").style.left = `${(Math.min(snap.now, span) / span) * 100}%`;
}

function renderEvents(snap) {
  const tbody = $("#event-body");
  const rows = [].concat(snap.events).reverse().map((ev) => {
    const tr = document.createElement("tr");
    tr.dataset.type = ev.type;
    const time = document.createElement("td");
    time.className = "num";
    time.textContent = fmtTime(ev.time);
    tr.appendChild(time);
    const type = document.createElement("td");
    type.appendChild(badge(eventLabel(ev.type), eventKind(ev.type)));
    tr.appendChild(type);
    const side = document.createElement("td");
    side.textContent = ev.side || "—";
    tr.appendChild(side);
    const message = document.createElement("td");
    message.className = "event-message";
    message.textContent = ev.message;
    tr.appendChild(message);
    const affected = document.createElement("td");
    affected.className = "event-affected";
    affected.textContent = ev.affected && ev.affected.length ? ev.affected.join(", ") : "—";
    tr.appendChild(affected);
    return tr;
  });
  tbody.replaceChildren(...rows);
}

const EVENT_LABELS = {
  init: "初始化", reset: "重置", restart: "重启", reconnect: "重连",
  drop: "再次掉线", readvertise: "重报", eor: "报齐", withdraw: "撤销",
  advertise: "通告", advance: "推进时钟", grace_expired: "宽限到期",
  stale_ignored: "丢弃迟到消息", noop: "无操作", set_cap: "设置上限",
  waitlist_enqueue: "进入候补", waitlist_update: "候补更新",
  waitlist_admit: "候补补位", waitlist_purge: "清除候补",
};
function eventLabel(type) { return EVENT_LABELS[type] || type; }
function eventKind(type) {
  if (["restart", "drop", "grace_expired"].includes(type)) return "danger";
  if (["reconnect", "readvertise", "eor", "waitlist_admit"].includes(type)) return "info";
  if (type === "stale_ignored" || type === "waitlist_enqueue" || type === "waitlist_purge") return "warn";
  return "neutral";
}

function renderMetrics(snap) {
  $("#metric-batches").textContent = snap.metrics.recompute_batches;
  $("#metric-prefixes").textContent = snap.metrics.recomputed_prefixes;
  $("#metric-last").textContent = snap.metrics.last_recomputed.length
    ? `${snap.metrics.last_recomputed.join(", ")}（${snap.metrics.last_reason}）`
    : "—";
}

/* ---------------------------------------------------------------- timeline */

/* A client-side read-only trace of *what was displayed* after each action, so
   a reviewer can see the UI never rendered a half-withdrawn table. It is not
   authoritative state. */
function renderTimeline(snap) {
  if (!state.lastSeq || snap.publish_seq <= state.lastSeq) {
    state.lastSeq = snap.publish_seq;
    return;
  }
  state.lastSeq = snap.publish_seq;
  const lastEvent = snap.events[snap.events.length - 1];
  const key = `${snap.publish_seq}`;
  if (state.timelineKeys.has(key)) return;
  const egressByPrefix = Object.fromEntries(
    snap.prefixes.map((row) => [row.prefix, row.selected.egress || "∅"])
  );
  const entry = {
    seq: snap.publish_seq,
    time: snap.now,
    label: lastEvent ? eventLabel(lastEvent.type) : "初始",
    message: lastEvent ? lastEvent.message : "",
    egressByPrefix,
  };
  state.timeline.push(entry);
  state.timelineKeys.add(key);
  if (state.timeline.length > 25) state.timeline.shift();

  const box = $("#timeline");
  const items = state.timeline
    .slice()
    .reverse()
    .map((item) => {
      const pairs = Object.entries(item.egressByPrefix)
        .map(([p, e]) => `<span class="tl-pair">${p} → <b>${e}</b></span>`)
        .join("");
      return `<li><span class="tl-time">${fmtTime(item.time)}</span>
        <span class="tl-label">${escapeHtml(item.label)}</span>
        <span class="tl-egress">${pairs}</span></li>`;
    })
    .join("");
  box.innerHTML = items || `<li class="muted">还没有操作</li>`;
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
}

/* ------------------------------------------------------------------ events */

function bindStaticActions() {
  const bind = (selector, action) => {
    const el = $(selector);
    if (el) el.onclick = action;
  };
  bind("#btn-restart", () => sendAction({ type: "restart", side: "A" }));
  bind("#btn-down", () => sendAction({ type: "drop", side: "A" }));
  bind("#btn-connect", () => sendAction({ type: "reconnect", side: "A" }));
  bind("#btn-eor", () => sendAction({ type: "complete", side: "A" }));

  bind("#btn-b-restart", () => sendAction({ type: "restart", side: "B" }));
  bind("#btn-b-drop", () => sendAction({ type: "drop", side: "B" }));
  bind("#btn-b-connect", () => sendAction({ type: "reconnect", side: "B" }));
  bind("#btn-b-eor", () => sendAction({ type: "complete", side: "B" }));

  bind("#btn-readv", () => {
    const prefix = $("#readv-prefix").value;
    const priorityRaw = $("#readv-priority").value.trim();
    const sessionRaw = $("#readv-session").value.trim();
    const action = { type: "readvertise", side: "A", prefix };
    if (priorityRaw) action.priority = Number(priorityRaw);
    if (sessionRaw) action.session_id = Number(sessionRaw);
    sendAction(action);
  });

  bind("#btn-b-adv", () => {
    const prefix = $("#adv-prefix").value;
    const priorityRaw = $("#adv-priority").value.trim();
    const action = { type: "advertise", side: "B", prefix };
    if (priorityRaw) action.priority = Number(priorityRaw);
    sendAction(action);
  });

  bind("#btn-cap-set", () => {
    const raw = $("#cap-limit").value.trim();
    const limit = Number(raw);
    if (!Number.isInteger(limit) || limit <= 0) {
      setFlash("接收上限必须是正整数", "warn");
      return;
    }
    sendAction({ type: "set_cap", side: "B", limit });
  });

  bind("#btn-cap-clear", () => {
    sendAction({ type: "set_cap", side: "B" });
  });

  $$("button[data-advance]").forEach((btn) => {
    btn.onclick = () => sendAction({ type: "advance", seconds: Number(btn.dataset.advance) });
  });

  bind("#btn-advance-custom", () => {
    const seconds = Number($("#advance-seconds").value);
    if (!Number.isInteger(seconds) || seconds <= 0) {
      setFlash("推进秒数必须是正整数", "warn");
      return;
    }
    sendAction({ type: "advance", seconds });
  });

  bind("#btn-reset", async () => {
    if (!confirm("重置为初始状态？当前演练记录会清空。")) return;
    state.timeline = [];
    state.timelineKeys = new Set();
    state.lastSeq = null;
    const body = await api("/api/reset", { method: "POST" });
    applySnapshot(body.state);
    setFlash("已重置", "ok");
  });
}

function fillSelect(el, prefixes) {
  el.replaceChildren(
    ...prefixes.map((p) => {
      const opt = document.createElement("option");
      opt.value = p;
      opt.textContent = p;
      return opt;
    })
  );
}

function bindPresets() {
  const select = $("#preset-select");
  PRESETS.forEach((preset) => {
    const opt = document.createElement("option");
    opt.value = preset.id;
    opt.textContent = preset.name;
    select.appendChild(opt);
  });
  const sync = () => {
    state.preset = PRESETS.find((p) => p.id === select.value) || null;
    $("#preset-hint").textContent = state.preset ? state.preset.hint : "";
    const list = $("#preset-steps");
    list.replaceChildren(
      ...(state.preset ? state.preset.steps.map((step, i) => {
        const li = document.createElement("li");
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "step-btn";
        btn.dataset.step = String(i);
        btn.textContent = `${i + 1}. ${step.label}`;
        btn.onclick = () => sendAction(step.action);
        li.appendChild(btn);
        return li;
      }) : [])
    );
  };
  select.onchange = sync;
  $("#preset-run").onclick = async () => {
    if (!state.preset) return;
    const preset = state.preset;
    if (!confirm(`依次执行「${preset.name}」的 ${preset.steps.length} 步？`)) return;
    const steps = preset.steps.slice();
    // Restart the drill from a clean slate so step numbers match the browser.
    await api("/api/reset", { method: "POST" });
    state.timeline = [];
    state.timelineKeys = new Set();
    state.lastSeq = null;
    let i = 0;
    const tick = async () => {
      if (i >= steps.length) {
        setFlash(`演示「${preset.name}」执行完毕`, "ok");
        return;
      }
      const step = steps[i++];
      try {
        const body = await api("/api/action", {
          method: "POST",
          body: JSON.stringify(step.action),
        });
        applySnapshot(body.state);
        setFlash(`步骤 ${i}/${steps.length}：${step.label}`, "ok");
      } catch (err) {
        setFlash(`步骤 ${i}/${steps.length} 被拒绝：${err.message}`, "warn");
        await refresh();
      }
      setTimeout(tick, 650);
    };
    tick();
  };
  sync();
}

async function boot() {
  bindStaticActions();
  bindPresets();
  const cfg = await api("/api/config").catch(() => null);
  if (cfg) {
    const prefixes = cfg.prefixes.map((p) => p.prefix);
    fillSelect($("#readv-prefix"), prefixes);
    fillSelect($("#adv-prefix"), prefixes);
    $("#grace-len").textContent = `${cfg.grace_seconds}s`;
  }
  await refresh();
  setInterval(refresh, 5000);
}

boot().catch((err) => setFlash(`初始化失败：${err.message}`, "error"));
