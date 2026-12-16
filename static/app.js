const tg = window.Telegram && window.Telegram.WebApp;
if (tg) { tg.ready(); tg.expand(); }
const H = { "X-Init-Data": tg ? tg.initData : "" };
const $ = id => document.getElementById(id);
let peer = null, poll = null, me_oauth = "";

async function api(path, opts = {}) {
  const res = await fetch(path, Object.assign({}, opts, {
    headers: Object.assign({}, H, opts.headers || {})
  }));
  if (res.status === 401 && path !== "/api/me") { show("auth"); throw new Error("unauthorized"); }
  return res;
}

function show(id) {
  document.querySelectorAll(".screen").forEach(s => s.classList.add("hidden"));
  $(id).classList.remove("hidden");
}

function esc(s) {
  const d = document.createElement("div");
  d.textContent = s || "";
  return d.innerHTML;
}

async function init() {
  const me = await (await api("/api/me")).json();
  me_oauth = me.oauth_url || "";
  if (me.linked) loadDialogs();
  else show("auth");
}

async function bind() {
  $("auth-error").textContent = "";
  const token = $("token-input").value.trim();
  if (!token) { $("auth-error").textContent = "Вставь токен"; return; }
  const r = await api("/api/auth", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ token })
  });
  const j = await r.json();
  if (!r.ok) { $("auth-error").textContent = j.error || "Ошибка"; return; }
  loadDialogs();
}

async function loadDialogs() {
  const r = await api("/api/dialogs");
  if (!r.ok) { show("auth"); return; }
  const j = await r.json();
  const list = $("dialog-list");
  list.innerHTML = "";
  (j.dialogs || []).forEach(d => {
    const b = document.createElement("button");
    b.className = "dialog";
    b.innerHTML = "<span>" + esc(d.name) + "</span><small>" + esc(d.last) + "</small>";
    b.onclick = () => openChat(d.peer, d.name);
    list.appendChild(b);
  });
  if (!(j.dialogs || []).length) list.innerHTML = "<p class='sub'>Диалогов нет</p>";
  show("dialogs");
}

async function openChat(p, t) {
  peer = p;
  $("chat-title").textContent = t;
  show("chat");
  await refresh();
  if (poll) clearInterval(poll);
  poll = setInterval(refresh, 3000);
}

async function refresh() {
  if (!peer) return;
  const r = await api("/api/history?peer=" + peer);
  if (!r.ok) return;
  const j = await r.json();
  const box = $("messages");
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  box.innerHTML = "";
  (j.messages || []).forEach(m => {
    const row = document.createElement("div");
    row.className = "msg " + (m.out ? "me" : "");
    let html = m.name ? "<div class='who'>" + esc(m.name) + "</div>" : "";
    (m.attachments || []).forEach(a => {
      if (a.type === "photo") html += "<img src='" + a.url + "'>";
      else if (a.type === "voice") html += "<audio controls src='" + a.url + "'></audio>";
      else if (a.type === "doc") html += "<a href='" + a.url + "'>📎 " + esc(a.name) + "</a>";
    });
    if (m.text) html += "<div class='text'>" + esc(m.text) + "</div>";
    row.innerHTML = html;
    box.appendChild(row);
  });
  if (atBottom) box.scrollTop = box.scrollHeight;
}

async function send() {
  const inp = $("msg-input");
  const text = inp.value.trim();
  if (!text || !peer) return;
  inp.value = "";
  await api("/api/send", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ peer, text })
  });
  refresh();
}

$("file-input").addEventListener("change", async e => {
  const f = e.target.files[0];
  if (!f || !peer) return;
  const fd = new FormData();
  fd.append("peer", peer);
  fd.append("photo", f);
  await api("/api/send_photo", { method: "POST", body: fd });
  e.target.value = "";
  refresh();
});

$("oauth-btn").onclick = e => {
  e.preventDefault();
  if (!me_oauth) { alert("Сервер не отдал ссылку авторизации"); return; }
  window.open(me_oauth, "_blank");
};
$("bind-btn").onclick = bind;
$("send-btn").onclick = send;
$("msg-input").addEventListener("keydown", e => { if (e.key === "Enter") send(); });
$("back-btn").onclick = () => { peer = null; if (poll) clearInterval(poll); loadDialogs(); };
$("unlink-btn").onclick = async () => { await api("/api/unlink", { method: "POST" }); show("auth"); };

init();
