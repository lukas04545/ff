// The playground bot's website: its modules and their settings, through the RCE bot's panel API (same login).
"use strict";

const $ = (sel) => document.querySelector(sel);
const PANEL = document.body.dataset.panel || "";
const OBJECT_LISTS = new Set(["shop", "entries", "quiz_questions", "timed_messages"]);
let modules = [];
let lists = null;            // channels and roles of the bot's Discord servers (null = not loaded / unavailable)
let current = "";

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "checked" || k === "disabled" || k === "selected" || k === "multiple") el[k] = !!v;
    else if (k === "value") el.value = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined) el.append(c);
  return el;
}

function toast(text, bad = false) {
  const t = h("div", { class: `toast${bad ? " bad" : ""}`, text });
  $("#toasts").append(t);
  setTimeout(() => t.remove(), bad ? 6000 : 3000);
}

async function api(path, body) {
  const opts = { method: body === undefined ? "GET" : "POST", credentials: "same-origin",
    headers: { "X-Requested-With": "rce-web" } };
  if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  const res = await fetch(path, opts);
  let data = {};
  try { data = await res.json(); } catch { /* empty */ }
  if (res.status === 401 && path !== "/api/login") { showLogin(); throw new Error("Not logged in"); }
  if (!res.ok) { const e = new Error(data.error || `HTTP ${res.status}`); e.data = data; throw e; }
  return data;
}

function show(id) {
  for (const s of ["#login", "#offline", "#app"]) $(s).classList.toggle("hidden", s !== id);
}

// ------------------------------------------------------------ login (the control panel's)

function showLogin() {
  show("#login");
  $("#who").classList.add("hidden");
  $("#logout").classList.add("hidden");
  $("#conn").textContent = "Signed out";
  $("#conn").className = "pill";
  $("#login-user").focus();
}

$("#login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("#login-err").textContent = "";
  try {
    await api("/api/login", { username: $("#login-user").value.trim(), password: $("#login-pass").value,
      code: $("#login-code").value.trim() });
    $("#login-pass").value = "";
    $("#login-code").value = "";
    await start();
  } catch (e) {
    $("#login-err").textContent = e.message;
    if (e.data?.need_2fa) { $("#login-code-row").classList.remove("hidden"); $("#login-code").focus(); }
  }
});

$("#logout").addEventListener("click", async () => {
  try { await api("/api/logout", {}); } catch { /* signed out anyway */ }
  showLogin();
});
$("#retry").addEventListener("click", () => start());

// ------------------------------------------------------------ modules

async function start() {
  let me;
  try { me = await api("/api/me"); } catch { return; }
  $("#who").textContent = `${me.user} · ${me.role === "owner" ? "Owner" : "Admin"}`;
  $("#who").classList.remove("hidden");
  $("#logout").classList.remove("hidden");
  await load();
}

async function load() {
  let data;
  try { data = await api("/api/playground"); } catch (e) {
    if (e.message !== "Not logged in") { setConn(false, e.message); show("#offline"); }
    return;
  }
  if (!data.connected) { setConn(false); show("#offline"); return; }
  modules = data.modules || [];
  setConn(true);
  $("#bot-name").textContent = data.bot ? `${data.bot} · modules & settings` : "Modules & settings";
  show("#app");
  renderList();
  if (!current && location.hash.length > 1) current = decodeURIComponent(location.hash.slice(1));
  if (current && modules.some((m) => m.name === current)) renderModule(current);
  if (lists === null) {
    api("/api/playground/discord").then((d) => { lists = d.guilds || []; if (current) renderModule(current); })
      .catch(() => { lists = []; });
  }
}

function setConn(ok, why = "") {
  $("#conn").textContent = ok ? "● Connected" : "● Not connected";
  $("#conn").className = `pill ${ok ? "on" : "off"}`;
  $("#conn").title = why;
}

const pretty = (name) => name.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());

