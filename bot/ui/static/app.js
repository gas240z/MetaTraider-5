/* MetaTraider dashboard — обычный JS, без фреймворков. Данные только из API этого же сервера. */
"use strict";

const REFRESH_FAST_MS = 1000;   // статус, котировки, позиции (из snapshot.json — дёшево)
const REFRESH_SLOW_MS = 3000;   // сделки, решения, журнал (чтение лога)
const CHECKS = ["bot_state", "terminal_session", "data_fresh", "spread", "limits", "daily_loss",
  "sizing", "daily_budget", "stops", "margin", "order_check", "idempotency"];
const STATUS_TEXT = {
  running: "работает", paused: "пауза", soft_pause: "мягкая пауза (связь)", kill_switch: "KILL-SWITCH",
  not_responding: "бот не отвечает", no_data: "нет данных от бота",
};
const SYMBOL_STATUS = {
  active: "активен", spread_blocked: "блок по спреду до завтра", no_data: "нет данных",
  disabled: "выключен", market_closed: "рынок закрыт",
};

const ui = {
  selected: null,
  loadedBar: {},
  level: "",
  lastStatus: null,
  charts: null,
  quotes: {},        // прошлые bid/ask и направление последнего изменения — для подсветки
  closedTime: {},    // время последней закрытой свечи на графике
  forming: {},       // текущая незакрытая свеча по символу
  tf: {},            // таймфрейм символа — для подписи свечи в журнале отрезком
};

// ---------------------------------------------------------------- helpers
const $ = (id) => document.getElementById(id);

function el(tag, attrs, ...children) {
  const n = document.createElement(tag);
  if (attrs) for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v; else if (k === "title") n.title = v; else n.setAttribute(k, v);
  }
  for (const c of children) n.append(c instanceof Node ? c : document.createTextNode(c == null ? "—" : String(c)));
  return n;
}

function fmt(v, d = 2) {
  if (v === null || v === undefined || Number.isNaN(v)) return "—";
  return Number(v).toLocaleString("ru-RU", { minimumFractionDigits: d, maximumFractionDigits: d });
}
function price(v) {
  if (v === null || v === undefined) return "—";
  const s = String(v);
  const decimals = s.includes(".") ? Math.min(s.split(".")[1].length, 5) : 0;
  return Number(v).toFixed(Math.max(decimals, 2));
}
// время сервера: MT5 отдаёт время сервера как epoch, поэтому форматируем как UTC
function serverTime(epoch, withDate = true) {
  if (!epoch) return "—";
  const iso = new Date(epoch * 1000).toISOString();
  return withDate ? iso.slice(0, 16).replace("T", " ") : iso.slice(11, 16);
}
function pcLabel() { return (ui.lastStatus && ui.lastStatus.pc_time_label) || "ПК"; }
// время сервера (epoch MT5) -> «2026-10-28 15:00 сервер (Баку 16:00)»
function srvPc(epoch, withDate = true) {
  if (!epoch) return "—";
  const s = ui.lastStatus || {};
  let pc = "?";
  if (s.gmt_offset_minutes !== null && s.gmt_offset_minutes !== undefined &&
      s.pc_offset_minutes !== null && s.pc_offset_minutes !== undefined) {
    pc = serverTime(epoch + (s.pc_offset_minutes - s.gmt_offset_minutes) * 60, false);
  }
  return `${serverTime(epoch, withDate)} сервер (${pcLabel()} ${pc})`;
}
// время записи лога: поля server_time / pc_time пишет сам бот; для старых записей — время браузера
function recTime(r) {
  if (r && r.server_time) {
    const pc = r.pc_time ? r.pc_time.slice(11, 19) : "?";
    return el("span", null, `${r.server_time.slice(11, 19)} сервер`,
      el("span", { class: "muted small sub" }, `${r.pc_label || pcLabel()} ${pc}`));
  }
  if (!r || !r.ts) return "—";
  return new Date(r.ts).toLocaleTimeString("ru-RU", { hour12: false });
}
function gmt(off) {
  if (off === null || off === undefined) return "GMT ?";
  const s = off >= 0 ? "+" : "-";
  const a = Math.abs(off);
  return `GMT${s}${String(Math.floor(a / 60)).padStart(2, "0")}:${String(a % 60).padStart(2, "0")}`;
}
function signed(v) {
  const span = el("span", { class: v > 0 ? "ok-text" : v < 0 ? "bad-text" : "" }, (v > 0 ? "+" : "") + fmt(v));
  return span;
}
function tag(text, cls) { return el("span", { class: `tag ${cls}` }, text); }

