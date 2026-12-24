"use strict";
const { invoke } = window.__TAURI__.core;
const { listen } = window.__TAURI__.event;

const KIND = {
  upload: "올리기", download: "내려받기", update_remote: "드라이브 것 바꾸기", update_local: "로컬 것 바꾸기",
  move_remote: "드라이브에서 옮기기", move_local: "로컬에서 옮기기", fix_name: "이름 고치기",
  delete_remote: "드라이브에서 지우기", delete_local: "로컬에서 지우기", conflict: "골라야 함",
};
const POLICY = [
  ["ask", "물어보기", "지운 파일을 따로 보여 주고, 고른 것만 반대쪽에서도 지웁니다."],
  ["mirror", "반대쪽도 지우기", "맞출 때 반대쪽에서도 지웁니다. 한꺼번에 많이 사라졌을 때는 다시 물어봅니다."],
  ["restore", "되살리기", "지우지 않고, 남아 있는 쪽에서 다시 복사합니다."],
  ["leave", "그대로 두기", "지우지도 되살리지도 않습니다. 목록에도 나오지 않습니다."],
];
const ROW = 34;

const S = {
  pairs: [], run: null, settings: {}, version: "", view: "pair", name: null,
  changes: [], rev: -1, filter: "all", find: "", closed: new Set(), picks: {}, space: {}, seenRun: 0,
};

// ── 도우미 ──────────────────────────────────────────────

const $ = (id) => document.getElementById(id);

function h(tag, props = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "class") el.className = v;
    else if (["checked", "value", "disabled", "indeterminate", "open"].includes(k)) el[k] = v;
    else el.setAttribute(k, v);
  }
  el.append(...kids.flat().filter((x) => x !== null && x !== undefined && x !== false));
  return el;
}

const num = (n) => n.toLocaleString("ko");

function size(n) {
  let u = 0;
  for (; n >= 1000 && u < 4; u++) n /= 1024;
  return `${u && n < 100 ? n.toFixed(1) : Math.round(n)} ${["B", "KB", "MB", "GB", "TB"][u]}`;
}

function span(sec) {
  sec = Math.round(sec);
  if (sec < 60) return `${sec}초`;
  if (sec < 3600) return `${Math.floor(sec / 60)}분 ${sec % 60}초`;
  return `${Math.floor(sec / 3600)}시간 ${Math.floor(sec / 60) % 60}분`;
}

function ago(ms) {
  const m = Math.floor((Date.now() - ms) / 60000);
  if (m < 1) return "방금";
  if (m < 60) return `${m}분 전`;
  if (m < 1440) return `${Math.floor(m / 60)}시간 전`;
  return `${Math.floor(m / 1440)}일 전`;
}

let toastTimer;
function toast(text) {
  $("toast").textContent = text;
  $("toast").classList.add("on");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $("toast").classList.remove("on"), 5000);
}

const errorText = (e) => (e && e.message ? e.message + (e.hint ? " " + e.hint : "") : String(e));

async function call(cmd, args) {
  try {
    return await invoke(cmd, args);
  } catch (e) {
    toast(errorText(e));
    throw e;
  }
}
const go = (f) => (...a) => Promise.resolve(f(...a)).catch((e) => console.warn(errorText(e)));

const pair = () => S.pairs.find((p) => p.name === S.name);
const todo = (p) => Object.values(p.counts).reduce((n, c) => n + c.count, 0);
const running = () => S.run && !["done", "stopped", "failed"].includes(S.run.phase);
const runHere = () => running() && S.run.pair === S.name;
const moved = (r) => Math.min(r.bytes, r.bytes_done + r.active.reduce((n, a) => n + a.bytes, 0));

function bar(value, thin) {
  return h("div", { class: thin ? "bar thin" : "bar", role: "progressbar", "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": Math.round(value * 100) },
    h("i", { style: `transform:scaleX(${value})` }));
}

// ── 고르기 ──────────────────────────────────────────────
// 기본값과 다르게 고른 것만 기억한다. 목록이 새로 바뀌어도 고른 것이 남는다.

