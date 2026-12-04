(function(){
  const $=id=>document.getElementById(id);

  // Keep blank space equal to three quarters of the last visible thread row.
  (function(){
    const table=document.querySelector(".table-container table"), rows=$("rows"), gap=$("thread-gap");
    let frame=0;
    function scheduleGap(){
      cancelAnimationFrame(frame);
      frame=requestAnimationFrame(()=>{
        const row=[...rows.querySelectorAll("tr[data-t]")].pop();
        gap.style.height=(row ? row.getBoundingClientRect().height*.75 : 0)+"px";
      });
    }
    new ResizeObserver(scheduleGap).observe(table);
    new MutationObserver(scheduleGap).observe(rows,{childList:true});
    window.addEventListener("resize",scheduleGap);
    scheduleGap();
  })();

  // column resizing: drag the right edge of a header; widths are remembered in this browser
  (function(){
    const table=document.querySelector(".table-container table"), ths=[...table.querySelectorAll("thead th")], KEY="board.colw";
    // widths are kept as shares of the table, so it always fits the window (no sideways scrolling)
    function apply(w){ if(!w||w.length!==ths.length) return; const sum=w.reduce((a,b)=>a+b,0)||1; ths.forEach((th,i)=>th.style.width=(100*w[i]/sum).toFixed(2)+"%"); table.style.width=""; }
    try{ apply(JSON.parse(localStorage.getItem(KEY)||"null")); }catch(e){}
    ths.forEach((th,i)=>{ if(i===ths.length-1) return; const g=document.createElement("span"); g.className="col-grip"; g.title="drag to resize · double-click to reset"; th.appendChild(g);
      g.addEventListener("dblclick",e=>{ e.stopPropagation(); ths.forEach(t=>t.style.width=""); table.style.width=""; try{localStorage.removeItem(KEY);}catch(_){} });
      g.addEventListener("pointerdown",e=>{ e.preventDefault(); e.stopPropagation(); const w=ths.map(t=>t.getBoundingClientRect().width), x0=e.clientX, w0=w[i]; g.classList.add("on"); document.body.classList.add("resizing"); g.setPointerCapture(e.pointerId);
        const move=ev=>{ w[i]=Math.max(40,Math.round(w0+ev.clientX-x0)); apply(w); };
        const up=()=>{ g.classList.remove("on"); document.body.classList.remove("resizing"); g.removeEventListener("pointermove",move); g.removeEventListener("pointerup",up); try{localStorage.setItem(KEY,JSON.stringify(w));}catch(_){} };
        g.addEventListener("pointermove",move); g.addEventListener("pointerup",up); });
    });
  })();
  let S={threads:{},messages:[],permissions:[]}, threads=[], filter="need", sel=null, connected=false, dataAt=null, sending=false;
  const LABEL={need:"needs you",working:"working",done:"done"};
  const SNOOZE=[["1 hour",1],["1 day",24],["1 week",168],["1 month",720]];
  let snoozeOpen=null;
  const snoozed=t=>!!(t&&t.snoozeUntil&&Date.parse(t.snoozeUntil)>Date.now());
  function untilText(iso){ const d=new Date(iso); const sameDay=d.toDateString()===new Date().toDateString();
    return sameDay ? d.toLocaleTimeString([],{hour:"2-digit",minute:"2-digit"}) : d.toLocaleString([],{weekday:"short",day:"numeric",month:"short",hour:"2-digit",minute:"2-digit"}); }
  // a snooze that runs out brings the thread back without a reload
  let snoozeSeen=""; setInterval(()=>{ const k=threads.map(t=>snoozed(t)?"1":"0").join(""); if(k!==snoozeSeen){ snoozeSeen=k; renderTable(); } },30000);
  // live view: only the last few lines of what the agent is doing
  const lastLines=(s,n)=>{ const l=String(s||"").split(/\r?\n/).map(x=>x.trim()).filter(Boolean); return (l.length>n?"…\n":"")+l.slice(-n).join("\n"); };
  const isOrch=t=>!!t&&t.id==="ORCH";
  const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
  // bare links in already-escaped text: http(s) URLs open in a new tab, Windows paths use the "open" action.
  // a link ends before a trailing . , ; : ! ? or a ) it didn't open; text already inside a link is left alone
  const trimTail=u=>{ let m; while((m=u.match(/[.,;:!?)]$/))){ if(m[0]===")"&&u.split("(").length>=u.split(")").length) break; u=u.slice(0,-1); } return u; };
  // a link or path stops at a backtick (inline code); a path that goes on after a space (C:\Program Files\x) is left as text
  const linkBare=h=>h.replace(/(<a\b[^>]*>[\s\S]*?<\/a>)|\bhttps?:\/\/(?:[^\s<>"&`]|&amp;)+|(?<![\w\/\\:])[A-Za-z]:\\(?:[^\s<>"&*?|`]|&amp;)+/g,(m,a,off,all)=>{ if(a) return a; const u=trimTail(m), rest=m.slice(u.length); if(!u||/^(https?:\/\/|[A-Za-z]:\\)$/i.test(u)) return m;
    if(!/^https?:/i.test(u)&&/^ [^\n`]*?(?<![A-Za-z]:)\\/.test(all.slice(off+m.length).split("\n")[0])) return m;
    return (/^https?:/i.test(u)?`<a href="${u}" target="_blank" rel="noopener noreferrer">${u}</a>`:`<a href="#" class="loc" data-open="${u}" title="${u}">${u}</a>`)+rest; });
  // tiny markdown: only **bold**, [text](http-link or path) and bare links; everything else stays plain, escaped text
  const md=s=>linkBare(esc(s).split(location.origin+"/#").map((part,i,a)=>i===0?part:a[i-1].endsWith("(")?location.origin+"/#"+part:part.replace(/^([A-Za-z0-9]+)/,(m,id)=>`[${id}](${location.origin}/#${id})`)).join("").replace(/\*\*([^*\n]+?)\*\*/g,"<b>$1</b>").replace(/\[([^\]\n]+)\]\((https?:\/\/[^)\s"<>]+)\)/g,(m,t,u)=>u.startsWith(location.origin+"/#")?`<a href="${u}" data-go="${u.split("#")[1]}">${t}</a>`:`<a href="${u}" target="_blank" rel="noopener noreferrer">${t}</a>`).replace(/\[([^\]\n]+)\]\(((?:[A-Za-z]:[\\\/]|\\\\)[^)\n"<>]+)\)/g,(m,t,u)=>`<a href="#" class="loc" data-open="${u}" title="${u}">${t}</a>`));

  // block markdown: ``` code fences, | tables |, `inline code`; everything else goes through md()
  const inl=t=>md(t).replace(/`([^`\n]+)`/g,"<code class=\"ic\">$1</code>");
  function mdb(src){
    const lines=String(src||"").split(/\r?\n/), out=[]; let i=0, para=[];
    const flush=()=>{ if(para.length){ out.push(`<div class="md-p">${inl(para.join("\n"))}</div>`); para=[]; } };
    while(i<lines.length){
      const l=lines[i];
      if(/^\s*```/.test(l)){ flush(); const body=[]; i++; while(i<lines.length && !/^\s*```/.test(lines[i])) body.push(lines[i++]); i++; out.push(`<pre class="md-code">${esc(body.join("\n"))}</pre>`); continue; }
      if(/^\s*\|.*\|\s*$/.test(l)){ flush(); const rows=[]; while(i<lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) rows.push(lines[i++]);
        const cells=r=>r.trim().replace(/^\||\|$/g,"").split("|").map(c=>c.trim());
        const body=rows.filter(r=>!/^\s*\|[\s:|-]+\|\s*$/.test(r));
        const head=body.shift();
        out.push(`<div class="md-tw"><table class="md-t"><thead><tr>${cells(head||"").map(c=>`<th>${inl(c)}</th>`).join("")}</tr></thead><tbody>${body.map(r=>`<tr>${cells(r).map(c=>`<td>${inl(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`); continue; }
      para.push(l); i++;
    }
    flush(); return out.join("");
  }
  function since(ms){ if(ms==null||isNaN(ms)) return "—"; const s=Math.max(0,Math.round((Date.now()-ms)/1000)); if(s<60) return s+" s ago"; const m=Math.round(s/60); if(m<60) return m+" min ago"; return Math.round(m/60)+" h ago"; }
  const hm=iso=>{try{return new Date(iso).toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"})}catch(e){return ""}};
  const nothing=v=>!v||/^(nothing|none|-)\.?$/i.test(v.trim());
  // an "OPTION: none" line is no button: an option whose label or text is none, nothing, n/a or empty is never shown
  const junkOpt=o=>!o||[o.label,o.text||o.label].some(v=>/^\s*[("'\[]?\s*(?:none|nothing|n\/?a|empty|-+)?\s*[)"'\]]?\s*\.?\s*$/i.test(String(v??"")));
  const stripSummary=t=>String(t||"").split(/\r?\n/).filter(l=>!/^\s*[\*\-]*\s*(DONE|LEFT|NEEDS YOU|GOAL REACHED|OPTION|CHECKPOINT|VERDICT|MUST FIX):/i.test(l)).join("\n").trim();

  function tick(){
    $("live").className = connected ? "live on" : "live late";
    $("relay-t").textContent = connected ? "" : "not connected";
    $("data-t").textContent = "";
  }
  setInterval(tick,1000);

  const fileName=p=>String(p||"").split(/[\\/]/).pop();
  const clip=(s,n)=>{ s=String(s||""); return s.length>n ? s.slice(0,n)+"…" : s; };
  function describe(p){
    const i=p.input||{}, tool=p.tool||"";
    if(tool==="Bash"||tool==="PowerShell") return {what:"wants to run a command"+(i.description?": "+i.description:""), detail:clip(i.command,500), always:"always allow commands"};
    if(tool==="Write") return {what:"wants to create or overwrite "+fileName(i.file_path), detail:clip(i.file_path,300), always:"always allow writing files"};
    if(tool==="Edit"||tool==="MultiEdit"||tool==="NotebookEdit") return {what:"wants to change "+fileName(i.file_path||i.notebook_path), detail:clip(i.file_path||i.notebook_path,300), always:"always allow file changes"};
    if(tool==="Read") return {what:"wants to read "+fileName(i.file_path), detail:clip(i.file_path,300), always:"always allow reading"};
    if(tool==="WebFetch"||tool==="WebSearch") return {what:"wants to look something up online", detail:clip(i.url||i.query,300), always:"always allow web lookups"};
    if(/^mcp__/.test(tool)) return {what:"wants to use the outside tool "+tool.split("__").slice(1).join(" "), detail:clip(JSON.stringify(i),300), always:"always allow this tool"};
    return {what:"wants to use "+tool, detail:clip(JSON.stringify(i),300), always:"always allow "+tool};
  }
  // the decision engine's latest decision for a row, in a few words, with a "why" that opens its reason
  // the open "why" shows about one short sentence (120 characters) with "more" for the rest, and closes when the decision changes
  const openWhy=new Map(), moreWhy=new Set();   // thread id -> the decision it was opened for
  const decKey=d=>[d.at||"",d.kind||"",d.short||""].join("|");
  const shortWhy=(r,n=120)=>{ r=String(r||"").replace(/\s+/g," ").trim(); if(r.length<=n) return r; const s=r.slice(0,n), e=Math.max(s.lastIndexOf(". "),s.lastIndexOf("; ")), sp=s.lastIndexOf(" ");
    return s.slice(0, e>=40 ? e+1 : sp>=40 ? sp : n).trim()+"…"; };
  function decLine(t){ const d=t.lastDecision; if(!d||isOrch(t)) return "";
    if(openWhy.has(t.id)&&openWhy.get(t.id)!==decKey(d)){ openWhy.delete(t.id); moreWhy.delete(t.id); }
    const open=openWhy.has(t.id)&&!!d.reason, full=String(d.reason||"").replace(/\s+/g," ").trim(), s=shortWhy(full), all=moreWhy.has(t.id);
    return `<div class="row-dec clamp">orchestrator: ${esc(d.words||d.kind)}${d.short?" · "+esc(d.short):""}${d.reason?`<button class="why" data-why="${esc(t.id)}" data-dec="${esc(decKey(d))}" aria-expanded="${open}">why</button>`:""}</div>`
      + (open?`<div class="row-dec-why">${esc(all?full:s)}${s!==full?` <button class="why" data-why-more="${esc(t.id)}" aria-expanded="${all}">${all?"less":"more"}</button>`:""}</div>`:""); }
  function waitingPerms(tid){ return S.permissions.filter(p=>p.thread===tid && p.state==="waiting"); }

  function renderTable(){ const _y=window.scrollY, _tc=document.querySelector(".table-container"), _ty=_tc?_tc.scrollTop:0, _tx=_tc?_tc.scrollLeft:0; try{ renderTable0(); } finally { if(_tc){ _tc.scrollTop=_ty; _tc.scrollLeft=_tx; } if(Math.abs(window.scrollY-_y)>1) window.scrollTo(window.scrollX,_y); } }
  function renderTable0(){
    const c={need:0,working:0,done:0};
    threads.filter(t=>!isOrch(t)).forEach(t=>{ const k=tabOf(t); c[k]=(c[k]||0)+1; });
    $("n-need").textContent=c.need||0; $("n-working").textContent=c.working||0; $("n-done").textContent=c.done||0; $("n-all").textContent=threads.filter(t=>!isOrch(t)).length;
    document.querySelectorAll(".tab").forEach(b=>b.setAttribute("aria-selected",String(b.dataset.f===filter)));
    // snoozed threads stay in their tab but sink to the bottom, dimmed, and don't count as "needs you"
    const shown=visibleThreads();
    if(!threads.length) return;
    if(!shown.length){ $("rows").innerHTML='<tr><td colspan="5"><div class="empty"><strong>nothing here</strong><p>no thread is in this state right now.</p></div></td></tr>'; return; }
    $("rows").innerHTML=shown.map(t=>{
      const perms=waitingPerms(t.id);
      const d0 = perms.length ? describe(perms[0]) : null;
      const you = perms.length ? d0.what : (nothing(t.needs)||t.deciding||summarizing(t)?"":t.needs);   // not "you" while the orchestrator decides or the answer is summarized
      const nowText = t.run==="running" ? "working now…" : (t.done||t.now);
      const onBoard = t.driver==="board";
      // action: permission answers first, otherwise the next-step buttons from the last answer, sent straight to this thread
      // action: there is always something for you to confirm
      const optBtns = (t.options||[]).map((o,i)=>junkOpt(o)?"":`<button class="act${o.rec&&!t.complete?" primary":""}${o.review?" review":""}" data-act-opt="${i}" data-thread="${esc(t.id)}" title="${esc(o.text||o.label)}"${onBoard?"":" disabled"}>${esc(o.label)}</button>`).join("");
      const doneBtn = `<button class="act${t.complete?" primary":""}" data-act-status="done" data-thread="${esc(t.id)}" title="${t.complete?"the goal is reached; accept it (the other buttons are optional extras)":"close this thread"}">${t.complete?"accept as done":"move to done"}</button>`;
      const acts = perms.length
        ? `<button class="act primary" data-act-perm="${esc(perms[0].id)}" data-allow="1">allow</button><button class="act" data-act-perm="${esc(perms[0].id)}" data-allow="0">deny</button>`
        : t.run==="running" ? `<button class="act" data-act-stop="${esc(t.id)}">stop</button>`
        : t.deciding ? `<span class="number">orchestrator deciding…</span>`
        : summarizing(t) ? `<span class="number">summarizing…</span>`
        : t.waitingProbe ? `<span class="number">waiting for probe ${esc(t.waitingProbe)}</span>`
        : t.status==="done" ? (false ? doneBtn+optBtns : `<button class="act" data-act-status="need" data-thread="${esc(t.id)}">reopen</button>`)
        : isOrch(t) ? optBtns
        : (t.complete ? doneBtn+optBtns : optBtns || (onBoard ? `<button class="act primary" data-act-cont="${esc(t.id)}">continue</button>` : ""));
      const act = lastAct[t.id];
      const zz = snoozed(t);
      const snoozeBtn = (isOrch(t)||t.status==="done") ? "" : `<div class="snooze-wrap"><button class="done-ico${zz?" is-snoozed":""}" data-snooze-open="${esc(t.id)}" title="${zz?"snoozed until "+esc(untilText(t.snoozeUntil))+" · click to change":"snooze"}" aria-label="snooze ${esc(t.id)}" aria-haspopup="menu" aria-expanded="${snoozeOpen===t.id}"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="13" r="7"/><path d="M12 9.5V13l2.5 1.8M5 4.5L3 6.5M19 4.5l2 2"/></svg></button>${snoozeOpen===t.id?`<div class="snooze-menu" role="menu"><div class="snooze-head">snooze for</div>${SNOOZE.map(([l,h])=>`<button role="menuitem" data-snooze="${h}" data-thread="${esc(t.id)}">${l}</button>`).join("")}${zz?`<button role="menuitem" data-snooze="0" data-thread="${esc(t.id)}">wake now</button>`:""}</div>`:""}</div>`;
      const pinBtn = isOrch(t) ? "" : `<button class="done-ico pin-ico${t.pinned?" is-pinned":""}" data-pin="${esc(t.id)}" data-on="${t.pinned?0:1}" title="${t.pinned?"pinned to the top · click to unpin":"pin to the top"}" aria-label="${t.pinned?"unpin":"pin"} ${esc(t.id)}" aria-pressed="${!!t.pinned}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 4h6l-1 6 3 3H7l3-3zM12 13v7"/></svg></button>`;
      return `<tr data-t="${esc(t.id)}" class="${isOrch(t)?"orch":""}${zz?" snoozed":""}${t.pinned?" pinned":""}" aria-selected="${t.id===sel}" tabindex="0">
      <td><div class="row-id">${esc(t.id)}</div>${isOrch(t)?"":(t.status==="done"
        ? `<button class="done-ico is-done" data-act-status="need" data-thread="${esc(t.id)}" title="done · click to reopen" aria-label="reopen ${esc(t.id)}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg></button>`
        : `<button class="done-ico" data-act-status="done" data-thread="${esc(t.id)}" title="move to done" aria-label="move ${esc(t.id)} to done"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg></button>`)}${snoozeBtn}${pinBtn}</td>
      <td><div class="row-name">${esc(t.title)}</div><div class="row-meta">${busy(t)&&!isOrch(t)?`<span class="pill working">working</span>`:`<span class="pill ${esc(t.status)}">${esc(t.complete?"complete · accept":(LABEL[t.status]||t.status))}</span>`}${t.kind==="probe"?`<span class="pill probe" title="${esc(t.probeQuestion||"")}">probe for ${esc(t.spawned_by||"?")}</span>`:""}${t.whereShort?`<span class="row-where" title="${esc(t.where||t.cwd||"")}">${esc(t.whereShort)}</span>`:""}</div><div class="row-now clamp">${esc(nowText)}</div>${decLine(t)}</td>
      <td>${zz?`<div class="row-snooze">snoozed until ${esc(untilText(t.snoozeUntil))}</div>`:""}${you?`<div class="row-wait clamp"><b>you</b> ${esc(you)}</div>`:""}${(t.left&&!nothing(t.left))?`<div class="row-miss clamp"><b>left</b> ${esc(t.left)}</div>`:""}${(!you&&(!t.left||nothing(t.left)))?"—":""}</td>
      <td>${acts?`<div class="acts">${acts}</div>`:"—"}</td>
      <td><span class="number">${t.run==="running"?"now":(act?esc(since(act)):"")}</span></td></tr>`;}).join("");
  }

  // the table's list. a snoozed thread that needs you sits at the bottom of "working" until the snooze ends
  // the latest answer still waits for its summary (stopped and failed runs get none; a failed summary ends the wait)
  // the summary times out after 3 minutes; an answer older than 4 minutes without one waits no longer (a failure may not reach the page)
  const sumWait=m=>m.state==="answered"&&m.summary==null&&!m.summaryError&&!(Date.now()-Date.parse(m.answeredAt)>240000);
  const summarizing=t=>{ for(let i=S.messages.length-1;i>=0;i--){ const m=S.messages[i]; if(m.thread===t.id&&m.answer&&m.state!=="deleted") return sumWait(m); } return false; };
  // running, deciding or summarizing: the thread is working, whatever its status says
  const busy=t=>t.run==="running"||!!t.deciding||summarizing(t);
  const tabOf=t=>busy(t)?"working":t.status==="need"&&snoozed(t)?"working":t.status;
  // pinned threads stay at the top of every tab they are in (under the orchestrator); snoozed ones sink to the bottom
  const rank=t=>isOrch(t)?0:t.pinned?1:snoozed(t)?3:2;
  function visibleThreads(){
    const list=threads.filter(t=>isOrch(t)||filter==="all"||tabOf(t)===filter).sort((a,b)=>rank(a)-rank(b) || (a.pinned&&b.pinned ? String(a.pinned).localeCompare(String(b.pinned)) : 0));
    // probes sit right under their parent (when the parent is in the list); otherwise where they are
    const ids=new Set(list.map(t=>t.id)), out=[];
    const under=p=>list.filter(t=>t.kind==="probe"&&t.spawned_by===p.id);
    list.forEach(t=>{ if(t.kind==="probe"&&ids.has(t.spawned_by)) return; out.push(t); under(t).forEach(c=>out.push(c)); });
    return out; }

  // copy buttons on your messages and the agent's answers (the full answer, without the board's status lines)
  const cpBtn=(id,k)=>`<button class="cp" data-copy="${esc(id)}" data-kind="${k}" title="${k==="a"?"copy the agent's full answer":"copy this message"}" aria-label="${k==="a"?"copy answer":"copy message"}">copy</button>`;
  async function copyText(t){ try{ await navigator.clipboard.writeText(t); return true; }catch(e){
    const ta=document.createElement("textarea"); ta.value=t; ta.style.position="fixed"; ta.style.opacity="0"; document.body.appendChild(ta); ta.select();
    let ok=false; try{ ok=document.execCommand("copy"); }catch(_){} ta.remove(); return ok; } }

  const openFull=new Set();
  document.addEventListener("toggle",e=>{ const d=e.target; if(d.matches&&d.matches("details[data-full]")){ if(d.open) openFull.add(d.dataset.full); else openFull.delete(d.dataset.full); } },true);
  function renderPanel(){
    const t=S.threads[sel];
    const ta=$("msg"), orb=$("orb");
    const key=$("runkey");
    const running=!!(t&&t.run==="running");
    key.dataset.mode = running ? "stop" : "play";
    $("runkey-icon").setAttribute("d", running ? "M6 6h12v12H6z" : "M7 5l12 7-12 7z");
    key.title = running ? "stop this run" : "run: continue where it left off";
    key.setAttribute("aria-label", key.title);
    key.disabled = !connected || !t || t.driver!=="board";
    if(!t){ $("p-sub").textContent="pick a thread on the right."; $("conv").innerHTML=""; convDrawn=""; convSel=null; ta.disabled=true; orb.disabled=true; return; }
    // a different thread: start again at its last PAGE messages and open at its latest answer
    const sw=t.id!==convSel; if(sw) convFirst=null;
    const all=S.messages.filter(m=>m.thread===t.id && m.state!=="deleted");
    let from=convFirst?all.findIndex(m=>m.id===convFirst):-1;
    if(from<0){ from=Math.max(0,all.length-PAGE); convFirst=all[from]?all[from].id:null; }
    convMore=from>0;
    const perms=waitingPerms(t.id);
    $("p-sub").textContent = perms.length ? "it's waiting for your permission." : "";   // errors also show here (status())
    const onBoard=t.driver==="board";
    ta.disabled=!onBoard; orb.disabled=!onBoard||sending;
    const ck=$("cleankey"); if(ck) ck.disabled=!connected||!onBoard||t.run==="running"; const cmk=$("compactkey"); if(cmk) cmk.disabled=!connected||!onBoard||t.run==="running"||!(t.engine==="codex"?t.codex_sid:t.ccid); ta.placeholder= onBoard ? "write to "+t.id+"'s agent" : "not run from the board yet";
    const html=[];
    if(!onBoard) html.push(`<div class="driver-note">${esc(t.driverNote||"")}</div>`);
    // screens, in the style of the Bot Maker bots: a welcome screen on top, a "your call" or "done" screen at the end
    const orchT=isOrch(t), stands=t.done||t.now||"";
    if(convMore) html.push(`<div class="older">earlier messages load as you scroll up</div>`);
    else html.push(`<div class="screen welcome"><div class="sc-h">🚀 welcome to ${esc(orchT?"the orchestrator":t.id)}</div>`
      +`<div class="sc-title">${esc(t.title||"")}</div>`
      +`<p>${orchT?"hi, i'm the orchestrator 🤖 – i watch every thread, decide what i'm allowed to, and bring you the rest.":"hi, i'm "+esc(t.id)+"'s agent 🤖 – i work on: "+esc(t.goal||t.title||"")}</p>`
      +(stands&&!orchT?`<p class="sc-now">where it stands: ${esc(stands)}</p>`:"")
      +`<div class="sc-cta">👉 >> write a message, type / for a skill, or pick an action below</div></div>`);
    const hi=hist[t.id];
    if(hi && hi.items.length && !convMore){
      html.push(`<details class="hist" data-hist="${esc(t.id)}"${histOpen[t.id]?" open":""}><summary>earlier in this thread (${hi.items.length})</summary>${hi.items.map(x=>`<div class="message${x.role==="user"?" user":""}"><span class="who">${x.role==="user"?"you":"agent"} · ${esc(hmd(x.at))}</span>${md(x.text)}</div>`).join("")}</details>`);
    }
    loadHist(t);
    // each agent answer is a screen: the open one (nothing sent after it yet) carries the buttons inside its own box,
    // sticky to the bottom while it is on screen; an answer that got a reply or a newer message carries none
    let ansIdx=-1, ansRec=-1, ansRaw=false; const ansPos={};
    all.slice(from).forEach((m,k)=>{
      const st = m.state==="queued" ? "waiting for the current run to finish" : m.state==="running" ? "running since "+hm(m.startedAt) : m.state==="answered" ? "answered "+hm(m.answeredAt)+(m.cost!=null?" · $"+Number(m.cost).toFixed(2):"") : m.state==="stopped" ? "stopped" : m.state==="failed" ? "failed" : m.state==="steering" ? "passing it into the running turn…" : m.state==="steered" ? "sent into the running turn ✓ "+hm(m.steeredAt) : m.state;
      if(m.state==="queued"){
        if(editing===m.id){ html.push(`<div class="message user"><span class="who">you · ${esc(hm(m.at))} · waiting</span><textarea class="q-edit" id="q-edit" data-id="${esc(m.id)}">${esc(m.text)}</textarea><span class="st"><button class="qb" data-qsave="${esc(m.id)}">save</button> <button class="qb" data-qcancel>cancel</button></span></div>`); }
        else html.push(`<div class="message user queued" title="${esc(m.text)}"><span class="who">you · ${esc(hm(m.at))} · waiting</span><span class="q-line">${esc(clip(m.text.replace(/\s+/g," "),30))}</span><span class="q-btns"><button class="qb" data-qedit="${esc(m.id)}" title="edit while it waits" aria-label="edit">✎</button><button class="qb" data-qnow="${esc(m.id)}" title="send now: stop the current run and start this" aria-label="send now">➤</button><button class="qb" data-del="${esc(m.id)}" title="remove: it won't run" aria-label="remove">✕</button></span></div>`);
        return;
      }
      if(m.by_orch){
        const verb={continue:"sent the next step",events:"sent board events",probe:"passed on a probe result",approve:"approved",answer:"answered",review:"started a review",notify:"passed on"}[m.orch_kind]||"decided";
        html.push(`<div class="message orch"><span class="who">orchestrator ${esc(verb)} · ${esc(hm(m.at))}${cpBtn(m.id,"q")}</span>${inl(m.text.replace(/^Orchestrator(?: \(from [^)]*\))?:\s*/,""))}${m.orch_reason?`<div class="orch-why">why: ${esc(m.orch_reason)}</div>`:""}<span class="st">${esc(st)}${m.state==="running"||m.state==="queued"?` · <button class="del" data-override="${esc(m.thread)}" data-mid="${esc(m.id)}">override</button>`:""}</span></div>`);
      } else
      html.push(`<div class="message user"><span class="who">${m.from_agent?"an agent (not you)":"you"} · ${esc(hm(m.at))}${cpBtn(m.id,"q")}</span>${withAtt(m.text)}<span class="st">${esc(st)}</span></div>`);
      if(m.state==="running" && m.live){
        const ls=m.live.split("\n"), words=stripSummary(ls.filter(l=>l.trim() && !l.startsWith("· ")).join("\n")), doing=[...ls].reverse().find(l=>l.startsWith("· "));
        html.push(`<div class="message"><span class="who">agent · working</span>${words?mdb(words):""}${doing?`<div class="doing">now: ${esc(doing.slice(2).replace(/^running: /,""))}</div>`:""}</div>`);
      }
      if(m.answer){
        const full=mdb(stripSummary(m.answer)||m.answer);
        html.push(m.summary
          ? `<div class="message" data-mid="${esc(m.id)}"><span class="who">${m.review?"independent reviewer · "+esc(m.review):"agent"}${cpBtn(m.id,"a")}</span>${m.title?`<div class="sum-title">${esc(m.title)}</div>`:""}${m.subtitle?`<div class="sum-sub">${inl(m.subtitle)}</div>`:""}<div class="md-p sum-body">${inl(m.summary)}</div><details class="full" data-full="${esc(m.id)}"${openFull.has(m.id)?" open":""}><summary>full answer</summary><div class="full-cp">${cpBtn(m.id,"a")}</div>${full}</details></div>`
          : (m.state==="stopped"||m.state==="failed")
            ? `<div class="message" data-mid="${esc(m.id)}"><span class="who">agent · ${m.state==="stopped"?"stopped":"broke off"}</span><div class="sum-sub">${m.state==="stopped"?"you stopped this run.":"this run ended without an answer."} pick continue below, or ask where it stood.</div></div>`
            : sumWait(m)   // the raw answer stays hidden until its summary is in (or the summary failed or took over 4 min)
              ? `<div class="message" data-mid="${esc(m.id)}"><span class="who">agent · summarizing…</span></div>`
              : `<div class="message" data-mid="${esc(m.id)}"><span class="who">agent${cpBtn(m.id,"a")}</span>${full}</div>`);
        ansIdx=html.length-1; ansRec=from+k; ansPos[m.id]=ansIdx; ansRaw=!m.summary&&m.state!=="stopped"&&m.state!=="failed";
        if(isOrch(t)) html.push(sinceLine(m));
      }
    });
    const used=new Set(all.map(m=>m.text.trim()));
    // the same buttons as the thread's row: "move to done" first when the agent says the goal is reached
    const doneQ = (t.complete && !isOrch(t) && t.status!=="done") ? `<button class="button primary" data-act-status="done" data-thread="${esc(t.id)}" title="the goal is reached; accept it (the other buttons are optional extras)">accept as done</button>` : "";
    const qBtns=doneQ+(t.options||[]).map((o,i)=>{ if(junkOpt(o)) return ""; const u=used.has((o.text||o.label).trim()); return `<button class="button${o.rec&&!u&&!doneQ?" primary":""}${o.review?" review":""}" data-i="${i}" title="${esc(o.text||o.label)}" ${sending||u||!onBoard?"disabled":""}>${u?"sent ✓ ":""}${esc(o.label)}</button>`; }).join("");
    const qHtml=qBtns&&!t.deciding&&!summarizing(t) ? `<div class="quick" id="quick">${qBtns}</div>` : "";   // nothing to click while the orchestrator decides
    // a work thread: a newer message (yours, the orchestrator's or an agent's) answers its latest question.
    // the orchestrator's chat (4 Dec): it relays questions from many threads, and its own events and check-ins answer none
    // of them, so every answer keeps its buttons until you click one or dismiss it, or the thread it asks about moves on
    const answeredSince = orchT ? (ansRec>=0 && orchSettled(all[ansRec], t.options)) || outbox.some(o=>o.tid===t.id)
                                : ansRec>=0 && (ansRec<all.length-1 || outbox.some(o=>o.tid===t.id));
    if(qHtml&&ansIdx>=0&&!answeredSince) html[ansIdx]=html[ansIdx].replace(/<\/div>$/, (ansRaw?qHtml.replace('class="quick"','class="quick flat"'):qHtml)+"</div>");
    // earlier orchestrator answers: the buttons the board saved with each one (m.options)
    const setKey=o=>(o||[]).map(x=>x.text||x.label).join("␞"), seenSets=new Set([setKey(t.options)]);   // the same set twice: only the newest
    if(orchT) all.slice(from).map((m,k)=>[m,from+k]).reverse().forEach(([m,at])=>{
      if(at===ansRec||ansPos[m.id]==null||!(m.options||[]).length||seenSets.has(setKey(m.options))) return;
      seenSets.add(setKey(m.options)); if(orchSettled(m, m.options)) return;
      const b=m.options.map((o,i)=>junkOpt(o)?"":`<button class="button${o.rec?" primary":""}${o.review?" review":""}" data-mid="${esc(m.id)}" data-oi="${i}" title="${esc(o.text||o.label)}" ${sending||!onBoard?"disabled":""}>${esc(o.label)}</button>`).join("");
      if(b) html[ansPos[m.id]]=html[ansPos[m.id]].replace(/<\/div>$/, `<div class="quick flat" data-set="${esc(m.id)}">${b}<button class="qb" data-dismiss="${esc(m.id)}" title="hide these buttons: you've dealt with it">not now ✕</button></div></div>`);
    });
    if((t.allowed||[]).length){
      const autoN=S.permissions.filter(p=>p.thread===t.id && p.auto).length;
      html.unshift(`<div class="allowed-line">always allowed here: ${(t.allowed).map(x=>`<button class="del" data-revoke="${esc(x)}" title="stop always allowing this">${esc(x==="Bash"||x==="PowerShell"?"commands":x==="Write"?"writing files":x==="Edit"?"file changes":x)} ✕</button>`).join(" ")}${autoN?` · used ${autoN}×`:""}</div>`);
    }
    perms.forEach(p=>{
      const d=describe(p);
      html.push(`<div class="perm"><b>${esc(d.what)}</b>${d.detail?`<code>${esc(d.detail)}</code>`:""}<div class="row"><button class="button primary" data-perm="${esc(p.id)}" data-allow="1">allow</button><button class="button" data-perm="${esc(p.id)}" data-allow="1" data-always="1">${esc(d.always)}</button><button class="button" data-perm="${esc(p.id)}" data-allow="0">don't allow</button></div></div>`);
    });
    const idleNow=t.run!=="running"&&!t.deciding&&!S.messages.some(m=>m.thread===t.id&&(m.state==="queued"||m.state==="running"));
    if(idleNow&&!orchT&&t.status==="done"&&!summarizing(t))
      html.push(`<div class="screen done"><div class="sc-h">✅ done</div><p>${esc(stands||"the goal is reached.")}</p>${t.left&&!/^(nothing|none|-)\b/i.test(t.left)?`<p class="sc-now">left: ${esc(t.left)}</p>`:""}<div class="sc-cta">👉 write a message to reopen it</div></div>`);
    const conv=$("conv"); const atEnd=conv.scrollHeight-conv.scrollTop-conv.clientHeight<60;
    outbox.filter(o=>o.tid===t.id).forEach(o=>html.push(`<div class="message user queued" title="${esc(o.text)}"><span class="who">you · ${esc(hm(o.at))} · not sent yet: no board connection</span><span class="q-line">${esc(clip(o.text.replace(/\s+/g," "),30))}</span></div>`));
    if(qHtml&&ansIdx<0) html.push(qHtml);           // no answer yet at all (a run that broke off before answering)
    const qd=$("q-edit"), qv=qd&&qd.value, qf=qd&&document.activeElement===qd, qs=qd&&qd.selectionStart;
    // don't wipe the user's text selection or an open right-click menu; catch up once they're gone
    const newHtml=html.join("");
    // live updates from any thread redraw the panel several times a second; replacing the chat mid-scroll cancels the
    // wheel's scrolling, so: skip redraws that change nothing, and wait while you are scrolling
    // a thread switch or loading older messages always redraws at once; the old thread's scroll offset never carries over
    const force=sw||convGrow, scrolling=!force&&Date.now()-userScrollAt<1200;
    if(scrolling && !convTimer) convTimer=setTimeout(()=>{ convTimer=null; renderPanel(); },1300);
    if(!force&&(ctx||selInConv()||scrolling)){ convPending=true; }
    else if(!force&&newHtml===convDrawn && conv.childElementCount){ convPending=false; }
    else { convPending=false; const prevTop=conv.scrollTop, h0=conv.scrollHeight; conv.innerHTML=newHtml; convDrawn=newHtml;
      const lastAns=lastAnswer(conv), key=t.id+":"+(lastAns?lastAns.dataset.mid:"");
      if(sw){ convSel=t.id; jumpAt=Date.now(); conv.scrollTop=0; }
      if(convGrow){ convGrow=false; conv.scrollTop=prevTop+conv.scrollHeight-h0; }   // older messages added on top: keep your place
      else if(jumping()){ seenAns[t.id]=key; toLastAnswer(); }   // just opened: stay on the latest answer while history and images arrive
      else { conv.scrollTop=prevTop;   // a redraw never moves what you're reading
        if(lastAns && seenAns[t.id]!==key){ seenAns[t.id]=key; toLastAnswer(); }
        else if(atEnd) conv.scrollTop=conv.scrollHeight; }
      conv.querySelectorAll("img").forEach(im=>{ if(!im.complete) im.addEventListener("load",()=>{ if(jumping()) toLastAnswer(); },{once:true}); });
      if(convMore && conv.scrollHeight<=conv.clientHeight+80) setTimeout(older,0); }   // too short to scroll up: fetch more now
    updateDock();
    const qn=$("q-edit"); if(qn&&qd){ qn.value=qv; if(qf){ qn.focus({preventScroll:true}); qn.setSelectionRange(qs,qs); } }   // keep an edit in progress across live updates
  }
  // buttons you dismissed on an earlier orchestrator answer (kept in this browser)
  const DISMISS_KEY="board.dismissed"; let dismissed=new Set();
  try{ dismissed=new Set(JSON.parse(localStorage.getItem(DISMISS_KEY)||"[]")); }catch(e){}
  function saveDismissed(){ try{ localStorage.setItem(DISMISS_KEY,JSON.stringify([...dismissed].slice(-300))); }catch(e){} }
  // the threads a set of orchestrator buttons acts on: "Send T07: …" or a "T07: …" label
  const optTargets=opts=>[...new Set((opts||[]).map(o=>((o.text||"").match(/^Send\s+(T\d+)\b/)||(o.label||"").match(/^(T\d+)\b/)||[])[1]).filter(Boolean))];
  // an orchestrator answer's question is settled once you clicked one of its buttons or dismissed it,
  // or every thread its buttons act on got a newer message (the question there has moved on)
  function orchSettled(m, opts){
    if(!m||dismissed.has(m.id)) return true;
    const sent=new Set(S.messages.filter(x=>x.thread===m.thread&&!x.by_orch&&!x.from_agent).map(x=>(x.text||"").trim()));
    if((opts||[]).some(o=>sent.has((o.text||o.label||"").trim()))) return true;
    const since=m.answeredAt||m.at||"", tg=optTargets(opts);
    return tg.length>0 && tg.every(id=>S.messages.some(x=>x.thread===id&&(x.at||"")>since));
  }
  // the line under the chat: buttons stay inside the answer they belong to; when open questions are scrolled out of
  // sight, one short line says how many and jumps to the nearest (4 Dec: no copied buttons piled up at the bottom)
  function updateDock(){
    const dock=$("dock"), conv=$("conv"); if(!dock||!conv) return;
    const cr=conv.getBoundingClientRect(), above=[], below=[];
    conv.querySelectorAll(".quick").forEach(q=>{
      const msg=q.closest(".message[data-mid]"); if(!msg) return;
      const r=q.getBoundingClientRect();
      if(r.bottom<=cr.top+4) above.push(msg.dataset.mid); else if(r.top>=cr.bottom-4) below.push(msg.dataset.mid);
    });
    const line=(ids,arrow,where)=>ids.length?`<button class="dock-q" data-dock-go="${esc(ids[0])}" title="show the nearest one">${arrow} ${ids.length} open question${ids.length>1?"s":""} ${where}</button>`:"";
    const rows=[line(above.reverse(),"↑","above"),line(below,"↓","below")].filter(Boolean);
    const h=rows.join("");
    if(dock.dataset.h!==h){ dock.dataset.h=h; dock.innerHTML=h; }
    dock.hidden=!rows.length;
  }
  let dockRaf=0; const dockSoon=()=>{ if(!dockRaf) dockRaf=requestAnimationFrame(()=>{ dockRaf=0; updateDock(); }); };
  $("conv").addEventListener("scroll",dockSoon,{passive:true}); window.addEventListener("resize",dockSoon);
  // the latest answer in the chat (only answer bubbles carry data-mid on the .message itself)
  const lastAnswer=c=>[...c.querySelectorAll(".message[data-mid]")].pop();
  function toLastAnswer(){ const c=$("conv"), a=lastAnswer(c); if(!a){ c.scrollTop=c.scrollHeight; return; } c.scrollTop+=a.getBoundingClientRect().top-c.getBoundingClientRect().top-8; }
  // for a few seconds after opening a thread, until you scroll yourself
  const jumping=()=>Date.now()-jumpAt<4000 && userScrollAt<jumpAt;
  // load the PAGE messages before the first one shown
  function older(){ const t=S.threads[sel]; if(!t||!convMore||convGrow) return;
    const all=S.messages.filter(m=>m.thread===t.id && m.state!=="deleted"), i=all.findIndex(m=>m.id===convFirst); if(i<=0) return;
    convFirst=all[Math.max(0,i-PAGE)].id; convGrow=true; renderPanel(); }

  // under an orchestrator answer: the threads it talks about that have moved on since, and what each does now
  function sinceLine(m){
    const at=Date.parse(m.answeredAt)||0, ids=[...new Set((m.answer.match(/\bT\d{2,}\b/g)||[]))];
    const parts=ids.map(id=>S.threads[id]).filter(x=>x && lastActivity(x)>at+5000).map(x=>{
      const now = x.status==="done" ? "done" : x.run==="running" ? "working now, asks nothing" : (x.needs&&!nothing(x.needs) ? "asks: "+clip(x.needs,90) : "waiting");
      return `<a href="#${esc(x.id)}" data-go="${esc(x.id)}">${esc(x.id)}</a> ${esc(now)}`; });
    return parts.length ? `<div class="since">since this answer: ${parts.join(" · ")}</div>` : "";
  }
  // orchestrator pinned on top; the rest by latest activity (update, message sent, run started or answered), newest first
  function lastActivity(t){ let m=Date.parse(t.updated)||0;
    for(const x of S.messages) if(x.thread===t.id) for(const k of ["at","startedAt","answeredAt"]){ const v=Date.parse(x[k]); if(v>m) m=v; }
    return t.run==="running" ? Math.max(m, Date.now()) : m; }
  let lastAct={};
  // the list never moves under the mouse: while the pointer is over it, rows keep their order (new threads go to the
  // bottom); it re-sorts by activity once the pointer leaves (the user, 4 Dec: "the list jumps from beneath my cursor")
  let listOrder=[], listHover=false;
  function render(){ const act={}; Object.values(S.threads).forEach(t=>act[t.id]=lastActivity(t)); lastAct=act;
    const fresh=Object.values(S.threads).sort((a,b)=>(isOrch(b)-isOrch(a)) || (act[b.id]-act[a.id]) || a.id.localeCompare(b.id));
    if(listHover&&listOrder.length){ const pos=new Map(listOrder.map((id,i)=>[id,i])), at=t=>pos.has(t.id)?pos.get(t.id):listOrder.length;
      threads=fresh.sort((a,b)=>at(a)-at(b)); }
    else threads=fresh;
    listOrder=threads.map(t=>t.id);
    renderTable(); renderPanel(); renderTray(); tick(); }
  // a mouse over the list holds its order; leaving it lets the list catch up
  { const list=$("rows").closest("table");
    list.addEventListener("pointerenter",e=>{ if(e.pointerType==="mouse") listHover=true; });
    list.addEventListener("pointerleave",()=>{ if(listHover){ listHover=false; render(); } }); }
  let errTimer=null;
  function status(text,err){ if(!err) return; const v=$("p-sub"); v.textContent=text; v.style.color="var(--warn-ink)"; clearTimeout(errTimer); errTimer=setTimeout(()=>{ v.style.color=""; renderPanel(); },5000); }

  // the user is the signed-in browser (an HttpOnly session cookie the browser sends by itself). An older board put a
  // token into the page instead: it is still sent when the page has one, so this page also works with that board.
  const BOARD_TOKEN=(document.querySelector('meta[name="board-token"]')||{}).content||"";
  const SIGNED_OUT="signed out: open the sign-in link the board printed at its start, or start the board again (start-board.cmd).";
  async function post(path, body){
    const r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json","X-Board-Token":BOARD_TOKEN},body:JSON.stringify(body)});
    const j=await r.json().catch(()=>({}));
    if(r.status===401) throw new Error(SIGNED_OUT);
    if(!r.ok) throw new Error(j.error||"failed");
    return j;
  }

  // settings menu (top right): restart the board, stop every running agent
  { const btn=$("menu-btn"), menu=$("board-menu"), note=$("menu-note");
    const shut=()=>{ menu.hidden=true; btn.setAttribute("aria-expanded","false"); note.hidden=true; };
    const say=t=>{ note.textContent=t; note.hidden=false; };
    btn.addEventListener("click",e=>{ e.stopPropagation(); const open=menu.hidden; shut(); if(open){ menu.hidden=false; btn.setAttribute("aria-expanded","true"); } });
    document.addEventListener("click",e=>{ if(!menu.hidden&&!e.target.closest(".board-menu")) shut(); });
    document.addEventListener("keydown",e=>{ if(e.key==="Escape"&&!menu.hidden){ shut(); btn.focus(); } });
    menu.addEventListener("click",async e=>{ const it=e.target.closest("[data-menu]"); if(!it) return; e.stopPropagation();
      if(it.dataset.menu==="stop-all"){
        const n=Object.values(S.threads).filter(t=>t.run==="running").length;
        if(!n){ say("no agent is running."); return; }
        if(!confirm(`Stop all ${n} running agent${n>1?"s":""}?`)) return;
        try{ const j=await post("/api/stop-all",{}); say(`stopped: ${(j.stopped||[]).join(", ")||"none"}`); }catch(err){ say(err.message); }
        return; }
      if(it.dataset.menu==="restart"){
        try{ await post("/api/restart",{}); }catch(err){ say(err.message); return; }
        say("restarting…");
        // the new board has a new page token: reload once it answers again
        const t0=Date.now(); await new Promise(r=>setTimeout(r,1500));
        while(Date.now()-t0<60000){ try{ const r=await fetch("/api/state",{cache:"no-store"}); if(r.ok||r.status===401){ location.reload(); return; } }catch(_){}
          await new Promise(r=>setTimeout(r,1000)); }
        say("the board didn't come back within a minute: start it with start-board.cmd.");
      } });
  }

  // outbox: messages typed while the board is unreachable; kept in this browser and sent when it's back
  const OUT_KEY="board.outbox"; let outbox=[];
  try{ outbox=JSON.parse(localStorage.getItem(OUT_KEY)||"[]"); }catch(e){}
  function saveOut(){ try{ localStorage.setItem(OUT_KEY,JSON.stringify(outbox)); }catch(e){} }
  function queueOffline(tid,text){ outbox.push({tid,text,at:new Date().toISOString()}); saveOut(); $("msg").value=""; if(pendingAtt[tid]){ pendingAtt[tid]=[]; renderTray(); } status("",false); renderPanel(); }
  let flushing=false;
  async function flushOutbox(){
    if(flushing||!outbox.length||!connected) return; flushing=true;
    try{ while(outbox.length&&connected){ const o=outbox[0];
        try{ await post("/api/send",{thread:o.tid,text:o.text,by:"you"}); }
        catch(e){ if(e instanceof TypeError) break; status(o.tid+": "+e.message,true); }   // refused: drop it, say why
        outbox.shift(); saveOut(); }
    } finally{ flushing=false; renderPanel(); }
  }
  // attachments
  function attUrl(path){ const i=path.replace(/\\/g,"/").lastIndexOf("/uploads/"); return i<0?null:path.replace(/\\/g,"/").slice(i); }
  function withAtt(text){
    return esc(text).replace(/\[attached: ([^\]\n]+)\]/g,(m,p)=>{ const raw=p.replace(/&amp;/g,"&"), u=attUrl(raw); if(!u) return m;
      const name=raw.split(/[\\/]/).pop().replace(/^\d{8}-\d{6}_/,""); const img=/\.(png|jpe?g|gif|webp)$/i.test(raw);
      return `<a class="att" href="${esc(u)}" target="_blank" rel="noopener">${img?`<img src="${esc(u)}" alt="">`:"📎"} ${esc(name)}</a>`; });
  }
  // pending attachments per thread, shown as thumbnails above the box until the message is sent
  const pendingAtt={};
  function renderTray(){
    const tray=$("att-tray"), list=(sel&&pendingAtt[sel])||[];
    tray.hidden=!list.length;
    tray.innerHTML=list.map((a,i)=>`<div class="att-chip${a.busy?" busy":""}" title="${esc(a.name)}">${a.img?`<img src="${esc(a.preview||a.url||"")}" alt="">`:`📎<br>${esc(clip(a.name,18))}`}<button class="att-x" data-att-x="${i}" aria-label="remove ${esc(a.name)}">✕</button></div>`).join("");
  }
  async function uploadFiles(files){
    const t=S.threads[sel]; if(!t||!files||!files.length) return;
    if(!connected){ status("attachments need the board connection",true); return; }
    const list=pendingAtt[t.id]=pendingAtt[t.id]||[];
    for(const f of files){
      const a={name:f.name||"screenshot.png", img:/^image\//.test(f.type||""), busy:true};
      if(a.img) a.preview=URL.createObjectURL(f);
      list.push(a); renderTray();
      try{
        const r=await fetch("/api/upload?thread="+encodeURIComponent(t.id)+"&name="+encodeURIComponent(a.name),{method:"POST",headers:{"Content-Type":f.type||"application/octet-stream","X-Board-Token":BOARD_TOKEN},body:f});
        const j=await r.json().catch(()=>({})); if(!r.ok) throw new Error(j.error||"upload failed");
        Object.assign(a,{path:j.path,url:j.url,busy:false});
      }catch(e){ list.splice(list.indexOf(a),1); status(a.name+": "+e.message,true); }
      renderTray();
    }
    $("msg").focus();
  }
  document.addEventListener("click",e=>{ const x=e.target.closest("[data-att-x]"); if(!x) return; const list=pendingAtt[sel]||[]; list.splice(+x.dataset.attX,1); renderTray(); });
  document.addEventListener("paste",e=>{ if(e.target.id!=="msg") return; const files=[...(e.clipboardData&&e.clipboardData.files||[])]; if(files.length){ e.preventDefault(); uploadFiles(files); } });
  document.addEventListener("dragover",e=>{ if(e.target.closest&&e.target.closest(".panel")&&[...(e.dataTransfer&&e.dataTransfer.types||[])].includes("Files")){ e.preventDefault(); document.querySelector(".composer").classList.add("drop"); } });
  document.addEventListener("dragleave",e=>{ if(!e.relatedTarget) document.querySelector(".composer").classList.remove("drop"); });
  document.addEventListener("drop",e=>{ document.querySelector(".composer").classList.remove("drop"); if(e.target.closest&&e.target.closest(".panel")&&e.dataTransfer&&e.dataTransfer.files.length){ e.preventDefault(); uploadFiles([...e.dataTransfer.files]); } });
  async function send(text){
    text=(text||"").trim();
    if(!sel||sending) return;
    const atts=(pendingAtt[sel]||[]);
    if(atts.some(a=>a.busy)){ status("wait a moment: the attachment is still uploading",true); return; }
    const sentAtts=atts.length;
    if(sentAtts) text=(text?text+"\n":"")+atts.map(a=>"[attached: "+a.path+"]").join("\n");
    if(!text){ const ta=$("msg"), ph=ta.placeholder; ta.placeholder="type a message first"; ta.classList.add("need-text"); ta.focus({preventScroll:true}); setTimeout(()=>{ ta.placeholder=ph; ta.classList.remove("need-text"); },2500); return; }
    if(!connected){ queueOffline(sel,text); return; }
    sending=true; $("orb").dataset.state="sending"; renderPanel(); status("starting…");
    try{
      let j;
      try{ j=await post("/api/send",{thread:sel,text,by:"you"}); }
      catch(e){ if(e instanceof TypeError){ queueOffline(sel,text); return; } throw e; }   // network failure, not a refusal
      $("msg").value=""; if(sentAtts){ pendingAtt[sel]=[]; renderTray(); } $("orb").dataset.state="sent"; $("orb-dot").textContent="✓";
      status(j.queued ? "it's busy; this starts as soon as the current run ends." : "started.");
      setTimeout(()=>{ $("orb").dataset.state="idle"; $("orb-dot").textContent=""; },2000);
    }catch(e){ $("orb").dataset.state="idle"; status(e.message,true); }
    finally{ sending=false; renderPanel(); }
  }

  // right-click on selected text (or a whole message) -> new orchestrator thread from it
  let editing=null;
  // the thread's earlier conversation (before the board drove it), fetched once a minute at most
  const hist={}, histOpen={};
  function hmd(iso){ const d=new Date(iso); return isNaN(d)?"":d.toLocaleDateString([], {day:"numeric",month:"short"})+" "+d.toLocaleTimeString([], {hour:"2-digit",minute:"2-digit"}); }
  function loadHist(t){
    const h=hist[t.id]; if(!t.ccid || (h && (h.loading || Date.now()-h.at<60000))) return;
    hist[t.id]={items:h?h.items:[], at:Date.now(), loading:true};
    fetch("/api/history?thread="+encodeURIComponent(t.id)).then(r=>r.ok?r.json():{items:[]}).then(j=>{
      const changed=JSON.stringify(j.items||[])!==JSON.stringify(hist[t.id].items);
      hist[t.id]={items:j.items||[], at:Date.now(), loading:false}; if(changed && sel===t.id) renderPanel();
    }).catch(()=>{ hist[t.id].loading=false; });
  }
  document.addEventListener("toggle",e=>{ const d=e.target; if(d.matches&&d.matches("details[data-hist]")) histOpen[d.dataset.hist]=d.open; },true);
  let ctx=null, convPending=false, convDrawn="", convTimer=null, userScrollAt=0; const seenAns={};
  // the chat shows the last PAGE messages; scrolling to the top loads PAGE more. convSel: the thread the chat shows now
  const PAGE=20; let convSel=null, convFirst=null, convMore=false, convGrow=false, jumpAt=0;
  $("conv").addEventListener("scroll",()=>{ if($("conv").scrollTop<80) older(); },{passive:true});
  $("conv").addEventListener("wheel",e=>{ if(e.deltaY<0 && $("conv").scrollTop<80) older(); },{passive:true});   // already at the very top: no scroll event
  // your own scrolling in the chat (wheel, touch, scrollbar drag, keys) holds back redraws for a moment
  ["wheel","touchmove","pointerdown","keydown"].forEach(ev=>document.addEventListener(ev,e=>{ const c=$("conv"); if(!c||!c.contains(e.target)) return; if(ev==="keydown"&&!/^(Arrow|Page|Home|End| )/.test(e.key)) return; if(ev==="pointerdown"&&!(e.target===c&&e.clientX>c.getBoundingClientRect().left+c.clientWidth)) return; userScrollAt=Date.now(); },{passive:true,capture:true}));
  function selInConv(){ const s=window.getSelection(); if(!s||s.isCollapsed||!s.rangeCount) return false; const c=$("conv"); return !!c&&c.contains(s.getRangeAt(0).commonAncestorContainer); }
  function closeCtx(){ if(ctx){ ctx.remove(); ctx=null; } if(convPending&&!selInConv()) renderPanel(); }
  document.addEventListener("contextmenu",e=>{
    const msgEl=e.target.closest("#conv .message"); closeCtx();
    if(!msgEl) return;
    const selTxt=String(window.getSelection()||"").trim();
    let text=selTxt;
    if(!text){ const c=msgEl.cloneNode(true); c.querySelectorAll(".who,.st,button").forEach(x=>x.remove()); text=c.innerText.trim(); }
    if(!text||!sel) return;
    e.preventDefault();
    ctx=document.createElement("div"); ctx.className="ctx"; ctx.setAttribute("role","menu");
    ctx.innerHTML=`<button role="menuitem" data-fork>new thread from ${selTxt?"this selection":"this message"}</button>`;
    document.body.appendChild(ctx);
    const r=ctx.getBoundingClientRect();
    ctx.style.left=Math.min(e.clientX,innerWidth-r.width-8)+"px"; ctx.style.top=Math.min(e.clientY,innerHeight-r.height-8)+"px";
    ctx.querySelector("[data-fork]").onclick=async()=>{ const src=sel, st=S.threads[src]; closeCtx();
      // made at once, in parallel: it doesn't wait behind anything that is running
      try{ const j=await post("/api/threads/from-text",{source:src,text}); sel=j.thread; render(); }
      catch(err){ if(!/not found/.test(err.message)){ status(err.message,true); return; }
        // older board server without the endpoint: hand it to the orchestrator instead
        try{ await post("/api/send",{thread:"ORCH",text:"make a thread from this: "+text+String.fromCharCode(10,10)+"(from "+src+": "+((st&&st.title)||"")+" · "+location.origin+"/#"+src+")"}); sel="ORCH"; render(); }catch(e2){ status(e2.message,true); } } };
  });
  document.addEventListener("keydown",e=>{ if(e.key==="Escape") closeCtx(); });
  // close only on the user's own scrolling (wheel / resize), not on the board's own scrollTop updates
  window.addEventListener("wheel",closeCtx,{passive:true});
  window.addEventListener("resize",closeCtx);
  document.addEventListener("selectionchange",()=>{ if(convPending&&!ctx&&!selInConv()) renderPanel(); });
  function goHash(){ const h=decodeURIComponent(location.hash.slice(1)); if(h&&S.threads[h]){ sel=h; render(); } }
  window.addEventListener("hashchange",goHash);

  document.addEventListener("click",async e=>{
    if(ctx&&!e.target.closest(".ctx")) closeCtx();
    const cp=e.target.closest("[data-copy]"); if(cp){ e.stopPropagation(); const m=S.messages.find(x=>x.id===cp.dataset.copy); if(!m) return;
      const txt = cp.dataset.kind==="a" ? (stripSummary(m.answer)||m.answer||"") : (m.text||"");
      if(await copyText(txt)){ cp.textContent="copied ✓"; cp.classList.add("done"); setTimeout(()=>{ cp.textContent="copy"; cp.classList.remove("done"); },1500); } else status("couldn't copy",true);
      return; }
    const wm=e.target.closest("[data-why-more]"); if(wm){ e.stopPropagation(); const id=wm.dataset.whyMore; moreWhy.has(id)?moreWhy.delete(id):moreWhy.add(id); renderTable(); return; }
    const wy=e.target.closest("[data-why]"); if(wy){ e.stopPropagation(); const id=wy.dataset.why; if(openWhy.has(id)){ openWhy.delete(id); moreWhy.delete(id); } else openWhy.set(id,wy.dataset.dec); renderTable(); return; }
    const pn=e.target.closest("[data-pin]"); if(pn){ e.stopPropagation(); try{ await post("/api/pin",{thread:pn.dataset.pin,on:pn.dataset.on==="1"}); }catch(err){ status(err.message,true); } return; }
    const so=e.target.closest("[data-snooze-open]"); if(so){ e.stopPropagation(); snoozeOpen = snoozeOpen===so.dataset.snoozeOpen ? null : so.dataset.snoozeOpen; renderTable(); return; }
    const sz=e.target.closest("[data-snooze]"); if(sz){ e.stopPropagation(); snoozeOpen=null; renderTable(); try{ await post("/api/snooze",{thread:sz.dataset.thread,hours:Number(sz.dataset.snooze)}); }catch(err){ status(err.message,true); } return; }
    if(snoozeOpen){ snoozeOpen=null; renderTable(); }
    const as=e.target.closest("[data-act-status]"); if(as){ e.stopPropagation(); as.disabled=true; try{ await post("/api/status",{thread:as.dataset.thread,status:as.dataset.actStatus,by:"you"}); }catch(err){ as.disabled=false; status(err.message,true); } return; }
    const ac=e.target.closest("[data-act-cont]"); if(ac){ e.stopPropagation(); ac.disabled=true; try{ await post("/api/continue",{thread:ac.dataset.actCont}); }catch(err){ ac.disabled=false; status(err.message,true); } return; }
    const ast=e.target.closest("[data-act-stop]"); if(ast){ e.stopPropagation(); ast.disabled=true; try{ await post("/api/stop",{thread:ast.dataset.actStop}); }catch(err){ ast.disabled=false; status(err.message,true); } return; }
    const ap=e.target.closest("[data-act-perm]"); if(ap){ e.stopPropagation(); ap.disabled=true; try{ await post("/api/permission",{id:ap.dataset.actPerm,allow:ap.dataset.allow==="1",always:false}); }catch(err){ status(err.message,true); } return; }
    const ao=e.target.closest("[data-act-opt]"); if(ao){ e.stopPropagation(); const t=S.threads[ao.dataset.thread]; const o=t&&(t.options||[])[+ao.dataset.actOpt]; if(!o) return; ao.disabled=true;
      try{ const j=await post("/api/send",{thread:t.id,text:o.text||o.label,by:"you"}); if(sel!==t.id){ sel=t.id; render(); } status(j.queued?"it's busy; this starts when the current run ends.":"",false); }catch(err){ ao.disabled=false; status(err.message,true); } return; }
    const go=e.target.closest("a[data-go]"); if(go){ e.preventDefault(); if(S.threads[go.dataset.go]){ sel=go.dataset.go; render(); } return; }
    const lo=e.target.closest("a[data-open]"); if(lo){ e.preventDefault(); e.stopPropagation(); post("/api/open",{path:lo.dataset.open}).catch(err=>status(err.message,true)); return; }
    const ov=e.target.closest("[data-override]"); if(ov){ e.preventDefault(); e.stopPropagation(); const qm=S.messages.find(x=>x.id===ov.dataset.mid);
      try{ if(qm&&qm.state==="queued") await post("/api/delete",{id:qm.id}); else await post("/api/stop",{thread:ov.dataset.override}); status("overridden: write what you want instead."); $("msg").focus({preventScroll:true}); }catch(err){ status(err.message,true); } return; }
    const tab=e.target.closest(".tab"); if(tab){ filter=tab.dataset.f; render(); return; }
    const row=e.target.closest("tbody tr[data-t]"); if(row){ sel=row.dataset.t; status(""); render(); if(!$("msg").disabled) $("msg").focus({preventScroll:true});
      if(matchMedia("(max-width:820px)").matches) document.querySelector(".panel").scrollIntoView({block:"start",behavior:"smooth"});   // narrow: back up to the panel
      return; }
    const qb=e.target.closest(".quick .button"); if(qb&&(qb.dataset.i!=null||qb.dataset.oi!=null)){ const t=S.threads[sel]; if(!t) return;
      const m=qb.dataset.oi!=null&&S.messages.find(x=>x.id===qb.dataset.mid);
      const o=qb.dataset.oi!=null ? m&&(m.options||[])[+qb.dataset.oi] : (t.options||[])[+qb.dataset.i];
      if(o){ qb.disabled=true; send(o.text||o.label); } return; }
    const dx=e.target.closest("[data-dismiss]"); if(dx){ dismissed.add(dx.dataset.dismiss); saveDismissed(); renderPanel(); return; }
    const dg=e.target.closest("[data-dock-go]"); if(dg){ const el=[...$("conv").querySelectorAll(".message[data-mid]")].find(x=>x.dataset.mid===dg.dataset.dockGo); if(el) el.scrollIntoView({block:"center",behavior:"smooth"}); return; }
    const del=e.target.closest("[data-del]"); if(del){ try{ await post("/api/delete",{id:del.dataset.del}); status("removed. it won't run."); }catch(err){ status(err.message,true); } return; }
    const qe=e.target.closest("[data-qedit]"); if(qe){ editing=qe.dataset.qedit; renderPanel(); const ta=$("q-edit"); if(ta){ ta.focus({preventScroll:true}); ta.setSelectionRange(ta.value.length,ta.value.length); } return; }
    if(e.target.closest("[data-qcancel]")){ editing=null; renderPanel(); return; }
    const qs=e.target.closest("[data-qsave]"); if(qs){ const ta=$("q-edit"); try{ await post("/api/edit",{id:qs.dataset.qsave,text:ta?ta.value:""}); editing=null; renderPanel(); }catch(err){ status(err.message,true); } return; }
    const qn=e.target.closest("[data-qnow]"); if(qn){ qn.disabled=true; try{ await post("/api/send-now",{id:qn.dataset.qnow}); }catch(err){ status(err.message,true); } return; }
    const rv=e.target.closest("[data-revoke]"); if(rv){ try{ await post("/api/revoke",{thread:sel,tool:rv.dataset.revoke}); status("it will ask again for this."); }catch(err){ status(err.message,true); } return; }
    const pb=e.target.closest("[data-perm]"); if(pb){ pb.disabled=true; try{ await post("/api/permission",{id:pb.dataset.perm,allow:pb.dataset.allow==="1",always:pb.dataset.always==="1"}); status(pb.dataset.allow==="1"?"allowed.":"denied."); }catch(err){ status(err.message,true); } return; }
    const cb=e.target.closest("#cleankey"); if(cb){ const t=S.threads[sel]; if(!t) return;
      if(!confirm("Clean "+t.id+"'s history?\n\nIts board messages are archived and its next message starts a fresh conversation. The old conversation stays saved on disk.")) return;
      cb.disabled=true; try{ await post("/api/clear",{thread:t.id}); }catch(err){ status(err.message,true); } finally{ renderPanel(); } return; }
    const cmb=e.target.closest("#compactkey"); if(cmb){ const t=S.threads[sel]; if(!t) return; cmb.disabled=true;
      try{ await post("/api/compact",{thread:t.id}); status(t.id==="ORCH"?"compacting the orchestrator's conversation hard…":"compacting "+t.id+"'s conversation…"); }catch(err){ status(err.message,true); } finally{ renderPanel(); } return; }
    const k=e.target.closest("#runkey"); if(k){ const t=S.threads[sel]; if(!t) return; k.disabled=true;
      try{ if(t.run==="running"){ await post("/api/stop",{thread:sel}); status("stopped."); } else { await post("/api/continue",{thread:sel}); status("running."); } }catch(err){ status(err.message,true); } return; }
    if(e.target.closest("#orb")) send($("msg").value);
  });
  // "/" skill picker: type /name (or $name) in the text box to link one of the agent's skills
  const skillCache={}; let pick={open:false,items:[],i:0,start:0};
  async function skillsFor(tid){
    const c=skillCache[tid]; if(c&&Date.now()-c.at<300000) return c.list;
    try{ const r=await fetch("/api/skills?thread="+encodeURIComponent(tid)); const j=await r.json(); skillCache[tid]={at:Date.now(),list:j.skills||[]}; return skillCache[tid].list; }catch(e){ return []; }
  }
  function closePick(){ pick.open=false; const p=$("skill-pick"); if(p){ p.hidden=true; p.innerHTML=""; } }
  function drawPick(){
    const p=$("skill-pick");
    p.innerHTML=pick.items.length?pick.items.map((s,k)=>`<button type="button" class="sk" role="option" data-sk="${k}" aria-selected="${k===pick.i}"><b>/${esc(s.name)}</b><span>${esc(s.description||"")}</span></button>`).join(""):`<div class="sk-none">no skill matches</div>`;
    p.hidden=false; const cur=p.querySelector('[aria-selected="true"]'); if(cur) cur.scrollIntoView({block:"nearest"});
  }
  async function updatePick(){
    const ta=$("msg"); if(!ta||!sel){ closePick(); return; }
    const before=ta.value.slice(0,ta.selectionStart), m=before.match(/(^|\s)([\/$])([\w:.-]*)$/);
    if(!m||ta.selectionStart!==ta.selectionEnd){ closePick(); return; }
    const q=m[3].toLowerCase().replace(/^[\w-]+:/,""), list=await skillsFor(sel);
    if(!list.length){ closePick(); return; }
    const starts=list.filter(s=>s.name.toLowerCase().startsWith(q)), has=list.filter(s=>!s.name.toLowerCase().startsWith(q)&&(s.name.toLowerCase().includes(q)||(q.length>2&&(s.description||"").toLowerCase().includes(q))));
    pick={open:true,items:starts.concat(has).slice(0,40),i:0,start:before.length-m[3].length-1};
    drawPick();
  }
  function choosePick(k){
    const s=pick.items[k], ta=$("msg"); if(!s||!ta) return closePick();
    const end=ta.selectionStart, rest=ta.value.slice(end).replace(/^[\w:.-]*/,"");
    ta.value=ta.value.slice(0,pick.start)+"/"+s.name+" "+rest.replace(/^ /,"");
    const pos=pick.start+s.name.length+2; ta.setSelectionRange(pos,pos); closePick(); ta.focus();
  }
  document.addEventListener("input",e=>{ if(e.target.id==="msg") updatePick(); });
  document.addEventListener("click",e=>{ const b=e.target.closest("[data-sk]"); if(b){ e.preventDefault(); choosePick(+b.dataset.sk); } else if(!e.target.closest("#msg")) closePick(); });
  document.addEventListener("keydown",e=>{
    if(e.target.id==="msg"&&pick.open){
      if(e.key==="ArrowDown"||e.key==="ArrowUp"){ if(!pick.items.length) return; e.preventDefault(); pick.i=(pick.i+(e.key==="ArrowDown"?1:-1)+pick.items.length)%pick.items.length; drawPick(); return; }
      if((e.key==="Enter"||e.key==="Tab")&&!e.shiftKey&&pick.items.length){ e.preventDefault(); e.stopImmediatePropagation(); choosePick(pick.i); return; }
      if(e.key==="Escape"){ e.preventDefault(); closePick(); return; }
    }
  },true);
  document.addEventListener("keydown",e=>{
    if(e.target.matches("tbody tr[data-t]")&&(e.key==="Enter"||e.key===" ")){ e.preventDefault(); e.target.click(); }
    if(e.target.id==="msg"&&e.key==="Enter"&&!e.shiftKey&&!e.isComposing){ e.preventDefault(); send(e.target.value); }
  });

  function connect(){
    const es=new EventSource("/api/events");
    es.onopen=()=>{ connected=true; $("notice").hidden=true; tick(); flushOutbox(); };
    es.onmessage=ev=>{ S=JSON.parse(ev.data); dataAt=Date.now();
      if(!sel){ const h=decodeURIComponent(location.hash.slice(1)); if(h&&S.threads[h]){ sel=h; history.replaceState(null,"",location.pathname); } else if(S.threads.ORCH) sel="ORCH"; else { const first=Object.values(S.threads).sort((a,b)=>a.id.localeCompare(b.id)).find(t=>t.status==="need"); if(first) sel=first.id; } }
      render(); };
    es.onerror=()=>{ connected=false; tick(); renderPanel();
      fetch("/api/state",{cache:"no-store"}).then(r=>{ if(r.status===401){ const n=$("notice"); n.textContent=SIGNED_OUT; n.hidden=false; } }).catch(()=>{}); };
  }
  // the board page reloads itself when index.html, board.js or board.css changes, so an open tab never runs old code.
  // it waits while you're typing, editing a waiting message, selecting text or using the right-click menu.
  let pageSig=null;
  const sigOf=s=>{ let x=0; for(let i=0;i<s.length;i++) x=(x*31+s.charCodeAt(i))|0; return s.length+":"+x; };
  const PAGE_FILES=["/","/static/board.js","/static/board.css"];
  async function checkPage(){
    try{
      // a file that doesn't answer (being written, server restarting) skips this round instead of reloading into a broken page
      const texts=await Promise.all(PAGE_FILES.map(async u=>{ const r=await fetch(u,{cache:"no-store"}); if(!r.ok) throw new Error(u); return r.text(); }));
      const sig=texts.map(sigOf).join("|");
      if(pageSig===null){ pageSig=sig; return; }
      if(sig===pageSig) return;
      const busy=$("msg").value.trim()||$("q-edit")||ctx||selInConv();
      if(busy) return;
      if(sel) history.replaceState(null,"","#"+sel);   // come back to the same thread
      location.reload();
    }catch(e){}
  }
  checkPage(); setInterval(checkPage,4000);
  connect(); tick();
})();
