/* Laser Studio — интерфейс MVP-1.
   Без сборки: обычный JS, всё состояние в одном объекте state. */

"use strict";

// ─────────────────────────────────────────── состояние
const state = {
  status: null,          // последний ответ /api/status
  connected: false,
  // вид холста: мм → экранные px
  view: { scale: 3, ox: 0, oy: 0 },   // screen = (mm * scale) + offset
  tool: "select",
  showGrid: true,
  mouse: null,           // {x,y} в мм или null
  drag: null,            // {x0,y0,vx0,vy0} при перетаскивании
  cutArmed: false,       // подтверждение реза
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

// ─────────────────────────────────────────── API
async function api(path, method = "GET", body = undefined) {
  const opts = { method, headers: { "Content-Type": "application/json" } };
  if (body !== undefined) opts.body = JSON.stringify(body);
  const res = await fetch(path, opts);
  let data = {};
  try { data = await res.json(); } catch { /* пусто */ }
  if (!res.ok) {
    const msg = (data && data.detail) ? data.detail : `HTTP ${res.status}`;
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return data;
}

function toastError(err) {
  console.error(err);
  pushConsole(`! ${err.message || err}`, "err");
}

// ─────────────────────────────────────────── консоль
function pushConsole(text, kind = "line") {
  const out = $("#console-out");
  const div = document.createElement("div");
  div.textContent = text;
  if (kind === "command") div.className = "cmd";
  if (kind === "err") div.className = "err";
  out.appendChild(div);
  while (out.children.length > 300) out.firstChild.remove();
  out.scrollTop = out.scrollHeight;
}

async function pollConsole() {
  if (!state.connected) return;
  try {
    const data = await api("/api/console?count=50");
    // рисуем только новые строки (по индексу — сервер хранит кольцевой буфер,
    // поэтому просто перерисовываем хвост целиком раз в 2 с)
    const out = $("#console-out");
    const existing = out.dataset.fingerprint || "";
    const fingerprint = data.lines.map(l => l.time + l.message).join("|");
    if (fingerprint === existing) return;
    out.dataset.fingerprint = fingerprint;
    out.innerHTML = "";
    for (const line of data.lines) {
      const div = document.createElement("div");
      div.textContent = line.message;
      if (line.kind === "command") div.className = "cmd";
      if (line.message.startsWith("!")) div.className = "err";
      out.appendChild(div);
    }
    out.scrollTop = out.scrollHeight;
  } catch { /* сеть моргнула — не ругаемся */ }
}

// ─────────────────────────────────────────── порты / подключение
async function loadPorts() {
  try {
    const data = await api("/api/ports");
    const sel = $("#port-select");
    const current = sel.value;
    sel.innerHTML = '<option value="">— COM-порт —</option>';
    for (const p of data.ports) {
      const opt = document.createElement("option");
      opt.value = p.device;
      opt.textContent = p.device + (p.chip ? ` (${p.chip})` : ` — ${p.description}`);
      sel.appendChild(opt);
    }
    if (current) sel.value = current;
    // автовыбор: единственный порт или единственный с чипом контрочки
    if (!sel.value && data.ports.length) {
      const chipPorts = data.ports.filter(p => p.chip);
      sel.value = (chipPorts.length === 1) ? chipPorts[0].device
                 : (data.ports.length === 1) ? data.ports[0].device : "";
    }
  } catch (err) { toastError(err); }
}

async function toggleConnect() {
  const btn = $("#btn-connect");
  if (state.connected) {
    try { await api("/api/disconnect", "POST", {}); }
    catch (err) { toastError(err); return; }
    state.connected = false;
    updateConnectionUI();
    return;
  }
  const port = $("#port-select").value;
  if (!port) { pushConsole("! Выберите COM-порт", "err"); return; }
  btn.disabled = true;
  btn.textContent = "Подключение…";
  try {
    const info = await api("/api/connect", "POST", { port });
    state.connected = true;
    pushConsole(`Подключено: ${info.port} @ ${info.baud} — ${info.firmware || "?"}`);
    $("#fw-label").textContent = `${info.firmware || ""} · $30=${info.settings["30"] ?? "?"}`;
    if (info.settings["32"] !== "1") {
      pushConsole("! ВНИМАНИЕ: $32≠1 — лазерный режим выключен, M3 может жечь статически!", "err");
    }
  } catch (err) {
    toastError(err);
  } finally {
    btn.disabled = false;
    btn.textContent = state.connected ? "Отключить" : "Подключить";
    updateConnectionUI();
  }
}

function updateConnectionUI() {
  $("#btn-connect").textContent = state.connected ? "Отключить" : "Подключить";
  $("#top-status").textContent = state.connected ? `подключено: ${state.status?.port || ""}` : "не подключено";
  $("#top-status").className = "pill " + (state.connected ? "pill-on" : "pill-off");
  if (!state.connected) {
    $("#fw-label").textContent = "";
    setStateBadge("—", "off");
    $("#wpos-x").textContent = $("#wpos-y").textContent = "—";
    $("#mpos-x").textContent = $("#mpos-y").textContent = "—";
    $("#progress-wrap").classList.add("hidden");
    $("#btn-stop-main").disabled = true;
  }
}

// ─────────────────────────────────────────── статус
function setStateBadge(text, cls) {
  const b = $("#state-badge");
  b.textContent = text;
  b.className = "badge badge-" + cls;
}

const STATE_CLASS = {
  Idle: "idle", Run: "run", Hold: "hold", Alarm: "alarm",
  Door: "hold", Home: "run", Sleep: "hold", Check: "hold",
};

function renderStatus(st) {
  state.status = st;
  if (!st.connected) { state.connected = false; updateConnectionUI(); return; }
  state.connected = true;

  const cls = STATE_CLASS[st.state] || "off";
  setStateBadge(st.state || "?", cls);

  if (st.wpos) {
    $("#wpos-x").textContent = st.wpos[0].toFixed(2);
    $("#wpos-y").textContent = st.wpos[1].toFixed(2);
  }
  if (st.mpos) {
    $("#mpos-x").textContent = st.mpos[0].toFixed(2);
    $("#mpos-y").textContent = st.mpos[1].toFixed(2);
  }

  // тревога: показываем разблокировку
  if (st.state === "Alarm" && !$("#btn-unlock")) {
    const b = document.createElement("button");
    b.id = "btn-unlock";
    b.className = "btn warn";
    b.textContent = "$X Снять тревогу";
    b.onclick = async () => { try { await api("/api/unlock", "POST", {}); } catch (e) { toastError(e); } };
    $(".controls").appendChild(b);
  } else if (st.state !== "Alarm" && $("#btn-unlock")) {
    $("#btn-unlock").remove();
  }

  renderJob(st.job);
  draw();
}

async function pollStatus() {
  if (!state.connected) return;
  try {
    renderStatus(await api("/api/status"));
  } catch { /* потеря связи — покажется на кнопке подключения */ }
}

// ─────────────────────────────────────────── работа
function renderJob(job) {
  const wrap = $("#progress-wrap");
  const stopMain = $("#btn-stop-main");
  if (!job || (job.state !== "running" && job.state !== "paused")) {
    if (job && job.state === "error" && job.error) {
      // последняя работа упала — покажем один раз в консоли
      const key = job.started_at + job.error;
      if (renderJob._lastError !== key) {
        renderJob._lastError = key;
        pushConsole(`! Работа прервана: ${job.error}`, "err");
      }
    }
    wrap.classList.add("hidden");
    stopMain.disabled = true;
    $("#btn-cut").disabled = false;
    return;
  }
  wrap.classList.remove("hidden");
  stopMain.disabled = false;
  $("#btn-cut").disabled = true;
  $("#progress-fill").style.width = job.progress + "%";
  $("#progress-label").textContent =
    `${job.filename || "работа"} ${job.state === "paused" ? "(пауза)" : ""} ` +
    `${job.current}/${job.total} · ${job.progress}% · ${job.elapsed_s} c`;
  $("#btn-pause").textContent = job.state === "paused" ? "▶ Продолжить" : "⏸ Пауза";
}

async function jobAction(action) {
  try { await api(`/api/job/${action}`, "POST", {}); }
  catch (err) { toastError(err); }
}

// ─────────────────────────────────────────── холст
const canvas = $("#canvas");
const ctx = canvas.getContext("2d");

function resizeCanvas() {
  const rect = canvas.parentElement.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  canvas.width = rect.width * dpr;
  canvas.height = rect.height * dpr;
  canvas.style.width = rect.width + "px";
  canvas.style.height = rect.height + "px";
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  draw();
}

// мм → экранные px (ось Y вверх, как в станке)
function toScreen(x, y) {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  return [x * state.view.scale + state.view.ox, h - (y * state.view.scale + state.view.oy)];
}
function toWorld(sx, sy) {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  return [(sx - state.view.ox) / state.view.scale, (h - sy - state.view.oy) / state.view.scale];
}

function fitView() {
  const area = state.status?.work_area;
  const w = canvas.clientWidth, h = canvas.clientHeight;
  const aw = (area && area.width) || 200;
  const ah = (area && area.height) || 200;
  const pad = 40;
  const scale = Math.min((w - pad * 2) / aw, (h - pad * 2) / ah);
  state.view.scale = Math.max(0.2, Math.min(scale, 40));
  state.view.ox = (w - aw * state.view.scale) / 2;
  state.view.oy = (h - ah * state.view.scale) / 2;
  draw();
}

function gridStep() {
  // шаг сетки ~50 px
  const candidates = [0.5, 1, 2, 5, 10, 25, 50, 100, 250];
  for (const c of candidates) if (c * state.view.scale >= 45) return c;
  return 500;
}

function draw() {
  const w = canvas.clientWidth, h = canvas.clientHeight;
  ctx.clearRect(0, 0, w, h);
  const { scale, ox, oy } = state.view;

  // сетка
  if (state.showGrid) {
    const step = gridStep();
    const [wx0, wy0] = toWorld(0, h);
    const [wx1, wy1] = toWorld(w, 0);
    ctx.strokeStyle = "#1b212b";
    ctx.lineWidth = 1;
    ctx.beginPath();
    for (let x = Math.ceil(wx0 / step) * step; x <= wx1; x += step) {
      const [sx] = toScreen(x, 0);
      ctx.moveTo(sx, 0); ctx.lineTo(sx, h);
    }
    for (let y = Math.ceil(wy0 / step) * step; y <= wy1; y += step) {
      const [, sy] = toScreen(0, y);
      ctx.moveTo(0, sy); ctx.lineTo(w, sy);
    }
    ctx.stroke();
  }

  // рабочая зона $130/$131
  const area = state.status?.work_area;
  if (area && area.width && area.height) {
    const [x0, y0] = toScreen(0, 0);
    const [x1, y1] = toScreen(area.width, area.height);
    ctx.strokeStyle = "#334155";
    ctx.setLineDash([6, 4]);
    ctx.strokeRect(x0, y1, x1 - x0, y0 - y1);
    ctx.setLineDash([]);
    ctx.fillStyle = "#475569";
    ctx.font = "11px Consolas, monospace";
    ctx.fillText(`${area.width}×${area.height} мм`, x0 + 6, y1 - 6);
  }

  // ноль: перекрестие в (0,0) рабочей системы
  const [oxs, oys] = toScreen(0, 0);
  ctx.strokeStyle = "#f97316";
  ctx.lineWidth = 1.5;
  ctx.beginPath();
  ctx.moveTo(oxs - 12, oys); ctx.lineTo(oxs + 12, oys);
  ctx.moveTo(oxs, oys - 12); ctx.lineTo(oxs, oys + 12);
  ctx.stroke();
  ctx.fillStyle = "#f97316";
  ctx.font = "11px Consolas, monospace";
  ctx.fillText("0,0", oxs + 4, oys + 14);

  // голова лазера (рабочие координаты)
  const st = state.status;
  if (st && st.connected && st.wpos) {
    const [hx, hy] = toScreen(st.wpos[0], st.wpos[1]);
    const running = st.state === "Run";
    ctx.strokeStyle = running ? "#60a5fa" : "#22c55e";
    ctx.fillStyle = running ? "#60a5fa" : "#22c55e";
    ctx.lineWidth = 2;
    ctx.beginPath(); ctx.arc(hx, hy, 6, 0, Math.PI * 2); ctx.stroke();
    ctx.beginPath(); ctx.arc(hx, hy, 2, 0, Math.PI * 2); ctx.fill();
    ctx.font = "11px Consolas, monospace";
    ctx.fillText(`✕ ${st.wpos[0].toFixed(1)}, ${st.wpos[1].toFixed(1)}`, hx + 10, hy - 8);
  }
}

// ── манипуляции видом: колесо = зум к курсору, средняя/панорама = сдвиг
canvas.addEventListener("wheel", (e) => {
  e.preventDefault();
  const rect = canvas.getBoundingClientRect();
  const sx = e.clientX - rect.left, sy = e.clientY - rect.top;
  const [wx, wy] = toWorld(sx, sy);
  const factor = e.deltaY < 0 ? 1.15 : 1 / 1.15;
  state.view.scale = Math.max(0.2, Math.min(state.view.scale * factor, 80));
  // точка под курсором остаётся на месте
  state.view.ox = sx - wx * state.view.scale;
  state.view.oy = (canvas.clientHeight - sy) - wy * state.view.scale;
  draw();
}, { passive: false });

canvas.addEventListener("mousedown", (e) => {
  if (e.button === 1 || state.tool === "pan" || e.button === 2) {
    e.preventDefault();
    state.drag = { x: e.clientX, y: e.clientY, ox: state.view.ox, oy: state.view.oy };
    canvas.style.cursor = "grabbing";
  }
});
window.addEventListener("mousemove", (e) => {
  const rect = canvas.getBoundingClientRect();
  if (e.clientX >= rect.left && e.clientX <= rect.right &&
      e.clientY >= rect.top && e.clientY <= rect.bottom) {
    const [wx, wy] = toWorld(e.clientX - rect.left, e.clientY - rect.top);
    state.mouse = { x: wx, y: wy };
    $("#hud-x").textContent = `X ${wx.toFixed(2)}`;
    $("#hud-y").textContent = `Y ${wy.toFixed(2)}`;
  }
  if (state.drag) {
    state.view.ox = state.drag.ox + (e.clientX - state.drag.x);
    state.view.oy = state.drag.oy - (e.clientY - state.drag.y);
    draw();
  }
});
window.addEventListener("mouseup", () => {
  if (state.drag) { state.drag = null; canvas.style.cursor = "crosshair"; }
});
canvas.addEventListener("contextmenu", (e) => e.preventDefault());
window.addEventListener("resize", resizeCanvas);

// ─────────────────────────────────────────── инструменты слева
$$(".tool[data-tool]").forEach(btn => btn.addEventListener("click", () => {
  $$(".tool[data-tool]").forEach(b => b.classList.remove("active"));
  btn.classList.add("active");
  state.tool = btn.dataset.tool;
}));
$("#btn-grid").addEventListener("click", () => {
  state.showGrid = !state.showGrid;
  $("#btn-grid").classList.toggle("active", state.showGrid);
  draw();
});
$("#btn-fit").addEventListener("click", fitView);
$("#btn-grid").classList.add("active");

// ─────────────────────────────────────────── вкладки
$$(".tab").forEach(tab => tab.addEventListener("click", () => {
  $$(".tab").forEach(t => t.classList.remove("active"));
  tab.classList.add("active");
  $$(".tab-page").forEach(p => p.classList.add("hidden"));
  $("#tab-" + tab.dataset.tab).classList.remove("hidden");
}));

// ─────────────────────────────────────────── модалки
function openModal(id) { $(id).classList.remove("hidden"); }
function closeModals() { $$(".modal-mask").forEach(m => m.classList.add("hidden")); }
$$("[data-close]").forEach(b => b.addEventListener("click", closeModals));
$$(".modal-mask").forEach(m => m.addEventListener("click", (e) => {
  if (e.target === m) closeModals();
}));

// ─────────────────────────────────────────── джог
$("#btn-jog").addEventListener("click", () => openModal("#modal-jog"));
$$(".jog-btn").forEach(btn => btn.addEventListener("click", async () => {
  try {
    if (btn.dataset.axis === "HOME") { await api("/api/home", "POST", {}); return; }
    const step = parseFloat(document.querySelector('input[name="jogstep"]:checked').value);
    const feed = parseFloat($("#jog-feed").value) || 3000;
    await api("/api/jog", "POST", {
      axis: btn.dataset.axis,
      distance: step * parseInt(btn.dataset.dir, 10),
      feed,
    });
  } catch (err) { toastError(err); }
}));
$("#btn-jog-stop").addEventListener("click", async () => {
  try { await api("/api/jog/cancel", "POST", {}); } catch (err) { toastError(err); }
});
$("#btn-home").addEventListener("click", async () => {
  if (!confirm("Ехать на домашние концевики? Убедитесь, что путь свободен.")) return;
  try { await api("/api/home", "POST", {}); } catch (err) { toastError(err); }
});

// ─────────────────────────────────────────── ноль
$("#btn-origin-set").addEventListener("click", async () => {
  try {
    const r = await api("/api/origin/set", "POST", {});
    pushConsole(`Ноль установлен в машинных ${r.machine_x.toFixed(2)}, ${r.machine_y.toFixed(2)}`);
    await pollStatus();
  } catch (err) { toastError(err); }
});
$("#btn-origin-goto").addEventListener("click", async () => {
  if (!confirm("Поехать в 0,0? Путь к нулю должен быть свободен.")) return;
  try { await api("/api/origin/goto", "POST", {}); } catch (err) { toastError(err); }
});

// ─────────────────────────────────────────── тестовый огонь (двойной клик)
let fireClicks = 0, fireTimer = null;
$("#btn-fire").addEventListener("click", () => {
  fireClicks++;
  if (fireClicks === 1) {
    $("#btn-fire").textContent = "🔦 Ещё раз!";
    fireTimer = setTimeout(() => {
      fireClicks = 0;
      $("#btn-fire").textContent = "🔦 Огонь";
    }, 1500);
    return;
  }
  clearTimeout(fireTimer);
  fireClicks = 0;
  $("#btn-fire").textContent = "🔦 Огонь";
  doFire();
});
async function doFire() {
  const power = Math.round((parseFloat($("#cut-power").value) || 10) / 100 * (state.status?.s_max || 1000));
  if (!confirm(`Тестовый импульс: S=${power} (≈${((power / (state.status?.s_max || 1000)) * 100).toFixed(0)}%). Материал убран из-под луча?`)) return;
  try {
    const r = await api("/api/fire", "POST", { power_s: power, duration_s: 1.5 });
    pushConsole(`Тест-огонь S=${r.power_s}, ${r.duration_s} с`);
  } catch (err) { toastError(err); }
}

// ─────────────────────────────────────────── стоп
$("#btn-stop-main").addEventListener("click", () => jobAction("cancel"));
$("#btn-cancel").addEventListener("click", () => jobAction("cancel"));
$("#btn-pause").addEventListener("click", async () => {
  const paused = $("#btn-pause").textContent.includes("Продолжить");
  await jobAction(paused ? "resume" : "pause");
});

// ─────────────────────────────────────────── G-code вкладка
$("#btn-gcode-file").addEventListener("click", () => $("#gcode-file").click());
$("#gcode-file").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  $("#gcode").value = await file.text();
  await calcBounds();
  e.target.value = "";
});
$("#btn-gcode-clear").addEventListener("click", () => {
  $("#gcode").value = "";
  $("#gcode-bounds").textContent = "Габарит не рассчитан";
  $("#gcode-bounds").className = "bounds-box muted";
  $("#gcode-warnings").classList.add("hidden");
});
$("#btn-bounds").addEventListener("click", calcBounds);