const picks = () => (S.picks[S.name] ??= new Map());
const twoSided = (c) => ["conflict", "update_remote", "update_local"].includes(c.kind);
const choosable = (c) => !twoSided(c) || c.remote_size !== undefined;

/** 고른 상태: 보통 파일은 true/false, 양쪽이 다른 파일은 쓸 방향이나 "" */
function picked(c) {
  const p = picks().get(c.path);
  if (p && p.kind === c.kind) return p.value;
  return twoSided(c) ? "" : c.on;
}
const pick = (c, value) => picks().set(c.path, { kind: c.kind, value });
const chosen = () => S.changes.filter((c) => picked(c)).map((c) => (twoSided(c) ? { ...c, kind: picked(c) } : c));
const moveSize = (c) => (c.kind === "update_local" ? c.remote_size : c.size);
const copies = (k) => ["upload", "download", "update_remote", "update_local"].includes(k);
const deletes = (k) => k.startsWith("delete_");

// ── 왼쪽 ────────────────────────────────────────────────

function pairStatus(p) {
  if (running() && S.run.pair === p.name) return ["todo", S.run.phase === "checking" ? "마지막 확인 중" : `맞추는 중 ${Math.floor(S.run.share * 100)}%`];
  if (p.error) return ["bad", "확인하지 못함"];
  if (!p.checked_at) return ["", "처음 확인하는 중"];
  const n = todo(p);
  return n ? ["todo", `바뀐 파일 ${num(n)}개`] : ["", "모두 맞음"];
}

function drawSide() {
  $("pairs").replaceChildren(...S.pairs.map((p) => {
    const [cls, text] = pairStatus(p);
    return h("button", { class: "pair", "aria-current": S.view === "pair" && p.name === S.name, onclick: () => open(p.name) },
      h("b", { class: "cut" }, p.name), h("span", { class: cls + " num" }, text));
  }));
  $("go-history").setAttribute("aria-current", S.view === "history");
  $("go-settings").setAttribute("aria-current", S.view === "settings");
}

const open = go(async (name) => {
  Object.assign(S, { view: "pair", name, rev: -1, changes: [], filter: "all", find: "" });
  S.closed.clear();
  draw();
  await sync();
  if (!S.space[name]) await loadSpace(name);
});

async function loadSpace(name) {
  S.space[name] = await invoke("space", { name }).catch(() => undefined);
  if (S.name === name && S.view === "pair" && $("head")) drawHead();
}

/** 할 일이 바뀌었으면 목록을 다시 받는다. */
async function sync() {
  const p = pair();
  if (!p || p.rev === S.rev) return;
  const { name, rev } = p;
  const list = await call("changes", { name });
  if (S.name !== name) return;
  S.changes = list;
  S.rev = rev;
  if (S.filter !== "all" && !p.counts[S.filter]) S.filter = "all";
  if (S.view === "pair") draw();
}

// ── 폴더 화면 ───────────────────────────────────────────

function draw() {
  drawSide();
  if (S.view === "history") return drawHistory();
  if (S.view === "settings") return drawSettings();
  const p = pair();
  if (!p) return drawWelcome();
  if (runHere()) return drawRun();
  const list = h("div", { class: "list", id: "list" }, h("div", { id: "rows" }));
  list.addEventListener("scroll", () => requestAnimationFrame(drawRows));
  $("main").replaceChildren(
    h("header", { id: "head" }), h("div", { id: "notices" }),
    ...(S.changes.length ? [h("div", { class: "tools", id: "tools" }), list, h("footer", { id: "foot" })] : [h("div", { class: "empty", id: "empty" })]),
  );
  drawHead();
  drawNotices();
  if (S.changes.length) {
    drawTools();
    makeRows();
    drawRows();
    drawFoot();
  } else drawEmpty(p);
}