function fillTable(tableId, rows, emptyText, cols) {
  const tbody = $(tableId).querySelector("tbody");
  tbody.replaceChildren();
  if (!rows.length) {
    tbody.append(el("tr", null, el("td", { class: "empty", colspan: String(cols) }, emptyText)));
    return;
  }
  for (const r of rows) tbody.append(r);
}

const storage = {
  get(k) { try { return window.sessionStorage.getItem(k); } catch (e) { return null; } },
  set(k, v) { try { window.sessionStorage.setItem(k, v); } catch (e) { /* без хранилища — ок */ } },
};

async function getJSON(url) {
  const r = await fetch(url, { cache: "no-store" });
  if (!r.ok) throw new Error(`${url}: HTTP ${r.status}`);
  return r.json();
}

function banner(text) {
  const b = $("banner");
  if (text) { b.textContent = text; b.hidden = false; } else { b.hidden = true; }
}

// ---------------------------------------------------------------- top bar
function renderStatus(s) {
  ui.lastStatus = s;
  const mode = $("mode");
  mode.textContent = s.mode || "—";
  mode.className = "badge" + (s.mode === "LIVE" ? " live" : "");

  const st = $("botStatus");
  st.textContent = STATUS_TEXT[s.bot_status] || s.bot_status;
  st.className = "pill " + s.bot_status;

  if (s.bot_status === "not_responding") {
    banner(`Бот не отвечает: последние данные ${s.snapshot_age_sec ?? "?"} с назад. Проверьте, запущен ли python -m bot.main.`);
  } else if (s.bot_status === "no_data") {
    banner("Нет данных от бота: snapshot.json ещё не создан. Запустите бота.");
  } else banner(null);
  $("softPause").hidden = !s.soft_pause;
  $("softPause").textContent = s.soft_pause ? `Новые входы приостановлены: ${s.soft_pause}` : "";

  const ki = $("killInfo");
  if (s.kill_switch && s.kill_switch.active) {
    ki.hidden = false;
    ki.textContent = `Kill-switch: ${s.kill_switch.reason || ""} (${s.kill_switch.at || ""}). ` +
      `Позиции закрыты: ${s.kill_switch.positions_closed ? "да" : "НЕТ — проверьте терминал"}. ` +
      "Снять: python -m bot.cli unlock --confirm";
  } else ki.hidden = true;

  $("serverTime").textContent = s.server_time ? srvPc(s.server_time) : "—";
  $("serverGmt").textContent = s.server_time ? `сервер ${gmt(s.gmt_offset_minutes)} · ${pcLabel()} ${gmt(s.pc_offset_minutes)}` : "";
  const a = s.account || {};
  $("equity").textContent = a.equity !== undefined ? `${fmt(a.equity)} ${a.currency || ""}` : "—";
  $("balance").textContent = a.balance !== undefined ? `${fmt(a.balance)} ${a.currency || ""}` : "—";

  const d = s.day || {};
  const pnl = $("pnl");
  pnl.replaceChildren(signed(d.realized ?? 0), " / ", signed(d.floating ?? 0));
  bar("lossBar", d.loss_pct, `${fmt(d.loss)} из ${fmt(d.limit)}` + (d.blocked ? " · входы заблокированы" : ""), "lossTxt");
  bar("budgetBar", d.budget_pct, `${fmt(d.budget_used)} из ${fmt(d.limit)}` + (d.open_risk_unknown ? " · риск позиции неизвестен!" : ""), "budgetTxt");

  const streak = $("streak");
  streak.textContent = `${s.consecutive_sl ?? 0} / ${s.max_consecutive_sl ?? "—"}`;
  streak.className = "value mono" + ((s.consecutive_sl || 0) >= (s.max_consecutive_sl || 99) - 1 ? " warn-text" : "");
  $("tradesCount").textContent = `${s.trades_today ?? 0} / ${s.max_trades_today ?? "—"}`;

  renderControls(s);
}