function renderList() {
  const q = $("#search").value.trim().toLowerCase();
  const on = modules.filter((m) => m.enabled).length;
  $("#counts").textContent = `${on} of ${modules.length} modules on`;
  $("#modules").replaceChildren(...modules
    .filter((m) => !q || m.name.includes(q) || (m.description || "").toLowerCase().includes(q))
    .map((m) => h("li", { class: m.name === current ? "active" : "", onclick: (ev) => {
      if (ev.target.closest(".switch")) return;
      renderModule(m.name);
    } },
    h("span", { class: `dot ${m.loaded ? "on" : (m.enabled ? "fail" : "")}`,
      title: m.loaded ? "Running" : (m.enabled ? "On, but it failed to load" : "Off") }),
    h("span", { class: "name" }, pretty(m.name), h("small", { text: m.description || "" })),
    toggle(m))));
}
$("#search").addEventListener("input", renderList);

function toggle(m) {
  const input = h("input", { type: "checkbox", checked: m.enabled, disabled: m.always_on,
    title: m.always_on ? "Always on" : "", onchange: async () => {
      input.disabled = true;
      try {
        const r = await api(`/api/playground/modules/${m.name}/toggle`, { enabled: input.checked });
        m.enabled = r.enabled;
        m.loaded = r.loaded;
        toast(r.ok ? `${pretty(m.name)} is now ${r.enabled ? "on" : "off"}.`
          : `${pretty(m.name)} failed to load – see the playground bot's log.`, !r.ok);
      } catch (e) { input.checked = !input.checked; toast(e.message, true); }
      input.disabled = m.always_on;
      renderList();
      if (current === m.name) renderModule(m.name);
    } });
  return h("label", { class: "switch" }, input, h("span"));
}

// ------------------------------------------------------------ one module's settings

function channelOptions(kind) {
  const many = (lists || []).length > 1;
  const icon = { voice: "🔊 ", stage_voice: "🎙 ", category: "📁 ", forum: "💬 ", news: "📢 " };
  const out = [];
  for (const g of lists || []) {
    const items = kind === "role" ? g.roles : g.channels;
    for (const it of items) {
      const prefix = kind === "role" ? "@" : (icon[it.type] || "# ");
      out.push({ id: it.id, label: `${prefix}${it.name}${many ? ` (${g.name})` : ""}` });
    }
  }
  return out;
}

function pickerKind(key) {
  if (/user/.test(key)) return "";
  if (/role/.test(key)) return "role";
  if (/channel|category/.test(key)) return "channel";
  return "";
}

const isIdList = (key) => key.endsWith("_ids");
const isTextList = (key, def, val) => Array.isArray(def) && !OBJECT_LISTS.has(key) && !isIdList(key)
  && [...def, ...(Array.isArray(val) ? val : [])].every((x) => typeof x === "string");

// An editor for one setting: [element, read() -> value to send]
function editor(key, def, val) {
  const kind = pickerKind(key);
  if (typeof def === "boolean") {
    const input = h("input", { type: "checkbox", checked: !!val });
    return [h("label", { class: "switch" }, input, h("span")), () => input.checked];
  }
  if (typeof def === "number" && kind && lists && lists.length) {
    const opts = channelOptions(kind);
    const cur = String(val ?? 0);
    const sel = h("select", {}, h("option", { value: "0", text: "— none —" }),
      opts.map((o) => h("option", { value: o.id, text: o.label, selected: o.id === cur })));
    if (cur !== "0" && !opts.some((o) => o.id === cur)) sel.append(h("option", { value: cur, text: `ID ${cur} (not found)`, selected: true }));
    return [sel, () => sel.value];
  }
  if (typeof def === "number") {
    const input = h("input", { type: "text", inputmode: "decimal", value: String(val ?? "") });
    return [input, () => {
      const t = input.value.trim();
      if (/^\d{15,21}$/.test(t)) return t;                     // a Discord ID – stays text, the bot converts it
      const n = Number(t);
      if (t === "" || Number.isNaN(n)) throw new Error(`${key}: enter a number`);
      return n;
    }];
  }
  if (isIdList(key) && kind && lists && lists.length) {
    const chosen = new Set((val || []).map(String));
    const opts = channelOptions(kind);
    const boxes = opts.map((o) => h("input", { type: "checkbox", value: o.id, checked: chosen.has(o.id) }));
    const unknown = [...chosen].filter((id) => !opts.some((o) => o.id === id));
    const extra = unknown.map((id) => h("input", { type: "checkbox", value: id, checked: true }));
    const wrap = h("div", { class: "checks" },
      opts.map((o, i) => h("label", {}, boxes[i], o.label)),
      unknown.map((id, i) => h("label", {}, extra[i], `ID ${id}`)));
    if (!opts.length) wrap.append(h("span", { class: "muted", text: "Nothing to pick" }));
    return [wrap, () => [...boxes, ...extra].filter((b) => b.checked).map((b) => b.value)];
  }
  if (isIdList(key)) {
    const input = h("input", { type: "text", value: (val || []).join(", "), placeholder: "IDs, separated by commas" });
    return [input, () => input.value.split(/[\s,;]+/).map((x) => x.trim()).filter(Boolean)];
  }
  if (isTextList(key, def, val)) {
    const ta = h("textarea", { class: "lines", placeholder: "One per line" });
    ta.value = (val || []).join("\n");
    return [ta, () => ta.value.split("\n").map((x) => x.trim()).filter(Boolean)];
  }
  if (typeof def === "string") {
    const long = (val || "").length > 60 || /\n/.test(val || "") || /message|text|template|description/.test(key);
    const el = long ? h("textarea", { class: "lines" }) : h("input", { type: "text" });
    el.value = val ?? "";
    return [el, () => el.value];
  }
  const ta = h("textarea", { spellcheck: "false" });                 // lists of objects, dicts: JSON
  ta.value = JSON.stringify(val ?? def, null, 2);
  return [ta, () => {
    try { return JSON.parse(ta.value); } catch { throw new Error(`${key}: that isn't valid JSON`); }
  }];
}