function headline(p) {
  if (p.error && !p.checked_at) return "확인하지 못했습니다";
  if (!p.checked_at) return "처음 확인하는 중입니다";
  const kinds = Object.keys(p.counts), n = todo(p);
  if (!n) return "모두 맞습니다";
  const what = kinds.length > 1 ? "바뀐 파일" : { upload: "올릴 파일", download: "내려받을 파일" }[kinds[0]] ?? "확인할 파일";
  return `${what} ${num(n)}개, ${size(Object.values(p.counts).reduce((s, c) => s + c.bytes, 0))}`;
}

function drawHead() {
  const p = pair();
  const sp = S.space[p.name];
  const facts = [`맞은 파일 ${num(p.same)}개`, p.checking ? "확인하는 중" : p.checked_at ? `${ago(p.checked_at)} 확인함` : null];
  if (sp?.local) facts.push(`남은 공간 로컬 ${size(sp.local[0])}`);
  if (sp?.drive?.[0]) facts.push(`드라이브 ${size(sp.drive[0])}`);
  $("head").replaceChildren(
    h("div", { class: "row" },
      h("div", { class: "grow" }, h("h1", { "aria-live": "polite", class: "num" }, headline(p)), h("p", { class: "dim num" }, facts.filter(Boolean).join(" · "))),
      h("button", { id: "refresh", disabled: p.checking, onclick: go(() => call("refresh", { name: p.name })) }, p.checking ? "확인 중" : "다시 확인"),
      h("button", { id: "pair-settings", onclick: () => pairDialog(p) }, "폴더 설정")),
    h("p", { class: "paths dim sel cut" }, `${p.local}  ↔  ${p.remote}`),
  );
}

function drawNotices() {
  const p = pair(), out = [];
  if (p.error) out.push(h("div", { class: "notice" }, h("b", { class: "bad" }, p.error.message), p.error.hint && h("p", {}, p.error.hint)));
  const r = S.run;
  if (r && !running() && r.pair === p.name && r.id !== S.seenRun) {
    const title = r.phase === "failed" ? "시작하지 못했습니다" : r.phase === "stopped" ? `멈췄습니다. 끝난 파일은 ${num(r.files_done)}개이고, 남은 것은 다시 맞추면 됩니다.`
      : `${num(r.files_done - r.failed.length)}개를 맞추고 양쪽을 다시 확인했습니다. ${span(r.seconds)} 걸렸습니다.`;
    out.push(h("div", { class: "notice", id: "result" },
      h("div", { class: "row" }, h("b", { class: "grow" }, title), h("button", { class: "plain", onclick: () => { S.seenRun = r.id; drawNotices(); } }, "닫기")),
      r.error && h("p", { class: "bad" }, errorText(r.error)),
      r.failed.length > 0 && h("p", { class: "bad" }, `${num(r.failed.length)}개는 맞추지 못했습니다.`),
      r.failed.length > 0 && h("ul", { class: "sel" }, r.failed.slice(0, 200).map((f) => h("li", {}, f.path, h("div", { class: "dim" }, errorText(f.error)))))));
  }
  if (p.mass_delete) out.push(h("div", { class: "notice" }, h("b", { class: "bad" }, "파일이 한꺼번에 많이 사라졌습니다. "), "실수로 지웠거나 폴더를 옮긴 것은 아닌지 확인해 주세요. 지우기는 자동으로 고르지 않았습니다."));
  if (p.dupes.length) out.push(h("div", { class: "notice" }, h("b", {}, `드라이브에 이름이 같은 파일이 ${num(p.dupes.length)}쌍 있습니다. `), "한 폴더에 같은 이름이 둘이면 하나만 비교합니다: ", p.dupes.slice(0, 3).join(", ")));
  $("notices").replaceChildren(...out);
}

function drawEmpty(p) {
  const kids = p.error && !p.checked_at ? [] : !p.checked_at ? [h("p", { class: "dim" }, "양쪽 폴더의 목록을 읽고 있습니다.")]
    : [h("h2", {}, "로컬과 드라이브가 같습니다"), h("p", { class: "dim" }, "폴더에 파일을 넣거나 바꾸면 여기에 바로 나타납니다. 창을 닫아도 트레이에서 계속 지켜봅니다.")];
  $("empty").replaceChildren(...kids);
}