function bar(id, pct, text, textId) {
  const b = $(id);
  const p = Math.max(0, Math.min(100, pct || 0));
  b.style.width = p + "%";
  b.className = "bar-fill" + (p >= 80 ? " bad" : p >= 50 ? " warn" : "");
  $(textId).textContent = text;
}

// ---------------------------------------------------------------- controls
function renderControls(s) {
  $("readonly").hidden = !!s.control_enabled;
  $("controlBox").hidden = !s.control_enabled;
  if (!s.control_enabled) return;
  const pause = $("pauseBtn");
  pause.textContent = s.paused ? "Продолжить" : "Пауза";
  const busy = !!s.pending_command;
  pause.disabled = busy;
  $("killBtn").disabled = busy || (s.kill_switch && s.kill_switch.active);
  if (busy) setMsg(`Команда «${s.pending_command.command}» отправлена, ждём бота…`, "warn-text");
}

function setMsg(text, cls) {
  const m = $("ctlMsg");
  m.textContent = text || "";
  m.className = "small " + (cls || "");
}

async function sendCommand(body) {
  const token = $("token").value.trim();
  if (!token) { setMsg("Введите UI_CONTROL_TOKEN", "bad-text"); return; }
  storage.set("mt_token", token);
  try {
    const r = await fetch("/api/control", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Control-Token": token },
      body: JSON.stringify(body),
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) { setMsg(`Ошибка ${r.status}: ${data.detail || ""}`, "bad-text"); return; }
    setMsg(`Команда «${data.command}» отправлена`, "ok-text");
    refresh();
  } catch (e) { setMsg("Нет связи с дашбордом", "bad-text"); }
}

$("pauseBtn").addEventListener("click", () => {
  const paused = ui.lastStatus && ui.lastStatus.paused;
  sendCommand({ command: paused ? "resume" : "pause" });
});
$("killBtn").addEventListener("click", () => {
  const ok = window.confirm("Kill-switch: закрыть ВСЕ позиции бота по рынку и заблокировать бота?\n" +
    "Снять блокировку можно только командой python -m bot.cli unlock --confirm.");
  if (ok) sendCommand({ command: "kill_switch", confirm: "KILL" });
});
$("token").value = storage.get("mt_token") || "";

// ---------------------------------------------------------------- quotes
// Подсветка как в «Обзоре рынка» MT5: рост — зелёный, падение — красный; цвет держится до следующего изменения.
function quoteCell(sym, side, value, digits) {
  if (value === null || value === undefined) return el("td", { class: "num muted" }, "—");
  const prev = ui.quotes[sym] || {};
  const last = prev[side];
  let dir = prev[side + "Dir"] || "";
  let flash = "";
  if (last !== undefined && value !== last) { dir = value > last ? "up" : "down"; flash = " flash"; }
  prev[side] = value; prev[side + "Dir"] = dir;
  ui.quotes[sym] = prev;
  return el("td", { class: `num quote ${dir}${flash}` }, Number(value).toFixed(digits));
}
function changeCell(v) {
  if (v === null || v === undefined) return el("td", { class: "num muted" }, "—");
  return el("td", { class: "num " + (v > 0 ? "ok-text" : v < 0 ? "bad-text" : "") }, `${v > 0 ? "+" : ""}${fmt(v)}%`);
}

