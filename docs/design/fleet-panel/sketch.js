/* Simulated fleet data and actions for the three sketches. Nothing here calls the board; every action only changes
   the sketch's own copy and says so in a line at the bottom. Machine states are the registry's (healthy, unhealthy,
   provisioned, created) plus "draining", which does not exist yet. */
const Fleet = (() => {
  const machines = [
    {name: "board-2", state: "healthy", pool: "workers", load: 71, threads: 4, perHour: 0.042, idleMin: 0, idleOf: 30, pin: "3bb24d3", onPin: true, size: "4 cpu · 8 gb"},
    {name: "board-3", state: "healthy", pool: "workers", load: 18, threads: 1, perHour: 0.042, idleMin: 0, idleOf: 30, pin: "3bb24d3", onPin: true, size: "4 cpu · 8 gb"},
    {name: "board-4", state: "healthy", pool: "workers", load: 0, threads: 0, perHour: 0.042, idleMin: 14, idleOf: 30, pin: "3bb24d3", onPin: true, size: "4 cpu · 8 gb"},
    {name: "board-5", state: "provisioned", pool: "workers", load: 0, threads: 0, perHour: 0.042, idleMin: 0, idleOf: 30, pin: "3bb24d3", onPin: false, size: "4 cpu · 8 gb"},
    {name: "board-6", state: "unhealthy", pool: "review", load: 0, threads: 0, perHour: 0.021, idleMin: 0, idleOf: 30, pin: "f81d73a", onPin: false, size: "2 cpu · 4 gb", note: "health check failed 3 min ago"},
  ];
  const auto = {on: true, min: 1, max: 4, budgetDay: 12, spentDay: 6.84, idleOf: 30};
  let nextNo = 7;
  const subs = [];
  let toastTimer = 0;
  const api = {
    machines, auto,
    get(n) { return machines.find(m => m.name === n); },
    live() { return machines.filter(m => m.state !== "deleted"); },
    perHourTotal() { return api.live().filter(m => m.state !== "created").reduce((s, m) => s + m.perHour, 0); },
    load(m) { return m.load; },
    idleText(m) {
      if (m.state === "draining") return m.threads ? "draining: " + m.threads + " left" : "drained";
      if (m.threads) return "busy";
      if (m.state !== "healthy") return "not idle-timed";
      return "stops in " + (m.idleOf - m.idleMin) + "m";
    },
    idleFrac(m) { return m.threads || m.state !== "healthy" ? 0 : m.idleMin / m.idleOf; },
    blocker(m) { return m.threads ? m.threads + " thread" + (m.threads > 1 ? "s" : "") + " running here: drain first" : ""; },
    stateText(m) { return m.state; },
    money(x) { return x.toFixed(2); },
    drain(n) { const m = api.get(n); if (!m) return; m.state = "draining"; api.say(n + " is draining: no new threads, " + m.threads + " finish first (simulated)"); api.emit(); },
    snapshot(n) { api.say("snapshot of " + n + " requested (simulated)"); },
    del(n) { const m = api.get(n); if (!m || m.threads) return; m.state = "deleted"; api.say(n + " deleted from the fleet (simulated)"); api.emit(); },
    add(pool) { const name = "board-" + nextNo++; machines.push({name, state: "created", pool: pool || "workers", load: 0, threads: 0, perHour: 0.042, idleMin: 0, idleOf: 30, pin: "3bb24d3", onPin: false, size: "4 cpu · 8 gb"}); api.say(name + " requested: create script runs, then provision (simulated)"); api.emit(); return name; },
    setAuto(patch) {
      Object.assign(auto, patch);
      auto.min = Math.max(0, Math.min(auto.min, auto.max));
      api.say("autoscale " + (auto.on ? "on" : "off") + ": " + auto.min + " to " + auto.max + " machines, budget " + auto.budgetDay + " a day (simulated)");
      api.emit();
    },
    confirming: "",
    actsHtml(m) {
      const block = api.blocker(m), gone = m.state === "draining" ? "already draining" : (m.state === "created" ? "not provisioned yet" : "");
      return `<span class="acts-m" data-m="${m.name}">
        <button class="act" data-act="drain" ${gone || m.state === "unhealthy" ? "disabled" : ""} title="${gone || "stop new threads here; running ones finish"}">drain</button>
        <button class="act" data-act="snapshot" ${m.state === "created" ? "disabled" : ""} title="save the machine's disk as an image">snapshot</button>
        <button class="act danger" data-act="delete" ${block ? "disabled" : ""} title="${block || "retire this machine"}">delete</button></span>`;
    },
    confirmHtml(m) {
      return api.confirming === m.name ? `<div class="confirm" role="alert">delete ${m.name}? It checks again for running threads and unpushed work first.<div class="acts-m"><button class="act danger" data-act="delete-yes" data-m="${m.name}">delete ${m.name}</button><button class="act" data-act="delete-no">keep it</button></div></div>` : "";
    },
    bindActs(root, redraw) {
      root.querySelectorAll("[data-act]").forEach(b => b.onclick = e => {
        e.stopPropagation();
        const n = b.closest("[data-m]")?.dataset.m || b.dataset.m, a = b.dataset.act;
        if (a === "drain") api.drain(n);
        else if (a === "snapshot") api.snapshot(n);
        else if (a === "delete") { api.confirming = n; redraw(); }
        else if (a === "delete-yes") { api.confirming = ""; api.del(n); }
        else if (a === "delete-no") { api.confirming = ""; redraw(); }
      });
    },
    summaryText() { const l = api.live(), run = l.reduce((s, m) => s + m.threads, 0); return `${l.length} machines · ${run} threads running · ${api.money(api.perHourTotal())} an hour`; },
    on(fn) { subs.push(fn); },
    emit() { subs.forEach(fn => fn()); },
    say(text) {
      let t = document.getElementById("toast");
      if (!t) { t = document.createElement("div"); t.id = "toast"; t.className = "toast"; t.setAttribute("role", "status"); document.body.append(t); }
      t.textContent = text; t.hidden = false;
      clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, 4000);
    },
    // small html helpers shared by the options
    esc(s) { return String(s).replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c])); },
    stateHtml(m) { return `<span class="st ${m.state}"><i></i>${m.state}</span>`; },
    loadHtml(m) {
      if (m.state === "created" || m.state === "provisioned" || m.state === "unhealthy") return `<span class="load"><span class="mono-s">no load data</span></span>`;
      return `<span class="load${m.load >= 70 ? " hot" : ""}" title="cpu load"><span class="bar"><b style="width:${m.load}%"></b></span>${m.load}%</span>`;
    },
    autoHtml(opts = {}) {
      const a = auto, over = a.spentDay / a.budgetDay > 0.9;
      return `<div class="auto${a.on ? "" : " off"}">
        <button class="sw" role="switch" aria-checked="${a.on}" data-auto="on"><span class="track"></span>autoscale ${a.on ? "on" : "off"}</button>
        <span class="step"><label>min</label><button data-auto="min-" aria-label="fewer minimum machines">−</button><output>${a.min}</output><button data-auto="min+" aria-label="more minimum machines">+</button></span>
        <span class="step"><label>max</label><button data-auto="max-" aria-label="fewer maximum machines">−</button><output>${a.max}</output><button data-auto="max+" aria-label="more maximum machines">+</button></span>
        <span class="budget" style="min-width:150px"><span class="mono-s">budget ${api.money(a.spentDay)} of ${api.money(a.budgetDay)} today</span><div class="meter${over ? " over" : ""}"><b style="width:${Math.min(100, a.spentDay / a.budgetDay * 100)}%"></b></div></span>
        ${opts.extra || ""}</div>`;
    },
    bindAuto(root) {
      root.querySelectorAll("[data-auto]").forEach(b => b.onclick = () => {
        const k = b.dataset.auto;
        if (k === "on") api.setAuto({on: !auto.on});
        else if (k === "min-") api.setAuto({min: Math.max(0, auto.min - 1)});
        else if (k === "min+") api.setAuto({min: Math.min(auto.max, auto.min + 1)});
        else if (k === "max-") api.setAuto({max: Math.max(Math.max(1, auto.min), auto.max - 1)});
        else if (k === "max+") api.setAuto({max: Math.min(12, auto.max + 1)});
      });
    },
    frame(title) {
      return `<div class="sk-bar"><span><b>${title}</b></span><span>sketch · static, simulated actions, no board calls</span></div>
        <div class="sk-frame"><aside class="sk-panel"><strong>board</strong>The selected thread's chat stays here, unchanged.</aside><main class="fleet" id="fleet"></main></div>`;
    },
  };
  return api;
})();