function drawTools() {
  const p = pair();
  const chip = (key, text) => h("button", { class: "chip num", "aria-pressed": S.filter === key, onclick: () => { S.filter = key; relist(); } }, text);
  const find = h("input", { type: "search", placeholder: "파일 이름 찾기", "aria-label": "파일 이름 찾기", value: S.find, oninput: (e) => { S.find = e.target.value; relist(false); } });
  $("tools").replaceChildren(chip("all", `전체 ${num(S.changes.length)}`),
    ...Object.keys(KIND).filter((k) => p.counts[k]).map((k) => chip(k, `${KIND[k]} ${num(p.counts[k].count)}`)), find);
}

let rows = [];
function shown() {
  const q = S.find.trim().normalize("NFC").toLowerCase();
  return S.changes.filter((c) => (S.filter === "all" || c.kind === S.filter) && (!q || (c.path + "\n" + (c.to ?? "")).toLowerCase().includes(q)));
}

function makeRows() {
  const dirs = new Map();
  for (const c of shown()) {
    const dir = c.path.includes("/") ? c.path.slice(0, c.path.lastIndexOf("/")) : "";
    if (!dirs.has(dir)) dirs.set(dir, []);
    dirs.get(dir).push(c);
  }
  rows = [];
  for (const dir of [...dirs.keys()].sort((a, b) => a.localeCompare(b, "ko", { numeric: true }))) {
    const items = dirs.get(dir).sort((a, b) => a.path.localeCompare(b.path, "ko", { numeric: true }));
    rows.push({ dir, items });
    if (!S.closed.has(dir)) rows.push(...items.map((c) => ({ c })));
  }
  $("rows").style.height = rows.length * ROW + "px";
}

function relist(tools = true) {
  if (tools) drawTools();
  $("list").scrollTop = 0;
  makeRows();
  drawRows();
  drawFoot();
}

/** 보이는 줄만 그린다. 파일이 수만 개여도 느려지지 않는다. */
function drawRows() {
  const list = $("list");
  if (!list) return;
  const focus = document.activeElement?.dataset?.key;
  const from = Math.max(0, Math.floor(list.scrollTop / ROW) - 6), to = Math.min(rows.length, from + Math.ceil(list.clientHeight / ROW) + 12);
  $("rows").replaceChildren(...rows.slice(from, to).map((r, i) => (r.c ? fileRow(r.c, from + i) : folderRow(r, from + i))));
  if (focus) $("rows").querySelector(`[data-key="${CSS.escape(focus)}"]`)?.focus({ preventScroll: true });
}

const again = () => { drawRows(); drawFoot(); };
const top_ = (i) => `top:${i * ROW}px`;

function folderRow({ dir, items }, i) {
  const can = items.filter((c) => !twoSided(c)), on = can.filter(picked).length;
  const closed = S.closed.has(dir), label = dir || "맨 위 폴더";
  return h("div", { class: "item folder", style: top_(i) },
    h("input", { type: "checkbox", "data-key": "d:" + dir, "aria-label": `${label} 모두 고르기`, checked: can.length > 0 && on === can.length, indeterminate: on > 0 && on < can.length, disabled: !can.length,
      onchange: (e) => { can.forEach((c) => pick(c, e.target.checked)); again(); } }),
    h("button", { class: "name cut", "data-key": "o:" + dir, "aria-expanded": !closed, title: label, onclick: () => { closed ? S.closed.delete(dir) : S.closed.add(dir); makeRows(); again(); } }, (closed ? "▸ " : "▾ ") + label),
    h("span", { class: "note num" }, `${num(items.length)}개`),
    h("span", { class: "size" }, size(items.reduce((n, c) => n + c.size, 0))), h("span"));
}