// ---------------------------------------------------------------- tables
function renderSymbols(list) {
  const rows = list.map((s) => {
    const q = s.quote || {};
    if (s.forming) ui.forming[s.symbol] = s.forming; else delete ui.forming[s.symbol];
    ui.tf[s.symbol] = s.timeframe;
    const sig = s.last_signal;
    const risk = s.last_risk;
    let riskCell = "—";
    if (risk) {
      riskCell = risk.approved
        ? el("span", { class: "ok-text" }, `одобрено${risk.execution ? " · " + risk.execution : ""}`)
        : el("span", { class: "bad-text", title: risk.reason || "" }, `отказ: ${risk.reason_code || risk.failed_check}`);
    }
    const spreadBad = s.spread !== null && s.spread !== undefined && s.spread > s.max_spread;
    return el("tr", null,
      el("td", null, el("b", null, s.symbol), el("div", { class: "muted small" }, `${s.broker_symbol} · ${s.timeframe} · ${s.session}`)),
      quoteCell(s.symbol, "bid", q.bid, q.digits ?? 5),
      quoteCell(s.symbol, "ask", q.ask, q.digits ?? 5),
      changeCell(q.change_pct),
      el("td", null, s.enabled ? "да" : "нет"),
      el("td", { class: "num" }, s.rsi === null || s.rsi === undefined ? "—" : fmt(s.rsi)),
      el("td", null, s.zone ? tag(s.zone, s.zone) : "нет"),
      el("td", { class: "num" + (spreadBad ? " bad-text" : "") }, `${s.spread ?? "—"} / ${s.max_spread}`),
      el("td", null, sig ? el("span", null, tag(sig.direction, sig.direction), " ", srvPc(sig.bar_time)) : "—"),
      el("td", null, tag(SYMBOL_STATUS[s.status] || s.status, s.status)),
      el("td", null, riskCell),
    );
  });
  fillTable("symbolsTable", rows, "нет символов", 11);
  updateSymbolSelect(list);
  drawForming();
}

// Текущая незакрытая свеча: серая, поверх закрытых. Стратегия её не учитывает.
function drawForming() {
  const sym = ui.selected;
  const f = ui.forming[sym];
  if (!ui.charts || !f || !ui.closedTime[sym] || f.time <= ui.closedTime[sym]) return;
  const c = cssVar("--forming");
  try {
    ui.charts.candles.update({ time: f.time, open: f.open, high: f.high, low: f.low, close: f.close,
      color: c, borderColor: c, wickColor: c });
  } catch (e) { /* график ещё не готов — нарисуем при следующем обновлении */ }
}

function renderPositions(list) {
  const rows = list.map((p) => el("tr", null,
    el("td", null, p.symbol),
    el("td", null, tag(p.direction, p.direction)),
    el("td", { class: "num" }, p.volume),
    el("td", { class: "num" }, price(p.price_open)),
    el("td", { class: "num" }, price(p.sl)),
    el("td", { class: "num" }, price(p.tp)),
    el("td", { class: "num" }, signed(p.profit)),
    el("td", { class: "num" + (p.risk_usd === null ? " bad-text" : "") }, p.risk_usd === null ? "неизвестен" : fmt(p.risk_usd)),
  ));
  fillTable("positionsTable", rows, "нет открытых позиций", 8);
}

function renderTrades(list) {
  const rows = list.slice().reverse().map((t) => el("tr", null,
    el("td", { class: "mono" }, srvPc(t.time, false)),
    el("td", null, t.symbol),
    el("td", null, t.entry === "IN" ? "вход" : "выход"),
    el("td", null, t.side ? tag(t.side, t.side) : "—"),
    el("td", { class: "num" }, t.volume),
    el("td", { class: "num" }, price(t.price)),
    el("td", null, t.reason || "—"),
    el("td", { class: "num" }, signed(t.profit)),
  ));
  fillTable("tradesTable", rows, "сделок сегодня не было", 8);
}