function describe(key, def) {
  const kind = pickerKind(key);
  if (kind && (typeof def === "number" || isIdList(key))) return isIdList(key) ? `${kind}s` : kind;
  if (isIdList(key)) return "IDs";
  if (Array.isArray(def)) return "list";
  if (def === null) return "value";
  if (typeof def === "object") return "JSON object";
  if (typeof def === "boolean") return "on / off";
  return typeof def === "number" ? "number" : "text";
}

function renderModule(name) {
  const m = modules.find((x) => x.name === name);
  if (!m) return;
  current = name;
  if (location.hash.slice(1) !== name) history.replaceState(null, "", `#${name}`);
  renderList();
  const fields = Object.entries(m.defaults || {}).map(([key, def]) => {
    const val = (m.settings || {})[key];
    const [el, read] = editor(key, def, val);
    const saved = h("span", { class: "saved" });
    const save = h("button", { class: "small primary", type: "button", text: "Save", onclick: async () => {
      let value;
      try { value = read(); } catch (e) { toast(e.message, true); return; }
      save.disabled = true;
      try {
        const r = await api(`/api/playground/modules/${m.name}/set`, { key, value });
        m.settings[key] = r.value;
        saved.textContent = "✓ saved";
        setTimeout(() => { saved.textContent = ""; }, 2500);
      } catch (e) { toast(e.message, true); }
      save.disabled = false;
    } });
    const reset = h("button", { class: "small", type: "button", text: "Default", title: "Back to the default value",
      onclick: async () => {
        if (!confirm(`Reset ${key} to its default?`)) return;
        try {
          const r = await api(`/api/playground/modules/${m.name}/set`, { key, value: def });
          m.settings[key] = r.value;
          renderModule(m.name);
          toast(`${key} reset.`);
        } catch (e) { toast(e.message, true); }
      } });
    return h("div", { class: "field" },
      h("div", { class: "key" }, pretty(key), h("small", { text: `${key} · ${describe(key, def)}` })),
      h("div", {}, el),
      h("div", { class: "actions" }, save, reset, saved));
  });
  const state = m.loaded ? "Running" : (m.enabled ? "On, but it failed to load" : "Off – settings are kept");
  $("#detail").replaceChildren(
    h("div", { class: "card" },
      h("div", { class: "mod-head" },
        h("div", {}, h("h2", { text: pretty(m.name) }), h("p", { class: "muted", text: m.description || "" })),
        h("div", { class: "actions" }, h("span", { class: `pill ${m.loaded ? "on" : "off"}`, text: state }), toggle(m)))),
    h("div", { class: "card" }, fields.length ? fields
      : h("p", { class: "muted", text: "This module has no settings – just switch it on or off." })));
}

window.addEventListener("hashchange", () => {
  const name = decodeURIComponent(location.hash.slice(1));
  if (name && name !== current) renderModule(name);
});

start();