function fileRow(c, i) {
  const name = c.path.slice(c.path.lastIndexOf("/") + 1);
  const to = c.to && (c.kind.startsWith("move_") ? c.to : c.to.slice(c.to.lastIndexOf("/") + 1));
  const value = picked(c);
  const box = twoSided(c) ? h("span")
    : h("input", { type: "checkbox", "data-key": c.path, "aria-label": `${name} ${KIND[c.kind]}`, checked: value, onchange: (e) => { pick(c, e.target.checked); again(); } });
  const what = !twoSided(c) ? h("span", { class: `k-${c.kind} cut` }, KIND[c.kind])
    : h("select", { "data-key": c.path, "aria-label": `${name} 어느 쪽을 쓸지`, disabled: !choosable(c), onchange: (e) => { pick(c, e.target.value); again(); } },
      [["", "그대로 두기"], ["update_remote", `로컬 것 쓰기 (${size(c.size)})`], ["update_local", `드라이브 것 쓰기 (${size(c.remote_size ?? 0)})`]]
        .map(([v, t]) => { const o = h("option", { value: v }, t); o.selected = v === value; return o; }));
  return h("div", { class: "item", style: top_(i), title: c.path + (c.to ? `\n→ ${c.to}` : "") + (c.note ? `\n${c.note}` : ""),
    ondblclick: go(() => call("reveal", { name: S.name, path: c.path, drive: ["download", "delete_remote", "move_remote"].includes(c.kind) })) },
    box, h("span", { class: "name cut" }, to ? `${name} → ${to}` : name), h("span", { class: "note cut" }, c.note), h("span", { class: "size" }, size(c.size)), what);
}

function drawFoot() {
  const list = chosen(), kinds = {};
  for (const c of list) kinds[c.kind] = (kinds[c.kind] ?? 0) + 1;
  const bytes = list.filter((c) => copies(c.kind)).reduce((n, c) => n + moveSize(c), 0);
  const all = shown().filter((c) => !twoSided(c)), every = all.length > 0 && all.every(picked);
  $("foot").replaceChildren(
    h("button", { onclick: () => { all.forEach((c) => pick(c, !every)); again(); }, disabled: !all.length }, every ? "모두 빼기" : "모두 고르기"),
    h("p", { class: "grow num dim cut", id: "summary" }, list.length ? `${Object.entries(kinds).map(([k, n]) => `${KIND[k]} ${num(n)}`).join(", ")}${bytes ? ` · ${size(bytes)}` : ""}` : "맞출 파일을 골라 주세요"),
    h("button", { class: "main num", id: "start", disabled: !list.length, onclick: go(start) }, list.length ? `${num(list.length)}개 맞추기` : "맞추기"));
}

async function start() {
  const p = pair(), list = chosen();
  const gone = list.filter((c) => deletes(c.kind)).length, over = list.filter((c) => c.kind.startsWith("update_")).length;
  if (gone && (p.on_delete !== "mirror" || p.mass_delete) || over) {
    const lines = [gone && `${num(gone)}개를 휴지통으로 보냅니다.`, over && `${num(over)}개를 고른 쪽 내용으로 바꿉니다. 로컬의 예전 파일은 휴지통에, 드라이브의 예전 내용은 버전 기록에 남습니다.`].filter(Boolean);
    if (!(await ask("지우거나 바꾸는 파일이 있습니다", lines, "맞추기", true))) return;
  }
  const busy = running();
  await call("start", { name: p.name, changes: list });
  if (busy) toast("지금 하는 작업이 끝나면 시작합니다.");
}

// ── 진행 중 ─────────────────────────────────────────────