function renderDecisions(list) {
  const rows = list.map((d) => {
    const byName = Object.fromEntries((d.checks || []).map((c) => [c.name, c]));
    const dots = el("span", null);
    CHECKS.forEach((name, i) => {
      const c = byName[name] || { status: "skip", detail: "" };
      dots.append(el("span", { class: `chk ${c.status}`, title: `${i} ${name}: ${c.status}${c.detail ? " — " + c.detail : ""}` }));
    });
    const verdict = d.approved
      ? el("span", { class: "ok-text" }, "одобрено")
      : el("span", { class: "bad-text" }, `${d.failed_check}: ${d.reason || ""}`);
    return el("tr", null,
      el("td", { class: "mono" }, recTime(d)),
      el("td", null, d.symbol, d.retry ? el("span", { class: "muted small" }, " (повтор)") : ""),
      el("td", null, d.signal ? tag(d.signal, d.signal) : "—"),
      el("td", null, dots),
      el("td", { class: "wrap" }, verdict),
    );
  });
  fillTable("decisionsTable", rows, "решений пока не было", 5);
}

// ---------------------------------------------------------------- журнал событий
// «Очистка» только скрывает записи в этом браузере (localStorage). Файл logs/bot.jsonl,
// отчёты и сервер не меняются; «Вернуть скрытые» показывает всё снова.
const JOURNAL_KEY = "mt_journal_hidden_v1";
const journal = { clearedAt: "", hidden: new Set(), selected: new Set(), open: new Set(), last: [], all: [] };
(function loadJournal() {
  try {
    const raw = JSON.parse(window.localStorage.getItem(JOURNAL_KEY) || "{}");
    journal.clearedAt = typeof raw.clearedAt === "string" ? raw.clearedAt : "";
    journal.hidden = new Set(Array.isArray(raw.hidden) ? raw.hidden.slice(-500) : []);
  } catch (e) { /* без хранилища — скрытие действует до перезагрузки страницы */ }
})();
function saveJournal() {
  try {
    window.localStorage.setItem(JOURNAL_KEY, JSON.stringify(
      { clearedAt: journal.clearedAt, hidden: [...journal.hidden].slice(-500) }));
  } catch (e) { /* без хранилища — ок */ }
}
function evKey(e) { return `${e.ts}|${e.event}|${(e.text || "").slice(0, 80)}`; }
function evVisible(e) {
  return !(journal.clearedAt && e.ts && e.ts <= journal.clearedAt) && !journal.hidden.has(evKey(e));
}
// «свеча: … 08:00 сервер (Баку 12:00)» -> «08:00–09:00 сервер (Баку 12:00–13:00)»: бот подписывает свечу временем открытия
const TF_MIN = { M1: 1, M5: 5, M15: 15, M30: 30, H1: 60, H4: 240 };
function addMin(hhmm, m) {
  const t = (Number(hhmm.slice(0, 2)) * 60 + Number(hhmm.slice(3, 5)) + m) % 1440;
  return `${String(Math.floor(t / 60)).padStart(2, "0")}:${String(t % 60).padStart(2, "0")}`;
}
function barSpan(line, sym) {
  const m = TF_MIN[ui.tf[sym]];
  return m ? line.replace(/^(свеча: \S+ )(\d\d:\d\d)( сервер \(\S+ )(\d\d:\d\d)\)/,
    (_, a, s, b, p) => `${a}${s}–${addMin(s, m)}${b}${p}–${addMin(p, m)})`) : line;
}
function evSplit(e) {
  const lines = String(e.text || e.event || "").split("\n");
  const title = lines[0].replace(/^\[(DEMO|LIVE|BACKTEST)\]\s*/, "");
  const sym = e.event === "bar_check" ? title.split(" · ")[1] : null;
  const body = lines.slice(1).filter((l) => !l.startsWith("время:")).map((l) => (sym ? barSpan(l, sym) : l)).join("\n");
  return { title, body };
}
function evTime(e) {
  if (e.server_time) {
    const pc = e.pc_time ? `${e.pc_label || pcLabel()} ${e.pc_time.slice(11, 19)}` : "";
    return el("span", { class: "ev-time mono", title: pc ? `сервер; ${pc}` : "время сервера" }, e.server_time.slice(11, 19));
  }
  return el("span", { class: "ev-time mono" }, e.ts ? new Date(e.ts).toLocaleTimeString("ru-RU", { hour12: false }) : "—");
}
function updateJournalTools() {
  $("jHideSel").disabled = journal.selected.size === 0;
  $("jHideSel").textContent = journal.selected.size ? `Убрать выбранные (${journal.selected.size})` : "Убрать выбранные";
  const hiddenNow = journal.all.length - journal.last.length;
  $("jRestore").hidden = !(journal.clearedAt || journal.hidden.size);
  $("jRestore").textContent = hiddenNow > 0 ? `Вернуть скрытые (${hiddenNow})` : "Вернуть скрытые";
  $("jClearAll").disabled = journal.last.length === 0;
}