async function calcBounds() {
  const gcode = $("#gcode").value;
  if (!gcode.trim()) { pushConsole("! Пусто", "err"); return null; }
  try {
    const r = await api("/api/bounds", "POST", { gcode, filename: "" });
    const box = $("#gcode-bounds");
    if (!r.bounds) {
      box.textContent = "Нет режущих движений G1/G2/G3";
      box.className = "bounds-box muted";
      return null;
    }
    const b = r.bounds;
    const w = b.max_x - b.min_x, h = b.max_y - b.min_y;
    box.textContent = `Габарит: ${w.toFixed(1)} × ${h.toFixed(1)} мм  ` +
      `(X ${b.min_x.toFixed(1)}…${b.max_x.toFixed(1)}, Y ${b.min_y.toFixed(1)}…${b.max_y.toFixed(1)})`;
    box.className = "bounds-box";
    showWarnings(r.warnings);
    return b;
  } catch (err) { toastError(err); return null; }
}

function showWarnings(warnings) {
  const box = $("#gcode-warnings");
  if (!warnings || !warnings.length) { box.classList.add("hidden"); return; }
  box.innerHTML = warnings.map(w => `⚠ ${escapeHtml(w)}`).join("<br>");
  box.classList.remove("hidden");
}
function escapeHtml(s) {
  return s.replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// рамка — из G-code или из последнего габарита
$("#btn-frame").addEventListener("click", () => frameFromGcode());
$("#btn-frame-main").addEventListener("click", () => frameFromGcode());
async function frameFromGcode() {
  const gcode = $("#gcode").value;
  if (!gcode.trim()) { pushConsole("! Нет G-code для рамки", "err"); return; }
  try {
    const r = await api("/api/frame", "POST", { gcode, feed: 3000, power_s: 0 });
    pushConsole(`Рамка: X ${r.bounds.min_x.toFixed(1)}…${r.bounds.max_x.toFixed(1)}, ` +
                `Y ${r.bounds.min_y.toFixed(1)}…${r.bounds.max_y.toFixed(1)}`);
    showWarnings(r.warnings);
  } catch (err) { toastError(err); }
}

// рез: габарит → модалка подтверждения
$("#btn-cut").addEventListener("click", async () => {
  const gcode = $("#gcode").value;
  if (!gcode.trim()) { pushConsole("! Нет G-code", "err"); return; }
  const b = await calcBounds();
  const lines = gcode.split(/\r?\n/).filter(l => l.trim() && !l.trim().startsWith(";")).length;
  const area = state.status?.work_area;
  $("#cut-summary").innerHTML =
    `<div><b>Строк:</b> ${lines}</div>` +
    (b ? `<div><b>Габарит:</b> ${(b.max_x - b.min_x).toFixed(1)} × ${(b.max_y - b.min_y).toFixed(1)} мм</div>` : "") +
    (area ? `<div><b>Зона:</b> ${area.width} × ${area.height} мм</div>` : "") +
    `<div><b>Скорость:</b> ${$("#cut-speed").value} мм/мин · <b>Мощность:</b> ${$("#cut-power").value}%</div>` +
    `<div class="muted">Начало — от установленного нуля (0,0)</div>`;
  $("#cut-check").checked = false;
  $("#btn-cut-start").disabled = true;
  openModal("#modal-cut");
});
$("#cut-check").addEventListener("change", (e) => {
  $("#btn-cut-start").disabled = !e.target.checked;
});
$("#btn-cut-start").addEventListener("click", async () => {
  closeModals();
  try {
    const r = await api("/api/job/start", "POST", { gcode: $("#gcode").value, filename: "G-code" });
    pushConsole(`Рез запущен: ${r.job.total} строк`);
    showWarnings(r.warnings);
  } catch (err) { toastError(err); }
});

// ─────────────────────────────────────────── настройки
$("#btn-settings").addEventListener("click", async () => {
  openModal("#modal-settings");
  const body = $("#settings-body");
  if (!state.connected) { body.textContent = "Подключитесь к лазеру, чтобы прочитать $$."; return; }
  body.textContent = "Читаю $$…";
  try {
    const data = await api("/api/command", "POST", { command: "$$" });
    // $$ печатается в консоль — берём оттуда
    const lines = await api("/api/console?count=200");
    const settings = lines.lines
      .map(l => l.message.replace(/^→\s*/, "").trim())
      .filter(m => /^\$\d+=/.test(m));
    body.innerHTML = settings.length
      ? settings.map(escapeHtml).join("<br>")
      : "Настройки не пришли — смотрите консоль ниже.";
  } catch (err) {
    body.textContent = "Ошибка: " + (err.message || err);
  }
});
$("#btn-console-clear").addEventListener("click", () => {
  $("#console-out").innerHTML = "";
  delete $("#console-out").dataset.fingerprint;
});

// ─────────────────────────────────────────── старт
$("#btn-connect").addEventListener("click", toggleConnect);
$("#btn-refresh-ports").addEventListener("click", loadPorts);
loadPorts();
resizeCanvas();
fitView();
setInterval(pollStatus, 400);
setInterval(pollConsole, 2000);
// страница могла открыться, когда лазер уже подключён
api("/api/status").then(renderStatus).catch(() => {});