function drawRun() {
  const r = S.run, main = $("main");
  if (!$("run-title")) {
    main.replaceChildren(
      h("header", {}, h("div", { class: "row" }, h("h1", { class: "grow num", id: "run-title" }), h("button", { id: "stop", onclick: go(() => call("stop")) }, "멈추기"))),
      h("div", { class: "run", id: "run" }), h("div", { class: "run-files", id: "run-files" }));
  }
  $("run-title").textContent = { preparing: "준비하는 중입니다", checking: "양쪽을 다시 확인하는 중입니다", stopping: "멈추는 중입니다" }[r.phase] ?? `맞추는 중 ${Math.floor(r.share * 100)}%`;
  $("stop").disabled = r.phase === "stopping" || r.phase === "checking";
  const facts = [`${num(r.files_done)} / ${num(r.files)}개`, r.bytes && `${size(moved(r))} / ${size(r.bytes)}`, r.speed > 0 && `초당 ${size(r.speed)}`,
    r.phase === "working" && r.seconds > 3 && r.share > 0.005 && `약 ${span((r.seconds * (1 - r.share)) / r.share)} 남음`, r.waiting && `대기 ${r.waiting}`];
  $("run").replaceChildren(bar(r.share), h("p", { class: "num", id: "run-facts" }, facts.filter(Boolean).join(" · ")), ...(r.failed.length ? [h("p", { class: "bad" }, `맞추지 못함 ${num(r.failed.length)}개`)] : []));
  const line = (f) => h("div", { class: "done" }, h("span", { class: `k-${f.kind}` }, KIND[f.kind]), h("span", { class: "cut grow", title: f.path }, f.path), h("span", { class: "dim num" }, size(f.size)));
  $("run-files").replaceChildren(
    ...r.active.map((a) => h("div", { class: "moving" },
      h("div", { class: "row" }, h("span", { class: `k-${a.kind}` }, KIND[a.kind]), h("span", { class: "cut grow", title: a.path }, a.path), h("span", { class: "num dim" }, `${size(a.bytes)} / ${size(a.size)}${a.speed ? ` · 초당 ${size(a.speed)}` : ""}`)),
      bar(a.size ? a.bytes / a.size : 0, true))),
    ...(r.recent.length ? [h("h2", {}, "방금 끝난 파일"), ...r.recent.map(line)] : []));
}

// ── 기록과 설정 ─────────────────────────────────────────

const drawHistory = go(async () => {
  const list = await call("history");
  if (S.view !== "history") return;
  const sum = (r) => [r.copied_to_b && `${r.label_b}로 ${num(r.copied_to_b)}개 (${size(r.bytes_to_b ?? 0)})`, r.copied_to_a && `${r.label_a}로 ${num(r.copied_to_a)}개 (${size(r.bytes_to_a ?? 0)})`,
    r.renamed?.length && `이름 고침 ${r.renamed.length}개`, r.moved && `옮김 ${r.moved}개`, r.trashed && `휴지통 ${r.trashed}개`].filter(Boolean).join(", ") || "바뀐 것 없음";
  const state = (r) => (r.errors?.length ? h("span", { class: "bad" }, `오류 ${r.errors.length}`) : h("span", { class: "dim" }, r.stopped ? "멈춤" : "끝남"));
  $("main").replaceChildren(h("div", { class: "page" }, h("h1", {}, "작업 기록"),
    ...(list.length ? list.map((r) => {
      const d = h("details", {}, h("summary", { class: "num" }, h("span", { class: "dim" }, String(r.time).replace("T", " ").slice(0, 16)), h("span", { class: "cut" }, r.target), h("span", { class: "cut" }, sum(r)), state(r)));
      d.addEventListener("toggle", () => d.children.length === 1 && d.append(h("div", { class: "sel" }, h("p", { class: "dim" }, `${r.a}  ↔  ${r.b}, ${span(r.seconds ?? 0)} 걸림`),
        ...(r.errors ?? []).map((e) => h("p", { class: "bad" }, String(e))),
        ...(r.files ?? []).filter((f) => !f.error).slice(0, 300).map((f) => h("p", {}, `${KIND[f.kind]}  ${f.path}`)),
        (r.files ?? []).length > 300 && h("p", { class: "dim" }, `그 밖에 ${num(r.files.length - 300)}개`))), { once: true });
      return d;
    }) : [h("p", { class: "dim" }, "아직 맞춘 적이 없습니다.")])));
});