function renderEvents(list) {
  journal.all = list;
  const shown = list.filter(evVisible);
  journal.last = shown;
  const keys = new Set(shown.map(evKey));
  for (const k of [...journal.selected]) if (!keys.has(k)) journal.selected.delete(k);
  const ul = $("eventsList");
  ul.replaceChildren();
  if (!shown.length) {
    ul.append(el("li", { class: "ev-empty muted" }, list.length ? "все записи скрыты" : "событий нет"));
    updateJournalTools();
    return;
  }
  for (const e of shown) {
    const k = evKey(e);
    const { title, body } = evSplit(e);
    const box = el("input", { type: "checkbox", class: "ev-check", "aria-label": "выбрать запись" });
    box.checked = journal.selected.has(k);
    box.addEventListener("change", () => {
      if (box.checked) journal.selected.add(k); else journal.selected.delete(k);
      updateJournalTools();
    });
    const head = el("div", { class: "ev-head" },
      box, evTime(e), el("span", { class: `ev-dot ${e.level}`, title: e.level }),
      el("span", { class: "ev-title" }, title),
      body ? el("span", { class: "ev-more muted" }, journal.open.has(k) ? "▾" : "▸") : "");
    const li = el("li", { class: `ev ${journal.open.has(k) ? "open" : ""}` }, head);
    if (body) {
      head.classList.add("clickable");
      head.addEventListener("click", (ev) => {
        if (ev.target === box) return;
        if (journal.open.has(k)) journal.open.delete(k); else journal.open.add(k);
        renderEvents(journal.all);
      });
      if (journal.open.has(k)) li.append(el("pre", { class: "ev-body" }, body));
    }
    ul.append(li);
  }
  updateJournalTools();
}

$("jHideSel").addEventListener("click", () => {
  for (const k of journal.selected) journal.hidden.add(k);
  journal.selected.clear();
  saveJournal();
  renderEvents(journal.all);
});
$("jClearAll").addEventListener("click", () => {
  const newest = journal.all.reduce((m, e) => (e.ts && e.ts > m ? e.ts : m), journal.clearedAt || "");
  journal.clearedAt = newest;
  journal.hidden = new Set([...journal.hidden].filter((k) => k.split("|")[0] > newest));
  journal.selected.clear();
  saveJournal();
  renderEvents(journal.all);
});
$("jRestore").addEventListener("click", () => {
  journal.clearedAt = "";
  journal.hidden.clear();
  saveJournal();
  renderEvents(journal.all);
});

$("levelFilter").addEventListener("change", (ev) => { ui.level = ev.target.value; refresh(); });

