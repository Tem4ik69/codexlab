(function () {
  "use strict";
  var KIND = {say: ["", "--line"], propose: ["предлагает", "--propose"], agree: ["согласен", "--agree"], object: ["возражает", "--object"],
    vote: ["голос", "--brand"], decision: ["решение", "--decision"], task: ["задача", "--task"], done: ["выполнено", "--agree"],
    review: ["ревью", "--review"], lesson: ["урок", "--lesson"], system: ["", "--line"]};
  var STANCE = {agree: ["за", "--agree"], object: ["против", "--object"], propose: ["доработка", "--propose"]};
  var CHANNELS = ["все", "брифинг", "исследование", "спор", "задачи", "производство", "ревью", "ретро", "общий"];
  var HUES = ["#6D5BFF", "#FF6FB1", "#13A26B", "#F97316", "#0EA5E9", "#E5A50A", "#9B5DE5", "#E5484D", "#14B8A6", "#8B5CF6"];
  var token = (location.pathname.match(/^\/studio\/p\/([A-Za-z0-9_-]+)/) || [])[1] || "";
  var publicMode = !!token;
  // Пароль в браузере не хранится: вход выдаёт куки сессии HttpOnly (её не прочтёт ни один скрипт страницы).
  // Пароль из прежней версии страницы, если остался в sessionStorage, — стираем.
  try { sessionStorage.removeItem("council-pwd"); } catch (e) {}
  var loggedIn = false;
  var state = {agents: {}, agentList: [], after: 0, channel: "все", agent: "", project: "", messages: [], tasks: [], projects: [], lessons: []};
  var $ = function (id) { return document.getElementById(id); };

  function el(tag, cls, text) { var n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }
  function hue(id) { var h = 0; for (var i = 0; i < id.length; i++) h = (h * 31 + id.charCodeAt(i)) % HUES.length; return HUES[h]; }
  function time(iso) { try { return new Date(iso).toLocaleTimeString("ru-RU", {hour: "2-digit", minute: "2-digit"}); } catch (e) { return ""; } }

  function api(path) {
    return fetch(path, {credentials: "same-origin", cache: "no-store"}).then(function (r) {
      if (r.status === 401 || r.status === 403) {
        showLogin(r.status === 403 ? "На сервере не задан ADMIN_PASSWORD." : (loggedIn ? "Сессия закончилась — войдите снова." : ""));
        loggedIn = false; throw new Error("auth");
      }
      if (!r.ok) throw new Error(String(r.status));
      return r.json();
    });
  }
  function showLogin(msg) { $("login").hidden = false; $("login-err").textContent = msg || ""; $("pwd").focus(); }
  $("login-form").addEventListener("submit", function (e) {
    e.preventDefault();
    var password = $("pwd").value;
    fetch("/api/council/login", {method: "POST", credentials: "same-origin", cache: "no-store",
      headers: {Authorization: "Bearer " + encodeURIComponent(password)}}).then(function (r) {
      $("pwd").value = "";
      if (r.ok) { loggedIn = true; $("login").hidden = true; return loadState().then(function () { tick(true); }); }
      showLogin(r.status === 403 ? "На сервере не задан ADMIN_PASSWORD." : r.status === 429 ? "Слишком много попыток. Подождите и попробуйте позже." : "Пароль не подошёл.");
    }).catch(function () { showLogin("Сервер не ответил. Попробуйте ещё раз."); });
  });

  function renderTabs() {
    var box = $("tabs"); box.textContent = "";
    CHANNELS.forEach(function (c) {
      var b = el("button", "tab" + (state.channel === c ? " on" : ""), c);
      b.type = "button"; b.addEventListener("click", function () { state.channel = c; renderTabs(); renderFeed(true); });
      box.appendChild(b);
    });
  }

  function renderAgents(speaking) {
    var box = $("agents"); box.textContent = "";
    state.agentList.forEach(function (a) {
      var b = el("button", "agent" + (state.agent === a.id ? " on" : ""));
      b.type = "button"; b.title = a.role;
      var ava = el("span", "ava" + (speaking && speaking[a.id] ? " speaking" : ""), a.emoji); ava.style.setProperty("--h", hue(a.id));
      var info = el("span"); info.appendChild(el("b", null, a.name)); info.appendChild(el("small", null, a.role + " · " + a.messages + " реплик"));
      var lvl = el("span", "lvl", "ур. " + a.level); lvl.title = "Уроков: " + a.lessons + (a.rating ? " · средняя оценка клиентов " + a.rating : "");
      b.appendChild(ava); b.appendChild(info); b.appendChild(lvl);
      b.addEventListener("click", function () { state.agent = state.agent === a.id ? "" : a.id; renderAgents(); renderFeed(true); });
      box.appendChild(b);
    });
  }

  function extras(m, box) {
    var d = m.data || {};
    var add = function (text) { box.appendChild(el("span", "pill", text)); };
    if (d.stance && STANCE[d.stance]) { var s = el("span", "badge", STANCE[d.stance][0]); s.style.setProperty("--k", "var(" + STANCE[d.stance][1] + ")"); box.appendChild(s); }
    if (d.vote) add("голос за концепцию " + d.vote);
    if (d.score != null && m.kind === "review") add("оценка " + d.score + "/10");
    if (d.avg != null) add("средняя " + d.avg);
    if (d.tally) Object.keys(d.tally).forEach(function (k) { add("концепция " + k + ": " + d.tally[k]); });
    if (d.palette) Object.keys(d.palette).forEach(function (k) { var p = el("span", "pill"); var sw = el("span", "sw"); sw.style.background = d.palette[k]; p.appendChild(sw); p.appendChild(document.createTextNode(" " + k)); box.appendChild(p); });
    if (d.display) add("Aa " + d.display + " / " + d.body);
    if (d.hero_title) add("«" + String(d.hero_title).replace(/\*/g, "") + "»");
    if (d.concepts) d.concepts.forEach(function (c, i) { add((i + 1) + ". " + c.name); });
    if (d.effects) add("эффекты: " + d.effects.join(", "));
    if (d.issues) d.issues.forEach(function (i) { add("→ " + ((state.agents[i.owner] || {}).name || i.owner) + ": " + i.problem); });
    if (d.lessons && d.lessons.forEach) d.lessons.forEach(function (l) { if (l.text) add("📌 " + l.text); else if (typeof l === "string") add("📌 " + l); });
    if (d.version) add("версия " + d.version);
  }

  function messageNode(m) {
    var a = state.agents[m.agent] || {name: m.agent, emoji: "•", role: ""};
    if (m.kind === "system") return el("div", "sys", a.emoji + " " + m.content);
    var row = el("div", "msg");
    var ava = el("span", "ava", a.emoji); ava.style.setProperty("--h", hue(m.agent));
    var bub = el("div", "bubble"); var k = KIND[m.kind] || KIND.say; bub.style.setProperty("--k", "var(" + k[1] + ")");
    var meta = el("div", "meta"); meta.appendChild(el("b", null, a.name)); meta.appendChild(el("span", null, a.role));
    if (k[0]) { var badge = el("span", "badge", k[0]); meta.appendChild(badge); }
    if (m.reply_to && state.agents[m.reply_to]) meta.appendChild(el("span", null, "↩ " + state.agents[m.reply_to].name));
    meta.appendChild(el("span", null, "#" + m.channel + " · " + time(m.created_at)));
    bub.appendChild(meta); bub.appendChild(el("div", null, m.content));
    var ex = el("div", "extra"); extras(m, ex); if (ex.childNodes.length) bub.appendChild(ex);
    row.appendChild(ava); row.appendChild(bub);
    return row;
  }

  function visible(m) {
    return (state.channel === "все" || m.channel === state.channel) && (!state.agent || m.agent === state.agent || m.reply_to === state.agent);
  }

  function renderFeed(full, fresh) {
    var feed = $("feed");
    var nearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 160;
    if (full) { feed.textContent = ""; fresh = state.messages; }
    (fresh || []).filter(visible).forEach(function (m) { feed.appendChild(messageNode(m)); });
    if (!feed.childNodes.length) feed.appendChild(el("div", "empty", publicMode ? "Совет ещё не начал обсуждение…" : "Сообщений пока нет. Создайте проект в боте командой /site."));
    if (full || nearBottom) feed.scrollTop = feed.scrollHeight;
  }

  function renderTasks() {
    var box = $("kanban"); box.textContent = "";
    var tasks = state.tasks.slice(-40);
    [["open", "В работе"], ["done", "Готово"]].forEach(function (c) {
      var col = el("div", "col"); col.appendChild(el("h3", null, c[1]));
      tasks.filter(function (t) { return t.status === c[0]; }).slice(-12).reverse().forEach(function (t) {
        var n = el("div", "task" + (t.status === "done" ? " done" : ""));
        var from = state.agents[t.from_agent] || {name: t.from_agent, emoji: ""}, to = state.agents[t.to_agent] || {name: t.to_agent, emoji: ""};
        n.appendChild(el("div", "route", from.emoji + " " + from.name + " → " + to.emoji + " " + to.name));
        n.appendChild(el("div", null, t.title)); col.appendChild(n);
      });
      box.appendChild(col);
    });
  }

  function renderProject(p) {
    var box = $("proj"); box.textContent = "";
    if (!p) { box.appendChild(el("div", "empty", "Все проекты")); return; }
    box.appendChild(el("div", "proj-name", p.name));
    var labels = {queued: "в очереди", running: "агенты работают", done: "готов", failed: "сбой"};
    box.appendChild(el("span", "status", labels[p.status] || p.status));
    var info = el("p", null, (p.niche ? p.niche + " · " : "") + (p.version ? "версия " + p.version + " · оценка команды " + p.review + "/10" : "собирается…")
      + (p.rating ? " · клиент: " + p.rating + "★" : "") + (p.cost_usd != null ? " · $" + p.cost_usd : ""));
    info.style.color = "var(--muted)"; box.appendChild(info);
    if (p.url) { var a = el("a", "btn", "Открыть сайт ↗"); a.href = p.url; a.target = "_blank"; a.rel = "noopener"; box.appendChild(a); }
  }

  function renderLessons() {
    var box = $("lessons"); box.textContent = "";
    if (!state.lessons.length) { box.appendChild(el("div", "empty", "Уроков пока нет — они появятся после первого проекта.")); return; }
    var max = Math.max.apply(null, state.lessons.map(function (l) { return l.score; }).concat([1]));
    state.lessons.slice(0, 30).forEach(function (l) {
      var n = el("div", "lesson" + (l.active ? "" : " off"));
      var who = l.agent === "all" ? "Вся команда" : ((state.agents[l.agent] || {}).name || l.agent);
      var head = el("div", null); head.appendChild(el("b", null, who + ": ")); head.appendChild(document.createTextNode(l.text));
      n.appendChild(head);
      var meta = el("small", null, "вес " + Number(l.score).toFixed(1) + " · применён " + l.uses + " раз"); meta.style.color = "var(--muted)"; n.appendChild(meta);
      var bar = el("div", "bar"); var fill = el("i"); fill.style.width = Math.max(4, Math.min(100, l.score / max * 100)) + "%"; bar.appendChild(fill); n.appendChild(bar);
      box.appendChild(n);
    });
  }

  function renderKpis() {
    var box = $("kpis"); box.textContent = "";
    var total = state.agentList.reduce(function (s, a) { return s + a.messages; }, 0);
    var lessons = state.lessons.filter(function (l) { return l.active; }).length;
    [[state.projects.length || (publicMode ? 1 : 0), "проектов"], [total, "реплик"], [lessons, "уроков"]].forEach(function (k) {
      var s = el("span"); s.appendChild(el("b", null, String(k[0]))); s.appendChild(document.createTextNode(k[1])); box.appendChild(s);
    });
  }

  function setAgents(list) {
    state.agentList = list; state.agents = {};
    list.forEach(function (a) { state.agents[a.id] = a; });
  }

  function loadState() {
    if (publicMode) return Promise.resolve();
    return api("/api/council/state").then(function (d) {
      setAgents(d.agents); state.projects = d.projects; state.lessons = d.lessons;
      var sel = $("project"), current = state.project; sel.textContent = "";
      var all = el("option", null, "Все проекты"); all.value = ""; sel.appendChild(all);
      d.projects.forEach(function (p) { var o = el("option", null, "№" + p.id + " " + p.name + " · " + p.status); o.value = String(p.id); sel.appendChild(o); });
      sel.value = current; renderAgents(); renderLessons(); renderKpis();
      renderProject(d.projects.filter(function (p) { return String(p.id) === state.project; })[0]);
      if (!state.project) { state.tasks = d.tasks.slice().reverse(); renderTasks(); }
    });
  }

  $("project").addEventListener("change", function (e) {
    state.project = e.target.value; state.after = 0; state.messages = [];
    loadState().then(function () { tick(true); });
  });

  function tick(full) {
    var url = publicMode ? "/api/studio/p/" + token + "/feed?after=" + state.after
      : "/api/council/feed?after=" + state.after + (state.project ? "&project=" + state.project : "");
    return api(url).then(function (d) {
      if (publicMode) {
        setAgents(d.agents); renderProject(d.project); $("title").textContent = "Совет · " + d.project.name;
        state.lessons = []; $("lessons-panel").hidden = true; $("project").hidden = true;
      }
      var fresh = d.messages || [];
      if (fresh.length) state.after = fresh[fresh.length - 1].id;
      state.messages = state.messages.concat(fresh).slice(-1500);
      if (d.tasks && (state.project || publicMode)) { state.tasks = d.tasks; renderTasks(); }
      var speaking = {}; fresh.slice(-3).forEach(function (m) { speaking[m.agent] = true; });
      if (full) { renderAgents(speaking); renderFeed(true); } else if (fresh.length) { renderAgents(speaking); renderFeed(false, fresh); }
      renderKpis();
    }).catch(function () {});
  }

  renderTabs();
  // Админка: есть живая сессия — сразу данные, нет — api() покажет вход
  loadState().then(function () { if (!publicMode) loggedIn = true; return tick(true); }).catch(function () {});
  setInterval(function () { if ($("login").hidden) tick(false); }, 2500);
  setInterval(function () { if ($("login").hidden && !publicMode) loadState().catch(function () {}); }, 15000);
})();