function drawSettings() {
  const minutes = h("select", { id: "minutes" }, [1, 5, 15, 30, 60].map((m) => h("option", { value: m }, m === 60 ? "1시간마다" : `${m}분마다`)));
  const transfers = h("select", { id: "transfers" }, [1, 2, 4, 8].map((n) => h("option", { value: n }, `${n}개`)));
  minutes.value = S.settings.check_minutes;
  transfers.value = S.settings.transfers;
  const save = go(async () => {
    Object.assign(S.settings, { check_minutes: +minutes.value, transfers: +transfers.value });
    await call("set_options", { checkMinutes: +minutes.value, transfers: +transfers.value });
    toast("저장했습니다.");
  });
  minutes.onchange = transfers.onchange = save;
  $("main").replaceChildren(h("div", { class: "page" }, h("h1", {}, "설정"),
    h("div", { class: "field" }, h("label", { for: "minutes" }, "드라이브 확인"), h("div", {}, minutes), h("p", { class: "dim" }, "로컬 폴더는 바뀌는 즉시 알아챕니다. 드라이브는 이 간격으로 확인합니다.")),
    h("div", { class: "field" }, h("label", { for: "transfers" }, "동시에 복사할 파일"), h("div", {}, transfers), h("p", { class: "dim" }, "큰 영상은 적게, 작은 사진은 많이 두면 빠릅니다.")),
    h("p", { class: "dim" }, `rcm ${S.version}`)));
}

function drawWelcome() {
  $("main").replaceChildren(h("div", { class: "empty" }, h("h2", {}, "맞출 폴더를 추가해 주세요"), h("p", { class: "dim" }, "로컬 폴더 하나와 드라이브 폴더 하나를 짝지으면 무엇이 다른지 보여 줍니다."),
    h("button", { class: "main", onclick: () => pairDialog() }, "폴더 추가")));
}

// ── 대화 상자 ───────────────────────────────────────────

function ask(title, lines, ok, danger) {
  return new Promise((done) => {
    const d = $("dialog");
    d.replaceChildren(h("h2", {}, title), ...lines.map((l) => h("p", {}, l)),
      h("div", { class: "actions" }, h("button", { onclick: () => d.close() }, "취소"), h("button", { id: "ok", class: danger ? "main danger" : "main", onclick: () => d.close("ok") }, ok)));
    d.returnValue = "";
    d.onclose = () => done(d.returnValue === "ok");
    d.showModal();
  });
}