// ---------------------------------------------------------------- theme
// Светлая / тёмная тема: по умолчанию — как в системе; выбор пользователя запоминается в браузере.
const themeStore = {
  get() { try { return window.localStorage.getItem("mt_theme"); } catch (e) { return null; } },
  set(v) { try { window.localStorage.setItem("mt_theme", v); } catch (e) { /* без хранилища — ок */ } },
};
function systemTheme() {
  try { return window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark"; } catch (e) { return "dark"; }
}
function currentTheme() { return document.documentElement.dataset.theme || systemTheme(); }
function cssVar(name) { return getComputedStyle(document.documentElement).getPropertyValue(name).trim(); }
function chartColors() {
  return {
    layout: { background: { color: cssVar("--panel") }, textColor: cssVar("--muted") },
    grid: { vertLines: { color: cssVar("--grid") }, horzLines: { color: cssVar("--grid") } },
    timeScale: { borderColor: cssVar("--line") },
    rightPriceScale: { borderColor: cssVar("--line") },
  };
}
function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  $("themeBtn").textContent = theme === "light" ? "Тёмная тема" : "Светлая тема";
  if (ui.charts) {
    ui.charts.main.applyOptions(chartColors());
    ui.charts.rsiChart.applyOptions(chartColors());
  }
}
$("themeBtn").addEventListener("click", () => {
  const next = currentTheme() === "light" ? "dark" : "light";
  themeStore.set(next);
  applyTheme(next);
});
applyTheme(themeStore.get() || systemTheme());

// ---------------------------------------------------------------- chart
function initCharts() {
  if (!window.LightweightCharts) return null;
  const LC = window.LightweightCharts;
  const c = chartColors();
  const base = {
    autoSize: true,
    layout: { ...c.layout, attributionLogo: true },
    grid: c.grid,
    timeScale: { timeVisible: true, secondsVisible: false, ...c.timeScale },
    rightPriceScale: { ...c.rightPriceScale, minimumWidth: 70 },
    crosshair: { mode: LC.CrosshairMode.Normal },
    localization: { locale: "ru-RU" },
  };
  const main = LC.createChart($("candleChart"), base);
  const candles = main.addCandlestickSeries({
    upColor: "#3fb950", downColor: "#f85149", borderVisible: false, wickUpColor: "#3fb950", wickDownColor: "#f85149",
  });
  const rsiChart = LC.createChart($("rsiChart"), {
    ...base, layout: { ...base.layout, attributionLogo: false },
    rightPriceScale: { ...base.rightPriceScale, scaleMargins: { top: 0.04, bottom: 0.04 } },
  });
  const rsi = rsiChart.addLineSeries({ color: "#4c9aff", lineWidth: 2, priceLineVisible: false });
  rsi.applyOptions({ autoscaleInfoProvider: () => ({ priceRange: { minValue: 0, maxValue: 100 } }) });

  // синхронизация шкалы времени двух панелей
  let syncing = false;
  const link = (a, b) => a.timeScale().subscribeVisibleLogicalRangeChange((r) => {
    if (syncing || !r) return;
    syncing = true; b.timeScale().setVisibleLogicalRange(r); syncing = false;
  });
  link(main, rsiChart); link(rsiChart, main);
  return { main, candles, rsiChart, rsi };
}

function updateSymbolSelect(list) {
  const sel = $("chartSymbol");
  const names = list.filter((s) => s.enabled).map((s) => s.symbol);
  const current = Array.from(sel.options).map((o) => o.value);
  if (names.join() !== current.join()) {
    sel.replaceChildren(...names.map((n) => el("option", { value: n }, n)));
  }
  if (!ui.selected || !names.includes(ui.selected)) {
    ui.selected = storage.get("mt_symbol") && names.includes(storage.get("mt_symbol")) ? storage.get("mt_symbol") : names[0] || null;
  }
  if (ui.selected) sel.value = ui.selected;
  const info = list.find((s) => s.symbol === ui.selected);
  if (info && info.bar_time && ui.loadedBar[ui.selected] !== info.bar_time) loadCandles(ui.selected);
}

$("chartSymbol").addEventListener("change", (ev) => {
  ui.selected = ev.target.value;
  storage.set("mt_symbol", ui.selected);
  loadCandles(ui.selected);
});

