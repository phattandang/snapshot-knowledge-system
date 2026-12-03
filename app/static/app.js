/* Snapshot KB Console.
 * Safety: every piece of text that came from the server is inserted with textContent / createTextNode, never
 * as HTML, and only http(s) URLs become links. No inline handlers, no eval, nothing loaded from elsewhere. */
"use strict";

(() => {
  const MAX_Q = 2000;
  const HISTORY_KEY = "skb.history.v1";
  const THEME_KEY = "skb.theme";
  const EXAMPLES = [
    "APR for a 60-month auto loan on a 2025 vehicle?",
    "What is the APY on the 17-month special certificate?",
    "What are the mortgage rates right now?",
    "How many branches does Dupaco have?",
    "What are the drive-up hours?",
    "What is your rate on a 7/1 adjustable-rate mortgage?",
    "Is the 25-month special still offered?",
    "How much is a wire transfer?",
  ];

  // ------------------------------------------------------------------ helpers
  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, ...kids) => {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (v === undefined || v === null || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k === "dataset") Object.assign(node.dataset, v);
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : String(v));
    }
    for (const kid of kids.flat()) {
      if (kid === null || kid === undefined || kid === false) continue;
      node.append(kid instanceof Node ? kid : document.createTextNode(String(kid)));
    }
    return node;
  };
  const store = {
    get(key, fallback) {
      try { const v = localStorage.getItem(key); return v === null ? fallback : JSON.parse(v); }
      catch { return fallback; }
    },
    set(key, value) {
      try { localStorage.setItem(key, JSON.stringify(value)); } catch { /* storage unavailable */ }
    },
  };
  const safeUrl = (raw) => {
    try {
      const u = new URL(String(raw));
      return u.protocol === "http:" || u.protocol === "https:" ? u : null;
    } catch { return null; }
  };
  const shortUrl = (u) => (u.host.replace(/^www\./, "") + u.pathname.replace(/\/$/, "") + u.hash) || u.href;
  const prettyDate = (iso) => {
    const d = new Date(`${iso}T00:00:00`);
    return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
  };

  let toastTimer = 0;
  const toast = (msg) => {
    const t = $("toast");
    t.textContent = msg;
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, 1800);
  };

  async function api(path, options = {}) {
    const res = await fetch(path, {
      ...options,
      headers: { Accept: "application/json", ...(options.body ? { "Content-Type": "application/json" } : {}) },
      credentials: "same-origin",
      cache: "no-store",
    });
    let data = null;
    try { data = await res.json(); } catch { data = null; }
    if (!res.ok) throw new Error((data && data.error) || `Request failed (${res.status})`);
    return data;
  }

  // ------------------------------------------------------------------ theme
  const root = document.documentElement;
  const savedTheme = store.get(THEME_KEY, null);
  if (savedTheme === "light" || savedTheme === "dark") root.dataset.theme = savedTheme;
  $("theme-toggle").addEventListener("click", () => {
    const dark = root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    root.dataset.theme = dark ? "light" : "dark";
    store.set(THEME_KEY, root.dataset.theme);
  });

  // ------------------------------------------------------------------ navigation
  const VIEWS = ["workbench", "conflicts", "snapshots", "about"];
  function showView() {
    const name = VIEWS.includes(location.hash.slice(1)) ? location.hash.slice(1) : "workbench";
    for (const v of VIEWS) $(`view-${v}`).hidden = v !== name;
    for (const a of document.querySelectorAll(".nav-item")) {
      if (a.dataset.view === name) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    }
    document.title = `${name === "workbench" ? "Workbench" : $(`view-${name}`).querySelector(".page-title").textContent} · Snapshot KB Console`;
    if (name === "conflicts") loadConflicts();
  }
  window.addEventListener("hashchange", showView);

  // ------------------------------------------------------------------ status / loading
  let status = { state: "loading", snapshots: [] };
  async function pollStatus() {
    try {
      status = await api("/api/status");
    } catch (e) {
      setStatus("error", "Console server is not reachable");
      $("error-banner").textContent = "Cannot reach the console server. Is `python app/server.py` still running?";
      $("error-banner").hidden = false;
      setTimeout(pollStatus, 3000);
      return;
    }
    $("error-banner").hidden = true;
    if (status.state === "loading") {
      const pct = status.total ? Math.max(4, Math.round((status.loaded / status.total) * 100)) : 4;
      $("progress-bar").style.width = `${pct}%`;
      $("loading-text").textContent = status.total
        ? `Loading snapshots… ${status.loaded} of ${status.total}${status.current ? ` (${status.current})` : ""}`
        : "Reading snapshot files…";
      $("loading-banner").hidden = false;
      setStatus("loading", "Loading snapshots");
      setTimeout(pollStatus, 600);
      return;
    }
    $("loading-banner").hidden = true;
    if (status.state === "error") {
      setStatus("error", "Load failed");
      $("error-banner").textContent = `Could not load the snapshots: ${status.error || "unknown error"}`;
      $("error-banner").hidden = false;
      return;
    }
    const n = status.snapshots.length;
    setStatus("ready", `${n} snapshot${n === 1 ? "" : "s"} · ready`);
    renderSnapshots();
    fillAsOf();
    $("run").disabled = false;
    if (location.hash === "#conflicts") loadConflicts();
    else prefetchConflictCount();
    runFromUrl();
  }

  // ?q=...&as_of=YYYY-MM-DD pre-fills and runs a question (shareable links); values only ever become text
  function runFromUrl() {
    const params = new URLSearchParams(location.search);
    const q = (params.get("q") || "").slice(0, MAX_Q);
    if (!q) return;
    question.value = q;
    const asOf = params.get("as_of") || "";
    const sel = $("as-of");
    if ([...sel.options].some((o) => o.value === asOf)) sel.value = asOf;
    updateCount();
    run();
  }
  function setStatus(kind, text) {
    $("status-dot").className = `status-dot ${kind}`;
    $("status-text").textContent = text;
  }

  // ------------------------------------------------------------------ workbench
  const question = $("question");
  const isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  $("run-kbd").textContent = isMac ? "⌘ ↵" : "Ctrl ↵";

  function fillAsOf() {
    const sel = $("as-of");
    while (sel.options.length > 1) sel.remove(1);
    const snaps = [...status.snapshots].sort((a, b) => (a.date < b.date ? 1 : -1));
    if (snaps.length) sel.options[0].textContent = `Latest snapshot (${prettyDate(snaps[0].date)})`;
    for (const s of snaps.slice(1)) sel.append(el("option", { value: s.date, text: `As of ${prettyDate(s.date)}` }));
  }

  function updateCount() {
    const n = question.value.length;
    const c = $("char-count");
    c.textContent = `${n} / ${MAX_Q}`;
    c.classList.toggle("near", n > MAX_Q * 0.9);
  }
  question.addEventListener("input", updateCount);
  question.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); run(); }
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && document.activeElement === document.body && !$("view-workbench").hidden) {
      e.preventDefault(); question.focus();
    }
  });
  $("ask-form").addEventListener("submit", (e) => { e.preventDefault(); run(); });

  const examples = $("examples");
  for (const ex of EXAMPLES) {
    examples.append(el("button", {
      class: "chip", type: "button", text: ex,
      onclick: () => { question.value = ex; updateCount(); run(); },
    }));
  }

  let running = false;
  let lastPayload = null;
  async function run() {
    const q = question.value.trim();
    if (!q || running || status.state !== "ready") {
      if (!q) question.focus();
      return;
    }
    const asOf = $("as-of").value || null;
    running = true;
    const btn = $("run");
    btn.disabled = true;
    btn.classList.add("busy");
    try {
      const data = await api("/api/answer", { method: "POST", body: JSON.stringify({ question: q, as_of: asOf }) });
      renderAnswer(data);
      addHistory(q, asOf, data);
    } catch (e) {
      renderError(e.message);
    } finally {
      running = false;
      btn.disabled = false;
      btn.classList.remove("busy");
    }
  }

  // a line of text with bare URLs turned into safe links
  const URL_RE = /https?:\/\/[^\s)<>"']+[^\s)<>"'.,;:]/g;
  function linkified(line, tag = "p", cls) {
    const node = el(tag, { class: cls });
    let last = 0;
    for (const m of line.matchAll(URL_RE)) {
      node.append(line.slice(last, m.index));
      const u = safeUrl(m[0]);
      node.append(u ? el("a", { href: u.href, target: "_blank", rel: "noopener noreferrer", text: m[0] }) : m[0]);
      last = m.index + m[0].length;
    }
    node.append(line.slice(last));
    return node;
  }

  // "Lead: label: value; label: value; ... (Rates effective ...)" -> lead, rows, footnote
  function asRateList(line) {
    const parts = line.split(/;\s+/);
    if (parts.length < 3 || line.length < 140 || !/\d\s*%/.test(line)) return null;
    let lead = "";
    const m = parts[0].match(/^([^:]{3,70}):\s+(.+)$/);
    if (m && m[2].includes(":")) { lead = m[1]; parts[0] = m[2]; }
    let tail = "";
    const t = parts[parts.length - 1].match(/^(.*?)\.\s+(\(.*\)\.?)$/);
    if (t) { parts[parts.length - 1] = t[1]; tail = t[2]; }
    const rows = parts.map((p) => {
      const i = p.lastIndexOf(": ");
      return i > 0 ? [p.slice(0, i), p.slice(i + 2).replace(/\.$/, "")] : ["", p.replace(/\.$/, "")];
    });
    return { lead, rows, tail };
  }

  function richText(text) {
    const frag = document.createDocumentFragment();
    for (const line of String(text).split("\n")) {
      if (!line.trim()) continue;
      const list = asRateList(line);
      if (!list) { frag.append(linkified(line)); continue; }
      if (list.lead) frag.append(el("p", { class: "lead", text: `${list.lead}:` }));
      frag.append(el("ul", { class: "rate-list" }, ...list.rows.map(([label, value]) =>
        el("li", {}, el("span", { class: "rl-label", text: label }), el("span", { class: "rl-value", text: value })))));
      if (list.tail) frag.append(el("p", { class: "fine", text: list.tail }));
    }
    return frag;
  }

  // a note made of several sentences reads better as points
  function noteContent(note) {
    const parts = String(note).split(/(?<=\.)\s+(?=[A-Z/])/).filter((s) => s.trim());
    return parts.length > 1 ? el("ul", {}, ...parts.map((s) => el("li", { text: s }))) : el("p", { text: note });
  }

  function badge(text, cls = "", dot = false) {
    return el("span", { class: `badge ${cls}`.trim() }, dot ? el("span", { class: "dot" }) : null, text);
  }

  function renderAnswer(data) {
    const a = data.answer || {};
    lastPayload = data;
    $("answer-empty").hidden = true;
    const box = $("answer");
    box.hidden = false;
    box.classList.toggle("declined", !a.confident);

    const meta = $("answer-meta");
    meta.replaceChildren(
      a.confident ? badge("Answered", "badge-ok", true) : badge("Declined — not on the site", "badge-warn", true),
      data.snapshot ? badge(`Snapshot ${prettyDate(data.snapshot.date)}`) : null,
      data.route ? badge(data.route.replace(/^h_/, ""), "badge-mono") : null,
      badge(`${data.latency_ms < 1 ? "<1" : data.latency_ms} ms`, "badge-mono"),
    );
    $("answer-text").replaceChildren(richText(a.text || ""));
    const note = a.conflict_note;
    $("answer-note").hidden = !note;
    $("answer-note-body").replaceChildren(note ? noteContent(note) : "");

    const sources = Array.isArray(a.sources) ? a.sources : [];
    $("sources-count").textContent = String(sources.length);
    $("sources").replaceChildren(...sources.map(sourceItem));
    $("sources-empty").hidden = sources.length > 0;
    $("sources-empty").textContent = "This answer cites no sources.";

    $("json-out").replaceChildren(highlightJson(a));
    $("copy-json").disabled = false;
    selectTab("answer");
  }

  function renderError(message) {
    lastPayload = null;
    $("answer-empty").hidden = true;
    const box = $("answer");
    box.hidden = false;
    box.classList.add("declined");
    $("answer-meta").replaceChildren(badge("Error", "badge-warn", true));
    $("answer-text").replaceChildren(el("p", { text: message }));
    $("answer-note").hidden = true;
  }

  function sourceItem(s) {
    const u = safeUrl(s.url);
    const link = u
      ? el("a", { class: "source-url", href: u.href, target: "_blank", rel: "noopener noreferrer", title: u.href, text: shortUrl(u) })
      : el("span", { class: "source-url", text: String(s.url || "") });
    return el("li", { class: "source" },
      el("div", { class: "source-head" }, link, s.snapshot_id ? el("span", { class: "source-snap", text: s.snapshot_id }) : null),
      s.quote ? el("p", { class: "source-quote", text: s.quote }) : null,
    );
  }

  // JSON with light syntax colouring, built from text nodes only
  function highlightJson(value) {
    const src = JSON.stringify(value, null, 2);
    const frag = document.createDocumentFragment();
    const re = /("(?:\\.|[^"\\])*")(\s*:)?|\b(true|false|null)\b|(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)/g;
    let last = 0;
    for (const m of src.matchAll(re)) {
      frag.append(src.slice(last, m.index));
      if (m[1]) frag.append(el("span", { class: m[2] ? "k" : "s", text: m[1] }), m[2] || "");
      else frag.append(el("span", { class: "n", text: m[0] }));
      last = m.index + m[0].length;
    }
    frag.append(src.slice(last));
    return frag;
  }

  $("copy-json").addEventListener("click", async () => {
    if (!lastPayload) return;
    try {
      await navigator.clipboard.writeText(JSON.stringify(lastPayload.answer, null, 2));
      toast("Copied answer JSON");
    } catch { toast("Copy is not available here"); }
  });

  // tabs
  const TABS = ["answer", "sources", "json"];
  function selectTab(name) {
    for (const t of TABS) {
      const on = t === name;
      $(`tab-${t}`).setAttribute("aria-selected", String(on));
      $(`tab-${t}`).tabIndex = on ? 0 : -1;
      $(`panel-${t}`).hidden = !on;
    }
  }
  for (const t of TABS) $(`tab-${t}`).addEventListener("click", () => selectTab(t));
  document.querySelector(".tabs").addEventListener("keydown", (e) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    const cur = TABS.findIndex((t) => $(`tab-${t}`).getAttribute("aria-selected") === "true");
    const next = TABS[(cur + (e.key === "ArrowRight" ? 1 : TABS.length - 1)) % TABS.length];
    selectTab(next);
    $(`tab-${next}`).focus();
  });

  // ------------------------------------------------------------------ history
  let history = store.get(HISTORY_KEY, []);
  if (!Array.isArray(history)) history = [];
  history = history.filter((h) => h && typeof h.q === "string").slice(0, 15);

  function addHistory(q, asOf, data) {
    history = [{ q, asOf, ok: !!(data.answer && data.answer.confident) },
      ...history.filter((h) => !(h.q === q && h.asOf === asOf))].slice(0, 15);
    store.set(HISTORY_KEY, history);
    renderHistory();
  }
  function renderHistory() {
    $("history").replaceChildren(...history.map((h) => el("li", {},
      el("button", {
        type: "button", title: h.q,
        onclick: () => {
          question.value = h.q;
          const sel = $("as-of");
          sel.value = [...sel.options].some((o) => o.value === (h.asOf || "")) ? (h.asOf || "") : "";
          updateCount();
          run();
        },
      },
      el("span", { class: "h-q", text: h.q }),
      el("span", { class: "h-meta", text: h.asOf ? prettyDate(h.asOf) : (h.ok ? "answered" : "declined") })),
    )));
    $("history-empty").hidden = history.length > 0;
  }
  $("clear-history").addEventListener("click", () => { history = []; store.set(HISTORY_KEY, history); renderHistory(); });

  // ------------------------------------------------------------------ conflicts
  let conflicts = null;
  let conflictsLoading = false;
  async function fetchConflicts() {
    if (conflicts || conflictsLoading || status.state !== "ready") return conflicts;
    conflictsLoading = true;
    try {
      const data = await api("/api/conflicts");
      conflicts = Array.isArray(data.conflicts) ? data.conflicts : [];
      const c = $("nav-conflicts-count");
      c.textContent = String(conflicts.length);
      c.hidden = false;
    } finally {
      conflictsLoading = false;
    }
    return conflicts;
  }
  async function prefetchConflictCount() {
    try { await fetchConflicts(); } catch { /* shown when the page is opened */ }
  }
  async function loadConflicts() {
    if (status.state !== "ready") return;
    const list = $("conflicts");
    if (!conflicts) list.replaceChildren(el("div", { class: "card conflict" }, el("div", { class: "loading-row" }, el("span", { class: "spinner" }), "Finding contradictions…")));
    try {
      await fetchConflicts();
      renderConflicts();
    } catch (e) {
      list.replaceChildren(el("p", { class: "empty-note center", text: e.message }));
    }
  }
  function renderConflicts() {
    if (!conflicts) return;
    const term = $("conflict-filter").value.trim().toLowerCase();
    const shown = conflicts
      .map((c, i) => ({ c, i }))
      .filter(({ c }) => !term || [c.topic, c.resolution, c.reason, ...(c.values || [])].join(" ").toLowerCase().includes(term));
    $("conflicts").replaceChildren(...shown.map(({ c, i }) => conflictCard(c, i)));
    $("conflicts-empty").hidden = shown.length > 0;
  }
  function conflictCard(c, i) {
    const res = String(c.resolution || "");
    const values = (c.values || []).map((v) => String(v));
    const sources = Array.isArray(c.sources) ? c.sources : [];
    // "60-month auto loan APR, ... (matching keywords)" -> title + muted subtitle
    const topic = String(c.topic || "Untitled");
    const tm = topic.match(/^(.*\S)\s+\(([^()]+)\)$/);
    return el("article", { class: "card conflict" },
      el("div", { class: "conflict-top" },
        el("h2", { class: "conflict-topic" }, tm ? tm[1] : topic, tm ? el("span", { class: "conflict-aside", text: tm[2] }) : null),
        el("span", { class: "conflict-idx", text: `#${String(i + 1).padStart(2, "0")}` })),
      el("div", { class: "values", "aria-label": "Competing values" },
        ...values.map((v) => el("span", { class: `value${res.includes(v) ? " win" : ""}`, text: v }))),
      el("p", { class: "resolution" }, "Resolved to ", el("strong", { text: res || "—" })),
      c.reason ? el("p", { class: "reason", text: c.reason }) : null,
      sources.length ? el("details", {},
        el("summary", { text: `${sources.length} source${sources.length === 1 ? "" : "s"}` }),
        el("ol", { class: "sources" }, ...sources.map(sourceItem))) : null,
    );
  }
  $("conflict-filter").addEventListener("input", renderConflicts);

  // ------------------------------------------------------------------ snapshots
  function renderSnapshots() {
    const snaps = status.snapshots || [];
    const latest = snaps.reduce((a, b) => (!a || b.date > a.date ? b : a), null);
    const stats = [
      ["Snapshots", snaps.length],
      ["Pages (latest)", latest ? latest.pages : 0],
      ["Rate rows (latest)", latest ? latest.rate_rows ?? "—" : 0],
      ["Ingest time", status.ingest_seconds != null ? `${status.ingest_seconds}s` : "—"],
    ];
    $("stat-grid").replaceChildren(...stats.map(([label, value]) =>
      el("div", { class: "card stat" }, el("div", { class: "stat-label", text: label }), el("div", { class: "stat-value", text: String(value) }))));
    const tbody = $("snapshot-table").tBodies[0];
    tbody.replaceChildren(...snaps.map((s) => el("tr", {},
      el("td", { class: "mono" }, s.id, s === latest ? el("span", { class: "tag-latest", text: "current" }) : null),
      el("td", { text: prettyDate(s.date) }),
      el("td", { class: "num", text: String(s.pages) }),
      el("td", { class: "num", text: s.rate_rows ?? "—" }),
      el("td", { class: "num", text: s.passages ?? "—" }),
      el("td", { class: "num", text: s.carried ?? "—" }),
    )));
  }

  // ------------------------------------------------------------------ start
  updateCount();
  renderHistory();
  showView();
  pollStatus();
})();