function pairDialog(p) {
  const d = $("dialog");
  let local = p?.local ?? "", remote = p?.remote ?? "";
  const name = h("input", { type: "text", id: "f-name", value: p?.name ?? "", disabled: !!p });
  const localText = h("span", { class: "grow cut sel" }), remoteText = h("span", { class: "grow cut sel" }), folders = h("div", { class: "folders" });
  const show = () => { localText.textContent = local || "아직 고르지 않았습니다"; remoteText.textContent = remote || "아래에서 골라 주세요"; };
  const browse = go(async (at) => {
    remote = at;
    show();
    folders.replaceChildren(h("p", { class: "dim" }, "읽는 중"));
    const list = await call(at ? "folders" : "remotes", { fs: at });
    if (remote !== at) return;
    const up = at.endsWith(":") ? "" : at.includes("/") ? at.slice(0, at.lastIndexOf("/")) : at.slice(0, at.indexOf(":") + 1);
    folders.replaceChildren(...(at ? [h("button", { class: "dim", onclick: () => browse(up) }, "위로")] : []),
      ...list.map((n) => h("button", { onclick: () => browse(!at ? n : at.endsWith(":") ? at + n : `${at}/${n}`) }, n)));
  });
  const policy = POLICY.map(([v, t, s]) => h("label", { class: "choice" }, h("input", { type: "radio", name: "policy", value: v, checked: v === (p?.on_delete ?? "ask") }), h("span", {}, t, h("small", {}, s))));
  const save = go(async () => {
    const n = name.value.trim(), value = d.querySelector("[name=policy]:checked").value;
    if (!p && S.pairs.some((x) => x.name === n)) return toast("같은 이름이 이미 있습니다.");
    if (!p || local !== p.local || remote !== p.remote) await call("save_pair", { name: n, local, remote });
    if (value !== (p?.on_delete ?? "ask")) await call("set_policy", { name: n, policy: value });
    delete S.space[n];
    d.close();
    await open(n);
  });
  d.replaceChildren(h("h2", {}, p ? "폴더 설정" : "폴더 추가"),
    h("div", { class: "field" }, h("label", {}, "로컬 폴더"), h("div", { class: "row" }, localText, h("button", { onclick: go(async () => {
      const got = await call("pick_folder");
      if (!got) return;
      local = got;
      if (!name.value) name.value = got.split("\\").filter(Boolean).pop().replace(/[^\p{L}\p{N}_.-]+/gu, "-");
      show();
    }) }, "고르기"))),
    h("div", { class: "field" }, h("label", {}, "드라이브 폴더"), h("div", { class: "row" }, remoteText, p && h("button", { onclick: (e) => { e.target.remove(); folders.hidden = false; browse(remote); } }, "바꾸기")), folders),
    h("div", { class: "field" }, h("label", { for: "f-name" }, "이름"), name),
    h("div", { class: "field" }, h("label", {}, "한쪽에서 지운 파일"), h("div", {}, policy)),
    h("div", { class: "actions" },
      p && h("button", { class: "plain bad", style: "margin-right:auto", onclick: go(async () => {
        if (!(await ask(`${p.name}을(를) 목록에서 뺄까요?`, ["설정만 지웁니다. 로컬과 드라이브의 파일은 그대로입니다."], "목록에서 빼기", true))) return;
        await call("remove_pair", { name: p.name });
        S.name = S.pairs.find((x) => x.name !== p.name)?.name ?? null;
        S.name ? open(S.name) : draw();
      }) }, "목록에서 빼기"),
      h("button", { onclick: () => d.close() }, "취소"), h("button", { class: "main", id: "save", onclick: save }, "저장")));
  d.onclose = null;
  show();
  if (p) folders.hidden = true; else browse("");
  d.showModal();
}

// ── 시작 ────────────────────────────────────────────────

let frame = 0;
function onRun(r) {
  if (r.phase === "done") S.picks[r.pair]?.clear(); // 멈췄거나 실패했으면 고른 것을 남긴다.
  const was = runHere(), fresh = !S.run || S.run.id !== r.id;
  S.run = r;
  if (fresh && S.view === "pair" && runHere()) return draw();
  if (was && !runHere() && S.view === "pair") {
    draw();
    return loadSpace(S.name);
  }
  if (frame) return;
  frame = requestAnimationFrame(() => {
    frame = 0;
    drawSide();
    if (S.view === "pair" && runHere()) drawRun();
  });
}

function onPairs(list) {
  S.pairs = list;
  if (!pair()) S.name = list[0]?.name ?? null;
  drawSide();
  if (S.view !== "pair" || runHere()) return;
  if (!$("head") || !pair()) draw();
  else {
    drawHead();
    drawNotices();
    if (!S.changes.length) drawEmpty(pair());
  }
  go(sync)();
}

$("add").onclick = () => pairDialog();
$("go-history").onclick = () => { S.view = "history"; draw(); };
$("go-settings").onclick = () => { S.view = "settings"; draw(); };
setInterval(() => S.view === "pair" && $("head") && pair() && drawHead(), 30000);
addEventListener("resize", drawRows);

go(async () => {
  await listen("pairs", (e) => onPairs(e.payload));
  await listen("run", (e) => onRun(e.payload));
  try {
    Object.assign(S, await invoke("load"));
  } catch (e) {
    $("main").replaceChildren(h("div", { class: "empty" }, h("h2", {}, "앱을 시작하지 못했습니다"), h("p", { class: "sel" }, errorText(e))));
    return;
  }
  if (S.pairs.length) await open(S.pairs[0].name);
  else draw();
})();