// Пунктир и подпись зон RSI — из настроек бота (файл свечей), края шкалы 0 и 100 не рисуются
function drawZones(z) {
  if (!z || !z.buy || !z.sell || ui.zonesKey === JSON.stringify(z)) return;
  ui.zonesKey = JSON.stringify(z);
  for (const l of ui.zoneLines || []) ui.charts.rsi.removePriceLine(l);
  ui.zoneLines = [...z.buy.map((v) => [v, "#3fb950"]), ...z.sell.map((v) => [v, "#f85149"])].filter(([v]) => v > 0 && v < 100)
    .map(([v, color]) => ui.charts.rsi.createPriceLine({ price: v, color, lineWidth: 1, lineStyle: window.LightweightCharts.LineStyle.Dashed, axisLabelVisible: false, title: String(v) }));
  const zt = ([lo, hi], side) => (lo <= 0 ? `${side} при RSI ≤ ${hi}` : hi >= 100 ? `${side} при RSI ≥ ${lo}` : `${side} ${lo}–${hi}`);
  $("rsiLabel").textContent = `RSI(14) · ${zt(z.buy, "BUY")} · ${zt(z.sell, "SELL")}`;
}

async function loadCandles(sym) {
  if (!ui.charts) ui.charts = initCharts();
  if (!ui.charts || !sym) return;
  try {
    const d = await getJSON(`/api/candles/${encodeURIComponent(sym)}`);
    if (sym !== ui.selected) return;
    ui.charts.candles.setData(d.candles);
    ui.charts.candles.setMarkers((d.markers || []).map((m) => m.signal === "BUY"
      ? { time: m.time, position: "belowBar", color: "#3fb950", shape: "arrowUp", text: `BUY ${m.rsi ?? ""}` }
      : { time: m.time, position: "aboveBar", color: "#f85149", shape: "arrowDown", text: `SELL ${m.rsi ?? ""}` }));
    ui.charts.rsi.setData(d.rsi);
    drawZones(d.zones);
    ui.loadedBar[sym] = d.last_bar_time;
    ui.closedTime[sym] = d.last_bar_time;
    drawForming();
    $("chartInfo").textContent = `${d.timeframe} · последняя закрытая свеча ${srvPc(d.last_bar_time)} · ` +
      `серая свеча — текущая, ещё не закрыта (стратегия её не учитывает) · время на оси — сервер · ` +
      `сигналов на графике: ${(d.markers || []).length}`;
  } catch (e) {
    $("chartInfo").textContent = "нет данных свечей (бот ещё не записал файл)";
    ui.loadedBar[sym] = null;
  }
}

// ---------------------------------------------------------------- refresh loop
let fastBusy = false, slowBusy = false;
async function refreshFast() {
  if (fastBusy) return;
  fastBusy = true;
  try {
    const [status, symbols, positions] = await Promise.all([
      getJSON("/api/status"), getJSON("/api/symbols"), getJSON("/api/positions"),
    ]);
    renderStatus(status);
    renderSymbols(symbols.symbols);
    renderPositions(positions.positions);
  } catch (e) {
    banner("Нет связи с сервером дашборда (python -m bot.ui остановлен?)");
  } finally { fastBusy = false; }
}
async function refreshSlow() {
  if (slowBusy) return;
  slowBusy = true;
  try {
    const lvl = ui.level ? `?level=${encodeURIComponent(ui.level)}` : "";
    const [trades, decisions, events] = await Promise.all([
      getJSON("/api/trades"), getJSON("/api/decisions"), getJSON(`/api/events${lvl}`),
    ]);
    renderTrades(trades.trades);
    renderDecisions(decisions.decisions);
    renderEvents(events.events);
  } catch (e) { /* баннер покажет быстрый цикл */ } finally { slowBusy = false; }
}
function refresh() { refreshFast(); refreshSlow(); }

refresh();
setInterval(refreshFast, REFRESH_FAST_MS);
setInterval(refreshSlow, REFRESH_SLOW_MS);
