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
  // the orchestrator's chat on a page of its own (/panel): the panel only, always on the orchestrator, so it can float
  // in a window of its own while the board's main window shows a thread or the cards. it keeps no selection, view or
  // scroll of the main window's, and writes none of them
  const SOLO=location.pathname==="/panel";
  if(SOLO){ document.body.classList.add("solo"); $("p-sub").textContent=""; }   // no rows here to click
  let S={threads:{},messages:[],permissions:[]}, threads=[], filter="need", sel=SOLO?"ORCH":null, connected=false, dataAt=null;
  const LABEL={need:"needs you",working:"working",done:"done"};
  // the line above a tab's rows that says what the tab holds (no tab has one now)
  const TAB_NOTE={};   // three states only: working, needs you, done (there is no "waiting" tab)
  const SNOOZE=[["1 hour",1],["1 day",24],["3 days",72],["1 week",168],["1 month",720]];
  let snoozeOpen=null;
  const snoozed=t=>!!(t&&t.snoozeUntil&&Date.parse(t.snoozeUntil)>Date.now());
  // a thread on hold (moved to the cloud, or stopped on an order): nothing starts it until you write to it. it stays
  // in its tab but sinks to the bottom, dimmed, and doesn't count as "needs you"
  const onHold=t=>!!(t&&t.hold&&t.status!=="done");
  // who holds it: you (the page, your stop) or the orchestrator (relaying an order, or parking a thread until
  // something else happens, such as an experiment's judge). a hold the orchestrator set is not yours: its row sits
  // under "working" and says so; a hold you set stays under "needs you". neither is a card in the deck: a hold waits
  // for what its reason says, and you lift it whenever you write to the thread (12 Dec: 13 parked experiment threads
  // filled the deck as "kept for you")
  const heldByYou=t=>onHold(t)&&t.hold.by==="user";
  // who made a decision or a change (board/actors.py): short names for rows, the words for a sentence
  const ACTOR_SHORT={user:"you",orchestrator:"orchestrator",engine:"decision engine",agent:"agent",reviewer:"reviewer",rule:"board"};
  const ACTOR_WORDS={user:"you",orchestrator:"the orchestrator",engine:"the decision engine",agent:"the thread's agent",reviewer:"a reviewer",rule:"a board rule"};
  const actorShort=a=>ACTOR_SHORT[a]||ACTOR_SHORT.rule, actorWords=a=>ACTOR_WORDS[a]||ACTOR_WORDS.rule;
  const holdWho=t=>heldByYou(t)?"held by you":"held by "+actorWords((t.hold||{}).actor||"orchestrator");
  const holdLine=t=>`<div class="row-dim clamp"><b>${holdWho(t)}</b> ${esc(t.hold.why||"")}${heldByYou(t)?" · write to it to go on":" · nothing needed from you"}</div>`;
  // a thread whose own review runs in a review thread: nothing runs in the row itself, so it says where the work is
  // (13 Dec: four rows said "working" with no run, each waiting for a review in another thread)
  // a research thread's result (board/followups.py): what it found, what it recommends, what it costs, and what became of
  // each recommended action: the thread made for it, or "your choice"
  const followState=a=>{ const n=a.thread&&S.threads[a.thread]; return n?{txt:`${a.thread} · ${n.status==="done"?"done":n.startWhen?(n.startWhen.blocked?"blocked":"waits to start"):n.status==="need"?"needs you":"working"}`,thread:a.thread}
    : a.where==="user"?{txt:"your choice: "+(a.why||"")}:{txt:"to be made into a thread"}; };
  // "4 follow-ups: 2 started, 2 wait for your choice": what became of a finished research's recommended actions
  const followSum=t=>{ const f=t&&t.followups; if(!f) return ""; if(f.missing) return "finished without its list of recommended actions";
    const acts=f.actions||[]; if(!acts.length) return "nothing to follow up";
    const mine=acts.filter(a=>a.thread).length, ask=acts.filter(a=>!a.thread&&a.where==="user").length, left=acts.length-mine-ask;
    return `${acts.length} follow-up${acts.length>1?"s":""}: ${mine} started${ask?`, ${ask} wait for your choice`:""}${left?`, ${left} not made yet`:""}`; };
  const followOf=t=>{ const o=t&&t.followUpOf; if(!o) return ""; const src=S.threads[o.thread], a=src&&src.followups&&(src.followups.actions||[]).find(x=>x.id===o.action);
    return `<div class="row-snooze">follow-up of ${esc(o.thread)}${a?" · "+esc(a.title):""}</div>`; };
  const followLine=t=>{ const s=followSum(t); return followOf(t)+(s?`<div class="row-snooze">result: ${esc(s)}</div>`:""); };
  const followBlock=t=>{ const f=t&&t.followups; if(!f) return "";
    if(f.missing) return `<div class="screen need"><div class="sc-h">no list of recommended actions</div><p>This research ended without the list the board asks for; the orchestrator asks it to add one.</p></div>`;
    const acts=(f.actions||[]).map(a=>{ const st=followState(a); return `<li><b>${esc(a.title)}</b>${a.after&&a.after.length?` <span class="sc-now">(after ${esc(a.after.join(", "))})</span>`:""}<div class="sc-now">${st.thread?`<a href="#" data-goto="${esc(st.thread)}">${esc(st.txt)}</a>`:esc(st.txt)}</div></li>`; }).join("");
    return `<div class="screen followups"><div class="sc-h">result</div>`
      +(f.found?`<p><b>found</b> ${esc(f.found)}</p>`:"")+(f.recommends?`<p><b>recommends</b> ${esc(f.recommends)}</p>`:"")+(f.costs?`<p><b>costs</b> ${esc(f.costs)}</p>`:"")
      +(acts?`<ol class="fu-list">${acts}</ol>`:`<p class="sc-now">no recommended actions</p>`)+`</div>`; };
  const reviewLine=t=>{ const r=t&&t.waitingReview&&S.threads[t.waitingReview];
    return r&&t.status!=="done"&&!r.reviewDone&&r.status!=="done" ? `<div class="row-snooze">in review by <a href="#${esc(r.id)}" data-go="${esc(r.id)}">${esc(r.id)}</a> · its verdict comes back here</div>` : ""; };
  // a thread that waits to start (made with a start condition): its agent runs once the board sees the condition hold
  const waitStart=t=>!!(t&&t.startWhen&&t.status!=="done");
  // parked (server word): not finished, and the board can't take it further. there is no "waiting" tab: it is in
  // "needs you", and its row says what is open (the server's own line, or this note from an older server)
  const parked=t=>!!(t&&t.parked&&t.status==="need"&&!t.complete&&nothing(t.needs));
  // a thread the board moved to another engine because its account ran out (board/continuity.py row_note)
  const movedLine=t=>{ const m=t&&t.movedFrom; return m&&m.from&&m.to ? `<div class="row-snooze" title="${esc((m.at||"")+(m.when?" · resets "+m.when:""))}">moved from ${esc(m.from)} to ${esc(m.to)}: ${esc(m.why||"")}</div>` : ""; };
  // what a parked thread waits for, in its note's own words; "" when that is just its LEFT line (shown on the row anyway)
  const parkOwn=t=>{ const n=((t.parked||{}).note||"").trim(); return n&&n!==(t.left||"").trim() ? n : ""; };
  // the same, or the plain words when it has no note of its own
  const parkNote=t=>parkOwn(t)||"not finished · nothing is needed from you now";
  function untilText(iso){ if(!iso||isNaN(new Date(iso))) return ""; const d=new Date(iso); const sameDay=d.toDateString()===new Date().toDateString();
    return sameDay ? hm(iso) : d.toLocaleString("en-GB",{weekday:"short",day:"numeric",month:"short",hour:"2-digit",minute:"2-digit",hourCycle:"h23"}); }
  // the waiting row's line: "waits for: <its note>" (a note that itself starts with "waits for" says it once), or the
  // plain words when it has no note of its own. a thread that only its agent's report keeps open (parked.on is
  // "report") waits for nobody, and its label says so. under it, one small line: since when it waits, and why
  // (parked.why, the server's own sentence; an older server sends none, and one that only repeats the note is left out).
  // the line is cut after three lines like the row's other lines; all of the sentence is one hover away
  const parkLine=t=>{ const p=t.parked||{}, own=parkOwn(t).replace(/^(?:it\s+)?(?:waits|is\s+waiting|waiting)\s+(?:for|on)\s+(?=\S)/i,""), rep=p.on==="report";
    const why=String(p.why||"").trim(), said=why!==String(p.note||"").trim()?why:"", small=[p.at&&!isNaN(Date.parse(p.at))?"since "+untilText(p.at):"", said].filter(Boolean).join(" · ");
    return `<div class="row-park clamp"><b>${rep?"kept open by its report"+(own?":":""):own?"waits for:":"waiting"}</b>${own||!rep?" "+esc(own||parkNote(t)):""}</div>`
      +(small?`<div class="row-since clamp"${said?` title="${esc(said)}"`:""}>${esc(small)}</div>`:""); };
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
    return (/^https?:/i.test(u)?`<a href="${u}" target="_blank" rel="noopener noreferrer">${u}</a>`:`<a href="#" class="loc" data-open="${u}" data-fpath="${u}" title="${u}">${u}</a>`)+rest; });
  // tiny markdown: only **bold**, [text](http-link or path) and bare links; everything else stays plain, escaped text
  const md=s=>linkBare(esc(s).split(location.origin+"/#").map((part,i,a)=>i===0?part:a[i-1].endsWith("(")?location.origin+"/#"+part:part.replace(/^([A-Za-z0-9]+)/,(m,id)=>`[${id}](${location.origin}/#${id})`)).join("").replace(/\*\*([^*\n]+?)\*\*/g,"<b>$1</b>").replace(/\[([^\]\n]+)\]\((https?:\/\/[^)\s"<>]+)\)/g,(m,t,u)=>u.startsWith(location.origin+"/#")?`<a href="${u}" data-go="${u.split("#")[1]}">${t}</a>`:`<a href="${u}" target="_blank" rel="noopener noreferrer">${t}</a>`).replace(/\[([^\]\n]+)\]\(((?:[A-Za-z]:[\\\/]|\\\\)[^)\n"<>]+)\)/g,(m,t,u)=>`<a href="#" class="loc" data-open="${u}" title="${u}">${t}</a>`));

  // block markdown: ``` code fences, | tables |, `inline code`; everything else goes through md()
  const inl=t=>fileMark(md(t).replace(/`([^`\n]+)`/g,"<code class=\"ic\">$1</code>"));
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
  // file links (board/filelinks.py, 14 Dec: on a phone the user couldn't open docs/design/remote-boards.md named in an
  // answer). every path in an answer (docs/x.md, board/drivers.py, C:/x/y.py, path:line) is marked here; the board says
  // which of them are files of that thread (POST /api/files/check), and only those become links. a tap opens the file in
  // the board's own reader (a dialog over the page: closing it leaves you on the same card or message)
  const FILE_RE=/(?<![\w.\/\\:@~#$%-])(?:[A-Za-z]:\/|\/|\.{1,2}\/)?(?:[\w@+~-][\w.@+~-]*\/)+[\w@+~-][\w.@+~-]*\.[A-Za-z0-9]{1,10}(?::\d{1,7}(?:[:-]\d{1,7})?|#L\d{1,7}(?:-L?\d{1,7})?)?(?![\w\/])/g;
  const BARE_RE=/^[\w@+~-][\w.@+~-]*\.[A-Za-z][A-Za-z0-9]{0,9}(?::\d{1,7}(?:[:-]\d{1,7})?|#L\d{1,7}(?:-L?\d{1,7})?)?$/;
  const fspan=p=>`<span class="fpath" data-fpath="${p}">${p}</span>`;
  // in already-escaped html: text outside links and code blocks gets its paths marked; inside `inline code` a lone file
  // name (server.py) counts too. a path that is already a link (a C:\ path's "open" link) gets its mark on the link
  function fileMark(h){ let inA=0, inPre=0, inCode=0;
    return String(h).split(/(<[^>]*>)/).map(tok=>{
      if(tok.startsWith("<")){ const m=tok.match(/^<(\/?)(a|pre|code)\b/i); if(m){ const d=m[1]?-1:1, k=m[2].toLowerCase(); if(k==="a") inA+=d; else if(k==="pre") inPre+=d; else inCode+=d; } return tok; }
      if(!tok||inA>0||inPre>0) return tok;
      if(inCode>0&&BARE_RE.test(tok.trim())&&!/^\d/.test(tok.trim())) return tok.replace(tok.trim(),fspan(tok.trim()));
      return tok.replace(FILE_RE,m=>/^\.{1,2}\/?$/.test(m)?m:fspan(m)); }).join(""); }
  const fileKnown=new Map();       // "thread|path" -> {at, hit (the board's answer) or null}
  let fileAsking=false, fileTimer=null;
  const fileTid=el=>{ const s=el.closest("[data-tid]"); return s?s.dataset.tid:(typeof sel==="string"&&sel?sel:"ORCH"); };
  function fileApply(el,hit){ el.dataset.fok=hit?"1":"0"; if(!hit) return;
    el.classList.add("flink"); if(el.tagName!=="A"){ el.setAttribute("role","link"); el.tabIndex=0; }
    el.title="open "+hit.rel+(hit.line?" at line "+hit.line:"")+(hit.where&&hit.where!=="the thread's folder"?" ("+hit.where+")":""); }
  async function fileScan(){ fileTimer=null; if(fileAsking) return;
    const want=new Map();
    document.querySelectorAll("[data-fpath]:not([data-fok])").forEach(el=>{ const tid=fileTid(el), k=tid+"|"+el.dataset.fpath, kn=fileKnown.get(k);
      if(kn&&(kn.hit||Date.now()-kn.at<60000)) return fileApply(el,kn.hit);
      if(!want.has(tid)) want.set(tid,new Set()); want.get(tid).add(el.dataset.fpath); });
    if(!want.size) return;
    fileAsking=true;
    try{ for(const [tid,ps] of want){ const paths=[...ps].slice(0,200);
        let j; try{ j=await post("/api/files/check",{thread:tid,paths}); }catch(e){ j={found:{}}; }   // an older board: no links
        paths.forEach(p=>fileKnown.set(tid+"|"+p,{at:Date.now(),hit:(j.found||{})[p]||null})); } }
    finally{ fileAsking=false; }
    fileSoon(); }
  const fileSoon=()=>{ if(!fileTimer) fileTimer=setTimeout(fileScan,60); };
  new MutationObserver(fileSoon).observe(document.documentElement,{childList:true,subtree:true});
  // the reader: markdown drawn (headings, lists, quotes, tables, code), any other text as numbered lines with the named
  // line in view. ✕ (or the phone's back) closes it
  function mdFile(src){
    const lines=String(src||"").split(/\r?\n/), out=[]; let i=0, para=[];
    const flush=()=>{ if(para.length){ out.push(`<p>${inl(para.join("\n"))}</p>`); para=[]; } };
    const LI=/^(\s*)([-*+]|\d{1,4}[.)])\s+(.*)$/;
    while(i<lines.length){ const l=lines[i];
      if(/^\s*(```|~~~)/.test(l)){ flush(); const fence=l.trim().slice(0,3), body=[]; i++; while(i<lines.length&&!lines[i].trim().startsWith(fence)) body.push(lines[i++]); i++; out.push(`<pre class="md-code">${esc(body.join("\n"))}</pre>`); continue; }
      const h=l.match(/^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/); if(h){ flush(); const lv=Math.min(6,h[1].length+1); out.push(`<h${lv} class="fv-h">${inl(h[2])}</h${lv}>`); i++; continue; }
      if(/^\s{0,3}([-*_])(\s*\1){2,}\s*$/.test(l)){ flush(); out.push("<hr>"); i++; continue; }
      if(/^\s*\|.*\|\s*$/.test(l)){ flush(); const rows=[]; while(i<lines.length&&/^\s*\|.*\|\s*$/.test(lines[i])) rows.push(lines[i++]);
        const cells=r=>r.trim().replace(/^\||\|$/g,"").split("|").map(c=>c.trim()), body=rows.filter(r=>!/^\s*\|[\s:|-]+\|\s*$/.test(r)), head=body.shift();
        out.push(`<div class="md-tw"><table class="md-t"><thead><tr>${cells(head||"").map(c=>`<th>${inl(c)}</th>`).join("")}</tr></thead><tbody>${body.map(r=>`<tr>${cells(r).map(c=>`<td>${inl(c)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`); continue; }
      if(/^\s*>/.test(l)){ flush(); const q=[]; while(i<lines.length&&/^\s*>/.test(lines[i])) q.push(lines[i++].replace(/^\s*>\s?/,"")); out.push(`<blockquote>${mdFile(q.join("\n"))}</blockquote>`); continue; }
      if(LI.test(l)){ flush(); const stack=[]; let html="";
        while(i<lines.length&&(LI.test(lines[i])||(/^\s+\S/.test(lines[i])&&stack.length))){ const m=lines[i].match(LI);
          if(!m){ html+=" "+inl(lines[i].trim()); i++; continue; }
          const ind=m[1].replace(/\t/g,"    ").length, tag=/\d/.test(m[2])?"ol":"ul";
          while(stack.length&&ind<stack[stack.length-1].ind){ html+=`</li></${stack.pop().tag}>`; }
          if(stack.length&&ind===stack[stack.length-1].ind&&tag!==stack[stack.length-1].tag) html+=`</li></${stack.pop().tag}>`;
          if(!stack.length||ind>stack[stack.length-1].ind){ stack.push({ind,tag}); html+=`<${tag}><li>`; } else html+="</li><li>";
          html+=inl(m[3].replace(/^\[([ xX])\]\s+/,(x,c)=>c===" "?"☐ ":"☑ ")); i++; }
        while(stack.length) html+=`</li></${stack.pop().tag}>`; out.push(html); continue; }
      if(!l.trim()){ flush(); i++; continue; }
      para.push(l); i++; }
    flush(); return out.join(""); }
  function fileLines(text,line){ return `<div class="fv-text">${String(text).split(/\r?\n/).map((l,k)=>`<div class="fv-l${k+1===line?" fv-hit":""}" data-n="${k+1}"><span class="fv-n">${k+1}</span><span class="fv-t">${fileMark(esc(l))||" "}</span></div>`).join("")}</div>`; }
  let fileOpen=null, fileBacking=null; const fileBackDone=[];
  function fileDlg(){ let d=$("fv"); if(d) return d;
    d=document.createElement("dialog"); d.id="fv"; d.className="fv"; d.setAttribute("aria-labelledby","fv-h");
    d.innerHTML=`<div class="fv-head"><button class="fv-btn fv-x" id="fv-x" aria-label="back" title="back to where you were">‹ back</button><div class="fv-tl"><strong id="fv-h"></strong><span class="fv-where" id="fv-where"></span></div><button class="fv-btn fv-mode" id="fv-mode" hidden></button></div><div class="fv-body" id="fv-body" tabindex="0"></div>`;
    document.body.appendChild(d);
    d.addEventListener("cancel",e=>{ e.preventDefault(); fileClose(); });
    $("fv-x").addEventListener("click",()=>fileClose());
    $("fv-mode").addEventListener("click",()=>{ if(fileOpen){ fileOpen.raw=!fileOpen.raw; fileDraw(); } });
    // the phone's back closes the reader; the back the reader itself took on ✕ is only waited for (fileBacking)
    window.addEventListener("popstate",()=>{ if(fileBacking){ fileBacking=null; fileBackDone.splice(0).forEach(f=>f()); return; }
      if(fileOpen&&!(history.state&&history.state.fv)) fileClose(true); });
    return d; }
  function fileDraw(){ const f=fileOpen, d=fileDlg(), body=$("fv-body"), j=f.j;
    $("fv-h").textContent=j.rel; $("fv-where").textContent=j.where+(j.line?" · line "+j.line:"")+(j.cut?" · only the first 1 MB":"");
    const md=j.kind==="markdown"; $("fv-mode").hidden=!md; $("fv-mode").textContent=f.raw?"rendered":"as text";
    body.innerHTML=md&&!f.raw?`<div class="fv-md">${mdFile(j.text)}</div>`:fileLines(j.text,j.line);
    body.scrollTop=0; const hit=body.querySelector(".fv-hit"); if(hit) hit.scrollIntoView({block:"center"});
    if(!d.open) d.showModal(); }
  async function fileShow(tid,path,from){
    let j; try{ const r=await fetchWithin("/api/file?thread="+encodeURIComponent(tid)+"&path="+encodeURIComponent(path),{cache:"no-store"},30000);
      j=await r.json().catch(()=>({})); if(!r.ok) throw new Error(j.error||"couldn't open it"); }
    catch(e){ status(e.message,true); return; }
    if(fileBacking) await new Promise(ok=>{ fileBackDone.push(ok); setTimeout(ok,600); });   // the last close's back first
    const d=fileDlg(), again=!!fileOpen; d.dataset.tid=tid;
    fileOpen={j, raw:j.kind==="markdown"&&!!j.line, from:again?fileOpen.from:from};
    if(!again){ try{ history.pushState({...(history.state||{}),fv:1},""); }catch(e){} }
    fileDraw(); }
  function fileClose(popped){ const d=$("fv"); if(!fileOpen) return; const from=fileOpen.from; fileOpen=null;
    if(d&&d.open) d.close();
    if(!popped&&history.state&&history.state.fv){ try{ fileBacking=true; history.back(); setTimeout(()=>{ fileBacking=null; },600); }catch(e){ fileBacking=null; } }
    if(from&&from.isConnected) try{ from.focus({preventScroll:true}); }catch(e){} }
  const fileHit=e=>{ const el=e.target.closest&&e.target.closest('[data-fpath][data-fok="1"]'); if(!el) return;
    e.preventDefault(); e.stopPropagation(); fileShow(fileTid(el),el.dataset.fpath,el); };
  document.addEventListener("click",fileHit,true);
  document.addEventListener("keydown",e=>{ if(e.key==="Enter"&&e.target.matches&&e.target.matches('span[data-fpath][data-fok="1"]')) fileHit(e); },true);
  function since(ms){ if(ms==null||isNaN(ms)) return "—"; const s=Math.max(0,Math.round((Date.now()-ms)/1000)); if(s<30) return "just now"; if(s<60) return s+" s ago"; const m=Math.round(s/60); if(m<60) return m+" min ago"; return Math.round(m/60)+" h ago"; }
  // a time of day, 24-hour (18:21), never am/pm whatever the browser's locale: a message's time shows on hover only, in the chat and in the
  // screens alike (14 Dec: the screens are the chat in another design: same messages, same labels)
  // when a screen's question was asked, always in view (13 Dec): "asked 18:21", with the date when it is not today ("asked 12 Dec 22:40",
  // with the year when it is not this year)
  const askedAt=iso=>{ try{ const d=new Date(iso); if(isNaN(d)) return ""; const now=new Date();
    const day=d.toDateString()===now.toDateString()?"":d.toLocaleDateString("en-GB",{day:"numeric",month:"short",...(d.getFullYear()!==now.getFullYear()?{year:"numeric"}:{})})+" ";
    return "asked "+day+d.toLocaleTimeString("en-GB",{hour:"2-digit",minute:"2-digit",hourCycle:"h23"}); }catch(e){ return ""; } };
  const hm=iso=>{try{ const d=new Date(iso); return isNaN(d)?"":d.toLocaleTimeString("en-GB",{hour:"2-digit",minute:"2-digit",hourCycle:"h23"}); }catch(e){return ""}};
  const nothing=v=>!v||/^(nothing|none|-)\.?$/i.test(v.trim());
  // the orchestrator is deciding the thread (or its row still says so): working, never a question for the user
  const DECIDING_NOTE="the orchestrator is deciding this…";
  const deciding=t=>!!t&&(!!t.deciding||(t.needs||"")===DECIDING_NOTE);
  // an "OPTION: none" line is no button: an option whose label or text is none, nothing, n/a or empty is never shown
  const junkOpt=o=>!o||[o.label,o.text||o.label].some(v=>/^\s*[("'\[]?\s*(?:none|nothing|n\/?a|empty|-+)?\s*[)"'\]]?\s*\.?\s*$/i.test(String(v??"")));
  // a complete thread gets the board's own "accept as done": an agent's or engine's button that only closes the thread
  // ("Accept as done", "Close thread", "Move to done") would be the same click twice, so it is not drawn then
  const closeOpt=o=>!!o&&/^(accept( it| this( thread)?| the thread)? as (done|complete[d]?|finished)|close( it| this( thread)?| the thread| thread)|move( it| this( thread)?| the thread)? to done|mark( it| this( thread)?| the thread)?( as)? (done|complete[d]?)|done)$/i.test(String(o.label||"").replace(/[\s.!]+$/,"").replace(/\s+/g," ").trim());
  const closedOpt=o=>!!o&&Array.isArray(o.closes)&&o.closes.length>0&&o.closes.every(id=>!S.threads[id]||S.threads[id].status==="done");
  const dropOpt=(t,o)=>junkOpt(o)||(!!t&&!!t.complete&&closeOpt(o))||closedOpt(o);
  const stripSummary=t=>String(t||"").split(/\r?\n/).filter(l=>!/^\s*[\*\-]*\s*(DONE|LEFT|NEEDS YOU|GOAL REACHED|OPTION|CHECKPOINT|VERDICT|MUST FIX):/i.test(l)).join("\n").trim();
  // a run's live text: what the agent wrote (its steps, the "· " lines, and its summary lines left out), and its latest step
  const liveParts=live=>{ const ls=String(live||"").split("\n"); return {words:stripSummary(ls.filter(l=>l.trim()&&!l.startsWith("· ")).join("\n")), doing:[...ls].reverse().find(l=>l.startsWith("· "))||""}; };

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
  // the decision in the page's words: what the server calls "park" (not finished, the board can't take it further)
  // asks you, like any thread in "needs you"; one the board gave back ("park-returned") says so
  const decWords=d=>d.kind==="park-returned" ? "not put aside: no ground" : d.kind==="park"||d.words==="parked" ? "asks you" : (d.words||d.kind);
  const shortWhy=(r,n=120)=>{ r=String(r||"").replace(/\s+/g," ").trim(); if(r.length<=n) return r; const s=r.slice(0,n), e=Math.max(s.lastIndexOf(". "),s.lastIndexOf("; ")), sp=s.lastIndexOf(" ");
    return s.slice(0, e>=40 ? e+1 : sp>=40 ? sp : n).trim()+"…"; };
  function decLine(t){ const d=t.lastDecision; if(!d||isOrch(t)) return "";
    if(openWhy.has(t.id)&&openWhy.get(t.id)!==decKey(d)){ openWhy.delete(t.id); moreWhy.delete(t.id); }
    const open=openWhy.has(t.id)&&!!d.reason, full=String(d.reason||"").replace(/\s+/g," ").trim(), s=shortWhy(full), all=moreWhy.has(t.id);
    return `<div class="row-dec clamp">${esc(actorShort(d.actor||"orchestrator"))}: ${esc(decWords(d))}${d.short?" · "+esc(d.short):""}${d.reason?`<button class="why" data-why="${esc(t.id)}" data-dec="${esc(decKey(d))}" aria-expanded="${open}">why</button>`:""}</div>`
      + (open?`<div class="row-dec-why">${esc(all?full:s)}${s!==full?` <button class="why" data-why-more="${esc(t.id)}" aria-expanded="${all}">${all?"less":"more"}</button>`:""}</div>`:""); }
  // "always" on a card: a card the policy names a kind of step for allows that kind for good (its words in
  // p.policy.always); a card without one allows its tool. Either here only, or in every thread. A card for a file that
  // holds keys has no "always": it is asked every time
  function alwaysBtns(p,d){ const pol=p.policy||{}, kinds=pol.always, named=(pol.classes||[]).length;
    if(named&&!kinds) return "";
    const what=kinds?"always allow "+kinds:d.always;
    return `<button class="button" data-perm="${esc(p.id)}" data-allow="1" data-always="1" title="${esc(what)} in this thread">${esc(what)} here</button>`
      +`<button class="button" data-perm="${esc(p.id)}" data-allow="1" data-always="1" data-scope="all" title="${esc(what)} in every thread">… in every thread</button>`; }
  function waitingPerms(tid){ return S.permissions.filter(p=>p.thread===tid && p.state==="waiting"); }
  // why a step comes to you: the policy's own words for it (p.policy.why), shown on its card above the buttons
  const permWhy=p=>String(((p||{}).policy||{}).why||"").trim();
  // a step the orchestrator is still deciding (state "deciding") is no card: the thread only says that it is being checked
  const checking=tid=>(S.permissions||[]).some(p=>p.thread===tid&&p.state==="deciding");
  // your standing no (t.refused, by: "your no"): the server still refuses such a step by itself until you write to the
  // thread, but the page draws no note for it (11 Dec: "your no stands: <command>…" under answers read as nonsense)
  // a request answered without you, in a thread's history: a step whose card nobody answered in time (by: "no answer").
  // it was not run, and its thread asks for it again. it is said under the message it was tried in (the latest one sent
  // or started before it): one quiet line per step, with how often it was tried and when last
  const permBy=p=>(p||{}).by==="your no" ? "refused by your earlier no" : (p||{}).by==="no answer" ? "no answer on its card in time, not run" : "";
  // a message the board itself sent to a thread, in a few words: a review request (also one a review button sent) and
  // the must-fix items a review found. the conversation shows it as one muted "board" line, never as "you" (11 Dec)
  // who a board-made message came from, in the page's words: the decision engine's output is a decision, the orchestrator's
  // message an order, anything else the board sent (a rule's note, a retry) a message of the board's own
  const isOrderer=m=>m.decider==="orchestrator"||m.decider==="intake";
  const senderOf=m=>m.decider==="engine"?"decision engine":isOrderer(m)?"orchestrator":"board";
  const refKind=m=>m.decider==="engine"?"decision":isOrderer(m)?"order":"message";
  const boardSent=m=>!m ? "" : m.review ? `asked for an independent ${m.review} review`
    : m.by_orch&&m.orch_kind==="review-fix" ? `passed on the ${m.orch_reason||"must-fix items of a review"}`
    : m.by_orch&&m.orch_kind==="events" ? `news from ${newsFrom(m).join(", ")||"the threads"}`
    : m.by_orch&&m.orch_kind==="review-round" ? `review round: ${newsFrom(m).join(", ")||"the threads"} need attention`
    : m.by_orch&&m.orch_kind==="ci-watch" ? `CI watch: red ${newsFrom(m).length?`for ${newsFrom(m).join(", ")}`:"main or pull requests"}` : "";
  // the threads a board-events message is about, in order (11 Dec: an answer to them didn't say which thread it was from)
  const newsFrom=m=>[...new Set(String((m||{}).text||"").match(/\bT\d+\b/g)||[])];
  // who wrote an answer: the orchestrator in its own chat (and what it answered, when that was the threads' news)
  const answerBy=(t,m)=>!isOrch(t) ? "agent" : m.orch_kind==="events"&&newsFrom(m).length ? `orchestrator · on news from ${newsFrom(m).join(", ")}`
    : m.orch_kind==="review-round"&&newsFrom(m).length ? `orchestrator · review round of ${newsFrom(m).join(", ")}`
    : m.orch_kind==="ci-watch" ? "orchestrator · on the CI watch" : "orchestrator";
  const permOwner=(p,msgs)=>{ let o=""; for(const m of msgs) if(m.state!=="queued"&&(m.startedAt||m.at||"")<=(p.at||"")) o=m.id; return o; };
  const byLines=ps=>{ const g=new Map();
    (ps||[]).forEach(p=>{ const d=describe(p), k=String(d.detail||d.what).replace(/\s+/g," ").trim(), x=g.get(k)||{by:permBy(p),n:0,at:""}; x.n++; if((p.at||"")>x.at) x.at=p.at; g.set(k,x); });
    return [...g].map(([step,x])=>`<span class="perm-by">${esc(x.by)}${x.n>1?` ${x.n}×`:""}${x.at?` · ${x.n>1?"last ":""}${esc(hm(x.at))}`:""}: <code>${esc(clip(step,160))}</code></span>`).join(""); };

  // a row's action buttons: permission answers first, otherwise the thread's own next-step buttons, sent straight to it
  // a finished claim without the board's "complete": a work thread, not closed, not running, that reported GOAL REACHED: yes
  const claimsOnly=t=>!!t&&!t.complete&&t.claimsDone===true&&t.status!=="done"&&!isOrch(t)&&!isRunning(t)&&!parked(t);
  function rowActs(t,perms){ perms=perms||waitingPerms(t.id);
    const onBoard = t.driver==="board";
    // action: permission answers first, otherwise the next-step buttons from the last answer, sent straight to this thread
    // action: there is always something for you to confirm
    const rowOff = rowHide(t);   // the orchestrator's row: no button its latest answer closed or a thread's row asks
    // a button already sent (or on its way) says so and can't be sent twice, here as in the chat (optMark)
    // the agent says "goal reached" but the board has not judged it complete yet (or withdrew that): the row still offers
    // "accept as done" (T514: only "check quality" showed); the user's click is the call, "check quality" stays beside it
    const claimBtn = claimsOnly(t) ? `<button class="act" data-act-status="done" data-thread="${esc(t.id)}" title="the agent says the goal is reached; the board has not confirmed it yet. Accept it, or check quality first">accept as done</button>` : "";
    const optBtns = claimBtn + (t.options||[]).map((o,i)=>{ if(dropOpt(t,o)||rowOff.has(i)) return ""; const mk=optMark(t.id,o.text||o.label);
      return `<button class="act${o.rec&&!t.complete&&!mk?" primary":""}${o.review?" review":""}${mk?" sent":""}" data-act-opt="${i}" data-thread="${esc(t.id)}" title="${esc(o.text||o.label)}"${onBoard&&!mk?"":" disabled"}>${mk?esc(mk)+" ":""}${esc(o.label)}${o.grants&&o.grants.length?` <span class="grants">· ${esc(o.grants.join(", "))}</span>`:""}</button>`; }).join("");
    const doneBtn = `<button class="act${t.complete?" primary":""}" data-act-status="done" data-thread="${esc(t.id)}" title="${t.complete?"the goal is reached; accept it (the other buttons are optional extras)":"close this thread"}">${t.complete?"accept as done":"move to done"}</button>`;
    const acts = perms.length
      ? `<button class="act primary" data-act-perm="${esc(perms[0].id)}" data-allow="1">allow</button><button class="act" data-act-perm="${esc(perms[0].id)}" data-allow="0">deny</button>`
      : isRunning(t) ? (stopping(t.id) ? `<span class="number">stopping…</span>` : `<button class="act" data-act-stop="${esc(t.id)}">stop</button>`)
      : deciding(t) ? `<span class="number">orchestrator deciding…</span>`
      : summarizing(t) ? `<span class="number">summarizing…</span>`
      : t.waitingProbe ? `<span class="number">waiting for probe ${esc(t.waitingProbe)}</span>`
      : t.status==="done" ? (false ? doneBtn+optBtns : `<button class="act" data-act-status="need" data-thread="${esc(t.id)}">reopen</button>`)
      : isOrch(t) ? optBtns
      : (t.complete ? doneBtn+optBtns : optBtns || (onBoard ? `<button class="act${parked(t)?"":" primary"}" data-act-cont="${esc(t.id)}">continue</button>` : ""));
    // a waiting (parked) row also offers "decide again", quietly, after its own buttons
    const again = parked(t)&&canRedecide(t)&&!perms.length&&!t.waitingProbe ? againBtn(t.id) : "";
    return {acts,again}; }
  function renderTable(){ if(SOLO) return; lookFollow(); const _y=window.scrollY, _tc=document.querySelector(".table-container"), _ty=_tc?_tc.scrollTop:0, _tx=_tc?_tc.scrollLeft:0; try{ renderTable0(); markFloat(); } finally { if(_tc){ _tc.scrollTop=_ty; _tc.scrollLeft=_tx; } if(Math.abs(window.scrollY-_y)>1) window.scrollTo(window.scrollX,_y); } }
  function renderTable0(){
    const c={need:0,working:0,parked:0,done:0};
    threads.filter(t=>!isOrch(t)&&!onHold(t)).forEach(t=>{ const k=tabOf(t); c[k]=(c[k]||0)+1; });
    $("n-need").textContent=c.need||0; $("n-working").textContent=c.working||0; if($("n-parked")) $("n-parked").textContent=c.parked||0; $("n-done").textContent=c.done||0; $("n-all").textContent=threads.filter(t=>!isOrch(t)).length;
    document.querySelectorAll(".tab").forEach(b=>b.setAttribute("aria-selected",String(b.dataset.f===filter))); bulkDraw();
    const tn=$("tab-note"); if(tn){ tn.textContent=TAB_NOTE[filter]||""; tn.hidden=!TAB_NOTE[filter]; }
    // snoozed threads stay in their tab but sink to the bottom, dimmed, and don't count as "needs you"
    const shown=visibleThreads();
    if(!threads.length) return;
    if(!shown.length){ $("rows").innerHTML='<tr><td colspan="5"><div class="empty"><strong>nothing here</strong><p>no thread is in this state right now.</p></div></td></tr>'; $("rows")._h=null; return; }
    const html=groupRows(shown).map(t=>{
      if(t.head) return batchHead(t.head);
      const perms=waitingPerms(t.id);
      const d0 = perms.length ? describe(perms[0]) : null;
      const you = perms.length ? d0.what : (nothing(t.needs)||deciding(t)||summarizing(t)||(t.startWhen&&t.startWhen.blocked)?"":t.needs);   // a blocked start says so on its own line   // not "you" while the orchestrator decides or the answer is summarized
      const youWhy = perms.length ? permWhy(perms[0]) : "";   // why this step is yours to decide
      const nowText = perms.length ? "waiting for your answer on the step below" : isRunning(t) ? (!perms.length&&checking(t.id) ? "the orchestrator is checking a step…" : "working now…") : (t.done||t.now);
      const {acts,again}=rowActs(t,perms);
      const act = lastAct[t.id];
      const zz = snoozed(t), hold = onHold(t), ws = waitStart(t);
      return `<tr data-t="${esc(t.id)}" class="${isOrch(t)?"orch":""}${grouped(t)?" in-batch":""}${zz||hold&&!expiredStop(t)?" snoozed":""}${t.pinned?" pinned":""}" tabindex="0">
      <td><div class="row-id">${esc(t.id)}</div>${rowIcons(t)}</td>
      <td><div class="row-name">${esc(t.title)}</div><div class="row-meta">${perms.length&&!isOrch(t)?`<span class="pill need">${LABEL.need}</span>`:hold&&!busy(t)?`<span class="pill parked">${holdWho(t)}</span>`:busy(t)&&!isOrch(t)?`<span class="pill working">working</span>`:expiredStop(t)?`<span class="pill need">${LABEL.need}</span>`:waitOn(t)?`<span class="pill parked" title="${esc(waitOn(t))}">${esc(waitOn(t))}</span>`:waitsQuietly(t)?`<span class="pill parked">waiting to start</span>`:`<span class="pill ${esc(t.status)}">${esc(t.complete?"complete · accept":(LABEL[t.status]||t.status))}</span>`}${t.kind==="probe"?`<span class="pill probe" title="${esc(t.probeQuestion||"")}">probe for ${esc(t.spawned_by||"?")}</span>`:""}${t.whereShort?`<span class="row-where" title="${esc(t.where||t.cwd||"")}">${esc(t.whereShort)}</span>`:""}${engineTag(t)}</div><div class="row-now clamp">${esc(nowText)}</div>${decLine(t)}</td>
      <td>${isOrch(t)?updLine():""}${movedLine(t)}${optimLine(t)}${reviewLine(t)}${followLine(t)}${(t.waitFor&&t.status!=="done")?`<div class="row-snooze">waits for: ${esc(t.waitFor.text||"")}</div>`:""}${(t.slotWait&&t.run!=="running")?`<div class="row-snooze">${esc(t.slotWait.text||"waits for a free local slot")}</div>`:""}${ws?(t.startWhen.blocked?`<div class="row-wait clamp"><b>blocked</b> ${esc(t.startWhen.blocked)}</div><div class="row-why clamp">was waiting to start: ${esc(t.startWhen.text||"")}</div>`:`<div class="row-snooze">waiting to start: ${esc(t.startWhen.text||"")}</div>`):""}${expiredLine(t)}${hold?holdLine(t):""}${zz?`<div class="row-dim clamp"><b>snoozed</b> until ${esc(untilText(t.snoozeUntil))} · back in its tab then</div>`:""}${you?`<div class="row-wait clamp"><b>you</b> ${esc(you)}</div>`:""}${youWhy?`<div class="row-why clamp">${esc(youWhy)}</div>`:""}${parked(t)&&!you?parkLine(t):""}${(t.left&&!nothing(t.left))?`<div class="row-miss clamp"><b>left</b> ${esc(t.left)}</div>`:""}${(!you&&!(isOrch(t)&&updLine())&&!hold&&!ws&&!t.slotWait&&!parked(t)&&!reviewLine(t)&&(!t.left||nothing(t.left)))?"—":""}</td>
      <td>${acts||again?`<div class="acts">${acts}${again}</div>`:"—"}</td>
      <td><span class="number">${act?esc(since(act)):""}</span></td></tr>`;}).join("");
    // the rows are drawn again only when something in them changed: an update that changes nothing in the list leaves
    // its buttons, hover and focus alone
    const rows=$("rows"); if(rows._h!==html){ rows.innerHTML=html; rows._h=html; }
    markSel();
  }
  // the selected row is marked on the rows themselves, apart from their html: moving the selection (a swipe in the screens, a
  // click) changes two attributes and redraws no row (13 Dec: every card switch rebuilt all 400-odd rows, 170 ms on a phone)
  function markSel(){ const rows=$("rows"); if(!rows) return; const want=sel==null?null:[...rows.children].find(r=>r.dataset&&r.dataset.t===sel)||null;
    rows.querySelectorAll('tr[aria-selected="true"]').forEach(r=>{ if(r!==want) r.setAttribute("aria-selected","false"); });
    if(want&&want.getAttribute("aria-selected")!=="true") want.setAttribute("aria-selected","true"); }

  // a batch: the threads made together from one plan (or grouped later by the orchestrator), one topic. on every tab
  // its threads sit together, in their order, under one header with the topic and the whole batch's progress; the
  // header folds them away. a batch that is all done starts folded. standalone threads stay as they are
  const idOrder=(a,b)=>String(a.id).localeCompare(String(b.id),undefined,{numeric:true});
  const batchMembers=bid=>Object.values(S.threads).filter(t=>t.batch===bid&&!isOrch(t)&&t.kind!=="probe").sort(idOrder);
  // the batch a row is grouped under ("" for none): a batch needs a known record and two threads; a probe goes with its parent
  const batchOf=t=>{ if(!t) return ""; if(t.kind==="probe") return t.spawned_by&&S.threads[t.spawned_by]?batchOf(S.threads[t.spawned_by]):"";
    return t.batch&&S.batches&&S.batches[t.batch]&&batchMembers(t.batch).length>1?t.batch:""; };
  const grouped=t=>!!batchOf(t);
  function batchProgress(bid){ const c={n:0,done:0,accept:0,working:0,need:0,wait:0};
    batchMembers(bid).forEach(t=>{ c.n++; if(t.status==="done") c.done++; else if(t.complete) c.accept++; else if(waitStart(t)) c.wait++;
      else if(tabOf(t)==="working") c.working++; else c.need++; });
    return c; }
  function batchLine(bid){ const p=batchProgress(bid);
    return [`${p.done} of ${p.n} done`, p.accept?`${p.accept} to accept`:"", p.working?`${p.working} working`:"",
            p.need?`${p.need} needs you`:"", p.wait?`${p.wait} waiting to start`:""].filter(Boolean).join(" · "); }
  const batchFold=(()=>{ try{ return JSON.parse(localStorage.getItem("batchFold")||"{}")||{}; }catch(e){ return {}; } })();
  const folded=bid=>{ if(bid in batchFold) return !!batchFold[bid]; const p=batchProgress(bid); return p.n>0&&p.done===p.n; };
  function foldBatch(bid){ batchFold[bid]=!folded(bid); try{ localStorage.setItem("batchFold",JSON.stringify(batchFold)); }catch(e){} }
  function groupRows(list){
    const out=[], seen=new Set();
    list.forEach(t=>{ const bid=batchOf(t); if(!bid){ out.push(t); return; } if(seen.has(bid)) return; seen.add(bid);
      out.push({head:bid});
      if(folded(bid)) return;
      list.filter(x=>x.kind!=="probe"&&batchOf(x)===bid).sort(idOrder).forEach(x=>{ out.push(x);
        list.filter(c=>c.kind==="probe"&&c.spawned_by===x.id).forEach(c=>out.push(c)); }); });
    return out; }
  function batchHead(bid){ const b=(S.batches||{})[bid]||{}, open=!folded(bid);
    return `<tr class="batch-head" data-batch="${esc(bid)}"><td colspan="5"><button class="batch-toggle" data-batch-toggle="${esc(bid)}" aria-expanded="${open}" title="${open?"fold":"show"} this topic's threads"><span class="batch-caret" aria-hidden="true">${open?"▾":"▸"}</span><span class="batch-topic">${esc(b.topic||"batch "+bid)}</span><span class="batch-prog">${esc(batchLine(bid))}</span></button></td></tr>`; }

  // the table's list. a snoozed thread that needs you sits at the bottom of "working" until the snooze ends
  // the latest answer still waits for its summary (stopped and failed runs get none; a failed summary ends the wait)
  // the summary times out after 3 minutes; an answer older than 4 minutes without one waits no longer (a failure may not reach the page)
  const sumWait=m=>m.state==="answered"&&m.summary==null&&!m.summaryError&&!(Date.now()-Date.parse(m.answeredAt)>240000);
  // the board's own review placeholders and "compacted" lines never get a summary: no "summary coming" for them
  const summarizing=t=>{ for(let i=S.messages.length-1;i>=0;i--){ const m=S.messages[i]; if(m.thread===t.id&&m.answer&&m.state!=="deleted"&&!m.compact&&!(m.review&&!m.title)) return sumWait(m); } return false; };
  // running, deciding or summarizing: the thread is working, whatever its status says
  // an idle thread blocked on a wait is not working, even when the board is meant to resume it automatically
  // a permission card waiting for you: the thread stands still until you answer, so it needs you, run or not
  // a run that ended can still say run:"running" for a while (T410, 23:44). the thread's own messages tell: a live run has a
  // message that runs, steers or is taken by intake; when it has messages and the latest is already answered, stopped or
  // failed, with none live, nothing runs. (a compaction has no message of its own: its status text says so)
  const isRunning=t=>{ if(!t||t.run!=="running") return false;
    const ms=S.messages.filter(m=>m.thread===t.id&&m.state!=="deleted");
    if(!ms.length||t.needs==="compacting the conversation…"||ms.some(m=>m.state==="running"||m.state==="steering"||m.state==="intake")) return true;
    return !["answered","stopped","failed"].includes(ms[ms.length-1].state); };
  const busy=t=>!waitingPerms(t.id).length&&(isRunning(t)||deciding(t)||!waitOn(t)&&summarizing(t));
  // a thread that waits is not working: its row says on whom or on what it waits (the board's own limit / handoff / waitFor /
  // parked data). it appears under "needs you" with its waiting reason, rather than inflating the working count
  const waitOn=t=>{ if(!t||t.status==="done"||isOrch(t)) return "";
    if(t.handoff) return "waiting on the orchestrator"+(t.handoff.item?": "+clip(t.handoff.item,80):"");
    if(t.waitFor) return "waiting for: "+clip(t.waitFor.text||"its wait to end",80);
    if(t.parked&&t.parked.on==="outside") return "waiting for something outside: "+clip(t.parked.note||"outside the thread",80);
    if(t.limit) return "waiting for the usage limit to reset";
    return ""; };
  // a message that waits or runs (or waits to start): it counts as sent until it is answered
  const ACTIVE_ST=["queued","running","steering","pending","intake"];
  // a thread's messages the board hasn't answered yet: those after its latest answer, and every one still waiting or
  // running. the same rule as the server's refusal of a repeat (board/payload.py, repeat)
  const sinceAnswer=(tid,msgs)=>{ const ms=(msgs||S.messages).filter(m=>m.thread===tid&&m.state!=="deleted"), a=ms.map(m=>!!m.answer).lastIndexOf(true);
    return ms.filter((m,i)=>i>a||ACTIVE_ST.includes(m.state)); };
  // what a button whose text went to the thread says on itself: on its way, waiting in the queue, running, or sent.
  // the row, the chat and the cards all say it the same way, and none sends it twice (11 Dec: the same button was grey
  // in the chat and live in the row, and the row's click was refused with only a small line)
  const optSent=(tid,text,msgs)=>{ const x=String(text||"").trim(), m=sinceAnswer(tid,msgs).find(m=>String(m.text||"").trim()===x);
    return !m ? "" : m.state==="queued"||m.state==="pending" ? "queued ✓" : m.state==="running"||m.state==="steering"||m.state==="intake" ? "running ✓" : "sent ✓"; };
  const optKey=(tid,text)=>tid+"\n"+String(text||"").trim();
  const optOnWay=new Map();   // optKey -> when its request went out, until the board answered it
  const optMark=(tid,text,msgs)=>optOnWay.has(optKey(tid,text))||outPending(tid,text) ? "sending…" : optSent(tid,text,msgs);
  // a stop asked for: the row says "stopping…" until the run has ended (a runner ends its turn softly: up to 20 s)
  const stopAsked=new Map();
  const stopping=tid=>{ const at=stopAsked.get(tid); return !!at&&Date.now()-at<30000; };
  // three tabs only: working, needs you, done. a thread that isn't finished and isn't working needs you
  // a thread's own icons: move to done (or reopen), snooze, pin. the table's rows and the screens both carry them
  function rowIcons(t){ if(isOrch(t)) return ""; const zz=snoozed(t);
    const snoozeBtn = (isOrch(t)||t.status==="done") ? "" : `<div class="snooze-wrap"><button class="done-ico${zz?" is-snoozed":""}" data-snooze-open="${esc(t.id)}" title="${zz?"snoozed until "+esc(untilText(t.snoozeUntil))+" · click to change":"snooze"}" aria-label="snooze ${esc(t.id)}" aria-haspopup="menu" aria-expanded="${snoozeOpen===t.id}"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="13" r="7"/><path d="M12 9.5V13l2.5 1.8M5 4.5L3 6.5M19 4.5l2 2"/></svg></button>${snoozeOpen===t.id?`<div class="snooze-menu" role="menu"><div class="snooze-head">snooze for</div>${SNOOZE.map(([l,h])=>`<button role="menuitem" data-snooze="${h}" data-thread="${esc(t.id)}">${l}</button>`).join("")}${zz?`<button role="menuitem" data-snooze="0" data-thread="${esc(t.id)}">wake now</button>`:""}</div>`:""}</div>`;
    const pinBtn = isOrch(t) ? "" : `<button class="done-ico pin-ico${t.pinned?" is-pinned":""}" data-pin="${esc(t.id)}" data-on="${t.pinned?0:1}" title="${t.pinned?"pinned to the top · click to unpin":"pin to the top"}" aria-label="${t.pinned?"unpin":"pin"} ${esc(t.id)}" aria-pressed="${!!t.pinned}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 4h6l-1 6 3 3H7l3-3zM12 13v7"/></svg></button>`;
    return (t.status==="done"
        ? `<button class="done-ico is-done" data-act-status="need" data-thread="${esc(t.id)}" title="done · click to reopen" aria-label="reopen ${esc(t.id)}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg></button>`
        : `<button class="done-ico" data-act-status="done" data-thread="${esc(t.id)}" title="move to done" aria-label="move ${esc(t.id)} to done"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg></button>`)+snoozeBtn+pinBtn; }
  // a thread that waits to start asks nothing of you while its condition can still happen: it is under "working"
  // ("waiting to start"); a blocked one asks you (start anyway or discard) and stays under "needs you"
  const waitsQuietly=t=>waitStart(t)&&!t.startWhen.blocked&&!heldByYou(t);
  // a stop the board or the orchestrator owns whose clock ran out (board/effective.py): the thread is the user's now, with its
  // reason on the row. "working with nothing going" stays the rounds' (idle-working); the user's own hold is theirs already
  const expiredStop=t=>!!(t&&t.status!=="done"&&t.effective&&t.effective.state==="needs"&&/^expired:/.test(t.effective.kind||"")&&!/^expired:(user|idle-working)$/.test(t.effective.kind))
  const expiredLine=t=>expiredStop(t)?`<div class="row-wait clamp"><b>its time ran out</b> ${esc(t.effective.why||"")} · ${esc(String(t.effective.kind).slice(8))} since ${esc(untilText(t.effective.until))} · release, extend or close it</div>`:""
  // a parked result is settled: an unfinished summary must not disguise its explicit blocker as ongoing work
  const tabOf=t=>optimOf(t.id)?optimOf(t.id).tab:waitingPerms(t.id).length?(snoozed(t)?"working":"need"):expiredStop(t)?"need":
    isRunning(t)||deciding(t)?"working":waitOn(t)?"need":busy(t)?"working":
    t.status==="need"&&(snoozed(t)||onHold(t)&&!heldByYou(t)||waitsQuietly(t))?"working":t.status;
  // "decide again": the orchestrator looks at a thread once more under the rules as they are now (POST /api/redecide).
  // it is offered where a thread rests on the orchestrator's own call: a waiting (parked) thread, and a thread that is
  // with you because the orchestrator's latest decision was to ask you (nothing was sent to the thread since)
  const orchAsked=t=>{ const d=t&&t.lastDecision; return !!d&&d.kind==="ask-user"&&t.status==="need"&&!t.complete&&!nothing(t.needs)&&!deciding(t)&&!S.messages.some(m=>m.thread===t.id&&m.state!=="deleted"&&(m.at||"")>(d.at||"")); };
  const canRedecide=t=>!!t&&!isOrch(t)&&!busy(t)&&(parked(t)||orchAsked(t));
  const againBtn=id=>`<button class="again" data-redecide="${esc(id)}" title="ask the orchestrator to decide this thread again under your current rules">decide again</button>`;
  // pinned threads stay at the top of every tab they are in (under the orchestrator); snoozed ones sink to the bottom
  const rank=t=>isOrch(t)?0:t.pinned?1:snoozed(t)||onHold(t)?3:2;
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
  // a thread's earlier messages, fetched when you ask for them (GET /api/messages): {messages, permissions}. the live
  // updates carry only the latest of each thread's messages (board/payload.py); what was fetched stays while the
  // thread is open and is never wiped by an update
  const fetched={};
  // a thread's messages as the chat shows them: the fetched ones (each in its newest form from the live updates; one
  // that waited or ran then and is no longer in the updates has moved on, and goes), then the newer ones
  function threadMsgs(tid){ const now=S.messages.filter(m=>m.thread===tid&&m.state!=="deleted"), f=fetched[tid];
    if(!f||!f.messages) return now;
    const by=new Map(now.map(m=>[m.id,m])), seen=new Set();
    const out=f.messages.filter(m=>m.state!=="deleted"&&(by.has(m.id)||!ACTIVE_ST.includes(m.state))).map(m=>{ seen.add(m.id); return by.get(m.id)||m; });
    return out.concat(now.filter(m=>!seen.has(m.id))); }
  // a thread's permissions: the live ones, and the fetched ones of its earlier messages
  function permsOf(tid){ const now=S.permissions.filter(p=>p.thread===tid), f=fetched[tid];
    if(!f||!f.permissions) return now; const ids=new Set(now.map(p=>p.id)); return f.permissions.filter(p=>!ids.has(p.id)).concat(now); }
  // a message by its id, wherever the page has it
  function msgById(id){ let m=S.messages.find(x=>x.id===id); if(m) return m;
    for(const f of Object.values(fetched)){ m=(f.messages||[]).find(x=>x.id===id); if(m) return m; } return null; }
  // "earlier messages": the thread's whole history, then PAGE more of it above what you see (your place stays)
  async function loadOlder(tid,btn){ if(btn){ btn.disabled=true; btn.textContent="loading…"; }
    try{ const r=await fetchWithin("/api/messages?thread="+encodeURIComponent(tid),{cache:"no-store"},POST_WAIT); const j=await r.json().catch(()=>({}));
      if(!r.ok) throw new Error(r.status===404?(S.threads[tid]?OLD_SERVER:"no such thread"):(j.error||"failed"));
      fetched[tid]={messages:j.messages||[],permissions:j.permissions||[]};
      if(sel===tid){ const all=threadMsgs(tid), i=Math.max(0,all.findIndex(m=>m.id===convFirst)); convFirst=(all[Math.max(0,i-PAGE)]||{}).id||null; convGrow=true; renderPanel(); } }
    catch(e){ status(e.timeout?"the board didn't answer: try again.":e.message,true); if(btn&&btn.isConnected){ btn.disabled=false; btn.textContent="earlier messages"; } } }
  // the height of the text box's bar, for the page to leave room for it where it is pinned to the window's bottom
  { const foot=$("panel-foot"); if(foot&&window.ResizeObserver) new ResizeObserver(()=>document.documentElement.style.setProperty("--foot-h",foot.offsetHeight+"px")).observe(foot); }
  // the text typed per thread (swapDraft), kept in this tab across a reload (a restart from the menu reloads the page)
  const DRAFT_KEY="board.drafts"; let drafts={}, draftFor=null;
  try{ drafts=JSON.parse(sessionStorage.getItem(DRAFT_KEY)||"{}")||{}; }catch(e){ drafts={}; }
  function saveDrafts(){ try{ const ta=$("msg"); if(ta&&draftFor!=null){ if(ta.value.trim()) drafts[draftFor]=ta.value; else delete drafts[draftFor]; } sessionStorage.setItem(DRAFT_KEY,JSON.stringify(drafts)); }catch(e){} }
  document.addEventListener("input",e=>{ if(e.target&&e.target.id==="msg") saveDrafts(); });
  document.addEventListener("toggle",e=>{ const d=e.target; if(d.matches&&d.matches("details[data-full]")){ if(d.open) openFull.add(d.dataset.full); else openFull.delete(d.dataset.full); } },true);
  let keyWant=null;   // the run state a click on the play/stop key asked for, until the board reports it
  function renderPanel(){
    if(SOLO) sel="ORCH";   // nothing moves this page off the orchestrator
    renderLook();
    const t=orchAway()?null:S.threads[sel];
    const ta=$("msg"), orb=$("orb");
    const key=$("runkey");
    let running=!!(t&&t.run==="running");
    // a click on play or stop shows its result at once and keeps it until the board reports it (at most 15 s)
    if(keyWant&&t&&keyWant.tid===t.id&&keyWant.running!==running&&Date.now()-keyWant.at<15000) running=keyWant.running; else keyWant=null;
    key.dataset.mode = running ? "stop" : "play";
    $("runkey-icon").setAttribute("d", running ? "M6 6h12v12H6z" : "M7 5l12 7-12 7z");
    key.title = running ? "stop this run" : "run: continue where it left off";
    key.setAttribute("aria-label", key.title);
    // "continue where it left off" needs a conversation to continue: a fresh thread (a fresh orchestrator) has none yet
    const hasConv=!!(t&&(t.engine==="codex"?t.codex_sid:t.engine==="pi"?t.pi_sid:t.ccid));
    key.disabled = !connected || !t || t.driver!=="board" || (!running && !hasConv);
    if(!t){ $("p-sub").textContent=orchAway()?"the orchestrator is in its floating window.":SOLO?(dataAt?"the orchestrator isn't on the board yet.":"connecting to the board…"):"pick a thread on the right."; $("conv").innerHTML=""; convDrawn=""; convSel=null; ta.disabled=true; orb.disabled=true; return; }
    // a different thread: start again at its last PAGE messages and open at its latest answer
    const sw=t.id!==convSel; if(sw){ convFirst=null; Object.keys(fetched).forEach(k=>{ if(k!==t.id) delete fetched[k]; }); }   // earlier messages stay while the thread is open
    const all=threadMsgs(t.id), olderN=fetched[t.id]?0:(t.olderCount||0);
    let from=convFirst?all.findIndex(m=>m.id===convFirst):-1;
    if(from<0){ from=Math.max(0,all.length-PAGE); convFirst=all[from]?all[from].id:null; }
    convMore=from>0;
    const perms=waitingPerms(t.id);
    showNote(perms.length ? "it's waiting for your permission." : running&&checking(t.id) ? "the orchestrator is checking a step." : "");   // what status() says shows here first, for a few seconds
    const onBoard=t.driver==="board";
    ta.disabled=!onBoard; orb.disabled=!onBoard;
    const ck=$("cleankey"); if(ck) ck.disabled=!connected||!onBoard||t.run==="running"||(!hasConv&&!all.length);const cmk=$("compactkey"); if(cmk) cmk.disabled=!connected||!onBoard; ta.placeholder= onBoard ? "write to "+t.id+"'s agent" : "not run from the board yet";
    swapDraft(t.id);   // the text box holds what you typed for this thread, nothing typed for another one
    renderTo(t);   // who gets what you type: said at the text box
    // while the cards show, the chat is hidden: it is not built (an update used to rebuild it, unseen, several times a second);
    // setView("chat") forgets convSel, so the chat is drawn whole when it comes back
    if(view==="screens") return;
    const html=[];
    if(!onBoard) html.push(`<div class="driver-note">${esc(t.driverNote||"")}</div>`);
    // screens, in the style of the Bot Maker bots: a welcome screen on top, a "your call" or "done" screen at the end
    const orchT=isOrch(t), stands=t.done||t.now||"";
    if(convMore) html.push(`<div class="older">earlier messages load as you scroll up</div>`);
    // the page has only the latest of a thread's messages (board/payload.py): the rest come when you ask for them
    else if(olderN) html.push(`<div class="older"><button class="older-btn" data-older="${esc(t.id)}" title="load this thread's earlier messages">earlier messages (${olderN})</button></div>`);
    else html.push(`<div class="screen welcome"><div class="sc-h">🚀 welcome to ${esc(orchT?"the orchestrator":t.id)}</div>`
      +`<div class="sc-title">${esc(t.title||"")}</div>`
      +`<p>${orchT?"hi, i'm the orchestrator 🤖 – i watch every thread, decide what i'm allowed to, and bring you the rest.":"hi, i'm "+esc(t.id)+"'s agent 🤖 – i work on: "+esc(t.goal||t.title||"")}</p>`
      +(stands&&!orchT?`<p class="sc-now">where it stands: ${esc(stands)}</p>`:"")
      +(orchT?`<p class="sc-now rounds-line">${esc(roundsLine())}</p>`:"")
      +`<div class="sc-cta">👉 >> write a message, type / for a skill, or pick an action below</div></div>`);
    const hi=hist[t.id];
    if(hi && hi.items.length && !convMore){
      html.push(`<details class="hist" data-hist="${esc(t.id)}"${histOpen[t.id]?" open":""}><summary>earlier in this thread (${hi.items.length})</summary>${historyMessages(t).join("")}</details>`);
    }
    loadHist(t);
    const drawn=chatMessages(t,all,from), {qHtml,ansIdx}=drawn;
    html.push(...drawn.html);
    // what you allowed for good: tools and kinds of step, in this thread and in every thread; ✕ takes one back
    const toolName=x=>x==="Bash"||x==="PowerShell"?"commands":x==="Write"?"writing files":x==="Edit"?"file changes":x;
    const forGood=Object.entries(((t.goAheads||{}).user)||{}).filter(([,g])=>g&&g.always);
    const everyCls=Object.entries((S.alwaysAllowed||{}).classes||{}), everyTools=(S.alwaysAllowed||{}).tools||[];
    if((t.allowed||[]).length||forGood.length){
      const autoN=t.autoAllowed!=null ? t.autoAllowed : S.permissions.filter(p=>p.thread===t.id && p.auto && !permBy(p)).length;   // a step refused by your standing no is no use of these
      html.unshift(`<div class="allowed-line">always allowed here: ${(t.allowed||[]).map(x=>`<button class="del" data-revoke="${esc(x)}" title="stop always allowing this">${esc(toolName(x))} ✕</button>`).concat(forGood.map(([c,g])=>`<button class="del" data-revoke-class="${esc(c)}" title="stop always allowing this">${esc(g.title||c)} ✕</button>`)).join(" ")}${autoN?` · used ${autoN}×`:""}</div>`);
    }
    { const by={}; S.permissions.forEach(p=>{ if(p.thread===t.id&&(p.state==="allowed"||p.state==="denied")){ const a=p.decidedBy||"rule"; by[a]=(by[a]||0)+1; } });
      const ks=Object.keys(by); if(ks.length) html.unshift(`<div class="allowed-line" title="who allowed or refused the steps this thread asked for">steps decided: ${ks.map(a=>`${esc(actorWords(a))} ${by[a]}×`).join(" · ")}</div>`); }
    if(everyCls.length||everyTools.length)
      html.unshift(`<div class="allowed-line">always allowed in every thread: ${everyTools.map(x=>`<button class="del" data-revoke-all="${esc(x)}" title="stop allowing this in every thread">${esc(toolName(x))} ✕</button>`).concat(everyCls.map(([c,g])=>`<button class="del" data-revoke-all="${esc(c)}" data-kind="class" title="stop allowing this in every thread">${esc((g&&g.title)||c)} ✕</button>`)).join(" ")}</div>`);
    perms.forEach(p=>{
      const d=describe(p), why=permWhy(p);
      html.push(`<div class="perm"><b>${esc(d.what)}</b>${d.detail?`<code>${esc(d.detail)}</code>`:""}${why?`<div class="perm-why">${esc(why)}</div>`:""}<div class="row"><button class="button primary" data-perm="${esc(p.id)}" data-allow="1">allow</button>${alwaysBtns(p,d)}<button class="button" data-perm="${esc(p.id)}" data-allow="0">don't allow</button></div></div>`);
    });
    // 11 Dec: no "your no stands" note here, and the orchestrator's chat no longer lists the waiting threads' buttons
    // under its answer (they pushed the answer out of sight; the needs-you list shows those threads)
    const idleNow=t.run!=="running"&&!deciding(t)&&!S.messages.some(m=>m.thread===t.id&&(m.state==="queued"||m.state==="running"));
    if(!orchT&&t.followups) html.push(followBlock(t));
    if(idleNow&&!orchT&&t.status==="done"&&!summarizing(t))
      html.push(`<div class="screen done"><div class="sc-h">✅ done</div><p>${esc(stands||"the goal is reached.")}</p>${t.left&&!/^(nothing|none|-)\b/i.test(t.left)?`<p class="sc-now">left: ${esc(t.left)}</p>`:""}<div class="sc-cta">👉 write a message to reopen it</div></div>`);
    const conv=$("conv"); const atEnd=conv.scrollHeight-conv.scrollTop-conv.clientHeight<60;
    // what you sent and the board has not confirmed: "sending…" from the click on, "not sent yet" without a connection,
    // "not sent: why" when refused; gone once the board's own copy of the message is in the thread
    outbox.filter(o=>o.tid===t.id&&!o.path&&outShown(o)).forEach(o=>html.push(`<div class="message user queued${o.state==="failed"?" failed":""}" data-out="${esc(o.id)}" title="${esc(o.text)}"><span class="who">you · ${esc(outLabel(o))}${aboutTag(o)}</span><span class="q-line">${esc(clip(o.text.replace(/\s+/g," "),o.state==="failed"?200:30))}</span>${o.state==="failed"?`<button class="qb" data-out-retry="${esc(o.id)}" title="send it again">↻</button><button class="qb" data-out-x="${esc(o.id)}" title="hide this">✕</button>`:""}</div>`));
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
      else if(jumping()){ seenAns[t.id]=key; toLatest(); }   // just opened: stay on the latest answer while history and images arrive
      else { conv.scrollTop=prevTop;   // a redraw never moves what you're reading
        if(lastAns && seenAns[t.id]!==key){ seenAns[t.id]=key; toLastAnswer(); }
        else if(atEnd) conv.scrollTop=conv.scrollHeight; }
      if(sw) followLate();
      if(convMore && conv.scrollHeight<=conv.clientHeight+80) setTimeout(older,0); }   // too short to scroll up: fetch more now
    updateDock();
    const qn=$("q-edit"); if(qn&&qd){ qn.value=qv; if(qf){ qn.focus({preventScroll:true}); qn.setSelectionRange(qs,qs); } }   // keep an edit in progress across live updates
    soloFocus();
  }
  function renderConversation(){ renderPanel(); if(view==="screens"&&scrHistory) scrRender(true); }
  const historyMessages=t=>((hist[t.id]||{}).items||[]).map((x,i)=>`<div class="message${x.role==="user"?" user":""}" data-chat-key="history:${i}" data-chat-at="${esc(x.at||"")}" title="${esc(hmd(x.at))}"><span class="who">${x.role==="user"?"you":"agent"}</span>${md(x.text)}</div>`);
  // One renderer for the chat and its screen layout: labels, content and buttons stay identical.
  function chatMessages(t,all,from=0){
    const html=[], onBoard=t.driver==="board", orchT=isOrch(t);
    const remember=(m,first)=>{ for(let j=first;j<html.length;j++){ if(!/^<div class="message\b/.test(html[j])) continue;
      const at=j===ansPos[m.id]||j>first ? m.answeredAt||m.at : m.at;
      html[j]=html[j].replace("<div ",`<div data-chat-key="${esc(m.id)}:${j-first}" data-chat-at="${esc(at||"")}" `); } };
    // each agent answer is a screen: the open one (nothing sent after it yet) carries the buttons inside its own box,
    // sticky to the bottom while it is on screen; an answer that got a reply or a newer message carries none
    let ansIdx=-1, ansRec=-1, ansRaw=false; const ansPos={};
    // steps nobody answered in time: each is said under the message it was tried in (a step refused because your no
    // stands gets no note: 11 Dec)
    const tried={}; permsOf(t.id).forEach(p=>{ if(p.thread===t.id&&permBy(p)&&p.by!=="your no"){ const o=permOwner(p,all); if(o) (tried[o]=tried[o]||[]).push(p); } });
    all.slice(from).forEach((m,k)=>{
      const first=html.length;
      const st = m.state==="intake" ? "taken now by the intake run, next to the main run" : m.state==="merged" ? "read together with another message of yours: one answer for both" : m.state==="queued" ? (t.slotWait&&t.slotWait.msg===m.id&&t.run!=="running" ? t.slotWait.text : t.run==="running" ? "waiting for the current run to finish" : t.cloud ? "sending to the cloud session…" : "starting…") : m.state==="running" ? "running" : m.state==="answered" ? "answered"+(m.cost!=null?" · $"+Number(m.runCost!=null?m.runCost:m.cost).toFixed(2):"") : m.state==="stopped" ? "stopped" : m.state==="failed" ? "failed" : m.state==="pending" ? "waits to start: "+((t.startWhen||{}).text||"its start condition") : m.state==="steering" ? "passing it into the running turn…" : m.state==="steered" ? (m.reply ? "sent into the running turn ✓ · replied" : m.noReply ? "sent into the running turn · the run ended without a reply" : "sent into the running turn ✓ · waiting for its reply") : m.state;
      if(m.state==="queued"){
        if(editing===m.id){ html.push(`<div class="message user"><span class="who">you · waiting${aboutTag(m)}</span><textarea class="q-edit" id="q-edit" data-id="${esc(m.id)}">${esc(editDrafts.has(m.id)?editDrafts.get(m.id):m.text)}</textarea><div class="q-acts"><button class="button primary" data-qsave="${esc(m.id)}">save</button><button class="button" data-qcancel>cancel</button></div></div>`); }
        else html.push(`<div class="message user queued" title="${esc(hm(m.at))} · ${esc(m.text)}"><span class="who">you · ${m.resent?"no reply in the last run: it goes next":"waiting"}${aboutTag(m)}</span>${m.compact?`<span class="q-chip" title="compacts the conversation when its turn comes; what is queued after it runs on the compacted conversation">compact</span>`:""}<span class="q-line">${esc(clip((m.compact?(m.compactWith||"the conversation"):m.text).replace(/\s+/g," "),30))}</span><span class="q-btns"><button class="qb" data-qedit="${esc(m.id)}" title="edit while it waits" aria-label="edit">✎</button><button class="qb" data-qnow="${esc(m.id)}" title="send now: steer it into the running turn (where that can't be done: stop the run and start this)" aria-label="send now">➤</button><button class="qb" data-del="${esc(m.id)}" title="remove: it won't run" aria-label="remove">✕</button></span></div>`);
        remember(m,first); return;
      }
      const no=tried[m.id]?byLines(tried[m.id]):"";
      const fromBoard=boardSent(m);
      if(fromBoard){   // a message the board sent (a review request, the must-fix items a review found): one muted line
        html.push(`<div class="message board" title="${esc(hm(m.at))}"><details data-full="${esc(m.id)}:board"${openFull.has(m.id+":board")?" open":""}><summary><span class="who">board</span> ${esc(fromBoard)} · ${esc(st)}</summary>${inl(m.text.replace(/^(?:Orchestrator|Decision|Board)(?: \(from [^)]*\))?:\s*/,""))}</details>${no}</div>`);
      } else if(m.by_orch){
        const verb={continue:"sent the next step",events:"sent board events",probe:"passed on a probe result",approve:"approved",answer:"answered",review:"started a review",notify:"passed on"}[m.orch_kind]||"decided";
        html.push(`<div class="message orch" title="${esc(hm(m.at))}"><span class="who">${m.actor&&m.actor!=="engine"&&m.actor!=="orchestrator"?esc(actorShort(m.actor)):senderOf(m)} ${esc(verb)}${m.ref?` · ${refKind(m)} ${esc(m.ref)}`:""}${cpBtn(m.id,"q")}</span>${inl(m.text.replace(/^(?:Orchestrator|Decision|Board)(?: \(from [^)]*\))?:\s*/,""))}${m.orch_reason?`<div class="orch-why">why: ${esc(m.orch_reason)}</div>`:""}<span class="st">${esc(st)}${m.state==="running"||m.state==="queued"?` · <button class="del" data-override="${esc(m.thread)}" data-mid="${esc(m.id)}">override</button>`:""}</span>${no}</div>`);
      } else
      html.push(`<div class="message user" title="${esc(hm(m.at))}${m.answeredAt?" \u2192 "+esc(hm(m.answeredAt)):""}"><span class="who">${m.from_agent?(m.decider==="orchestrator"||m.decider==="intake"?"orchestrator order"+(m.ref?" "+esc(m.ref):""):"agent"):m.relay?`you, through your assistant session (${esc(m.relay)})`:"you"}${aboutTag(m)}${cpBtn(m.id,"q")}</span>${withAtt(m.text)}${m.startedBecause?`<div class="orch-why">${esc(m.startedBecause)}</div>`:""}<span class="st">${esc(st)}</span>${no}</div>`);
      if(m.state==="steered" && m.reply){
        // a reply that came as the run's report shows that report's summary (11 Dec: it showed raw, closing lines and
        // all, as the last thing on the page); its closing lines never show here
        const rp=m.replyIn?msgById(m.replyIn):null, rep=rp&&rp.summary?rp:null, said=mdb(stripSummary(m.reply)||m.reply);
        html.push(rep
          ? `<div class="message" data-mid="${esc(m.id)}" title="${esc(hm(m.answeredAt||m.at))}"><span class="who">${esc(answerBy(t,m))} · replied in its report</span>${rep.title?`<div class="sum-title">${esc(rep.title)}</div>`:""}${rep.subtitle?`<div class="sum-sub">${inl(rep.subtitle)}</div>`:""}<div class="md-p sum-body">${inl(rep.summary)}</div><details class="full" data-full="${esc(m.id)}:reply"${openFull.has(m.id+":reply")?" open":""}><summary>full reply</summary>${said}</details></div>`
          : `<div class="message" data-mid="${esc(m.id)}" title="${esc(hm(m.answeredAt||m.at))}"><span class="who">${esc(answerBy(t,m))} · replied while it works</span>${said}</div>`);
      }
      if((m.state==="running"||m.state==="intake") && m.live){
        const {words,doing}=liveParts(m.live);
        html.push(`<div class="message" title="${esc(hm(m.at))}"><span class="who">${esc(answerBy(t,m))} · ${m.state==="intake"?"intake run, working":"working"}</span>${words?mdb(words):""}${doing?`<div class="doing">now: ${esc(doing.slice(2).replace(/^running: /,""))}</div>`:""}</div>`);
      }
      if(m.answer){
        const full=mdb(stripSummary(m.answer)||m.answer);
        html.push(m.summary
          ? `<div class="message" data-mid="${esc(m.id)}" title="${esc(hm(m.answeredAt||m.at))}"><span class="who">${m.review?"independent reviewer · "+esc(m.review):esc(answerBy(t,m))}${cpBtn(m.id,"a")}</span>${m.title?`<div class="sum-title">${esc(m.title)}</div>`:""}${m.subtitle?`<div class="sum-sub">${inl(m.subtitle)}</div>`:""}<div class="md-p sum-body">${inl(m.summary)}</div><details class="full" data-full="${esc(m.id)}"${openFull.has(m.id)?" open":""}><summary>full answer</summary><div class="full-cp">${cpBtn(m.id,"a")}</div>${full}</details></div>`
          : (m.state==="stopped"||m.state==="failed")
            ? `<div class="message" data-mid="${esc(m.id)}" title="${esc(hm(m.answeredAt||m.at))}"><span class="who">${esc(answerBy(t,m))} · ${m.state==="stopped"?"stopped":m.stalled?"went silent":"broke off"}</span><div class="sum-sub">${m.state==="stopped"?"you stopped this run.":m.stalled?`no output for ${esc(m.stalled)} min: the board closed this run so what waits could go on.`:"this run ended without an answer."} pick continue below, or ask where it stood.</div></div>`
            : sumWait(m)   // until its summary is in (or the summary failed or took over 4 min): no raw answer, no question, no
                           // buttons (4 Dec), but what the agent wrote while it worked stays on screen (9 Dec: the box went blank)
              ? `<div class="message" data-mid="${esc(m.id)}" title="${esc(hm(m.answeredAt||m.at))}"><span class="who">${esc(answerBy(t,m))} · summarizing…</span>${liveParts(m.live).words?mdb(liveParts(m.live).words):""}</div>`
              : `<div class="message" data-mid="${esc(m.id)}" title="${esc(hm(m.answeredAt||m.at))}"><span class="who">${esc(answerBy(t,m))}${cpBtn(m.id,"a")}</span>${full}</div>`);
        ansIdx=html.length-1; ansRec=from+k; ansPos[m.id]=ansIdx; ansRaw=!m.summary&&m.state!=="stopped"&&m.state!=="failed";
        if(isOrch(t)) html.push(sinceLine(m));
      }
      remember(m,first);
    });
    // the same buttons as the thread's row: "move to done" first when the agent says the goal is reached
    const doneQ = (t.complete && !isOrch(t) && t.status!=="done") ? `<button class="button primary" data-act-status="done" data-thread="${esc(t.id)}" title="the goal is reached; accept it (the other buttons are optional extras)">accept as done</button>` : "";
    const hideOpt=orchT?dupOpts(t.options):new Set();
    const doneQc = (claimsOnly(t) && !doneQ) ? `<button class="button" data-act-status="done" data-thread="${esc(t.id)}" title="the agent says the goal is reached; the board has not confirmed it yet. Accept it, or check quality first">accept as done</button>` : "";
    const qBtns=doneQ+doneQc+(t.options||[]).map((o,i)=>{ if(dropOpt(t,o)||hideOpt.has(i)) return ""; const u=optMark(t.id,o.text||o.label,all); return `<button class="button${o.rec&&!u&&!doneQ?" primary":""}${o.review?" review":""}${u?" sent":""}" data-i="${i}" title="${esc(o.text||o.label)}" ${u||!onBoard?"disabled":""}>${u?esc(u)+" ":""}${esc(o.label)}</button>`; }).join("")
      +(canRedecide(t)?againBtn(t.id):"");   // waiting, or asked by the orchestrator: "decide again", quietly, after the thread's own buttons
    // the orchestrator's buttons can be hidden when you dealt with them elsewhere
    const notNow=orchT&&ansRec>=0 ? `<button class="qb" data-dismiss="${esc(all[ansRec].id)}" title="hide these buttons: you've dealt with it">not now ✕</button>` : "";
    const qHtml=qBtns&&!deciding(t)&&!summarizing(t) ? `<div class="quick" id="quick">${qBtns}${notNow}</div>` : "";   // nothing to click while the orchestrator decides
    // a work thread: a newer message (yours, the orchestrator's or an agent's) answers its latest question.
    // the orchestrator's chat (4 Dec): it relays questions from many threads, and its own events and check-ins answer none
    // of them, so every answer keeps its buttons until you click one or dismiss it, or the thread it asks about moves on
    // 5 Dec: the orchestrator's latest answer keeps its buttons until you click one, write to it, dismiss them or every
    // thread they act on moves on; a work thread's latest answer until anything newer comes in
    const fate = ansRec<0 ? "" : outbox.some(o=>o.tid===t.id&&o.state!=="failed") ? "answered"
               : orchT ? qFate(all[ansRec], t.options, false) : ansRec<all.length-1 ? "answered" : "";
    const answeredSince = !!fate;
    if(qHtml&&ansIdx>=0&&!answeredSince) html[ansIdx]=html[ansIdx].replace(/<\/div>$/, (ansRaw?qHtml.replace('class="quick"','class="quick flat"'):qHtml)+"</div>");
    else if(ansIdx>=0&&answeredSince&&(t.options||[]).some(o=>!junkOpt(o))) html[ansIdx]=html[ansIdx].replace(/<\/div>$/, qGone(fate,qChose(all[ansRec],t.options))+"</div>");
    // earlier answers (the buttons the board saved with each one, m.options): every question still open keeps working buttons
    // where it stands; a closed one says what you chose or where it was answered. a newer answer about something else closes nothing
    let laterTexts=(t.options||[]).filter(o=>!junkOpt(o)).map(o=>o.text||o.label);
    for(let k=all.length-1;k>=from;k--){ const m=all[k];
      if(k===ansRec||ansPos[m.id]==null||!(m.options||[]).some(o=>!junkOpt(o))) continue;
      const r=qRest(m,laterTexts,!orchT);
      laterTexts=laterTexts.concat((m.options||[]).filter(o=>!junkOpt(o)).map(o=>o.text||o.label));
      if(ansRec>=0&&k>ansRec) continue;
      const btns=r.open.map(i=>{ const o=m.options[i]; return `<button class="button${o.review?" review":""}" data-oi="${i}" data-mid="${esc(m.id)}" title="${esc(o.text||o.label)}">${esc(o.label)}</button>`; }).join("");
      const note=r.chose.length ? qGone("answered",r.chose) : r.moved.length&&!r.open.length ? qGone("answered in "+[...new Set(r.moved)].join(", ")) : r.again&&!r.open.length ? qGone("asked again below") : "";
      html[ansPos[m.id]]=html[ansPos[m.id]].replace(/<\/div>$/, (btns?`<div class="quick flat">${btns}</div>`:"")+note+"</div>");
    }
    return {html,qHtml,ansIdx};
  }
  // buttons you dismissed on an earlier orchestrator answer (kept in this browser)
  const DISMISS_KEY="board.dismissed"; let dismissed=new Set();
  try{ dismissed=new Set(JSON.parse(localStorage.getItem(DISMISS_KEY)||"[]")); }catch(e){}
  function saveDismissed(){ try{ localStorage.setItem(DISMISS_KEY,JSON.stringify([...dismissed].slice(-300))); }catch(e){} }
  // the threads a set of orchestrator buttons acts on: "Send T07: …" or a "T07: …" label
  const optTargets=opts=>[...new Set((opts||[]).map(o=>((o.text||"").match(/^Send\s+(T\d+)\b/)||(o.label||"").match(/^(T\d+)\b/)||[])[1]).filter(Boolean))];
  // an orchestrator answer's question is settled once you clicked one of its buttons or dismissed it,
  // or every thread its buttons act on got a newer message (the question there has moved on)
  function orchSettled(m, opts){ return qFate(m, opts, false)!==""; }
  // a question's words without times, numbers and punctuation: "Independent architecture review (20:21)" and "(20:45)"
  // are the same ask
  const askKey=s=>String(s||"").toLowerCase().replace(/^send\s+t\d+\s*:\s*/,"").replace(/\d{1,2}:\d{2}/g,"").replace(/[^a-z0-9]+/g," ").trim();
  // near-identical: the same words, or nine in ten of them shared
  const sameAsk=(a,b)=>{ const x=askKey(a), y=askKey(b); if(!x||!y) return false; if(x===y) return true;
    const A=new Set(x.split(" ")), B=new Set(y.split(" ")); let n=0; A.forEach(w=>{ if(B.has(w)) n++; });
    return n/Math.max(A.size,B.size)>=0.9; };
  // what you write yourself in a row (not the orchestrator's events, an agent's message or a scheduled check-in)
  const ownMsg=x=>!x.by_orch&&!x.from_agent&&!x.event&&!/^scheduled check-in\b/i.test(x.text||"");
  // the fate of a set of buttons under answer m (5 Dec): "" while it is open, otherwise why it is closed:
  //   "dismissed" you hid it · "answered" you clicked one of its buttons or wrote to the row after it · "answered in T07"
  //   every thread its buttons act on got a newer message. a newer answer closes nothing (13 Dec: "none of the previous
  //   chats have buttons"): newer says an answer came after this one, so only a message about its own buttons answers it
  function qFate(m, opts, newer){
    if(!m) return "";
    if(dismissed.has(m.id)) return "dismissed";
    const since=m.answeredAt||m.at||"", after=S.messages.filter(x=>x.thread===m.thread&&ownMsg(x)&&(x.at||"")>=since&&x.id!==m.id);
    if((opts||[]).some(o=>after.some(x=>sameAsk(x.text,o.text||o.label)))) return "answered";
    const tg=optTargets(opts);
    if(tg.length && tg.every(id=>S.messages.some(x=>x.thread===id&&(x.at||"")>since))) return "answered in "+tg.join(", ");
    return !newer && after.length ? "answered" : "";
  }
  // the labels of the buttons of answer m that you sent since: your own message says what the button says
  function qChose(m, opts){ const since=m.answeredAt||m.at||"", after=S.messages.filter(x=>x.thread===m.thread&&ownMsg(x)&&(x.at||"")>=since&&x.id!==m.id);
    return (opts||[]).filter(o=>!junkOpt(o)&&after.some(x=>sameAsk(x.text,o.text||o.label))).map(o=>o.label); }
  // an earlier answer's buttons, button by button: the open ones (indexes into m.options) and why the others are closed.
  // a button is closed when you sent what it says, when the thread it acts on has moved on (its own message since), or when
  // a later answer asks the same again (shown there, once). in a thread's own chat a message of yours after the answer
  // closes it as a whole (you answered the agent); in the orchestrator's chat only its own buttons do that, because it
  // relays questions about many threads and your next message is rarely about all of them
  function qRest(m, laterTexts, own){
    const opts=m.options||[], since=m.answeredAt||m.at||"", none={open:[],chose:[],moved:[],again:0};
    if(dismissed.has(m.id)) return none;
    const after=S.messages.filter(x=>x.thread===m.thread&&ownMsg(x)&&(x.at||"")>=since&&x.id!==m.id);
    if(own&&after.length) return {...none,chose:qChose(m,opts)};
    const out={open:[],chose:[],moved:[],again:0}, mine=S.threads[m.thread];
    opts.forEach((o,i)=>{ if(junkOpt(o)) return; if(closedOpt(o)){ out.chose.push(o.label); return; } if(mine&&dropOpt(mine,o)) return; const tx=o.text||o.label;
      if(after.some(x=>sameAsk(x.text,tx))){ out.chose.push(o.label); return; }
      const tg=optTargets([o])[0];
      if(tg&&S.messages.some(x=>x.thread===tg&&(x.at||"")>since)){ out.moved.push(tg); return; }
      if(laterTexts.some(l=>sameAsk(l,tx))){ out.again++; return; }
      out.open.push(i); });
    return out; }
  // the orchestrator's buttons that a thread's own row already asks (same thread, same ask), or that repeat an earlier
  // button of the same set: shown once only, where the thread asks it
  function dupOpts(opts){ const kept=[], drop=new Set();
    (opts||[]).forEach((o,i)=>{ if(junkOpt(o)) return; const tx=o.text||o.label, tg=optTargets([o])[0], row=tg&&S.threads[tg];
      if(kept.some(k=>sameAsk(k,tx)) || (row&&(row.options||[]).some(r=>!junkOpt(r)&&sameAsk(r.text||r.label,tx)))) drop.add(i); else kept.push(tx); });
    return drop; }
  function rowHide(t){ if(!isOrch(t)) return new Set();
    const ms=S.messages.filter(x=>x.thread===t.id&&x.state!=="deleted"), i=ms.map(x=>!!x.answer).lastIndexOf(true);
    return i>=0&&qFate(ms[i],t.options,false) ? new Set((t.options||[]).map((_,k)=>k)) : dupOpts(t.options); }
  // the note where a closed set of buttons was
  const qGone=(f,chose)=>f&&f!=="dismissed" ? `<div class="q-gone">${esc(f==="answered"&&chose&&chose.length?"you chose: "+chose.join(", "):f)} ✓</div>` : "";
  // the line under the chat (5 Dec): one link, "2 open questions", counting every open question in the chat (a set of
  // buttons under an answer, a step card); each click shows the next one in order and wraps around to the first
  const qEls=conv=>[...conv.querySelectorAll(".message[data-mid] .quick, .perm")];
  const qId=el=>el.classList.contains("perm") ? "perm:"+((el.querySelector("[data-perm]")||{}).dataset||{}).perm : el.closest(".message[data-mid]").dataset.mid;
  // the next question to show: the one after the last you jumped to; at first, the first one that starts below what you
  // see (reading on), else the first
  function nextQ(ids, last, firstBelow){ if(!ids.length) return null; const i=ids.indexOf(last);
    return i>=0 ? ids[(i+1)%ids.length] : ids[firstBelow>=0&&firstBelow<ids.length?firstBelow:0]; }
  let dockLast=null;
  // it says whose questions they are (8 Dec: "1 open question" over "to T02 · ..." read as one line: which question,
  // from whom to whom?)
  const dockLine=(n,who)=>n?`<button class="dock-q" data-dock-next title="show the next one">${n} open question${n>1?"s":""}${who?" from "+esc(who):""} · show</button>`:"";
  const askerOf=t=>!t ? "" : isOrch(t) ? "the orchestrator" : t.id+"'s agent";
  function updateDock(){
    const dock=$("dock"), conv=$("conv"); if(!dock||!conv) return;
    const h=dockLine(new Set(qEls(conv).map(qId)).size, askerOf(S.threads[sel]));
    if(dock.dataset.h!==h){ dock.dataset.h=h; dock.innerHTML=h; }
    dock.hidden=!h;
  }
  function dockNext(){ const conv=$("conv"), els=qEls(conv), ids=els.map(qId), bottom=conv.getBoundingClientRect().bottom;
    const id=nextQ(ids, dockLast, els.findIndex(el=>el.getBoundingClientRect().top>bottom-8)); if(id==null) return;
    dockLast=id; const el=els[ids.indexOf(id)]; (el.closest(".message[data-mid]")||el).scrollIntoView({block:"center",behavior:"smooth"}); }
  let dockRaf=0; const dockSoon=()=>{ if(!dockRaf) dockRaf=requestAnimationFrame(()=>{ dockRaf=0; updateDock(); }); };
  $("conv").addEventListener("scroll",dockSoon,{passive:true}); window.addEventListener("resize",dockSoon);
  // the latest answer in the chat (only answer bubbles carry data-mid on the .message itself)
  const lastAnswer=c=>[...c.querySelectorAll(".message[data-mid]")].pop();
  const toLastAnswer=()=>landAt($("conv"), false);
  // where an opened chat lands: the orchestrator's at its very bottom (it ends with every waiting thread's buttons),
  // a work thread at its latest answer
  function landAt(c, orch){ const a=lastAnswer(c); if(orch||!a){ c.scrollTop=c.scrollHeight; return; }
    c.scrollTop+=a.getBoundingClientRect().top-c.getBoundingClientRect().top-8; }
  const toLatest=()=>landAt($("conv"), isOrch(S.threads[sel]));
  // for a few seconds after opening a thread, until you scroll yourself
  const jumping=()=>Date.now()-jumpAt<4000 && userScrollAt<jumpAt;
  // what renders after the switch (images, the line of open questions under the chat that makes it shorter, buttons)
  // moves the place you landed on: land again whenever the chat's size changes, while jumping() lasts
  let lateTimer=0;
  function followLate(){ const c=$("conv"); let seen=""; clearTimeout(lateTimer);
    const step=()=>{ lateTimer=0; if(!jumping()) return; const k=c.scrollHeight+"/"+c.clientHeight;
      if(k!==seen){ seen=k; toLatest(); } lateTimer=setTimeout(step,16); };
    step(); }
  // load the PAGE messages before the first one shown
  function older(){ const t=S.threads[sel]; if(!t||!convMore||convGrow) return;
    const all=threadMsgs(t.id), i=all.findIndex(m=>m.id===convFirst); if(i<=0) return;
    convFirst=all[Math.max(0,i-PAGE)].id; convGrow=true; renderPanel(); }

  // under an orchestrator answer: the threads it talks about that have moved on since and now ask you something.
  // a thread that is done or works without asking is left out (11 Dec: a line that a thread works and asks nothing said nothing)
  function sinceLine(m){
    const at=Date.parse(m.answeredAt)||0, ids=[...new Set((m.answer.match(/\bT\d{2,}\b/g)||[]))];
    const parts=ids.map(id=>S.threads[id]).filter(x=>x && lastActivity(x)>at+5000).map(x=>{
      const now = waitingPerms(x.id).length ? "waits for your answer on a step" : x.status!=="need"||x.run==="running"||deciding(x) ? "" : (x.needs&&!nothing(x.needs) ? "asks: "+clip(x.needs,90) : "needs you");
      return now ? `<a href="#${esc(x.id)}" data-go="${esc(x.id)}">${esc(x.id)}</a> ${esc(now)}` : ""; }).filter(Boolean);
    return parts.length ? `<div class="since">since this answer: ${parts.join(" · ")}</div>` : "";
  }
  // a thread's latest change: its update, a message sent, a run started or answered, its agent's latest output.
  // never the clock (9 Dec: running rows read the clock a millisecond apart and swapped places at every redraw)
  function lastActivity(t){ let m=Math.max(Date.parse(t.updated)||0, Date.parse(t.lastOutputAt)||0);
    for(const x of S.messages) if(x.thread===t.id) for(const k of ["at","startedAt","answeredAt"]){ const v=Date.parse(x[k]); if(v>m) m=v; }
    return m; }
  // the order (11 Dec, the user: sorted by last updated): every thread, running or not, by its latest change, newest
  // first; the orchestrator on top and pinned threads under it (rank), snoozed and held ones at the bottom
  const orderKey=t=>lastActivity(t);
  let lastAct={};
  // the list never moves under the mouse: while the pointer is over it, rows keep their order (new threads go to the
  // bottom); it re-sorts by activity once the pointer leaves (reported on 4 Dec: the list moved under the pointer)
  let listOrder=[], listHover=false;
  function render(){ const act={}, key={}; Object.values(S.threads).forEach(t=>{ act[t.id]=lastActivity(t); key[t.id]=orderKey(t); }); lastAct=act;
    const fresh=Object.values(S.threads).sort((a,b)=>(isOrch(b)-isOrch(a)) || (key[b.id]-key[a.id]) || a.id.localeCompare(b.id));
    if(listHover&&listOrder.length){ const pos=new Map(listOrder.map((id,i)=>[id,i])), at=t=>pos.has(t.id)?pos.get(t.id):listOrder.length;
      threads=fresh.sort((a,b)=>at(a)-at(b)); }
    else threads=fresh;
    listOrder=threads.map(t=>t.id);
    renderTable(); renderPanel(); renderTray(); renderOutInd(); renderOutFail(); tick();
    scrRender();   // the screens view, when it is the one shown
    renderTo(S.threads[sel]); }
  // a mouse over the list holds its order; leaving it lets the list catch up
  { const list=$("rows").closest("table");
    list.addEventListener("pointerenter",e=>{ if(e.pointerType==="mouse") listHover=true; });
    list.addEventListener("pointerleave",()=>{ if(listHover){ listHover=false; render(); } }); }
  // the line under the panel's title: what a click did ("queued", "stopped") for 4 s, a refusal or an error for 9 s;
  // otherwise what the panel itself says. a redraw never wipes it (11 Dec: a refusal flashed and was gone at once,
  // and "started" or "queued" was never shown at all)
  let errTimer=null, note=null;
  function status(text,err,ms){ clearTimeout(errTimer); note=text?{text:String(text),err:!!err,until:Date.now()+(ms||(err?9000:4000))}:null;
    if(note) errTimer=setTimeout(()=>{ note=null; showNote(); },note.until-Date.now()); showNote(); }
  function showNote(base){ const v=$("p-sub"); if(!v) return; if(base!=null) v.dataset.base=base;
    const n=note&&Date.now()<note.until?note:null; v.textContent=n?n.text:(v.dataset.base||""); v.style.color=n&&n.err?"var(--warn-ink)":""; v.classList.toggle("said",!!n); }

  // first-sight notes: the first time a control the board added is on the page, one line under the panel's title says
  // what it is and why. each shows once, then the browser remembers it. a new control adds one entry here (its id, the
  // sentence, and when the control is there)
  const NEWS_KEY="board.news.seen";
  const NEWS=[
    {id:"queue", text:"New: a message you send while an agent is working waits in a queue you can see; edit it, send it now or remove it.",
     when:()=>S.messages.some(m=>m.state==="queued"&&!m.from_agent&&!m.by_orch)},
    {id:"screens", text:"New: the screens show each question as one small card; the switch beside the panel's title shows the chat again.",
     when:()=>!!$("panel-view")},
  ];
  const newsDue=(seen)=>NEWS.find(n=>!seen.includes(n.id)&&n.when());
  function showNews(){ if(note&&Date.now()<note.until) return;   // never over what a click just said
    let seen=[]; try{ seen=JSON.parse(localStorage.getItem(NEWS_KEY)||"[]"); }catch(e){}
    const n=newsDue(seen); if(!n) return;
    try{ localStorage.setItem(NEWS_KEY,JSON.stringify(seen.concat(n.id))); }catch(e){}
    status(n.text,false,12000); }

  // the user is the signed-in browser (an HttpOnly session cookie the browser sends by itself). An older board put a
  // token into the page instead: it is still sent when the page has one, so this page also works with that board.
  const BOARD_TOKEN=(document.querySelector('meta[name="board-token"]')||{}).content||"";
  const SIGNED_OUT="the board restarted: reload the page.";
  // every POST gives up after a while: a request the board never answers (one in flight across a restart, a server
  // stuck on something) must not leave a button or the send orb disabled until the page is reloaded
  const POST_WAIT=15000, SLOW_WAIT=60000;
  const NO_ANSWER="the board didn't answer within 15 s. it may still have arrived: look at the thread before sending it again.";
  // fetch with a time limit: aborted after `wait` ms, then it throws an error marked .timeout (no answer, not a refusal)
  async function fetchWithin(url, opts, wait){
    const ac=new AbortController(), timer=setTimeout(()=>ac.abort(),wait);
    try{ return await fetch(url,{...opts,signal:ac.signal}); }
    catch(e){ if(ac.signal.aborted) throw Object.assign(new Error("no answer in time"),{timeout:true}); throw e; }
    finally{ clearTimeout(timer); }
  }
  async function post(path, body, wait=POST_WAIT){
    const ac=new AbortController(), timer=setTimeout(()=>ac.abort(),wait);
    let r, j;
    try{
      r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json","X-Board-Token":BOARD_TOKEN},body:JSON.stringify(body),signal:ac.signal});
      j=await r.json().catch(()=>({}));
    }catch(e){
      if(ac.signal.aborted) throw Object.assign(new Error(wait===POST_WAIT?NO_ANSWER:"the board didn't answer in time. it may still have done it: look before trying again."),{timeout:true});
      throw e;
    }finally{ clearTimeout(timer); }
    if(r.status===401) throw new Error(SIGNED_OUT);
    if(!r.ok) throw Object.assign(new Error(j.error||"failed"),{status:r.status});   // .status: a 404 is a route this server doesn't have yet
    return j;
  }

  // the orchestrator's review round (board/rounds.py): its setting and its last result, one line
  const roundsOf=()=>((S.threads||{}).ORCH||{}).rounds||{};   // sent on ORCH's thread (board/payload.py)
  const roundsCfg=()=>{ const r=roundsOf(); return {on:r.on!==false, every:r.every_min||15}; };
  function roundsLine(){ const r=roundsOf(), c=roundsCfg(), l=r.last;
    return !c.on ? "review round: off (settings)" : `review round every ${c.every} min · `+(l?`last ${hm(l.at)}: ${l.result}`:"none yet"); }

  // settings menu (top right): settings (how the board runs), who decides what, restart the board, stop every running agent
  { const btn=$("menu-btn"), menu=$("board-menu"), note=$("menu-note");
    const shut=()=>{ menu.hidden=true; btn.setAttribute("aria-expanded","false"); note.hidden=true; };
    const say=t=>{ note.textContent=t; note.hidden=false; };
    btn.addEventListener("click",e=>{ e.stopPropagation(); const open=menu.hidden; shut(); if(open){ menu.hidden=false; btn.setAttribute("aria-expanded","true"); } });
    document.addEventListener("click",e=>{ if(!menu.hidden&&!e.target.closest(".board-menu")) shut(); });
    document.addEventListener("keydown",e=>{ if(e.key==="Escape"&&!menu.hidden){ shut(); btn.focus(); } });
    menu.addEventListener("click",async e=>{ const it=e.target.closest("[data-menu]"); if(!it) return; e.stopPropagation();
      if(it.dataset.menu==="who"){
        // the panel opens only with the policy in hand: an older server (no /api/policy) gets a note here instead
        say("opening…"); try{ await whoOpen(); shut(); }catch(err){ say(err.message); }
        return; }
      if(it.dataset.menu==="settings"){
        // how the board runs (board/runsettings.py): opens only with the settings in hand; an older server says so here
        say("opening…"); try{ await rsOpen(); shut(); }catch(err){ say(err.message); }
        return; }
      if(it.dataset.menu==="stop-all"){
        const n=Object.values(S.threads).filter(t=>t.run==="running").length;
        if(!n){ say("no agent is running."); return; }
        if(!confirm(`Stop all ${n} running agent${n>1?"s":""}?`)) return;
        try{ const j=await post("/api/stop-all",{},SLOW_WAIT); (j.stopped||[]).forEach(id=>stopAsked.set(id,Date.now())); render(); say(`stopping: ${(j.stopped||[]).join(", ")||"none"}. they stay on hold: what waits in their queues starts when you write to them.`); }catch(err){ say(err.message); }
        return; }
      if(it.dataset.menu==="update"){ await updateNow(say); return; }
      if(it.dataset.menu==="restart"){
        let j; try{ j=await post("/api/restart",{},SLOW_WAIT); }catch(err){ say(err.message); return; }
        say(j&&j.note?`restarting… ${j.note}`:"restarting…"); await backAfterRestart();
      } });
    // the board's folder takes main now (a fast-forward) and restarts when Python code changed; lets go of a hold
    async function updateNow(tell){
      tell("updating…");
      let j; try{ j=await post("/api/update-now",{},SLOW_WAIT); }catch(err){ tell(err.message); return; }
      showUpdate(j);
      if(j.state!=="restarting"){ tell(j.state==="current"?"up to date.":`not updated: ${j.why||j.state}`); return; }
      tell(j.note?`restarting… ${j.note}`:"restarting…"); await backAfterRestart(); }
    // the restart line beside the menu button: "restart now", and "hold" / "release" (POST /api/update-hold)
    { const tell=t=>{ const x=$("upd-text"); if(x) x.textContent=t; };
      $("upd-now").addEventListener("click",()=>updateNow(tell));
      $("upd-hold").addEventListener("click",async e=>{ const hold=e.currentTarget.dataset.held!=="1";
        try{ showUpdate(await post("/api/update-hold",{hold})); }catch(err){ tell(err.status===404?"restart the board first: it doesn't know hold yet":err.message); } }); }
    // the new board has a new page token: reload once it answers again
    async function backAfterRestart(){
      const t0=Date.now(); await new Promise(r=>setTimeout(r,1500));
      while(Date.now()-t0<60000){ try{ const r=await fetchWithin("/api/state",{cache:"no-store"},3000); if(r.ok||r.status===401||r.status===403){ saveDrafts(); if(sel&&!SOLO) history.replaceState(null,"","#"+sel); location.reload(); return; } }catch(_){}   // a check that hangs is dropped after 3 s, so the loop keeps its minute
        await new Promise(r=>setTimeout(r,1000)); }
      say("the board didn't come back within a minute: start it with start-board.cmd.");
    }
    btn.addEventListener("click",()=>{ if(!menu.hidden) loadUpdate(); });
  }

  // keeping the board current (board/selfupdate.py): the commit it runs, quietly in the menu; an update that waits
  // for the user to leave the page (or for their go) is a small grey note beside the menu button, never a reload
  function updateText(u){ if(!u) return "";
    const run=u.running?`running ${u.running}`+(u.folder&&u.folder!==u.running?` · page ${u.folder}`:""):"";
    const next=u.state==="ready"?`update ${u.target||""} ready: ${u.why}`:u.state==="held"?`update ${u.target||""} held: ${u.why}`:u.state==="failed"?`update ${u.target||""} failed: ${u.why}`:u.state==="off"?`no self-update: ${u.why}`:"";
    return [run,next].filter(Boolean).join(" · "); }
  // one line while a restart waits (restarts are batched: all merges since the last one go in one restart)
  function restartLine(u){ if(!u) return "";
    const n=u.changes||0, ch=`${n} merged change${n===1?"":"s"}`;
    if(u.held&&n) return `held: ${ch} wait`;
    return u.restartAt&&u.restartAtText?`restart at ${u.restartAtText} with ${ch}`:""; }
  // the orchestrator's row says why an update is not in yet, and how long an authority fix may wait
  let lastUpd=null;
  function updLine(){ const u=lastUpd; if(!u||!["held","ready","waiting","failed"].includes(u.state)||!u.enabled) return "";
    const n=k=>`${k} commit${k===1?"":"s"}`;
    const ahead=u.mainAhead&&u.behind&&u.mainAhead!==u.behind?`main is ${n(u.mainAhead)} ahead; this update takes ${n(u.behind)}`
      :u.mainAhead||u.behind?`main is ${n(u.mainAhead||u.behind)} ahead`:"an update is pending";
    const auth=u.authority&&u.authority.length?` <b>changes ${esc(u.authority.join(", "))}</b>: the old rule stays in force until it is in; automatic restarts wait for a quiet page and board.`:"";
    return `<div class="row-wait" data-upd="${esc(u.state)}"><b>update ${esc(u.state==="held"?"held":u.state==="failed"?"failed":"waiting")}</b> running ${esc(u.running)}, ${ahead}${u.target?` (to ${esc(u.target)})`:""}: ${esc(u.why||"")}.${auth}</div>`; }
  function showUpdate(u){
    const v=$("menu-ver"), n=$("upd-note"), b=$("menu-update"); if(!v||!u) return;
    const was=JSON.stringify(lastUpd); lastUpd=u; if(was!==JSON.stringify(u)&&typeof render==="function"&&S&&S.threads) { try{ render(); }catch(_){} }
    v.textContent=updateText(u);
    const pend=u.state==="ready"||u.state==="held"||u.state==="failed";
    const line=restartLine(u), l=$("upd-line");
    if(l){ l.hidden=!line; l.title=line?u.why||"":""; $("upd-text").textContent=line;
      const h=$("upd-hold"); h.textContent=u.held?"release":"hold"; h.dataset.held=u.held?"1":"";
      h.title=u.held?"let the board restart by itself again":"no restart by the board itself until you release it (pulls that need none go on)"; }
    n.hidden=!pend||!!line; n.textContent=u.state==="held"?"update held":u.state==="failed"?"update failed":"update ready"; n.title=pend?u.why:"";
    b.hidden=!pend;
    const s=$("save-note"); if(s){ s.hidden=!u.saveProblem; s.textContent=u.saveProblem?"not saved":""; s.title=u.saveProblem||""; } }
  async function loadUpdate(){ try{ const r=await fetchWithin("/api/update",{cache:"no-store"},5000); if(r.ok) showUpdate(await r.json()); }catch(_){} }
  loadUpdate(); setInterval(loadUpdate,30000);
  // the user is here: a click or a key tells the board (once a minute at most), so no update restarts under them
  { let sent=0; const seen=()=>{ const t=Date.now(); if(t-sent<60000) return; sent=t; post("/api/seen",{}).catch(()=>{}); };
    ["pointerdown","keydown","wheel"].forEach(ev=>document.addEventListener(ev,seen,{capture:true,passive:true})); }

  // ---- "who decides" (settings menu): the user's policy, shown and changed in a dialog. GET /api/policy describes it;
  // POST /api/policy saves one change and answers with the new description. The page's own words: "who decides" for a
  // tier, "kind of step" for a class, "starting point" for a preset
  const WHO={thread:"agent",orchestrator:"orchestrator",user:"you"};
  const WHO_ABOUT={thread:"does the step itself and reports it",orchestrator:"the agent asks first, the orchestrator answers",user:"only your own yes counts"};
  const OLD_SERVER="this board's server is older than its page: restart the board";
  const whoAll=p=>(p.groups||[]).flatMap(g=>g.classes||[]);
  const whoCount=p=>whoAll(p).reduce((n,c)=>{ n[c.tier]=(n[c.tier]||0)+1; return n; },{thread:0,orchestrator:0,user:0});
  const whoSummary=p=>{ const n=whoCount(p); return `You decide ${n.user} ${n.user===1?"kind of step":"kinds of steps"}, the orchestrator ${n.orchestrator}, the agents ${n.thread}.`; };
  // every choice as POST /api/policy wants it: each kind of step that can be moved, with who decides it now (the server
  // keeps the ones that differ from the starting point). id and tier put one new choice in
  const whoChoices=(p,id,tier)=>Object.fromEntries(whoAll(p).filter(c=>!c.fixed).map(c=>[c.id,c.id===id?tier:c.tier]));
  // the same for the limits: every limit goes along (the server drops the ones the starting point has anyway), k and v put one in
  const whoLimits=(p,k,v)=>({...(p.limits||{}),[k]:v});
  // what another starting point would change: the kinds of steps someone else decides then
  const whoSwitch=(p,to)=>{ const ti=((p.presets||[]).find(x=>x.id===to)||{}).tiers||{};
    return whoAll(p).filter(c=>ti[c.id]&&ti[c.id]!==c.tier).map(c=>({title:c.title,from:c.tier,to:ti[c.id]})); };
  const whoAgain=ids=>(ids||[]).length ? "The orchestrator is looking again at: "+ids.join(", ") : "";
  // a line that is not what the starting point says: marked "changed", with "reset" to put it back
  const whoMark=(attr,back)=>`<span class="who-mark"><b>changed</b><button class="who-reset" ${attr} title="back to the starting point: ${esc(back)}">reset</button></span>`;
  // one kind of step: its title, what it covers, and who decides it (a fixed one shows its answer and can't be moved)
  const whoRow=(c,tiers)=>{ const id=esc(c.id), moved=c.tier!==c.preset_tier;
    return `<div class="who-row${moved?" is-changed":""}"><div class="who-what"><div class="who-title">${esc(c.title)}`
      +(c.fixed?`<span class="who-mark">can't be changed</span>`:moved?whoMark(`data-who-reset="${id}" data-k="r:${id}"`,WHO[c.preset_tier]||c.preset_tier):"")
      +`</div><div class="who-about">${esc(c.what)}</div></div><div class="who-pick" role="radiogroup" aria-label="who decides: ${esc(c.title)}">`
      +tiers.map(t=>`<label title="${esc(WHO_ABOUT[t]||"")}"><input type="radio" name="who-${id}" value="${esc(t)}" data-who-class="${id}" data-k="c:${id}:${esc(t)}"${c.tier===t?" checked":""}${c.fixed?" disabled":""}><span>${esc(WHO[t]||t)}</span></label>`).join("")
      +`</div></div>`; };
  const whoLimit=(p,k)=>{ const id=esc(k), v=p.limits[k], d=(p.preset_limits||{})[k], moved=d!=null&&v!==d;
    return `<div class="who-row who-limit${moved?" is-changed":""}"><div class="who-what"><label class="who-about" for="who-l-${id}">${esc((p.limit_about||{})[k]||k)}</label>`
      +(moved?whoMark(`data-who-limit-reset="${id}" data-k="lr:${id}"`,d):"")
      +`</div><input type="number" min="0" step="any" id="who-l-${id}" data-who-limit="${id}" data-k="l:${id}" value="${esc(v)}"></div>`; };
  const whoNames=p=>{ const names=p.production_names||[];
    return `<div class="who-names">`+(names.length?names.map(n=>`<span class="who-name">${esc(n)}<button class="qb" data-who-name-x="${esc(n)}" data-k="x:${esc(n)}" title="remove" aria-label="remove ${esc(n)}">✕</button></span>`).join(""):`<span class="who-none">none yet</span>`)
      +`<span class="who-add"><input type="text" id="who-name" data-k="n" maxlength="80" placeholder="a name" aria-label="the name of a production system"><button class="button" data-who-name-add data-k="na">add</button></span></div>`; };
  // repository rules: one row per repository, the steps it allows (checkboxes), its note, who added it; a row to add one
  const whoRuleBy=r=>[r.added_by&&"added by "+r.added_by,r.added_at&&r.added_at.slice(0,10),r.changed_by&&"changed by "+r.changed_by+(r.changed_at?" "+r.changed_at.slice(0,10):"")].filter(Boolean).join(" · ");
  const whoRepoRules=p=>{ const steps=p.repo_steps||[], rules=p.repo_rules||[];
    return `<div class="who-rules">`+(rules.length?"":`<p class="who-none">none yet</p>`)
      +rules.map(r=>{ const id=esc(r.id);
        return `<div class="who-row who-rule"><div class="who-what"><div class="who-title">${esc(r.repo)}<button class="qb" data-who-rule-x="${id}" data-k="rx:${id}" title="remove this rule" aria-label="remove the rule for ${esc(r.repo)}">✕</button></div>`
          +steps.map(st=>`<label class="who-about"><input type="checkbox" data-who-rule-step="${id}" value="${esc(st.id)}" data-k="rs:${id}:${esc(st.id)}"${(r.allow||[]).includes(st.id)?" checked":""}> ${esc(st.title)}</label>`).join("")
          +`<input type="text" class="who-rule-note" data-who-rule-note="${id}" data-k="rn:${id}" maxlength="300" placeholder="a note (optional)" value="${esc(r.note||"")}" aria-label="note for ${esc(r.repo)}">`
          +`<div class="who-note">${esc(whoRuleBy(r))}</div></div></div>`; }).join("")
      +`<span class="who-add"><input type="text" id="who-rule-repo" data-k="rr" maxlength="200" placeholder="owner/name" aria-label="repository (owner/name)">`
      +`<input type="text" id="who-rule-note" data-k="rnn" maxlength="300" placeholder="note (optional)" aria-label="note for the new rule">`
      +`<button class="button" data-who-rule-add data-k="ra" title="${esc(steps.map(x=>x.what).join("; "))}">add: ${esc((steps[0]||{}).title||"rule")}</button></span></div>`; };
  // before another starting point applies, the panel says what it would change
  const whoAskHtml=(p,to)=>{ const ch=whoSwitch(p,to), own=whoAll(p).some(c=>c.tier!==c.preset_tier), name=esc(to);
    return `<div class="who-ask"><b>switch to ${name}?</b> `
      +(ch.length?`then someone else decides ${ch.length} ${ch.length===1?"kind of step":"kinds of steps"}:<ul>${ch.map(x=>`<li>${esc(x.title)}: ${esc(WHO[x.from]||x.from)} → ${esc(WHO[x.to]||x.to)}</li>`).join("")}</ul>`:"who decides each kind of step stays as it is now.")
      +`<p>${own?"your own changes to single lines are dropped. ":""}limits you changed stay; the other limits follow ${name}.</p>`
      +`<div class="row"><button class="button primary" data-who-go="${name}" data-k="go">switch to ${name}</button><button class="button" data-who-stay data-k="stay">keep ${esc(p.preset)}</button></div></div>`; };
  function whoHtml(p,ask,look){
    const tiers=p.tiers&&p.tiers.length?p.tiers:Object.keys(WHO), probs=p.problems||[];
    return (probs.length?`<div class="who-problems"><b>policy.json has problems:</b><ul>${probs.map(x=>`<li>${esc(x)}</li>`).join("")}</ul></div>`:"")
      +`<div class="who-look"><button class="button" data-who-look data-k="look">look again at everything that waits</button>`
      +`<p class="who-note">The orchestrator decides every waiting thread again under these rules. Threads that really need you stay with you.</p>`
      +(look?`<p class="who-looked${look.err?" err":""}">${esc(look.text)}</p>`:"")+`</div>`
      +`<p class="who-note">${tiers.filter(t=>WHO_ABOUT[t]).map(t=>`<b>${esc(WHO[t])}</b> ${esc(WHO_ABOUT[t])}`).join(" · ")}</p>`
      +`<h3 class="who-h">starting point</h3><p class="who-note">a ready answer for every kind of step. pick one, then change single lines below.</p>`
      +`<div class="who-presets">${(p.presets||[]).map(x=>`<button class="who-preset" data-who-preset="${esc(x.id)}" data-k="p:${esc(x.id)}" aria-pressed="${x.id===p.preset}"><b>${esc(x.id)}</b>${x.id===p.preset?"<i>in use</i>":""}<span>${esc(x.about)}</span></button>`).join("")}</div>`
      +(ask&&ask!==p.preset?whoAskHtml(p,ask):"")
      +(p.groups||[]).map(g=>`<h3 class="who-h">${esc(g.name)}</h3>${(g.classes||[]).map(c=>whoRow(c,tiers)).join("")}`).join("")
      +`<h3 class="who-h">limits</h3>${Object.keys(p.limits||{}).map(k=>whoLimit(p,k)).join("")}`
      +`<h3 class="who-h">names of your production systems</h3><p class="who-note">A step that names one of these counts as production.</p>${whoNames(p)}`
      +(Array.isArray(p.repo_rules)?`<h3 class="who-h">repository rules</h3><p class="who-note">Exceptions for single repositories: there, and nowhere else, the agents take these steps themselves. Every thread in that repository is told.</p>${whoRepoRules(p)}`:""); }
  // the panel's state: the policy as the server last described it, the starting point a switch is asked about, the
  // last "look again", the last save, and the requests still on their way
  let whoPol=null, whoAsk=null, whoLooked=null, whoNote={again:[]}, whoSaving=0, whoJobs=0, whoChain=Promise.resolve();
  const whoErr=e=>e instanceof TypeError ? "no board connection" : (e&&e.message)||"failed";
  // the policy as the server describes it. a server older than this page has no /api/policy (404): the menu says so
  async function whoLoad(){
    let r; try{ r=await fetch("/api/policy",{cache:"no-store"}); }catch(e){ throw new Error("no board connection."); }
    if(r.status===401) throw new Error(SIGNED_OUT);
    const j=r.ok ? await r.json().catch(()=>null) : null;
    if(!j||!Array.isArray(j.groups)||!j.limits) throw new Error(OLD_SERVER);   // a 404: this server knows no policy yet
    return j; }
  async function whoOpen(){ const dlg=$("who"), body=$("who-body"); if(!dlg||!body) return;
    whoPol=await whoLoad(); whoAsk=null; whoLooked=null; whoNote={again:[]};
    body.innerHTML=""; whoDraw(); if(!dlg.open) dlg.showModal(); body.scrollTop=0; }
  // the line at the bottom always says whether what you see is saved: a request on its way, a change the server
  // refused, a number or a name typed and not entered yet, or everything saved (with the time of the last save)
  const whoState=(saving,note,typing)=>saving ? ["","saving…"] : note.err ? ["err","not saved: "+note.err] : typing ? ["err","not saved yet: press enter"]
    : note.at ? ["ok","saved ✓ "+hm(note.at)] : ["","saved · every change here saves at once"];
  function whoFoot(){ const f=$("who-foot"), body=$("who-body"); if(!f||!body) return;
    const [cls,line]=whoState(whoSaving,whoNote,!!body.querySelector("[data-dirty]")), again=whoSaving?"":whoAgain(whoNote.again);
    f.className="who-foot"+(cls?" "+cls:""); f.innerHTML=`<span>${esc(line)}</span>`+(again?`<span class="who-again">${esc(again)}</span>`:""); }
  // drawn from the server's description every time; what you were typing and where you were (data-k) stay
  function whoDraw(key){ const p=whoPol, body=$("who-body"); if(!p||!body) return;
    const act=document.activeElement, cur=act&&body.contains(act)&&act.dataset.k, typed=[...body.querySelectorAll("[data-dirty]")].map(i=>[i.dataset.k,i.value]);
    $("who-sum").textContent=whoSummary(p);
    body.innerHTML=whoHtml(p,whoAsk,whoLooked);
    const at=k=>k&&[...body.querySelectorAll("[data-k]")].find(x=>x.dataset.k===k);
    typed.forEach(([k,v])=>{ const i=at(k); if(i){ i.value=v; i.dataset.dirty="1"; } });
    const el=at(cur)||at(key); if(el) el.focus({preventScroll:true});
    whoFoot(); }
  // one request after the other, each built on what the server answered last; the panel is drawn again when all are in
  function whoRun(job,key){ whoJobs++; whoChain=whoChain.then(job).catch(()=>{}).then(()=>{ if(!--whoJobs) whoDraw(key); }); }
  // every change saves at once (make: the POST's body, from the latest description)
  function whoSave(make,key,then,url){
    if(!whoSaving++) whoNote={again:[]};
    whoLooked=null; whoFoot();
    whoRun(async()=>{
      try{ const j=await post(url||"/api/policy",make(whoPol)); if(j.policy&&Array.isArray(j.policy.groups)) whoPol=j.policy;
        whoNote.at=Date.now(); (j.redeciding||[]).forEach(id=>{ if(!whoNote.again.includes(id)) whoNote.again.push(id); }); if(then) then(); }
      catch(e){ whoNote.err=whoNote.err||whoErr(e); }
      whoSaving--; },key); }
  // "look again at everything that waits": the orchestrator decides every waiting thread again (an older server: 404)
  function whoLook(btn){ btn.disabled=true;
    whoRun(async()=>{
      try{ const j=await post("/api/redecide",{}); whoLooked={text:whoAgain(j.redeciding)||"nothing is waiting"}; }
      catch(e){ whoLooked={err:true,text:e.status===404?OLD_SERVER:whoErr(e)}; } },"look"); }
  function whoAddName(){ const i=$("who-name"); if(!i||!whoPol) return;
    const n=i.value.replace(/\s+/g," ").trim(), have=whoPol.production_names||[], same=x=>x.toLowerCase()===n.toLowerCase();
    if(!n){ i.focus(); return; }
    if(have.some(same)||have.length>=50){ whoNote.err=have.some(same)?`"${n}" is on the list already`:"the list is full (50 names): remove one first"; whoFoot(); return; }
    whoSave(p=>({production_names:[...(p.production_names||[]).filter(x=>!same(x)),n]}),"n",()=>{ const x=$("who-name"); if(x){ x.value=""; delete x.dataset.dirty; } }); }
  const RULES_URL="/api/policy/repo-rules";
  function whoAddRule(){ const i=$("who-rule-repo"), n=$("who-rule-note"); if(!i||!whoPol) return;
    const repo=i.value.trim().replace(/^https:\/\/github\.com\//,"").replace(/\.git$/,"").replace(/\/+$/,"");
    if(!/^[\w.-]+\/[\w.-]+$/.test(repo)){ whoNote.err="a repository is owner/name, e.g. osnova-gmbh/board"; whoFoot(); i.focus(); return; }
    whoSave(()=>({action:"add",repo,allow:["admin-merge"],note:n?n.value.trim():""}),"rr",()=>{ [i,n].forEach(x=>{ if(x){ x.value=""; delete x.dataset.dirty; } }); },RULES_URL); }
  { const dlg=$("who"), body=$("who-body");
    if(dlg&&body){
      const cls=(p,id)=>whoAll(p).find(c=>c.id===id)||{};
      const beside=e=>{ const r=dlg.getBoundingClientRect(); return e.target===dlg&&(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom); };
      let downBeside=false;
      dlg.addEventListener("pointerdown",e=>{ downBeside=beside(e); });
      dlg.addEventListener("close",()=>{ whoAsk=null; const b=$("menu-btn"); if(b) b.focus(); });
      dlg.addEventListener("click",e=>{
        if(e.target.closest("#who-x")||(downBeside&&beside(e))){ dlg.close(); return; }   // ✕, or a click beside the panel
        const el=e.target.closest("button"), d=el&&el.dataset; if(!el||!body.contains(el)||!whoPol) return;
        whoNote.err=""; whoFoot();                       // an entry that was refused is said until the next thing you do here
        if(d.whoLook!=null) whoLook(el);
        else if(d.whoPreset!=null){ whoAsk=d.whoPreset===whoPol.preset?null:d.whoPreset; whoDraw(); }
        // a new starting point starts clean: every line as it says (classes: {})
        else if(d.whoGo!=null){ const to=d.whoGo; whoAsk=null; whoSave(()=>({preset:to,classes:{}}),"p:"+to); }
        else if(d.whoStay!=null){ const k="p:"+whoAsk; whoAsk=null; whoDraw(k); }
        else if(d.whoReset!=null){ const id=d.whoReset; whoSave(p=>({classes:whoChoices(p,id,cls(p,id).preset_tier)}),"c:"+id+":"+cls(whoPol,id).preset_tier); }
        else if(d.whoLimitReset!=null){ const k=d.whoLimitReset; whoSave(p=>({limits:whoLimits(p,k,(p.preset_limits||{})[k])}),"l:"+k); }
        else if(d.whoNameX!=null){ const n=d.whoNameX; whoSave(p=>({production_names:(p.production_names||[]).filter(x=>x!==n)}),"n"); }
        else if(d.whoNameAdd!=null) whoAddName();
        else if(d.whoRuleAdd!=null) whoAddRule();
        else if(d.whoRuleX!=null){ const id=d.whoRuleX, r=(whoPol.repo_rules||[]).find(x=>x.id===id);
          if(r&&confirm(`Remove the rule for ${r.repo}?`)) whoSave(()=>({action:"remove",id}),"rr",null,RULES_URL); }
      });
      body.addEventListener("change",e=>{ const el=e.target, d=el.dataset; if(!whoPol) return;
        if(d.whoClass!=null&&el.checked){ const id=d.whoClass, tier=el.value; whoSave(p=>({classes:whoChoices(p,id,tier)})); }
        else if(d.whoLimit!=null){ const k=d.whoLimit, s=el.value.trim(), v=Number(s); delete el.dataset.dirty;
          if(s===""||!isFinite(v)||v<0){ whoNote.err="a limit is a number, zero or more"; whoDraw(); }
          else if(v===whoPol.limits[k]) whoFoot();
          else whoSave(p=>({limits:whoLimits(p,k,v)})); }
        else if(d.whoRuleStep!=null){ const id=d.whoRuleStep, allow=[...body.querySelectorAll("[data-who-rule-step]")].filter(x=>x.dataset.whoRuleStep===id&&x.checked).map(x=>x.value);
          if(!allow.length){ whoNote.err="a rule allows one step at least: remove the rule instead"; whoDraw(); }
          else whoSave(()=>({action:"edit",id,allow}),el.dataset.k,null,RULES_URL); }
        else if(d.whoRuleNote!=null){ const id=d.whoRuleNote; delete el.dataset.dirty; whoSave(()=>({action:"edit",id,note:el.value.trim()}),el.dataset.k,null,RULES_URL); } });
      // typed and not entered yet: the line at the bottom says so
      body.addEventListener("input",e=>{ const el=e.target; if(el.dataset.whoLimit==null&&el.id!=="who-name"&&el.dataset.whoRuleNote==null&&el.id!=="who-rule-repo") return;
        if(el.id==="who-name"&&!el.value.trim()) delete el.dataset.dirty; else el.dataset.dirty="1";
        whoNote.err=""; whoFoot(); });
      body.addEventListener("keydown",e=>{ if(e.key!=="Enter"||e.isComposing) return;
        if(e.target.id==="who-name"){ e.preventDefault(); whoAddName(); }
        else if(e.target.id==="who-rule-repo"||e.target.id==="who-rule-note"){ e.preventDefault(); whoAddRule(); }
        else if(e.target.dataset.whoRuleNote!=null){ e.preventDefault(); e.target.blur(); } });
    } }

  // ---- "settings" (first in the settings menu): how the board runs, from board-settings.json. GET /api/run-settings
  // describes every setting (its value, what it does, its default, when a change applies); POST /api/run-settings
  // changes one ({key, value} or {key, reset:true}) and answers with the new description. Policies stay in "who decides".
  let rsData=null, rsNote={}, rsSaving=0, rsChain=Promise.resolve();
  const RS_OLD="this board's server doesn't know the settings page yet: restart the board";
  const rsShow=(it,v)=>it.type==="bool"?(v?"on":"off"):it.type==="order"?((v||[]).join(" → ")||"none"):it.type==="list"?((v||[]).join("; ")||"none"):(v===""||v==null)?"(none)":String(v);
  const rsSame=(a,b)=>JSON.stringify(a)===JSON.stringify(b);
  function rsControl(it){ const k=esc(it.key), v=it.value, dis=it.locked?" disabled":"";
    if(it.type==="bool"||(it.type==="choice"&&it.options.length<=3)){
      const opts=it.type==="bool"?[[true,"on"],[false,"off"]]:it.options.map(o=>[o,o]);
      return `<div class="who-pick" role="radiogroup" aria-label="${esc(it.title)}">`+opts.map(([o,l],i)=>`<label><input type="radio" name="rs-${k}" data-rs-key="${k}" data-rs-i="${i}" data-k="${k}:${i}"${rsSame(o,v)?" checked":""}${dis}><span>${esc(l)}</span></label>`).join("")+`</div>`; }
    if(it.type==="choice") return `<select class="rs-in" data-rs-key="${k}" data-k="${k}" aria-label="${esc(it.title)}"${dis}>${it.options.map(o=>`<option${o===v?" selected":""}>${esc(o)}</option>`).join("")}</select>`;
    if(it.type==="int"||it.type==="number") return `<input class="rs-in rs-num" type="number" min="${esc(it.min??0)}"${it.max!=null?` max="${esc(it.max)}"`:""} step="${it.type==="int"?1:"any"}" data-rs-key="${k}" data-k="${k}" value="${esc(v??"")}" placeholder="none" aria-label="${esc(it.title)}"${dis}>`;
    if(it.type==="text"||it.type==="list") return `<input class="rs-in rs-model" type="text" data-rs-key="${k}" data-k="${k}" value="${esc(it.type==="list"?(v||[]).join("; "):(v||""))}" placeholder="${it.type==="list"?"none (separate with ;)":"none"}" spellcheck="false" autocomplete="off" aria-label="${esc(it.title)}"${dis}>`;
    if(it.type==="model") return `<input class="rs-in rs-model" type="text" list="rs-l-${k}" data-rs-key="${k}" data-k="${k}" value="${esc(v||"")}" placeholder="${esc(it.default||"default")}" spellcheck="false" autocomplete="off" aria-label="${esc(it.title)}"${dis}><datalist id="rs-l-${k}">${(it.options||[]).map(o=>`<option value="${esc(o)}">`).join("")}</datalist>`;
    if(it.type==="order"){ const have=v||[], rest=(it.options||[]).filter(o=>!have.includes(o));
      return `<div class="rs-order" aria-label="${esc(it.title)}">`+(have.length?have.map((e,i)=>`<span class="who-name rs-eng">${i?`<button class="qb" data-rs-up="${k}" data-i="${i}" data-k="${k}:u${i}" title="earlier" aria-label="move ${esc(e)} earlier">←</button>`:""}${esc(e)}<button class="qb" data-rs-drop="${k}" data-i="${i}" data-k="${k}:x${i}" title="remove" aria-label="remove ${esc(e)}">✕</button></span>`).join(`<span class="rs-arrow">→</span>`):`<span class="who-none">none: no fallback</span>`)
        +rest.map(e=>`<button class="button rs-add" data-rs-add="${k}" data-e="${esc(e)}" data-k="${k}:+${esc(e)}" title="add ${esc(e)} at the end">+ ${esc(e)}</button>`).join("")+`</div>`; }
    return `<span class="who-none">${esc(rsShow(it,v))}</span>`; }
  function rsRow(it){ const k=esc(it.key), moved=it.set&&!rsSame(it.value,it.default);
    return `<div class="who-row rs-row${moved?" is-changed":""}"><div class="who-what"><div class="who-title">${esc(it.title)}`
      +(it.locked?`<span class="who-mark">${esc(it.locked)}</span>`:moved?`<span class="who-mark"><b>changed</b><button class="who-reset" data-rs-reset="${k}" data-k="${k}:r" title="back to the default: ${esc(rsShow(it,it.default))}">reset</button></span>`:"")
      +`</div><div class="who-about">${esc(it.about)}</div><div class="rs-meta">now: <b>${esc(rsShow(it,it.value))}</b> · default: ${esc(rsShow(it,it.default))} · applies ${esc(it.applies)}</div></div><div class="rs-ctl">${rsControl(it)}</div></div>`; }
  function rsHtml(d){
    return (d.problem?`<div class="who-problems"><b>${esc(d.problem)}</b></div>`:"")
      +(d.groups||[]).map(g=>`<h3 class="who-h">${esc(g.name)}</h3>`+(g.name==="engines"?`<p class="who-note">the fallback orders only act while "switch engines when an account runs out" is on.</p>`:"")+g.items.map(rsRow).join("")).join("")
      +`<p class="who-note">written to ${esc(d.file||"board-settings.json")}; the review round's on/off and interval are kept with the board's state. the board reads them fresh, so no restart is needed.</p>`; }
  const rsItem=k=>((rsData&&rsData.groups)||[]).flatMap(g=>g.items).find(x=>x.key===k);
  function rsFoot(){ const f=$("rs-foot"); if(!f) return;
    const [cls,line]=rsSaving?["","saving…"]:rsNote.err?["err","not saved: "+rsNote.err]:rsNote.at?["ok","saved ✓ "+hm(rsNote.at)+(rsNote.what?" · "+rsNote.what:"")]:["","every change here saves at once"];
    f.className="who-foot"+(cls?" "+cls:""); f.innerHTML=`<span>${esc(line)}</span>`; }
  function rsDraw(key){ const body=$("rs-body"); if(!body||!rsData) return;
    const act=document.activeElement, cur=act&&body.contains(act)&&act.dataset.k, top=body.scrollTop;
    body.innerHTML=rsHtml(rsData); body.scrollTop=top;
    const at=k=>k&&[...body.querySelectorAll("[data-k]")].find(x=>x.dataset.k===k);
    const el=at(cur)||at(key); if(el) el.focus({preventScroll:true});
    rsFoot(); }
  async function rsLoad(){
    let r; try{ r=await fetch("/api/run-settings",{cache:"no-store"}); }catch(e){ throw new Error("no board connection."); }
    if(r.status===401) throw new Error(SIGNED_OUT);
    const j=r.ok?await r.json().catch(()=>null):null;
    if(!j||!Array.isArray(j.groups)) throw new Error(RS_OLD);
    return j; }
  async function rsOpen(){ const dlg=$("rs"), body=$("rs-body"); if(!dlg||!body) return;
    rsData=await rsLoad(); rsNote={}; body.innerHTML=""; rsDraw(); if(!dlg.open) dlg.showModal(); body.scrollTop=0; }
  function rsSave(key,change,fkey){ const it=rsItem(key); rsSaving++; rsNote={}; rsFoot();
    rsChain=rsChain.then(async()=>{
      try{ const j=await post("/api/run-settings",{key,...change}); if(j.settings) rsData=j.settings;
        const now=rsItem(key); rsNote={at:Date.now(),what:it?`${it.title}: ${rsShow(now||it,(now||it).value)}`:""};
        if(key.startsWith("state:rounds.")&&S.threads.ORCH){ const r=rsItem("state:rounds.on"), e=rsItem("state:rounds.every_min");
          S.threads.ORCH.rounds=Object.assign({},roundsOf(),{on:r?r.value:true,every_min:e?e.value:15}); render(); } }
      catch(e){ rsNote={err:e.status===404?RS_OLD:(e instanceof TypeError?"no board connection":e.message)}; }
      rsSaving--; rsDraw(fkey); }); }
  { const dlg=$("rs"), body=$("rs-body");
    if(dlg&&body){
      const beside=e=>{ const r=dlg.getBoundingClientRect(); return e.target===dlg&&(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom); };
      let downBeside=false;
      dlg.addEventListener("pointerdown",e=>{ downBeside=beside(e); });
      dlg.addEventListener("close",()=>{ const b=$("menu-btn"); if(b) b.focus(); });
      dlg.addEventListener("click",e=>{
        if(e.target.closest("#rs-x")||(downBeside&&beside(e))){ dlg.close(); return; }
        const el=e.target.closest("button"), d=el&&el.dataset; if(!el||!body.contains(el)||!rsData) return;
        const key=d.rsReset||d.rsUp||d.rsDrop||d.rsAdd; const it=key&&rsItem(key); if(!it) return;
        if(d.rsReset!=null) rsSave(key,{reset:true});
        else { const o=[...(it.value||[])], i=Number(d.i);
          if(d.rsUp!=null){ [o[i-1],o[i]]=[o[i],o[i-1]]; rsSave(key,{value:o},`${key}:u${Math.max(1,i-1)}`); }
          else if(d.rsDrop!=null){ o.splice(i,1); rsSave(key,{value:o}); }
          else { o.push(d.e); rsSave(key,{value:o}); } } });
      body.addEventListener("change",e=>{ const el=e.target, key=el.dataset.rsKey, it=key&&rsItem(key); if(!it) return;
        let v;
        if(el.type==="radio"){ if(!el.checked) return; v=it.type==="bool"?el.dataset.rsI==="0":it.options[Number(el.dataset.rsI)]; }
        else if(it.type==="int"||it.type==="number"){ const s=el.value.trim(); if(s===""){ rsSave(key,{reset:true},el.dataset.k); return; } v=Number(s); if(!isFinite(v)){ rsNote={err:it.title+": a number"}; rsFoot(); return; } }
        else v=el.value.trim();
        if(it.type==="list") v=v.split(";").map(x=>x.trim()).filter(Boolean);
        if((it.type==="model"||it.type==="text"||it.type==="list")&&(v===""||(Array.isArray(v)&&!v.length))){ rsSave(key,{reset:true},el.dataset.k); return; }
        if(rsSame(v,it.value)) return;
        rsSave(key,{value:v},el.dataset.k); });
      body.addEventListener("keydown",e=>{ if(e.key==="Enter"&&!e.isComposing&&e.target.matches("input.rs-in")){ e.preventDefault(); e.target.blur(); } });
    } }

  // messages on their way to the board: {id, tid, text, at, state: "sending" | "sent" | "failed", why}. Drawn in the thread
  // from the click on; the board's own copy replaces it (inflightHas), a refusal marks it
  let inflight=[], flSeq=0;

  // the outbox: every message you send goes in at once, is kept in this browser (localStorage) until the board has it, and
  // is sent from there: in parallel for different threads, in order within one. Switching threads, a reload or a lost
  // connection loses nothing, and nothing waits for another thread's send. {id, tid, text, at, extra, n (tries), state:
  // "queued" | "sending" | "sent" | "failed", why, mid (the board's id for it)}. The id goes to the board as cid: it takes a
  // message of that id once, so a send repeated after a lost answer or a reload is no second message.
  // Every attempt ends in one of three things you can see, never silently: delivered (the board's id for it), kept and tried
  // again (with why), or refused (with the board's reason, where you typed, and the words back). Each step is written to the
  // send log (below), and what went wrong to the board's decisions log (POST /api/send-trace).
  const OUT_KEY="board.outbox", LOG_KEY="board.sendlog", KEEP_SENT_MS=300000, SHOW_SENT_MS=6000, UNDO_MS=8000, ACT_MAX_MS=600000, OPTIM_MS=20000;
  const newOutId=()=>"c"+Date.now().toString(36)+Math.random().toString(36).slice(2,10);
  let outbox=[], sendLog=[], traceBuf=[], traceTimer=null, storeWarned=false;
  try{ sendLog=JSON.parse(localStorage.getItem(LOG_KEY)||"[]")||[]; }catch(e){}
  function traceSoon(wait){ if(traceTimer) return;
    traceTimer=setTimeout(async()=>{ traceTimer=null; if(!connected||!traceBuf.length) return; const batch=traceBuf.splice(0,50);
      try{ await post("/api/send-trace",{entries:batch}); }catch(e){ traceBuf=batch.concat(traceBuf).slice(-200); traceSoon(10000); return; }
      if(traceBuf.length) traceSoon(); },wait||1500); }
  // the send log: what happened to each message on this page, newest last (kept in this browser, 200 lines). report: also
  // goes to the board's log, so a message that never arrived can be followed from the click to the board's answer
  function slog(ev,o,why,report){
    const e={at:new Date().toISOString(),ev,id:(o&&o.id)||"",tid:(o&&o.tid)||"",n:(o&&o.n)||0,why:why||""};
    sendLog.push(e); if(sendLog.length>200) sendLog=sendLog.slice(-200);
    try{ localStorage.setItem(LOG_KEY,JSON.stringify(sendLog)); }catch(x){}
    if(report){ traceBuf.push(e); traceSoon(); }
    const pre=$("send-log"); if(pre&&!pre.hidden) drawSendLog(); }
  const logLine=e=>`${(e.at||"").slice(11,19)} ${e.ev}${e.tid?" "+e.tid:""}${e.id?" "+e.id:""}${e.n>1?" try "+e.n:""}${e.why?" · "+e.why:""}`;
  function drawSendLog(){ const pre=$("send-log"); if(pre) pre.textContent=sendLog.slice(-40).map(logLine).join("\n")||"nothing sent from this page yet"; }
  try{ outbox=(JSON.parse(localStorage.getItem(OUT_KEY)||"[]")||[]).filter(o=>o&&o.tid&&(o.text||o.path))
        .map(o=>({...o,id:o.id||newOutId(),extra:o.extra||{by:"you",via:"typed"},state:o.state==="failed"?"failed":o.state==="sent"?"sent":"queued"}))
        .map(o=>o.path&&o.state==="queued"&&Date.now()-Date.parse(o.at)>ACT_MAX_MS?{...o,state:"failed",why:"too old to do now: it was clicked "+Math.round((Date.now()-Date.parse(o.at))/60000)+" min ago and the page was closed. click it again"}:o); }catch(e){}
  function saveOut(){ try{ localStorage.setItem(OUT_KEY,JSON.stringify(outbox.filter(o=>o.state!=="sent"||Date.now()-(o.sentAt||0)<KEEP_SENT_MS))); }
    catch(e){ if(!storeWarned){ storeWarned=true; slog("storage",null,"this browser can't keep the outbox ("+(e&&e.message||e)+"): a reload now would lose unsent messages",true); status("this browser can't keep unsent messages: don't reload until they are sent",true,20000); } } }
  const sameText=(a,b)=>String(a||"").trim()===String(b||"").trim();
  const outHas=o=>!o.path&&S.messages.some(m=>m.thread===o.tid&&(m.cid===o.id||(!m.cid&&sameText(m.text,o.text)&&Date.parse(m.at)>=Date.parse(o.at)-2000)));
  const outCid=o=>!o.path&&S.messages.some(m=>m.cid===o.id);
  const outShown=o=>!outHas(o)&&!(o.state==="sent"&&Date.now()-(o.sentAt||0)>SHOW_SENT_MS);
  const outPending=(tid,text)=>outbox.some(o=>o.tid===tid&&sameText(o.text,text)&&(o.state==="queued"||o.state==="sending"));
  const outLabel=o=>o.path?(o.state==="failed"?"not "+(o.label||"done")+": "+(o.why||"the board didn't take it"):o.state==="sent"?(o.label||"done")+" ✓":o.state==="sending"?(o.label||"sending")+"…":!connected?"not sent yet: no board connection · kept, goes out when it's back":o.why?"not sent yet: "+o.why+" · kept, trying again":"waiting to send…")
    :o.state==="failed"?"not sent: "+(o.why||"the board didn't take it")
    :o.state==="sent"?"sent ✓"+(o.mid?" · "+o.mid:"")
    :o.state==="sending"?"sending…"+(o.n>1?" (try "+o.n+")":"")
    :!connected?"not sent yet: no board connection · kept, goes out when it's back"
    :o.why?"not sent yet: "+o.why+" · kept, trying again"
    :outbox.some(x=>x!==o&&x.tid===o.tid&&outbox.indexOf(x)<outbox.indexOf(o)&&(x.state==="queued"||x.state==="sending"))?"queued · goes out after the one before it":"waiting to send…";
  const outWait=new Map();    // id -> [resolve, reject] of whoever awaits this message (in memory only)
  function outSettle(o,how,v){ const w=outWait.get(o.id); if(!w) return; outWait.delete(o.id); if(how==="fail") w[1](v); else w[0](how==="ok"?v:null); }
  // the small indicator at the top of the workspace: what is on its way or not sent, from any thread
  function renderOutInd(){ const el=$("out-ind"); if(!el) return;
    const going=outbox.filter(o=>(o.state==="queued"||o.state==="sending")&&!outHas(o)), bad=outbox.filter(o=>o.state==="failed");
    const first=bad[0]||going[0];
    el.hidden=!first;
    if(first){ el.toggleAttribute("data-bad",bad.length>0);
      el.innerHTML=(bad.length?`${bad.length} ${bad.every(o=>!o.path)?"message":"item"}${bad.length>1?"s":""} not ${bad.every(o=>o.path)?"done":"sent"}`:`sending ${going.length} ${going.every(o=>!o.path)?"message":"item"}${going.length>1?"s":""}…`)+` · <button class="linkish" data-out-go="${esc(first.tid)}">${esc(first.tid)}</button>`; } }
  // under the thread's own text box: what did not go out from here and why, until it is sent or you hide it
  function renderOutFail(){ const el=$("out-fail"); if(!el) return;
    const mine=outbox.filter(o=>(o.tid===sel||(o.path&&o.state==="failed"))&&(o.state==="failed"||(o.state==="queued"&&(o.why||!connected))));   // a click on another thread that was refused shows here too
    el.hidden=!mine.length;
    el.innerHTML=mine.map(o=>`<div class="of-row${o.state==="failed"?" bad":""}"><span>${o.tid!==sel?esc(o.tid)+" · ":""}${esc(outLabel(o))} ${o.text?` — “${esc(clip(o.text.replace(/\s+/g," "),60))}”`:""}</span><button class="qb" data-out-retry="${esc(o.id)}" title="${o.state==="failed"?"send it again":"try now"}">↻</button>${o.state==="failed"?`<button class="qb" data-out-x="${esc(o.id)}" title="hide this">✕</button>`:""}</div>`).join(""); }
  function outPrune(){ outbox=outbox.filter(o=>o.state!=="sent"||(o.path?Date.now()-(o.sentAt||0)<OPTIM_MS:Date.now()-(o.sentAt||0)<KEEP_SENT_MS&&!(outCid(o)&&Date.now()-(o.sentAt||0)>60000))); }
  function outChanged(){ outPrune(); saveOut();
    try{ renderOutInd(); renderOutFail(); renderUndo(); if(outbox.some(o=>o.tab)) render(); else renderPanel(); }catch(e){ slog("render-error",null,String(e&&e.message||e),true); } }   // a drawing error never stops a send
  // what the board acknowledged but does not have after a restart (it answers before it has written the file): sent again
  function outCheckSent(){ if(!connected) return; let any=false;
    for(const o of outbox) if(!o.path&&o.state==="sent"&&Date.now()-(o.sentAt||0)<KEEP_SENT_MS&&!outCid(o)){ o.state="queued"; o.why="the board lost it in a restart: sending it again"; slog("resend",o,o.why,true); any=true; }
    if(any){ outChanged(); drainAll(); } }
  let outTimer=null;
  function outRetrySoon(){ if(outTimer) return; outTimer=setTimeout(()=>{ outTimer=null; drainAll(); },5000); }
  const draining=new Set();
  async function drain(tid){
    if(draining.has(tid)) return; draining.add(tid);
    try{
      for(;;){
        const o=outbox.find(x=>x.tid===tid&&x.state==="queued"); if(!o||!connected) break;
        try{
          o.n=(o.n||0)+1; o.state="sending"; o.lastAt=Date.now(); slog("attempt",o); outChanged();
          let j;
          try{ j=await (o.path?post(o.path,{...o.body,cid:o.id}):post("/api/send",{...o.extra,thread:o.tid,text:o.text,cid:o.id})); }
          catch(e){
            if(e instanceof TypeError||e.timeout){ o.state="queued"; o.why=e.timeout?"the board didn't answer in time":"no connection to the board";
              slog(e.timeout?"timeout":"no-connection",o,o.why,true); outSettle(o,"later"); outChanged(); outRetrySoon(); break; }   // it may have arrived: sent again by its id
            if(e.message===SIGNED_OUT){ o.state="queued"; o.why=SIGNED_OUT+" Your message is kept and goes out after the reload.";
              slog("signed-out",o,o.why,true); outSettle(o,"later"); outChanged(); status(e.message,true); break; }
            if(o.path==="/api/continue"&&o.n>1&&e.status===409){ j={ok:true,already:true}; }   // the first try got through: it is running already
            else{ o.state="failed"; o.why=e.message; slog("refused",o,e.message+(e.status?" ("+e.status+")":""),true); outSettle(o,"fail",e); outChanged(); continue; } }
          o.state="sent"; o.why=""; o.mid=(j&&j.id)||""; o.sentAt=Date.now();
          slog("delivered",o,(j&&j.duplicate?"already had it: ":"")+o.mid); outSettle(o,"ok",j); outChanged();
          setTimeout(outChanged,Math.max(SHOW_SENT_MS,UNDO_MS)+200);     // the "sent ✓" line goes after a few seconds, whatever the board said
        }catch(err){ o.state="queued"; o.why="page error: "+(err&&err.message||err); slog("page-error",o,o.why,true); outChanged(); outRetrySoon(); break; }
      }
    } finally{ draining.delete(tid); outChanged(); }
  }
  function drainAll(){ if(!connected) return; [...new Set(outbox.filter(o=>o.state==="queued").map(o=>o.tid))].forEach(drain); }
  // a send that never came back (a stuck request or a page error): put back in the queue, and sent again by its id
  function outWatch(){ for(const o of outbox) if(o.state==="sending"&&Date.now()-(o.lastAt||0)>POST_WAIT+8000){ o.state="queued"; o.why="no answer: sending it again"; draining.delete(o.tid); slog("watchdog",o,o.why,true); }
    drainAll(); outChanged(); }
  setInterval(outWatch,10000);
  window.addEventListener("online",()=>{ outCheckSent(); drainAll(); });
  document.addEventListener("visibilitychange",()=>{ if(!document.hidden){ outCheckSent(); drainAll(); } });
  // puts a message in the outbox and starts sending it; the promise says what became of it: the board's answer, null when it
  // could not be asked yet (it goes on its own), or an error with the reason when the board refused it
  function outSend(tid,text,extra,opt){
    if(!opt) opt=actOpts(tid,"/api/send",{});       // an answer to a thread (not the orchestrator's chat) moves it to "working" at once
    const o={id:newOutId(),tid,text,at:new Date().toISOString(),extra:extra||{by:"you"},state:"queued",n:0,...(extra&&extra.looking?{looking:extra.looking}:{}),
      ...(opt&&opt.tab?{tab:opt.tab,label:opt.label||"answer sent"}:{})};
    const p=new Promise((ok,no)=>outWait.set(o.id,[ok,no]));
    outbox.push(o); slog("queued",o,connected?"":"no board connection"); outChanged(); drain(tid); return p;
  }
  // a button click is an action in the same outbox: {path, body, label, tab (where the thread goes at once: "done", "need" or
  // "working"), undo}. The thread changes tab on the click, before the board has answered; if the board refuses, it comes
  // back with the reason on it (optimLine, the row under the box), never silently
  function optimOf(tid){ for(let i=outbox.length-1;i>=0;i--){ const o=outbox[i];
    if(o.tid===tid&&o.tab&&(o.state==="queued"||o.state==="sending"||(o.state==="sent"&&Date.now()-(o.sentAt||0)<OPTIM_MS))) return o; } return null; }
  const optimLine=t=>{ const o=outbox.find(x=>x.tid===t.id&&x.tab&&x.state==="failed"); if(!o) return "";
    return `<div class="row-wait clamp optim-fail"><b>${esc(outLabel(o))}</b> <button class="again" data-out-retry="${esc(o.id)}">try again</button> <button class="again" data-out-x="${esc(o.id)}">hide</button></div>`; };
  const ACT_NAMES={"/api/status:done":["moved to done","reopened"],"/api/status:need":["reopened","moved to done"],"/api/continue:":["continued",null]};
  // what a click on one of the thread's buttons does at once: where the thread goes, what it says, how to take it back
  function actOpts(tid,path,body){
    if(path==="/api/status"){ const to=body.status==="done"?"done":"need", [label,back]=ACT_NAMES["/api/status:"+to];
      return {tab:to,label,undo:{path,body:{thread:tid,status:to==="done"?"need":"done",by:"you"},tab:to==="done"?"need":"done",label:back}}; }
    if(path==="/api/continue") return {tab:"working",label:"continued"};
    if(path==="/api/send"&&!isOrch(S.threads[tid]||{id:tid})) return {tab:"working",label:"answer sent"};
    return {}; }
  function outAct(tid,path,body,opt){
    const o={id:newOutId(),tid,text:"",path,body:{...body,thread:tid},at:new Date().toISOString(),extra:{},state:"queued",n:0,...(opt||actOpts(tid,path,body))};
    const p=new Promise((ok,no)=>outWait.set(o.id,[ok,no]));
    outbox.push(o); slog("queued",o,(o.label||path)+(connected?"":" · no board connection")); outChanged(); drain(tid); return p;
  }
  // the small trace of a click: "T05 · moved to done ✓ · undo" for a few seconds (undo: the opposite click; before the board
  // has it, undo just takes the click back)
  function renderUndo(){ const el=$("undo-bar"); if(!el) return;
    const items=outbox.filter(o=>o.tab&&o.state!=="failed"&&(o.state!=="sent"||Date.now()-(o.sentAt||0)<UNDO_MS));
    el.hidden=!items.length;
    el.innerHTML=items.slice(-3).map(o=>`<span class="ub-item">${esc(o.tid)} · ${esc(o.label||"sent")} ${o.state==="sent"?"✓":"…"}${o.undo&&!o.undone?` · <button class="linkish" data-out-undo="${esc(o.id)}">undo</button>`:""}</span>`).join(""); }
  function outUndo(id){ const o=outbox.find(y=>y.id===id); if(!o||!o.undo) return; o.undone=true;
    if(o.state==="queued"){ slog("undo",o,"taken back before it was sent"); outbox=outbox.filter(y=>y!==o); outSettle(o,"later"); outChanged(); return; }
    slog("undo",o,o.undo.label||"the opposite click");
    outAct(o.tid,o.undo.path,o.undo.body,{tab:o.undo.tab,label:o.undo.label}).catch(err=>status(o.tid+": "+err.message,true)); outChanged(); }
  document.addEventListener("click",e=>{
    const ud=e.target.closest("[data-out-undo]"); if(ud){ outUndo(ud.dataset.outUndo); return; }
    const x=e.target.closest("[data-out-x]"); if(x){ const o=outbox.find(y=>y.id===x.dataset.outX); if(o) slog("hidden",o,o.why); outbox=outbox.filter(y=>y.id!==x.dataset.outX); outChanged(); return; }
    const r=e.target.closest("[data-out-retry]"); if(r){ const o=outbox.find(y=>y.id===r.dataset.outRetry); if(o){ o.state="queued"; o.why=""; slog("retry",o,"by hand"); outChanged(); drain(o.tid); } return; }
    const g=e.target.closest("[data-out-go]"); if(g&&S.threads[g.dataset.outGo]){ sel=g.dataset.outGo; status(""); render(); return; }
    if(e.target.closest("[data-out-log]")){ const pre=$("send-log"); pre.hidden=!pre.hidden; if(!pre.hidden) drawSendLog(); } });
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
        // a hung upload must not leave the attachment "busy" for good (send() refuses while one is)
        const r=await fetchWithin("/api/upload?thread="+encodeURIComponent(t.id)+"&name="+encodeURIComponent(a.name),{method:"POST",headers:{"Content-Type":f.type||"application/octet-stream","X-Board-Token":BOARD_TOKEN},body:f},SLOW_WAIT)
          .catch(e=>{ throw e.timeout?new Error("the board didn't answer within a minute: attach it again"):e; });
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
  // a next-step button (in a row or under an answer): its text goes to the thread. the button says "sending…" at once,
  // and after that what became of it ("queued ✓", "running ✓", "sent ✓": optMark), through every redraw; a refusal
  // or no answer says why under the panel's title and the button can be clicked again
  async function sendOpt(tid,text,o){ const k=optKey(tid,text); if(optOnWay.has(k)||outPending(tid,text)||optSent(tid,text)) return;
    optOnWay.set(k,Date.now()); render();
    if(o&&Array.isArray(o.closes)&&o.closes.length){   // "Close the 42 threads": your own accept on each, nothing goes to the orchestrator
      if(!connected){ status("no board connection: try again when it's back.",true); optOnWay.delete(k); render(); return; }
      try{ const j=await post("/api/close-many",{threads:o.closes},SLOW_WAIT); const left=Object.keys(j.left||{});
        status((j.closed||[]).length+" thread"+((j.closed||[]).length===1?"":"s")+" moved to done"+(left.length?"; left open: "+left.join(", "):"")+".",!!left.length); }
      catch(e){ status("not closed: "+(e instanceof TypeError?"no board connection":e.message),true); }
      finally{ optOnWay.delete(k); render(); } return; }
    try{ const j=await outSend(tid,text,{by:"you",via:"click"},actOpts(tid,"/api/send",{}));
      if(!j) status(tid+": on its way: it goes out as soon as the board answers.");
      else status(j.queued?tid+": queued. it starts when the current run ends.":j.kept?tid+": not sent: see the thread.":tid+": sent. it runs now."); }
    catch(e){ status(tid+": not sent: "+e.message,true); }
    finally{ optOnWay.delete(k); render(); } }
  // extra: more fields for the request (the floating orchestrator's text box adds what you look at in the board)
  function send(text,fromBox,extra){
    text=(text||"").trim();
    if(!sel) return;
    const typed=fromBox?$("msg").value:null;
    const atts=fromBox?(pendingAtt[sel]||[]):[];
    if(atts.some(a=>a.busy)){ status("wait a moment: the attachment is still uploading",true); return; }
    const sentAtts=atts.length;
    if(sentAtts) text=(text?text+"\n":"")+atts.map(a=>"[attached: "+a.path+"]").join("\n");
    if(!text){ const ta=$("msg"), ph=ta.placeholder; ta.placeholder="type a message first"; ta.classList.add("need-text"); ta.focus({preventScroll:true}); setTimeout(()=>{ ta.placeholder=ph; ta.classList.remove("need-text"); },2500); return; }
    const tid=sel, backToOrch=view!=="screens"&&scrNeeds(S.threads[tid]);   // answered from needs you: the thread works on its own now (the deck moves on by itself)
    // in the outbox and drawn in the thread at once, as "sending…"; the box empties only when it still holds what was sent,
    // in the same thread: words typed while it was on its way stay (11 Dec). Another thread's send never blocks this one
    const ta0=$("msg"); const cleared=fromBox&&sel===tid&&draftFor===tid&&ta0.value===typed;
    if(cleared){ ta0.value=""; delete drafts[tid]; saveDrafts(); }
    if(sentAtts){ pendingAtt[tid]=[]; renderTray(); }
    $("orb").dataset.state="sending"; status("sending…");
    const card=view==="screens"&&fromBox?scrActive(tid):"";   // the screen in view: the one this answer belongs to (the orchestrator has one per question)
    if(view==="screens"&&fromBox) scrWritten(tid,text,card);   // gone from the deck the moment you send; the next screen that needs you shows
    outSend(tid,text,{by:"you",via:"typed",...extra}).then(j=>{
      if(!j){ $("orb").dataset.state="idle"; return; }                          // not asked yet: it goes out by itself
      $("orb").dataset.state="sent"; $("orb-dot").textContent="✓";
      if(view==="screens"){ if(scrPin===tid) scrPin=null; scrRender(true); }   // answered: the opened thread's card leaves the deck
      if(backToOrch&&sel===tid&&S.threads.ORCH){ sel="ORCH"; render(); $("msg").focus({preventScroll:true}); }
      status((j.queued ? "it's busy; this starts as soon as the current run ends." : "started.")+(j.id?" delivered · "+j.id:""));
      setTimeout(()=>{ $("orb").dataset.state="idle"; $("orb-dot").textContent=""; },2000);
    },e=>{ $("orb").dataset.state="idle"; scrUnwritten(tid,card); status(tid+": not sent: "+e.message,true);   // refused: the words go back into the box when it is empty
      const ta=$("msg"); if(cleared&&sel===tid&&draftFor===tid&&!ta.value){ ta.value=typed; drafts[tid]=typed; saveDrafts(); } });
  }

  // right-click on selected text (or a whole message) -> new orchestrator thread from it
  let editing=null;
  const editDrafts=new Map();
  document.addEventListener("input",e=>{ if(e.target.matches&&e.target.matches(".q-edit")) editDrafts.set(e.target.dataset.id,e.target.value); });
  // the thread's earlier conversation (before the board drove it), fetched once a minute at most
  const hist={}, histOpen={};
  function hmd(iso){ const d=new Date(iso); return isNaN(d)?"":d.toLocaleDateString("en-GB",{day:"numeric",month:"short"})+" "+hm(iso); }
  function loadHist(t){
    const h=hist[t.id]; if(!t.ccid || (h && (h.loading || Date.now()-h.at<60000))) return;
    hist[t.id]={items:h?h.items:[], at:Date.now(), loading:true};
    fetch("/api/history?thread="+encodeURIComponent(t.id)).then(r=>r.ok?r.json():{items:[]}).then(j=>{
      const changed=JSON.stringify(j.items||[])!==JSON.stringify(hist[t.id].items);
      hist[t.id]={items:j.items||[], at:Date.now(), loading:false}; if(changed && sel===t.id){ renderPanel(); if(view==="screens"&&scrHistory) scrRender(true); }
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
  // which agent runs a thread: claude, codex, pi or antigravity (with its model, if the thread has its own), shown in the row
  const engineTag=t=>(t&&t.engine?`<span class="row-engine" title="${esc(t.model?"agent "+t.engine+" · model "+t.model:"agent "+t.engine)}">${esc(t.engine)}</span>`:"")+
    (t&&t.cloud?(t.cloudUrl?`<a class="row-engine row-cloud" href="${esc(t.cloudUrl)}" target="_blank" rel="noopener" title="runs in the cloud: open its session on claude.ai">cloud<svg viewBox="0 0 10 10" aria-hidden="true"><path d="M2 8L8 2M3.5 2H8v4.5"/></svg></a>`:`<span class="row-engine row-cloud" title="runs in the cloud: its next run starts a cloud session">cloud</span>`):"")+
    (t&&!t.cloud&&t.localWhy?`<span class="row-engine row-local" title="${esc("runs on this PC: "+t.localWhy)}">this pc</span>`:"");   // why it isn't in the cloud, the default
  // the new-thread form: just the message, and the folder from a list of recently used ones (GET /api/folders).
  // The agent is the board's default; the title and goal come from the message
  const folderOptions=info=>(info.folders||[]).map(f=>`<option value="${esc(f)}"></option>`).join("");
  // the folder the form starts with: the one you started your last thread in (kept in this browser) while it is still
  // in the list, else the board's default
  const NT_FOLDER="board.newThreadFolder";
  const lastFolder=()=>{ try{ return localStorage.getItem(NT_FOLDER)||""; }catch{ return ""; } };
  const startFolder=(info,last)=>last&&(info.folders||[]).includes(last)?last:(info.default||"");
  // the form's fields as the body of POST /api/threads/new: the message trimmed, the folder only when given
  function newThreadBody(f){ const b={first_message:String(f.first_message||"").trim()};
    const cwd=String(f.cwd||"").trim(); if(cwd) b.cwd=cwd;
    if(f.runs==="local"){ b.cloud=false; b.local_why="you picked this pc in the form"; }   // empty: the board's default
    else if(f.runs){ b.cloud=true; b.cloud_model=String(f.runs);     // a cloud thread: its first run already goes to the cloud
      b.repos=String(f.repos||"").split(/[,\s]+/).filter(Boolean).map(x=>x.includes("github.com")?x:"https://github.com/"+x); }
    return b; }
  // the form itself: opened from the tabs bar, the thread starts at once and is selected
  { const dlg=$("nt"), form=$("nt-form"), foot=$("nt-foot"), msg=$("nt-msg"), cwd=$("nt-cwd"), list=$("nt-folders"), go=$("nt-go"), open=$("new-thread");
    const say=(t,err)=>{ foot.textContent=t; foot.className=err?"err":""; };
    if(dlg&&form&&open){
      open.onclick=async()=>{ say("",false); if(!dlg.open) dlg.showModal(); msg.focus();
        try{ const r=await fetch("/api/folders",{cache:"no-store"}); if(!r.ok) throw new Error("no folder list yet: restart the board from the menu");
          const info=await r.json(); list.innerHTML=folderOptions(info); if(!cwd.value) cwd.value=startFolder(info,lastFolder()); }
        catch(err){ say(err.message,true); } };
      $("nt-x").onclick=()=>dlg.close();
      // enter starts it, shift+enter is a new line (as in the text box)
      msg.onkeydown=e=>{ if(e.key==="Enter"&&!e.shiftKey&&!e.isComposing){ e.preventDefault(); form.requestSubmit(); } };
      // one start at a time: a second enter (or click) while the first is on its way starts nothing
      let starting=false;
      form.onsubmit=async e=>{ e.preventDefault(); if(starting) return; starting=true; go.disabled=true; say("starting…",false);
        try{ const body=newThreadBody(Object.fromEntries(new FormData(form)));
          const j=await post("/api/threads/new",body,SLOW_WAIT); if(body.cwd) try{ localStorage.setItem(NT_FOLDER,body.cwd); }catch{}
          form.reset(); dlg.close(); sel=j.thread; render(); }
        catch(err){ say(err.message,true); } finally{ starting=false; go.disabled=false; } }; } }
  // a thread's row: right-click offers "rename" (only the title changes), and, while it's idle, another agent for it
  function rowMenu(e,tid){
    const t=S.threads[tid]; if(!t||isOrch(t)) return;
    e.preventDefault();
    ctx=document.createElement("div"); ctx.className="ctx"; ctx.setAttribute("role","menu");
    const others=t.kind==="probe"||t.run==="running"?[]:["claude","codex","pi","antigravity"].filter(x=>x!==t.engine);
    const where=t.kind==="probe"||t.run==="running"?"":t.cloud?`<button role="menuitem" data-cloud="0">run on this PC</button>`:(t.engine||"claude")==="claude"?`<button role="menuitem" data-cloud="1">run in the cloud</button>`:"";
    ctx.innerHTML=`<button role="menuitem" data-rename>rename</button>`+others.map(x=>`<button role="menuitem" data-engine="${x}">run on ${x}</button>`).join("")+where;
    ctx.querySelectorAll("[data-cloud]").forEach(b=>b.onclick=async()=>{ closeCtx(); const on=b.dataset.cloud==="1";
      let repos, model;
      if(on){ const got=prompt(tid+" runs in a cloud session on claude.ai with its folder's GitHub repository. Other repositories it needs (owner/repo, comma-separated), or leave empty:", (t.cloudRepos||[]).map(u=>u.replace("https://github.com/","")).join(", "));
        if(got===null) return;
        repos=got.split(/[,\s]+/).filter(Boolean).map(x=>x.includes("github.com")?x:"https://github.com/"+x);
        const m=prompt("Model for its cloud session: opus, sonnet or haiku (the cloud takes no effort setting).", t.cloudPick?t.cloudPick.replace(/^claude-|-[\d-]+$/g,""):"opus");
        if(m===null) return; model=m.trim(); }
      else if(!confirm(tid+" runs on this PC again. Pull its branch first if the cloud session pushed work.")) return;
      try{ await post("/api/threads/cloud",{thread:tid,cloud:on,...(on?{repos,model}:{})},SLOW_WAIT); }catch(err){ status(err.message,true); } });
    ctx.querySelectorAll("[data-engine]").forEach(b=>b.onclick=async()=>{ closeCtx(); const x=b.dataset.engine;
      if(!confirm(tid+" moves to "+x+". A conversation can't move between agents: its next run starts a fresh one, told where the thread stands and where the earlier history is.")) return;
      try{ await post("/api/threads/engine",{thread:tid,engine:x},SLOW_WAIT); }catch(err){ status(err.message,true); } });
    document.body.appendChild(ctx);
    const r=ctx.getBoundingClientRect();
    ctx.style.left=Math.min(e.clientX,innerWidth-r.width-8)+"px"; ctx.style.top=Math.min(e.clientY,innerHeight-r.height-8)+"px";
    ctx.querySelector("[data-rename]").onclick=async()=>{ closeCtx();
      const got=prompt("New title for "+tid, t.title||""); if(got===null) return;
      const title=got.split(/\s+/).filter(Boolean).join(" "); if(!title||title===t.title) return;
      try{ await post("/api/threads/rename",{thread:tid,title}); }catch(err){ status(err.message,true); } };
  }
  document.addEventListener("contextmenu",e=>{
    const row=e.target.closest("tr[data-t]");
    if(row&&!e.target.closest("#conv")){ closeCtx(); return rowMenu(e,row.dataset.t); }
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
      try{ const j=await post("/api/threads/from-text",{source:src,text},SLOW_WAIT); if(SOLO) status(j.thread+": started. it is on the board."); else { sel=j.thread; render(); } }
      catch(err){ if(!/not found/.test(err.message)){ status(err.message,true); return; }
        // older board server without the endpoint: hand it to the orchestrator instead
        try{ await post("/api/send",{thread:"ORCH",text:"make a thread from this: "+text+String.fromCharCode(10,10)+"(from "+src+": "+((st&&st.title)||"")+" · "+location.origin+"/#"+src+")"}); sel="ORCH"; render(); }catch(e2){ status(e2.message,true); } } };
  });
  document.addEventListener("keydown",e=>{ if(e.key!=="Escape") return; closeCtx(); if(snoozeOpen){ snoozeOpen=null; renderTable(); scrRender(true); } });
  // close only on the user's own scrolling (wheel / resize), not on the board's own scrollTop updates
  window.addEventListener("wheel",closeCtx,{passive:true});
  window.addEventListener("resize",closeCtx);
  document.addEventListener("selectionchange",()=>{ if(convPending&&!ctx&&!selInConv()) renderPanel(); });
  function goHash(){ const h=decodeURIComponent(location.hash.slice(1)); if(h&&S.threads[h]){ sel=h; render(); } }
  if(!SOLO) window.addEventListener("hashchange",goHash);

  document.addEventListener("click",e=>{ const g=e.target.closest("[data-goto]"); if(!g) return; e.preventDefault(); if(S.threads[g.dataset.goto]){ sel=g.dataset.goto; render(); } });
  document.addEventListener("click",async e=>{
    if(ctx&&!e.target.closest(".ctx")) closeCtx();
    const cp=e.target.closest("[data-copy]"); if(cp){ e.stopPropagation(); const m=msgById(cp.dataset.copy); if(!m) return;
      const txt = cp.dataset.kind==="a" ? (stripSummary(m.answer)||m.answer||"") : (m.text||"");
      if(await copyText(txt)){ cp.textContent="copied ✓"; cp.classList.add("done"); setTimeout(()=>{ cp.textContent="copy"; cp.classList.remove("done"); },1500); } else status("couldn't copy",true);
      return; }
    const wm=e.target.closest("[data-why-more]"); if(wm){ e.stopPropagation(); const id=wm.dataset.whyMore; moreWhy.has(id)?moreWhy.delete(id):moreWhy.add(id); renderTable(); return; }
    const wy=e.target.closest("[data-why]"); if(wy){ e.stopPropagation(); const id=wy.dataset.why; if(openWhy.has(id)){ openWhy.delete(id); moreWhy.delete(id); } else openWhy.set(id,wy.dataset.dec); renderTable(); return; }
    const pn=e.target.closest("[data-pin]"); if(pn){ e.stopPropagation(); try{ await post("/api/pin",{thread:pn.dataset.pin,on:pn.dataset.on==="1"}); }catch(err){ status(err.message,true); } return; }
    const so=e.target.closest("[data-snooze-open]"); if(so){ e.stopPropagation(); snoozeOpen = snoozeOpen===so.dataset.snoozeOpen ? null : so.dataset.snoozeOpen; renderTable(); scrRender(true); return; }
    // a snooze shows at the click (the row moves, its line says until when); the board's push confirms it, a refusal undoes it
    const sz=e.target.closest("[data-snooze]"); if(sz){ e.stopPropagation(); snoozeOpen=null;
      const ztid=sz.dataset.thread, zh=Number(sz.dataset.snooze), zrow=S.threads[ztid], zwas=zrow?zrow.snoozeUntil:undefined;
      if(zrow){ if(zh>0) zrow.snoozeUntil=new Date(Date.now()+Math.min(zh,24*62)*3600e3).toISOString().replace(/\.\d+Z$/,"Z"); else delete zrow.snoozeUntil; }
      if(zh>0){ scrSnoozedAway.add(ztid); if(scrPin===ztid) scrPin=null; } else scrSnoozedAway.delete(ztid); renderTable(); scrRender(true); if(zh>0) scrLeave(ztid);
      try{ await post("/api/snooze",{thread:ztid,hours:zh}); }
      catch(err){ status(err.message,true); if(zrow&&S.threads[ztid]===zrow){ if(zwas) zrow.snoozeUntil=zwas; else delete zrow.snoozeUntil; if(zh>0) scrSnoozedAway.delete(ztid); renderTable(); scrRender(true); } }
      return; }
    if(snoozeOpen){ snoozeOpen=null; renderTable(); }
    // the thread's own buttons: the click is in the outbox at once and the thread moves; a refusal brings it back with the reason
    const as=e.target.closest("[data-act-status]"); if(as){ e.stopPropagation(); const tid=as.dataset.thread;
      outAct(tid,"/api/status",{thread:tid,status:as.dataset.actStatus,by:"you"}).then(j=>{ if(!j) status(tid+": kept. it goes out as soon as the board answers."); },err=>status(tid+": not done: "+err.message,true)); return; }
    const ac=e.target.closest("[data-act-cont]"); if(ac){ e.stopPropagation(); const tid=ac.dataset.actCont;
      outAct(tid,"/api/continue",{thread:tid}).then(j=>{ if(!j) status(tid+": kept. it goes out as soon as the board answers."); },err=>status(tid+": not continued: "+err.message,true)); return; }
    const ast=e.target.closest("[data-act-stop]"); if(ast){ e.stopPropagation(); const tid=ast.dataset.actStop; ast.disabled=true; stopAsked.set(tid,Date.now()); renderTable();
      try{ await post("/api/stop",{thread:tid},SLOW_WAIT); status(tid+": stopping. it ends its turn first."); }catch(err){ stopAsked.delete(tid); renderTable(); status(err.message,true); } return; }
    const ap=e.target.closest("[data-act-perm]"); if(ap){ e.stopPropagation(); ap.disabled=true; try{ await post("/api/permission",{id:ap.dataset.actPerm,allow:ap.dataset.allow==="1",always:false}); }catch(err){ status(err.message,true); } return; }
    const ao=e.target.closest("[data-act-opt]"); if(ao){ e.stopPropagation(); const t=S.threads[ao.dataset.thread]; const o=t&&(t.options||[])[+ao.dataset.actOpt]; if(!o) return;
      if(sel!==t.id){ sel=t.id; render(); } sendOpt(t.id,o.text||o.label,o); return; }
    // "decide again" on a waiting row or under an open thread's answer; an older server has no /api/redecide (404)
    const rd=e.target.closest("[data-redecide]"); if(rd){ e.stopPropagation(); const id=rd.dataset.redecide; rd.disabled=true;
      try{ const j=await post("/api/redecide",{threads:[id]}); if(!(j.redeciding||[]).includes(id)){ rd.disabled=false; status("the orchestrator has nothing to decide again in "+id+" right now.",true); } }
      catch(err){ rd.disabled=false; status(err.status===404?OLD_SERVER:err.message,true); } return; }
    const go=e.target.closest("a[data-go]"); if(go){ e.preventDefault(); if(SOLO) goMain(go.dataset.go); else if(S.threads[go.dataset.go]){ sel=go.dataset.go; render(); } return; }
    if(e.target.closest("[data-look-off]")){ lookOff=lookKey(S.looking); renderLook(); soloFocus(true); return; }
    const lo=e.target.closest("a[data-open]"); if(lo){ e.preventDefault(); e.stopPropagation(); post("/api/open",{path:lo.dataset.open}).catch(err=>status(err.message,true)); return; }
    const ov=e.target.closest("[data-override]"); if(ov){ e.preventDefault(); e.stopPropagation(); const qm=S.messages.find(x=>x.id===ov.dataset.mid);
      try{ if(qm&&qm.state==="queued") await post("/api/delete",{id:qm.id}); else await post("/api/stop",{thread:ov.dataset.override},SLOW_WAIT); status("overridden: write what you want instead."); $("msg").focus({preventScroll:true}); }catch(err){ status(err.message,true); } return; }
    const bt=e.target.closest("[data-batch-toggle]"); if(bt){ foldBatch(bt.dataset.batchToggle); render(); return; }
    const tab=e.target.closest(".tab"); if(tab){ filter=tab.dataset.f; render(); return; }
    const row=e.target.closest("tbody tr[data-t]"); if(row){ if(floats()&&isOrch(S.threads[row.dataset.t])){ focusFloat(); return; }   // it floats: bring its window to the front
      sel=row.dataset.t; status(""); if(floats()){ readOpen=true; applyRead(); } render(); if(isOrch(S.threads[sel])&&view!=="screens") setView("screens");   // the orchestrator's row: its deck
      if(view==="screens") scrPick(sel); else if(!$("msg").disabled) $("msg").focus({preventScroll:true});
      if(matchMedia("(max-width:820px)").matches) document.querySelector(".panel").scrollIntoView({block:"start",behavior:"smooth"});   // narrow: back up to the panel
      return; }
    const qb=e.target.closest(".quick .button"); if(qb&&(qb.dataset.i!=null||qb.dataset.oi!=null)){ const t=S.threads[sel]; if(!t) return;
      const m=qb.dataset.oi!=null&&msgById(qb.dataset.mid);
      const o=qb.dataset.oi!=null ? m&&(m.options||[])[+qb.dataset.oi] : (t.options||[])[+qb.dataset.i];
      if(o) sendOpt(t.id,o.text||o.label,o); return; }
    const ol=e.target.closest("[data-older]"); if(ol){ loadOlder(ol.dataset.older,ol); return; }
    const dx=e.target.closest("[data-dismiss]"); if(dx){ dismissed.add(dx.dataset.dismiss); saveDismissed(); renderConversation(); return; }
    if(e.target.closest("[data-dock-next]")){ dockNext(); return; }
    const del=e.target.closest("[data-del]"); if(del){ try{ await post("/api/delete",{id:del.dataset.del}); status("removed. it won't run."); }catch(err){ status(err.message,true); } return; }
    const qe=e.target.closest("[data-qedit]"); if(qe){ editing=qe.dataset.qedit; renderConversation(); const ta=$("q-edit"); if(ta){ ta.focus({preventScroll:true}); ta.setSelectionRange(ta.value.length,ta.value.length); } return; }
    if(e.target.closest("[data-qcancel]")){ editDrafts.delete(editing); editing=null; renderConversation(); return; }
    const qs=e.target.closest("[data-qsave]"); if(qs){ const ta=$("q-edit"); try{ await post("/api/edit",{id:qs.dataset.qsave,text:ta?ta.value:""}); editDrafts.delete(qs.dataset.qsave); editing=null; renderConversation(); }catch(err){ status(err.message,true); } return; }
    const qn=e.target.closest("[data-qnow]"); if(qn){ qn.disabled=true; try{ await post("/api/send-now",{id:qn.dataset.qnow}); }catch(err){ status(err.message,true); } return; }
    const rvc=e.target.closest("[data-revoke-class]"); if(rvc){ try{ await post("/api/revoke",{thread:sel,class:rvc.dataset.revokeClass}); status("it will ask again for this."); }catch(err){ status(err.message,true); } return; }
    const rva=e.target.closest("[data-revoke-all]"); if(rva){ try{ await post("/api/revoke",{scope:"all",[rva.dataset.kind==="class"?"class":"tool"]:rva.dataset.revokeAll}); status("every thread will ask again for this."); }catch(err){ status(err.message,true); } return; }
    const rv=e.target.closest("[data-revoke]"); if(rv){ try{ await post("/api/revoke",{thread:sel,tool:rv.dataset.revoke}); status("it will ask again for this."); }catch(err){ status(err.message,true); } return; }
    const pb=e.target.closest("[data-perm]"); if(pb){ pb.disabled=true; try{ await post("/api/permission",{id:pb.dataset.perm,allow:pb.dataset.allow==="1",always:pb.dataset.always==="1",...(pb.dataset.scope?{scope:pb.dataset.scope}:{})}); status(pb.dataset.allow==="1"?"allowed.":"denied."); }catch(err){ status(err.message,true); } return; }
    // in the screens the keys act on the card in view, also right after a swipe that has not settled yet; the last
    // card names no thread, so there they do nothing
    if(view==="screens"&&e.target.closest("#cleankey,#compactkey,#runkey")){ const i=scrIndex(); if(!scrList[i]) return; scrFollow(i); }
    const cb=e.target.closest("#cleankey"); if(cb){ const t=S.threads[sel]; if(!t) return;
      if(!confirm("Clean "+t.id+"'s history?\n\nIts board messages are archived and its next message starts a fresh conversation. The old conversation stays saved on disk.")) return;
      cb.disabled=true; try{ await post("/api/clear",{thread:t.id},SLOW_WAIT); }catch(err){ status(err.message,true); } finally{ renderPanel(); } return; }
    const cmb=e.target.closest("#compactkey"); if(cmb){ const t=S.threads[sel]; if(!t) return; cmb.disabled=true;
      try{ const j=await post("/api/compact",{thread:t.id},SLOW_WAIT); status(j.already?"a compact is already queued.":j.queued?"compact queued: it runs when the current run ends.":t.id==="ORCH"?"compacting the orchestrator's conversation hard…":"compacting "+t.id+"'s conversation…"); }catch(err){ status(err.message,true); } finally{ renderPanel(); } return; }
    const k=e.target.closest("#runkey"); if(k){ const t=S.threads[sel]; if(!t) return; k.disabled=true;
      const stopping=k.dataset.mode==="stop";
      // the key shows what it does next at once: play becomes stop, stop becomes play
      keyWant={tid:sel, running:!stopping, at:Date.now()}; renderPanel(); k.disabled=true;
      try{ if(stopping){ await post("/api/stop",{thread:sel},SLOW_WAIT); status("stopped."); } else { await post("/api/continue",{thread:sel}); status("running."); } }
      catch(err){ keyWant=null; status(err.message,true); } finally{ renderPanel(); } return; }
    if(e.target.closest("#orb")) sendBox($("msg").value);
  });
  // "/" skill picker: type /name (or $name) in the text box to link one of the agent's skills
  const skillCache={}; let pick={open:false,items:[],i:0,start:0};
  async function skillsFor(tid){
    const c=skillCache[tid]; if(c&&Date.now()-c.at<300000) return c.list;
    try{ const r=await fetch("/api/skills?thread="+encodeURIComponent(tid)); const j=await r.json(); skillCache[tid]={at:Date.now(),list:j.skills||[]}; return skillCache[tid].list; }catch(e){ return []; }
  }
  // "/compact" at the start of a message is the board's own: it queues a compaction of the conversation
  const COMPACT_ITEM={name:"compact",description:"compact the conversation when its turn comes in the queue; instructions may follow"};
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
    const q=m[3].toLowerCase().replace(/^[\w-]+:/,""), list=(m[2]==="/"&&m[1]===""&&before.length===m[0].length?[COMPACT_ITEM]:[]).concat(await skillsFor(sel));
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
    if(e.target.id==="msg"&&e.key==="Enter"&&!e.shiftKey&&!e.isComposing){ e.preventDefault(); sendBox(e.target.value); }
  });

  // ---- who gets what you type: the empty text box says it ("write to the orchestrator", or "write to T65 · its
  // title"), its frame in the accent colour on a thread so a message for the orchestrator doesn't land in a thread by
  // mistake. no label above the box (8 Dec, the user: not needed; the box already says it), and no "send to the
  // orchestrator instead" link (8 Dec, the user: not needed; pick the orchestrator on the right). no "sent to ..."
  // line after a send either (9 Dec, the user: not wanted)
  const toLabel=t=>!t ? "" : isOrch(t) ? "to the orchestrator" : "to "+t.id+(t.title?" · "+t.title:"");
  const toPlace=t=>!t ? "pick a thread on the right" : t.driver!=="board"&&!isOrch(t) ? "not run from the board yet" : "write "+toLabel(t);
  function renderTo(t){ const box=$("composer"); if(box) box.classList.toggle("to-thread",!!t&&!isOrch(t));
    const ta=$("msg"); if(ta&&ta.placeholder!==toPlace(t)) ta.placeholder=toPlace(t); }
  // ---- drafts, one per thread (8 Dec: words typed for one thread stayed in the box on every other thread and read
  // like a suggestion from nowhere). opening another thread keeps the text typed so far for the one you left and shows
  // the one typed for this thread, if any
  function swapDraft(tid){ const ta=$("msg"); if(!ta||tid===draftFor) return;
    if(draftFor!=null){ if(ta.value.trim()) drafts[draftFor]=ta.value; else delete drafts[draftFor]; }
    ta.value=drafts[tid]||""; draftFor=tid; }

  // ---- the orchestrator in a floating window: static/detach.js opens /panel always on top, puts "detached" on the
  // body and says so with the window event "board:detach". the main window reports the thread you read (POST
  // /api/looking); the floating one shows it above its text box and sends it with what you write there, so "this" or
  // "here" in a dictated message has a thread to point at
  const floats=()=>!SOLO&&document.body.classList.contains("detached");
  // while it floats the board's own panel is hidden and the table has the space (board.css, body.detached). a click on a
  // thread's row opens the panel for it (readOpen); its X closes it again
  let readOpen=false;
  const applyRead=()=>document.body.classList.toggle("reading",floats()&&readOpen);
  // while it floats, the main window's chat never shows the orchestrator: its chat is in the other window
  const orchAway=()=>floats()&&sel==="ORCH"&&view!=="screens";
  // the orchestrator's row says its chat is in the floating window (set after the table is drawn)
  function markFloat(){ if(!floats()) return; const m=document.querySelector('tbody tr[data-t="ORCH"] .row-meta'); if(!m||m.querySelector(".float-tag")) return;
    m.insertAdjacentHTML("beforeend",`<span class="row-where float-tag" title="the orchestrator's chat is in its floating window: a click brings it to the front">in its floating window</span>`); }
  const focusFloat=()=>{ try{ if(window.boardDetach) window.boardDetach.focus(); }catch(e){} };
  const lookKey=l=>l&&l.thread?l.thread+"|"+(l.at||""):"";
  // a message written while you looked at a thread: a small muted tag with its id (the outbox keeps only the id)
  const aboutTag=m=>{ const l=m&&m.looking, id=l&&(typeof l==="string"?l:l.thread);
    return id?`<span class="about" title="${esc("written while you looked at "+id+(l.title?" · "+l.title:""))}">about ${esc(id)}</span>`:""; };
  let lookLast=null, lookSeen=null, lookWant="", lookSent="", lookTimer=0, lookOff=null;
  // the thread the panel shows in the orchestrator's place: the one you read last, the one the board last heard of,
  // else the first that needs you
  function lookBack(){ for(const id of [lookLast,(S.looking||{}).thread]){ const t=id&&S.threads[id]; if(t&&!isOrch(t)) return t.id; }
    const n=threads.find(t=>!isOrch(t)&&tabOf(t)==="need"); return n?n.id:null; }
  // on every redraw of the main window. while it floats, whatever selects the orchestrator here (a button on its row,
  // "back to the orchestrator" after an answer, the end of the cards) brings its window to the front and the panel
  // keeps the thread you read. the thread in the chat, or the card's thread in the cards, is reported once it stays
  function lookFollow(){
    if(orchAway()&&lookSeen!=="ORCH"){ const back=lookBack(); if(back) sel=back; if(lookSeen) focusFloat(); }
    lookSeen=view==="screens"?"screens":sel;
    if(floats()&&!readOpen&&view!=="screens") return;     // the panel is closed and no cards show: nothing is being read
    const t=S.threads[sel]; if(SOLO||!t||isOrch(t)) return;
    lookLast=t.id; lookSend(t.id,view==="screens"?"screen":"chat"); }
  // 400 ms after it changed, once per change; nothing while the board is away, no word on a refusal
  function lookSend(tid,via){ const k=tid+" "+via; if(k===lookWant) return; lookWant=k; clearTimeout(lookTimer);
    lookTimer=setTimeout(()=>{ if(k===lookSent) return; lookSent=k;
      // a post that fails (the board is away) is forgotten, so the next redraw says it again
      post("/api/looking",{thread:tid,via}).catch(()=>{ if(lookSent===k) lookSent=""; if(lookWant===k) lookWant=""; }); },400); }
  // it opened: the panel closes and the table gets the space (the orchestrator's chat is in the window); closed: the
  // orchestrator's panel is back, on the orchestrator
  if(!SOLO) window.addEventListener("board:detach",e=>{ const d=e.detail||{}; if(d.error) status(d.error,true);
    readOpen=false;
    if(d.open) lookSeen=null; else if(!d.error&&S.threads.ORCH) sel="ORCH";
    applyRead(); render();
    if(!d.open&&!d.error&&view==="screens"&&S.threads.ORCH) scrPick("ORCH"); });   // the deck is back on the orchestrator's card
  document.addEventListener("click",e=>{ if(!e.target.closest) return;
    if(e.target.closest("#read-close")){ readOpen=false; applyRead(); }
    else if(e.target.closest("#float-view")){ readOpen=false; applyRead(); setView("screens"); } });   // table to screens while it floats
  // the floating page: the thread you look at in the main window, above the text box. ✕ leaves it out of the next
  // message (it is on again after that message, or when you look at something else)
  function renderLook(){ const el=$("looking"); if(!el) return; const l=SOLO&&S.looking&&S.looking.thread?S.looking:null, k=lookKey(l);
    if(lookOff&&lookOff!==k) lookOff=null;
    const h=l&&k!==lookOff ? `<span class="look-t" title="${esc("your next message names it: "+l.thread+(l.title?" · "+l.title:""))}">looking at <b>${esc(l.thread)}</b>${l.title?" · "+esc(l.title):""}</span><button class="qb" data-look-off title="leave it out of the next message" aria-label="leave ${esc(l.thread)} out of the next message">✕</button>` : "";
    if(el.dataset.h!==h){ el.dataset.h=h; el.innerHTML=h; } el.hidden=!h; }
  const lookExtra=()=>{ const el=$("looking"), l=S.looking; return SOLO&&sel==="ORCH"&&el&&!el.hidden&&l&&l.thread ? {looking:l.thread} : undefined; };
  // the text box's own send (enter, the send button): the floating page adds the thread in that line
  async function sendBox(text){ const ta=$("msg"), had=!!ta.value.trim(), x=lookExtra();
    await send(text,true,x);
    if(!SOLO) return;
    if(lookOff&&had&&!ta.value.trim()){ lookOff=null; renderLook(); }   // it went: the ✕ held for this one message
    soloFocus(true); }
  // the floating page's text box keeps the focus, since dictation types into the focused field: after a send, after a
  // redraw that left nothing focused, and when the window comes to the front. a text selection in the chat, the
  // right-click menu or another field keep theirs
  function soloFocus(force){ if(!SOLO) return; const ta=$("msg"), a=document.activeElement;
    if(!ta||ta.disabled||a===ta||ctx||selInConv()) return;
    if(!a||a===document.body||a===$("orb")||(force&&!a.closest("input,textarea,select,dialog"))) ta.focus({preventScroll:true}); }
  if(SOLO){ window.addEventListener("focus",()=>soloFocus(true));
    document.addEventListener("mousedown",e=>{ if(e.target.closest&&e.target.closest("[data-look-off]")) e.preventDefault(); }); }   // the ✕ leaves the caret where it is
  // a link to a thread in the floating page's chat opens it in the board's main window (same browser, one channel);
  // a browser without the channel opens the board in a new tab
  const goChan=(()=>{ try{ return new BroadcastChannel("board-go"); }catch(e){ return null; } })();
  function goMain(id){ if(goChan) goChan.postMessage({go:id}); else window.open("/#"+encodeURIComponent(id),"_blank","noopener"); }
  if(goChan&&!SOLO) goChan.onmessage=e=>{ const t=S.threads[(e.data||{}).go]; if(t&&!isOrch(t)) scrOpen(t.id); };

  // ---- screens: the panel as small decision cards, one at a time, the way a phone shows them. the first card is the
  // orchestrator's, then the thread opened from the table (when it has no card of its own below), then every thread
  // that needs you, newest request first. a card: a two- or three-word title, at most three sentences (the latest
  // answer's DONE, LEFT and NEEDS YOU lines), two to five buttons with one preselected, and the full answer one tap away.
  // swiping sideways, the arrow keys or the ‹ › buttons move one card; a long card scrolls up and down inside itself.
  // a choice grays the card's buttons out and moves on to the next card that still needs you. the switch in the tab
  // bar turns the panel from the chat to the screens and back; the table stays the table. the choice is kept here
  const VIEW_KEY="board.view", SCR_KEEP=30;
  // a thread's latest message, and its latest answer (what its card shows)
  const scrLastMsg=tid=>{ for(let i=S.messages.length-1;i>=0;i--){ const m=S.messages[i]; if(m.thread===tid&&m.state!=="deleted") return m; } return null; };
  // the board's own placeholders ("the quality review runs independently in T287 …", "compacted: …") are no answer:
  // the card keeps the agent's last real one, with its summary
  // the newest by when it was answered, not by its place in the list: the intake run answers a later message while an earlier
  // one still runs, so the earlier one (listed first) is answered last, and its answer is the newest (13 Dec: the card kept
  // the later-listed, older answer under the thread's newer subtitle and buttons)
  const scrLast=tid=>{ let best=null; for(const m of S.messages){ if(m.thread!==tid||!m.answer||m.state==="deleted"||m.compact||(m.review&&!m.title)) continue;
    if(!best||String(m.answeredAt||m.at||"")>=String(best.answeredAt||best.at||"")) best=m; } return best; };
  // the summary's body as the card's lines: at most three, each cut at about n characters
  const scrBody=(s,n=240)=>String(s||"").split(/\n+/).map(l=>l.replace(/\s+/g," ").trim()).filter(Boolean).slice(0,3)
    .map(l=>l.length>n ? l.slice(0,n-1).replace(/\s+\S*$/,"")+"…" : l);
  // the board's fixed "the goal looks reached: accept as done" is no news: the tag and the accept button say it
  const FIXED_NEED=/^the goal looks reached\b/i;
  // a message that deletes or removes something (the same list as DESTRUCTIVE in board/buttons.py)
  const DESTRUCTIVE=/\b(delet\w*|remov\w*|clean(?:s|ed|ing)?[\s-]*up|cleanup|purg\w*|drop(?:s|ped|ping)?|wip(?:e|es|ed|ing)|prun\w*|eras\w*|destroy\w*|discard\w*|truncat\w*|rm\s+\S+|rmdir|del\s+\/\w*|unlink\w*|uninstall\w*|overwrit\w*|revert\w*|roll(?:s|ed|ing)?[\s-]*back|rollback|reset\w*|git\s+clean|branch\s+-D|tag\s+-d|push\s+--delete|\s--force\w*|force[\s-]*push\w*|get(?:s|ting)?\s+rid\s+of|throw(?:s|ing|n)?\s+(?:away|out)|clear(?:s|ed|ing)?\s+(?:out|all|the|every)|empty(?:ing)?\s+the|tear(?:s|ing)?\s+down|teardown|deprovision\w*|decommission\w*|nuk(?:e|es|ed|ing)|trash\w*|kill\w*|archiv\w*|revok\w*|deactivat\w*|disabl\w*|unpublish\w*|close\s+(?:the\s+)?(?:pr|pull\s+requests?|issues?)|tags?|(?:branch(?:es)?|worktrees?|folders?|threads?|work)\s+of\s+other\s+threads)\b/i;
  // a thread needs you: it is under the "needs you" tab (a permission card waits, or it waits for you; not snoozed)
  // a thread on hold is no card: it waits for what its hold says, not for an answer of yours (heldByYou)
  // a snoozed thread that waits for you (a permission card, or it waits for your answer) has a card too: after the
  // others, marked as snoozed (the table lists it under "working" until the snooze ends)
  // ...but not one you just snoozed here (T298): that thread leaves the deck at once, as you asked. a snooze that ends or
  // is lifted ("wake now") takes it off this list again
  const scrSnoozedAway=new Set();
  // a snoozed thread has no screen until its snooze ends (14 Dec; this reverses "a snoozed thread that waits still gets a card"):
  // the table's tab already files it under "working", and the counter counts only the screens that show
  const scrNeeds=t=>!!t&&!isOrch(t)&&!onHold(t)&&tabOf(t)==="need"&&!snoozed(t);
  // one sentence: the first one of a text, cut at about n characters
  const scrLine=(s,n=180)=>{ s=String(s||"").replace(/\s+/g," ").trim(); if(!s) return ""; const f=s.match(/^.+?[.!?](?=\s|$)/); s=f?f[0]:s;
    return s.length>n ? s.slice(0,n-1).replace(/\s+\S*$/,"")+"…" : s; };
  // one card: which thread, a short title, its sentences and its buttons, each with the request it sends ("local":
  // done on the page). the key names the request: a new request in the same thread is a new card
  function scrOf(t){
    const p=waitingPerms(t.id)[0], onBoard=t.driver==="board", base={tid:t.id, name:t.title||"", on:onBoard, orch:isOrch(t), zz:snoozed(t)?t.snoozeUntil:"", rdy:t.acceptReady?"accept":t.mergeStep?"merge":""};
    const chat={label:"open the chat", local:"chat", title:"the whole conversation, in the panel"};
    // the card's headline is the chat's own title of the thread's latest answer (the summary's title), else the
    // thread's title: never a status word. where it stands goes in the small line above it
    const m=scrLast(t.id), head=(m&&m.title)||t.title||t.id;
    if(p){ const d=describe(p);
      return {...base, key:t.id+"|p:"+p.id, at:p.at||t.updated||"", kind:"perm", tag:"permission needed", title:head,
        sub:scrLine(d.what), lines:[scrLine(permWhy(p))].filter(Boolean), code:d.detail||"", full:"", fullHead:"",
        // a step the agent wants to take is never one enter away: the chat is preselected, "allow" is a click
        acts:[{label:"allow", path:"/api/permission", body:{id:p.id,allow:true,always:false}},
              {label:d.always, path:"/api/permission", body:{id:p.id,allow:true,always:true}},
              {label:"don't allow", path:"/api/permission", body:{id:p.id,allow:false,always:false}}, {...chat, primary:true}]}; }
    const lm=scrLastMsg(t.id), broke=!!lm&&(lm.state==="stopped"||lm.state==="failed");
    const running=t.run==="running", waiting=deciding(t)||summarizing(t), ask=nothing(t.needs)||waiting||FIXED_NEED.test(String(t.needs).trim())?"":String(t.needs).trim();
    const held=onHold(t)&&!running, stuck=!base.orch&&parked(t);
    const tag = held ? (heldByYou(t)?"held by you":actorShort((t.hold||{}).actor||"orchestrator")+" holds it") : broke ? (lm.state==="stopped"?"run stopped":"run broke off") : running ? "working now" : deciding(t) ? "orchestrator deciding"
      : waiting ? "summary coming" : t.status==="done" ? "thread done" : t.complete&&!base.orch ? "goal reached" : ask ? "your call" : stuck ? "not finished" : base.orch ? "where it stands" : "your next step";
    const doing=running&&lm&&lm.state==="running"&&lm.live ? liveParts(lm.live).doing.slice(2).replace(/^running: /,"") : "";
    // the subtitle: what is being decided (the NEEDS YOU line), else the answer's own subtitle; the body: the answer's
    // summary (what works, what is still open or risky, where it is), else its DONE and LEFT lines
    const sub=scrLine(held ? t.hold.why||"" : ask||(stuck?"Waits for: "+(parkOwn(t).replace(/^(?:it\s+)?(?:waits|is\s+waiting|waiting)\s+(?:for|on)\s+(?=\S)/i,"")||"nothing from you now"):"")||(m&&!broke&&m.subtitle)||"");
    const note=!doing&&m&&!broke ? scrBody(m.summary) : [];
    const lines=[held ? (heldByYou(t) ? "Nothing starts it until you write to it or press continue here." : "Nothing is needed from you: the orchestrator lifts the hold.") : "",
                 ...(note.length ? note : [scrLine(doing ? "Now: "+doing : t.done||t.now||t.goal),
                                           nothing(t.left)?"":scrLine("Left: "+t.left)])].filter(Boolean);
    if(!base.orch&&t.followups&&!running){ const fs=followSum(t); if(fs) lines.push(fs.charAt(0).toUpperCase()+fs.slice(1)+"."); }
    const acts=[], warn=[];
    if(running) acts.push({label:"stop", quiet:true, path:"/api/stop", body:{thread:t.id}});
    else if(t.status==="done"&&!base.orch) acts.push({label:"reopen", quiet:true, path:"/api/status", body:{thread:t.id,status:"need",by:"you"}});
    else if(!waiting){
      if(t.complete&&!base.orch) acts.push({label:"accept as done", primary:true, path:"/api/status", body:{thread:t.id,status:"done",by:"you"}});
      const hide=base.orch?dupOpts(t.options):new Set();
      // a button the summary writer made (gen), and one whose message deletes or removes something, shows its whole
      // message on the card and is never preselected: its short label alone could hide what it sends
      (t.options||[]).forEach((o,i)=>{ if(dropOpt(t,o)||hide.has(i)||(base.orch&&scrTarget(o))) return; const mk=optMark(t.id,o.text||o.label);
        const risky=DESTRUCTIVE.test((o.label||"")+" "+(o.text||"")); if((risky||o.gen)&&!mk) warn.push(`“${o.label}” sends: ${o.text||o.label}`);
        const closes=Array.isArray(o.closes)&&o.closes.length;
        acts.push({label:(mk?mk+" ":"")+o.label, title:o.text||o.label, primary:!!o.rec&&!t.complete&&!mk&&!risky&&!o.gen, off:!onBoard||!!mk,
          ...(closes ? {path:"/api/close-many", body:{threads:o.closes}} : {path:"/api/send", body:{thread:t.id,text:o.text||o.label,by:"you",via:"click"}})}); });
      if(!acts.length&&onBoard&&!base.orch) acts.push({label:"continue", primary:true, path:"/api/continue", body:{thread:t.id}}); }
    // "open the chat" only when the card has no other button: the thread's id at the card's top already opens it
    const out=acts.length ? acts.slice(0,4) : [chat];
    // at most one preselected: the recommended button (or the board's own accept or continue), else the lone chat;
    // a step nobody recommended is never one enter away
    let pre=out.findIndex(a=>a.primary&&!a.off); if(pre<0&&out.length===1&&out[0]===chat) pre=0;
    out.forEach((a,i)=>{ a.primary=i===pre; });
    return {...base, key:t.id+"|m:"+(lm?lm.id:t.updated||""), at:(m&&!broke&&(m.answeredAt||m.at))||(lm&&(lm.answeredAt||lm.at))||t.updated||"", kind:"ask",
      tag, title:head, sub, lines, warn, code:"", full:m&&!broke?stripSummary(m.answer)||m.answer:"", fullHead:m&&!broke?m.title||"":"", acts:out}; }
  // the orchestrator's screens (13 Dec: "an answer must not replace earlier ones"; "each question is its own item, with its own
  // buttons"; "screens are a scrollable history"). every answer of it is a screen, newest first: its open questions are open
  // screens (those that act on one other thread have a screen of their own: "Send T224: ..." is a question about T224), the
  // rest are past screens, grayed, saying what you chose. open ones come among the requests, past ones after them
  const scrTarget=o=>{ const m=String(o.label||"").match(/\bT\d{1,4}\b/)||String(o.text||"").match(/^\W*(?:send\s+)?(T\d{1,4})\b/i), id=m?(m[1]||m[0]).toUpperCase():""; return id&&id!=="ORCH"&&S.threads[id]?id:""; };
  const scrAct=(o,thread)=>{ const closes=Array.isArray(o.closes)&&o.closes.length;
    return {label:o.label, title:o.text||o.label, primary:false, off:false,
      ...(closes ? {path:"/api/close-many", body:{threads:o.closes}} : {path:"/api/send", body:{thread:thread||"ORCH",text:o.text||o.label,by:"you",via:"click"}})}; };
  function scrOrchCards(){ const O=S.threads.ORCH; if(!O) return {open:[],past:[]};
    const last=scrLast("ORCH"), open=[], past=[], risky=o=>DESTRUCTIVE.test((o.label||"")+" "+(o.text||""));
    let later=(O.options||[]).filter(o=>!junkOpt(o)).map(o=>o.text||o.label);
    const answers=S.messages.filter(m=>m.thread==="ORCH"&&m.answer&&m.state!=="deleted"&&!m.compact&&!(m.review&&!m.title))
      .sort((a,b)=>String(b.answeredAt||b.at||"").localeCompare(String(a.answeredAt||a.at||""))).slice(0,25);
    answers.forEach(m=>{
      const isLast=m===last, at=m.answeredAt||m.at||"";
      let opts, chose=[], moved=[], again=0;
      if(isLast){ const hide=dupOpts(O.options); opts=(O.options||[]).map((o,i)=>({o,i})).filter(x=>!dropOpt(O,x.o)&&!hide.has(x.i)&&!x.o.review); }
      else { const r=qRest(m,later,false); chose=r.chose; moved=r.moved; again=r.again; opts=r.open.map(i=>({o:m.options[i],i})).filter(x=>!x.o.review); }
      later=later.concat((m.options||[]).filter(o=>!junkOpt(o)).map(o=>o.text||o.label));
      const groups=new Map(), own=[];
      opts.forEach(x=>{ const t=scrTarget(x.o); if(t) groups.set(t,(groups.get(t)||[]).concat([x])); else own.push(x); });
      const base={tid:"ORCH", orch:true, on:true, zz:"", at, kind:"ask", q:true, warn:[], code:"", full:stripSummary(m.answer)||m.answer, fullHead:m.title||""};
      const note=chose.length ? "you chose: "+chose.join(", ") : moved.length ? "answered in "+[...new Set(moved)].join(", ") : again ? "asked again in a newer answer" : "";
      groups.forEach((xs,t)=>{ const th=S.threads[t];
        open.push({...base, slot:"ORCH#g:"+m.id+":"+t, key:"ORCH|g:"+m.id+":"+t, nameText:t+" \u00b7 "+(th.title||""), tag:"a question about "+t, title:th.title||t,
          sub:scrLine("From the orchestrator: "+(m.title||"")), lines:[], full:"", fullHead:"",
          acts:xs.slice(0,4).map(x=>scrAct(x.o,"ORCH")), warn:xs.filter(x=>risky(x.o)).map(x=>`\u201c${x.o.label}\u201d sends: ${x.o.text||x.o.label}`)}); });
      if(isLast) return;   // the latest answer's own screen is the orchestrator's card (scrOf)
      const card={...base, slot:"ORCH#"+m.id, key:"ORCH|"+(own.length?"q":"h")+":"+m.id, nameText:"every thread", tag:"earlier", title:m.title||"An answer",
        sub:scrLine(m.subtitle||""), lines:scrBody(m.summary)};
      if(own.length){ const acts=own.slice(0,4).map(x=>scrAct(x.o)); const pre=own.slice(0,4).findIndex(x=>!!x.o.rec&&!risky(x.o)); if(pre>=0) acts[pre].primary=true;
        open.push({...card, acts, warn:own.slice(0,4).filter(x=>risky(x.o)).map(x=>`\u201c${x.o.label}\u201d sends: ${x.o.text||x.o.label}`)}); }
      else past.push({...card, state:"past", pastNote:note||(groups.size?"its questions have screens of their own":""),
        acts:(m.options||[]).filter(o=>!junkOpt(o)&&!o.review).slice(0,4).map(o=>({...scrAct(o),off:true})), chosen:(m.options||[]).filter(o=>!junkOpt(o)&&!o.review).slice(0,4).findIndex(o=>chose.includes(o.label))}); });
    return {open:open.slice(0,20), past}; }
  // the cards: the orchestrator's and the opened thread's in front (head), then the open requests, and those answered or
  // seen here that are open no longer (grayed out), newest first. done: key -> the card as it was when you answered it
  // (chosen: its button, -1 for your own words); seen: key -> the card as last seen open. the oldest closed cards go,
  // but never keep (the one you are looking at). pin: the thread opened from the table, or none
  function scrFeed(list,done,seen,keep,pin,extra){
    const live=new Set();
    [...seen].forEach(([k,c])=>{ if(!done.has(k)&&!scrSnoozedAway.has(c.tid)&&snoozed(S.threads[c.tid])) seen.delete(k); });   // snoozed elsewhere: its card goes
    list.filter(scrNeeds).map(scrOf).concat(extra||[]).forEach(s=>{ if(!done.has(s.key)){ live.add(s.key); seen.set(s.key,s); } });
    const out=[...seen.values()].map(s=>live.has(s.key)?{...s,state:"open"}:done.has(s.key)?{...done.get(s.key),state:"answered"}:{...s,state:"gone"})
      .sort((a,b)=>(!!a.zz-!!b.zz)||(!!a.rdy-!!b.rdy)||String(b.at).localeCompare(String(a.at))||a.key.localeCompare(b.key));   // snoozed ones last
    let n=0;
    const needs=out.filter(s=>{ if(s.state==="open"||s.key===keep||++n<=SCR_KEEP) return true; seen.delete(s.key); done.delete(s.key); return false; });
    const head=[], o=list.find(isOrch), p=pin&&!isOrch(pin)&&!snoozed(pin)&&!needs.some(s=>s.tid===pin.id&&s.state==="open")?pin:null;
    [o,p].forEach(t=>{ if(!t) return; const s=scrOf(t); head.push(done.has(s.key)?{...done.get(s.key),head:true,state:"answered"}:{...s,head:true,state:"open"}); });
    return head.concat(needs).filter((c,i,all)=>all.findIndex(x=>x.key===c.key)===i); }   // one card per key
  // the next card that still needs you after index i (then from the top), or -1: nothing does. the cards in front
  // (the orchestrator's, the opened thread's) are not waited for
  const scrNext=(feed,i)=>{ const ok=k=>feed[k].state==="open"&&!feed[k].head; for(let k=i+1;k<feed.length;k++) if(ok(k)) return k; for(let k=0;k<i&&k<feed.length;k++) if(ok(k)) return k; return -1; };
  // a card's content; its text box is drawn once beside it and kept, so live updates never wipe what you type
  // your own messages to a card's thread that wait or run: said on the thread's newest card, outside its gray, so a
  // message you sent is never shown nowhere (13 Dec: sent from the deck while the thread ran, it was on no card at all)
  // say what really happens (13 Dec: "waits for the current run" under a message of a thread that had no run: it was on its way
  // to the cloud session): it waits for a run only when one goes; otherwise it is being started
  const scrMineSt=m=>m.state==="queued"?((S.threads[m.thread]||{}).run==="running"?"waits for the current run":((S.threads[m.thread]||{}).slotWait&&S.threads[m.thread].slotWait.msg===m.id)?S.threads[m.thread].slotWait.text:(S.threads[m.thread]||{}).cloud?"sending to the cloud session\u2026":"starting\u2026"):m.state==="intake"?"a second run is answering it now":m.state==="running"?"running now":m.state==="steering"?"passing it into the running turn…":"sent into the running turn · waiting for its reply";
  // what still waits for an answer: queued, taken by the intake run, running, being steered in. a message steered into a
  // run that gave no reply counts only while that run goes (or within the last 5 minutes): an old one whose run is long over has no answer
  // coming (13 Dec: seven such messages, days old, stood on their threads' cards for good)
  const scrMine=tid=>{ const t=S.threads[tid]||{}; return S.messages.filter(m=>m.thread===tid&&!m.from_agent&&!m.by_orch&&!m.review&&!m.compact
    &&(m.state==="queued"||m.state==="running"||m.state==="intake"||m.state==="steering"||(m.state==="steered"&&!m.reply&&!m.noReply&&(t.run==="running"||Date.now()-(Date.parse(m.steeredAt||m.at)||0)<300000)
      &&!S.messages.some(x=>x!==m&&x.thread===tid&&x.answer&&(x.answeredAt||"")>(m.steeredAt||m.at||""))))); };
  // under the answer, set off from it: a box of its own that says these wait, so they never read as part of the answer
  const scrMineHtml=ms=>ms.length?`<div class="scr-mine" role="status"><div class="scr-mine-h">${ms.length>1?"your "+ms.length+" messages wait":"your message waits"} for an answer</div>${ms.map(m=>`<p title="${esc(hm(m.at))}"><span class="scr-mine-who">you${m.looking&&m.looking.thread?` <span class="about">about ${esc(m.looking.thread)}</span>`:""}</span> ${esc(clip(String(m.text||"").replace(/\s+/g," "),90))} <span class="scr-mine-st">· ${esc(scrMineSt(m))}</span></p>`).join("")}</div>`:"";
  // The same bubbles and question buttons as the chat, one per screen, newest first.
  function scrChatCards(){ const t=S.threads.ORCH; if(!t) return [];
    const box=document.createElement("div"); box.innerHTML=historyMessages(t).concat(chatMessages(t,threadMsgs("ORCH")).html).join("");
    return [...box.children].filter(el=>el.dataset.chatKey).map(el=>({tid:"ORCH", orch:true,
      slot:"ORCH#chat:"+el.dataset.chatKey, key:"ORCH|chat:"+el.dataset.chatKey, state:"history", q:true,
      at:el.dataset.chatAt||"", tag:"", title:"", sub:"", lines:[], acts:[], chatHtml:el.outerHTML}))
      .sort((a,b)=>String(b.at).localeCompare(String(a.at))); }
  function scrHtml(s,i,n,err,icons,open,mine){
    if(s.chatHtml) return `<div class="scr-top"><button class="scr-id" data-scr-open="ORCH" title="open this thread's chat">orchestrator</button></div><div class="scr-scroll">${s.chatHtml}</div>`;
    const off=s.state!=="open", sent=s.state==="answered"||s.state==="past", pick=sent?(s.chosen==null?-2:s.chosen):-2;
    const btns=s.acts.map((a,k)=>`<button class="scr-b${a.primary&&!off?" primary":""}${pick===k?" chosen":""}${a.local?" local":""}" data-scr-act="${k}" title="${esc(a.title||a.label)}"${a.primary&&!off?' aria-current="true"':""}${(off&&!a.local)||a.off?" disabled":""}>${pick===k?"✓ ":""}${esc(a.label)}</button>`).join("");
    const note=s.state==="past" ? (s.pastNote||"") : sent ? (pick>=0?"you chose: "+((s.acts[pick]||{}).label||""):"you answered: "+clip(s.said||"",140)) : s.state==="gone" ? "no longer needs you" : "";
    return `<div class="scr-top"${askedAt(s.at)?` title="${esc(askedAt(s.at))}"`:""}><button class="scr-id" data-scr-open="${esc(s.tid)}" title="open this thread's chat">${esc(s.orch?"orchestrator":s.tid)}</button><span class="scr-name" title="${esc(s.orch?(s.nameText||"every thread"):s.name)}">${s.orch?esc(s.nameText||"every thread"):esc(s.name)}</span>${s.zz?`<span class="scr-n scr-zz" title="snoozed: it waits for you once the snooze ends">snoozed until ${esc(untilText(s.zz))}</span>`:""}${s.tag?`<span class="scr-n">${esc(s.tag)}</span>`:""}</div>`
      +`<div class="scr-scroll"><h2 class="scr-h">${esc(s.title)}</h2>`
      +(s.sub?`<p class="scr-sub">${inl(s.sub)}</p>`:"")
      +(s.lines.length?`<div class="scr-body">${s.lines.map(x=>`<p>${inl(x)}</p>`).join("")}</div>`:"")
      +((s.warn||[]).length?`<div class="scr-warn">${s.warn.map(x=>`<p>${esc(x)}</p>`).join("")}</div>`:"")
      +(s.code?`<code class="scr-code">${esc(s.code)}</code>`:"")
      +(s.full?`<details class="scr-full" data-full="scr:${esc(s.key)}"${open?" open":""}><summary title="full answer${s.fullHead?": "+esc(s.fullHead):""}">full answer${s.fullHead?": "+esc(s.fullHead):""}</summary><div class="scr-fulltext">${mdb(s.full)}</div></details>`:"")
      +`</div>`
      +(err?`<p class="scr-err" role="alert">not sent: ${esc(err)}</p>`:"")
      +(note?`<p class="scr-note">${esc(note)}</p>`:"")
      +scrMineHtml(mine||[])
      +(btns?`<div class="scr-acts">${btns}</div>`:""); }
  // past the last card the deck ends: no card says so, the panel drops back to the orchestrator's chat (13 Dec: "it
  // should just go back to the orchestrator"). the space behind the last card is only where a swipe lands on its way
  // there; while the board is still loading it says so instead
  const scrEndHtml=(loaded,empty)=>`<div class="scr-end"><p>${loaded?(empty?"nothing to swipe yet":"orchestrator →"):"loading…"}</p></div>`;
  let view="screens", scrList=[], scrTimer=null, scrScrollAt=0, scrFresh=true, scrPin=null;
  let scrHistory=false, scrHistoryLoading=false;
  async function scrLoadHistory(){ if(!scrHistory||!S.threads.ORCH) return; loadHist(S.threads.ORCH);
    if(scrHistoryLoading||!S.threads.ORCH.olderCount||fetched.ORCH) return;
    scrHistoryLoading=true;
    try{ await loadOlder("ORCH"); if(view==="screens"&&scrHistory) scrRender(true); }
    finally{ scrHistoryLoading=false; } }
  // the deck holds still while you are in it (13 Dec: "the orchestrator just keeps changing before I finish reading", and a
  // card moved from 3 to 14 while it was read). one card per thread. the order (scrOrder: thread ids) is set when the deck
  // opens (or a thread is picked in the table) and then only grows at the end; a card that stops needing you stays, gray, in
  // its place. the card in view never changes under you: what the board says new about it waits behind a quiet
  // "new answer · show it" note until you tap it (or move away and back). scrShown: what each card's element shows now
  let scrOrder=[], scrResort=true; const scrShown=new Map();
  const scrDone=new Map(), scrSeen=new Map(), scrErr=new Map();
  // the panel opens as the deck: the orchestrator's panel is where every thread that waits for you shows. the chat
  // only when you chose it
  // the page of its own is the orchestrator's chat only: no cards, and the main window's choice is not read
  if(SOLO) view="chat"; else try{ if(localStorage.getItem(VIEW_KEY)==="chat") view="chat"; }catch(e){}
  // the card in view (each card is as wide as the feed)
  function scrIndex(){ const f=$("scr-feed"); return f ? Math.max(0,Math.min(f.children.length-1,Math.round(f.scrollLeft/Math.max(1,f.clientWidth)))) : 0; }
  // each card lies exactly in place (13 Dec: "the screen is shifted left by a few pixels: the first letter of every line is cut
  // off and a sliver of the next screen shows at the right"). the strip's offset is the card's own left edge, put back after a
  // swipe, a resize, a fractional width or a card that came or went: a browser that does not snap again by itself (a phone
  // after its address bar moved) is told to. never while a finger is on the strip or it is still moving
  let scrTouch=false;
  function scrAlign(force){ const f=$("scr-feed"); if(!f||view!=="screens"||!f.clientWidth) return;
    if(!force&&(scrTouch||Date.now()-scrScrollAt<350)) return;
    const el=f.children[scrIndex()]; if(!el) return;
    const to=el.getBoundingClientRect().left-f.getBoundingClientRect().left+f.scrollLeft;
    if(Math.abs(f.scrollLeft-to)>0.5) f.scrollTo({left:to,behavior:"auto"}); }
  function scrWatch(feed){ const again=()=>{ scrAlign(); setTimeout(scrAlign,150); };
    if(window.ResizeObserver) new ResizeObserver(again).observe(feed);
    window.addEventListener("resize",again); window.addEventListener("orientationchange",again);
    if(window.visualViewport) window.visualViewport.addEventListener("resize",again);
    feed.addEventListener("touchstart",()=>{ scrTouch=true; },{passive:true});
    ["touchend","touchcancel"].forEach(ev=>feed.addEventListener(ev,()=>{ scrTouch=false; setTimeout(scrAlign,400); },{passive:true}));
    setInterval(()=>scrAlign(),1000); }   // whatever else moved it is put back within a second, while nothing is being swiped
  // the text box under the cards writes to the thread of the card in view; the end card keeps the last one
  function scrFollow(i){ const s=scrList[i]; if(s&&s.tid!==sel&&S.threads[s.tid]){ sel=s.tid; markSel(); renderPanel(); } }   // the table redraws no row (markSel); the panel swaps the draft: what is typed goes to this thread
  function scrGo(i,smooth){ if(dataAt&&scrList.length&&i>=scrList.length) return scrDrop();   // past the last card
    const f=$("scr-feed"), el=f&&f.children[Math.max(0,Math.min(f.children.length-1,i))]; if(!el) return;
    scrFollow(Math.max(0,Math.min(f.children.length-1,i)));
    f.scrollTo({left:el.offsetLeft,behavior:smooth&&!matchMedia("(prefers-reduced-motion:reduce)").matches?"smooth":"auto"}); }
  // the card a fresh look starts at: the open thread's (its open request first), else the first
  const scrStart=(feed,tid)=>{ let i=feed.findIndex(s=>s.tid===tid&&s.state==="open"); if(i<0) i=feed.findIndex(s=>s.tid===tid); return Math.max(0,i); };
  // drawn on every update of the board; only cards that changed are redrawn, and the card you look at stays put when
  // cards come or go before it. while you swipe, the update waits a moment
  // where you read inside each card (its text scrolls up and down): a redraw of the card (a live update, or opening
  // its full answer, which changes the card's html) puts the text back where it was instead of at its top
  const scrReadAt=new WeakMap();
  function scrKeepPlace(c){ const sc=c.querySelector(".scr-scroll"), top=scrReadAt.get(c)||0; if(sc&&top) sc.scrollTop=top; }
  // A live update may replace the queued editor while you type. Keep its selection and keyboard focus.
  function scrSetHtml(c,html){ const old=c.querySelector(".q-edit"), edit=old&&{id:old.dataset.id,value:old.value,
      focused:document.activeElement===old,start:old.selectionStart,end:old.selectionEnd,direction:old.selectionDirection,top:old.scrollTop};
    c.innerHTML=html; c._h=html; scrKeepPlace(c);
    const next=edit&&c.querySelector(".q-edit"); if(!next||next.dataset.id!==edit.id) return;
    next.value=edit.value;
    if(edit.focused) next.focus({preventScroll:true});
    next.setSelectionRange(edit.start,edit.end,edit.direction);
    next.scrollTop=edit.top; }
  // what a card says, for telling whether it changed while it was in view (not how it is drawn: opening its full answer is no change)
  const scrSig=(s,mine)=>JSON.stringify([s.key,s.state,s.tag,s.title,s.sub,s.lines,s.warn,s.code,s.full,s.chatHtml,s.acts.map(a=>a.label+(a.off?"!":"")),s.chosen,s.said,(mine||[]).map(m=>m.id+m.state)]);
  function scrRender(force){
    const box=$("screens"), feed=$("scr-feed"); if(!box||!feed) return;
    const on=view==="screens"; box.hidden=!on; document.body.classList.toggle("in-screens",on);
    // the panel's own key: an icon, always called "screens"; pressed while the screens show
    { const sw=$("panel-view"); if(sw){ sw.setAttribute("aria-pressed",String(on)); sw.dataset.view=on?"chat":"screens"; } }
    bulkDraw();
    if(!on) return;
    if(!force&&Date.now()-scrScrollAt<500){ if(!scrTimer) scrTimer=setTimeout(()=>{ scrTimer=null; scrRender(); },550); return; }
    const idx0=scrIndex(), anchor=feed.children[idx0], aKey=anchor&&anchor.dataset.key, aTid=anchor&&anchor.dataset.tid, aOff=anchor?feed.scrollLeft-anchor.offsetLeft:0;
    // the threads as they are now, never the table's list from its last redraw: with that, a message that came in the
    // same update met its thread still needing you, and the deck drew one more card that stayed gray (13 Dec)
    const oc=scrOrchCards();
    const fresh=scrHistory?scrChatCards():scrFeed(Object.values(S.threads).filter(t=>t&&t.id),scrDone,scrSeen,aKey,scrPin&&S.threads[scrPin],oc.open).concat(oc.past);
    const slot=s=>s.slot||s.tid;   // one card per thread; each unanswered question of the orchestrator has its own
    const by=new Map(); fresh.forEach(s=>{ const c=by.get(slot(s)); if(!c||(s.state==="open"&&c.state!=="open")) by.set(slot(s),s); });   // a thread's open card, else its newest
    const live=[...by.values()].filter(s=>s.state==="open"), kept=[...by.values()].filter(s=>s.state==="past");   // past screens: the orchestrator's history, after the requests
    const ordered=scrHistory?fresh:live.concat(kept);
    if(scrResort&&dataAt){ scrResort=false; scrShown.clear(); scrOrder=ordered.map(slot); }   // the order as the deck opens: the orchestrator's, the opened thread's, then newest request first
    else if(scrHistory) scrOrder=ordered.map(slot);   // fetched older messages and archived conversations keep chronological order
    else scrOrder=scrOrder.filter(tid=>{ const s=by.get(tid); return !!s&&!((s.state==="answered"||(s.state==="gone"&&scrSnoozedAway.has(tid)))&&tid!==aTid); })   // a card you answered or snoozed leaves once you look away; the rest keep their place
      .concat(ordered.map(slot).filter(tid=>!scrOrder.includes(tid)));                                              // new requests come at the end: nothing moves under you
    const shownCards=scrOrder.map(tid=>{ const s=by.get(tid), mine=s.q?[]:scrMine(s.tid), sig=scrSig(s,mine), was=scrShown.get(tid);
      if(!scrHistory&&tid===aTid&&was&&was.sig!==sig) return {s:was.s, mine:was.mine, sig:was.sig, held:was.s.key!==s.key?"new answer · show it":"this card changed · show it"};   // the history keeps each bubble's identity; its controls update as in chat
      scrShown.set(tid,{s,mine,sig}); return {s,mine,sig,held:""}; });
    scrList=shownCards.map(x=>x.s);
    const n=scrList.length;
    const want=shownCards.map(x=>({tid:slot(x.s), key:x.s.key, cls:"scr "+x.s.state, held:x.held, html:x.held?null:scrHtml(x.s,0,n,scrErr.get(x.s.key),"",openFull.has("scr:"+x.s.key),x.mine)}));
    want.push({tid:"", key:"", cls:"scr end", html:scrEndHtml(!!dataAt,!n)});
    const have=new Map([...feed.children].map(x=>[x.dataset.tid,x]));
    want.forEach((w,i)=>{ let el=have.get(w.tid);
      if(el) have.delete(w.tid);
      else { el=document.createElement("section"); el.dataset.tid=w.tid; el.innerHTML=`<div class="scr-c"></div>`; }
      el.dataset.key=w.key;
      if(el.className!==w.cls) el.className=w.cls;
      const c=el.firstElementChild; if(w.html!=null&&c._h!==w.html) scrSetHtml(c,w.html);
      const nt=c.querySelector(":scope>.scr-newer");
      if(w.held){ if(!nt){ const b=document.createElement("button"); b.type="button"; b.className="scr-newer"; b.dataset.scrRefresh="1"; b.textContent=w.held; c.insertBefore(b,c.children[1]||null); } else if(nt.textContent!==w.held) nt.textContent=w.held; }
      else if(nt) nt.remove();
      if(feed.children[i]!==el) feed.insertBefore(el,feed.children[i]||null); });
    have.forEach(el=>el.remove());
    if(dataAt&&!n){ scrPos(); return; }   // an empty deck says why there is nothing to swipe
    if(scrFresh&&dataAt){ scrFresh=false; scrGo(scrStart(scrList,sel),false); }   // scrGo also points the text box at that card's thread
    else if(aTid){ const a=[...feed.children].find(x=>x.dataset.tid===aTid), keep=(scrTouch||Date.now()-scrScrollAt<500)?aOff:0;   // a leftover offset is never carried over
      if(a&&Math.abs(feed.scrollLeft-(a.offsetLeft+keep))>1) feed.scrollLeft=a.offsetLeft+keep; }
    scrPos(); scrAlign(); }
  // where you are in the deck, and how many cards still need you (the gray ones are answered or gone)
  // "need you" counts real decisions only; the threads that only wait for "accept as done" or for a merge are counted apart
  // (13 Dec: "47 need you" was 41 clicks on accept and a handful of decisions)
  // the place counts the cards a decision can sit on; the finished ones (accept, merge) lie after them and are counted apart
  // ("1 / 48" over 41 threads that only wait for a click read as 48 things to do)
  const scrPosText=(i,n,open,acc,mrg)=>!n?"":((k,d)=>d<n&&k>=d?"finished "+(Math.min(k,n-1)-d+1)+" / "+(n-d):Math.min(k+1,d)+" / "+d)(i,n-(acc||0)-(mrg||0))+(open==null?"":" · "+(open?open+" need"+(open===1?"s":"")+" you":"none needs you")+(acc?" · "+acc+" to accept":"")+(mrg?" · "+mrg+" to merge":""));
  function scrPos(){ const el=$("scr-pos"); if(!el) return; const o=scrList.filter(s=>s.state==="open"&&!s.head);
    if(scrHistory){ el.textContent=scrList.length?`${Math.min(scrIndex()+1,scrList.length)} / ${scrList.length}`:""; return; }
    el.textContent=scrPosText(scrIndex(),scrList.length,o.filter(s=>!s.rdy).length,o.filter(s=>s.rdy==="accept").length,o.filter(s=>s.rdy==="merge").length); }

  // ---- one click for the many (board/bulk.py): the server marks the threads that only wait for "accept as done"
  // (acceptReady: goal reached, reviews done or not needed, nothing left) and those whose whole open step is to merge
  // one pull request (mergeStep). a bar says how many, with the number that needs a real decision; the button shows
  // their titles and asks once. the server checks every thread again, and the board's merge check every pull request
  const bulkOf=kind=>Object.values(S.threads).filter(t=>!isOrch(t)&&(kind==="accept"?t.acceptReady:t.mergeStep)&&tabOf(t)==="need"&&!snoozed(t));
  const bulkDecisions=()=>Object.values(S.threads).filter(t=>!isOrch(t)&&scrNeeds(t)&&!t.acceptReady&&!t.mergeStep).length;
  function bulkDraw(){ const a=bulkOf("accept").length, m=bulkOf("merge").length, d=bulkDecisions();
    const html=!a&&!m ? "" : `<span class="bulk-txt"><b>${d}</b> need${d===1?"s":""} a decision of yours${a?` · <b>${a}</b> only need accept as done`:""}${m?` · <b>${m}</b> only need a merge`:""}</span>`
      +(a?`<button class="act primary" data-bulk="accept" title="shows the ${a} threads first, then asks once">accept ${a} as done…</button>`:"")
      +(m?`<button class="act" data-bulk="merge" title="asks GitHub which of the ${m} are green and clean, then asks once">merge green PRs (${m})…</button>`:"");
    [["bulk-bar",filter==="need"],["scr-bulk",view==="screens"]].forEach(([id,show])=>{ const el=$(id); if(!el) return;
      const h=show?html:""; if(el._h!==h){ el.innerHTML=h; el._h=h; } el.hidden=!h; }); }
  let bulkOn=false;
  async function bulkOpen(kind){
    const dlg=$("bulk"); if(!dlg||bulkOn) return; const ts=bulkOf(kind); if(!ts.length) return;
    const body=$("bulk-body"), foot=$("bulk-foot"), go=$("bulk-go"), merge=kind==="merge", st=new Map();
    const draw=()=>{ body.innerHTML=ts.map(t=>{ const s=st.get(t.id)||{}; return `<li class="${s.ok===false?"no":s.ok?"ok":""}"><b>${esc(t.id)}</b> <span>${esc(t.title||"")}</span>${merge?` <i>#${esc(t.mergeStep.pr)} in ${esc(t.mergeStep.repo)}</i>`:""}<em>${esc(s.note||"")}</em></li>`; }).join(""); };
    $("bulk-h").textContent=merge?"merge green pull requests":"accept as done";
    go.hidden=false; go.disabled=true; $("bulk-x").textContent="cancel"; go.textContent="…"; foot.className="who-foot"; foot.textContent=merge?"asking GitHub which of them are green and clean…":"";
    draw(); if(!dlg.open) dlg.showModal();
    let ids=ts.map(t=>t.id);
    try{
      if(merge){ const r=await post("/api/bulk/merge-preview",{threads:ids},SLOW_WAIT);
        (r.checked||[]).forEach(c=>st.set(c.id,{ok:c.ok,note:c.ok?"green · will merge":c.why||"not now"}));
        ids=ids.filter(i=>(st.get(i)||{}).ok); draw(); }
      go.textContent=merge?`merge ${ids.length} green`:`accept ${ids.length} as done`; go.disabled=!ids.length;
      foot.textContent=merge?(ids.length?`${ids.length} of ${ts.length} may merge now. the others stay with you.`:"none of them may merge now."):`${ids.length} threads move to done. you can reopen any of them.`;
    }catch(err){ foot.className="who-foot err"; foot.textContent=err.message; return; }
    go.onclick=async()=>{ if(bulkOn) return; bulkOn=true; go.disabled=true; foot.className="who-foot"; foot.textContent=merge?"merging…":"accepting…";
      try{ const r=await post(merge?"/api/bulk/merge":"/api/bulk/accept",{threads:ids},SLOW_WAIT), did=(merge?r.merged:r.closed)||[];
        const ok=new Set(did.map(x=>x.id||x)); ids.forEach(i=>st.set(i,ok.has(i)?{ok:true,note:merge?"merged":"done"}:{ok:false,note:"not done"}));
        (r.skipped||[]).forEach(x=>st.set(x.id,{ok:false,note:x.why}));
        draw(); go.hidden=true; $("bulk-x").textContent="close";
        foot.className="who-foot "+((r.skipped||[]).length?"err":"ok"); foot.textContent=`${did.length} ${merge?"merged":"moved to done"}${(r.skipped||[]).length?` · ${(r.skipped||[]).length} left as they were`:""}`; }
      catch(err){ foot.className="who-foot err"; foot.textContent=err.message; go.disabled=false; } finally{ bulkOn=false; } }; }
  document.addEventListener("click",e=>{ const b=e.target.closest("[data-bulk]"); if(b){ e.stopPropagation(); bulkOpen(b.dataset.bulk); } });
  { const x=$("bulk-x"); if(x) x.onclick=()=>$("bulk").close(); }
  // a choice (k: a button, -1: your own words): gray the card out at once, move on, then send it. a refused send
  // opens the card again and says why, on the card and in the panel's line
  // stay: words written in the text box. the card stays in view with what you sent on it (past the last card the
  // deck goes back to the orchestrator's chat, where your message to this thread would show nowhere)
  function scrMark(s,k,text,stay){ const key=s.key;
    scrErr.delete(key); scrDone.set(key,{...s,chosen:k,said:k<0?text:""}); scrShown.delete(s.slot||s.tid);   // your own choice shows at once
    if(s.head&&!s.orch&&scrPin===s.tid) scrPin=null;   // the opened thread's card leaves once you answered it
    scrRender(true);
    if(stay) return;
    setTimeout(()=>{ const at=scrList.findIndex(x=>x.key===key), i=scrNext(scrList,at); if(at>=0&&scrIndex()===at) scrGo(i<0?scrList.length:i,true); setTimeout(()=>scrRender(true),600); },450); }
  // a thread left the deck's needs-you list on your word (snoozed, or a message sent): move off its closed card, then
  // drop it. soft: only when there is a next card to go to (past the last card the deck ends in the orchestrator's chat,
  // where a message to this thread would show nowhere, so that card stays in view with what you sent)
  function scrLeave(tid,soft){ setTimeout(()=>{ const at=scrList.findIndex(x=>x.tid===tid&&x.state!=="open"&&!x.head), i=scrNext(scrList,at);
    if(at<0||(soft&&i<0)) return;
    if(scrIndex()===at) scrGo(i<0?scrList.length:i,true);
    let tries=0; const t=setInterval(()=>{ if(scrIndex()!==at||++tries>20){ clearInterval(t); scrRender(true); } },100); },450); }
  // words written in the panel's own text box answer the open request of that thread, as a card's own-words answer did
  // the key of the screen in view when it is of this thread, else ""
  const scrActive=tid=>{ const c=scrList[scrIndex()]; return c&&c.tid===tid?c.key:""; };
  function scrWritten(tid,text,key){ if(view!=="screens") return;
    // the screen the answer was written on (key); without one, the thread's open screen. never another screen of the same thread
    const s=key?scrList.find(x=>x.key===key):(scrList.find(x=>x.tid===tid&&x.kind==="ask"&&x.state==="open")||scrList.find(x=>x.tid===tid&&x.kind==="ask"&&x.state==="gone"&&!x.head)); if(!s||s.kind!=="ask") return;
    // the card leaves at once and the next one that needs you shows (13 Dec: it stayed, grayed, while the message was on its way);
    // it comes back when the thread's answer arrives. with no other card to go to it stays (the deck would end in the orchestrator's chat)
    scrMark(s,-1,text,scrNext(scrList,scrList.indexOf(s))<0); }
  // the board refused what was written: the card is open again
  function scrUnwritten(tid,key){ let any=false; [...scrDone.entries()].forEach(([k,v])=>{ if(v.tid===tid&&v.chosen===-1&&(!key||k===key)){ scrDone.delete(k); scrShown.delete(v.slot||v.tid); any=true; } }); if(any) scrRender(true); }
  async function scrSend(key,k,text){
    const s=scrList.find(x=>x.key===key); if(!s) return false;
    const a=k>=0 ? s.acts[k] : {path:"/api/send",body:{thread:s.tid,text,by:"you",via:"typed"}}; if(!a||a.off) return false;
    if(a.local==="chat"){ scrOpen(s.tid); return true; }
    if(s.state!=="open") return false;
    scrMark(s,k,text);
    try{ if(a.path==="/api/send"){ const {thread,text:words,...extra}=a.body; await outSend(thread,words,extra,actOpts(thread,a.path,a.body)); }
      else if(a.path==="/api/status"||a.path==="/api/continue") await outAct(a.body.thread,a.path,a.body);
      else await post(a.path,a.body,a.path==="/api/stop"?SLOW_WAIT:undefined);
      return true; }
    catch(err){ const why=err instanceof TypeError?"no board connection":err.message; scrDone.delete(key); scrErr.set(key,why); scrShown.delete(s.slot||s.tid); status(s.tid+": not sent: "+why,true); scrRender(true); return false; } }
  function setView(v){ view=v==="screens"?"screens":"chat"; try{ localStorage.setItem(VIEW_KEY,view); }catch(e){} scrFresh=true; scrResort=true;
    if(view==="screens"){ scrHistory=isOrch(S.threads[sel]); scrPin=sel&&!scrHistory?sel:null;
      const c=$("conv"); if(c) c.replaceChildren(); convDrawn="";   // the hidden layout must not retain a second editor or quick-button id
      scrRender(true); scrLoadHistory(); const f=$("scr-feed"); if(f) f.focus({preventScroll:true}); }
    else { if(scrHistory){ const f=$("scr-feed"); if(f) f.replaceChildren(); scrList=[]; scrShown.clear(); }
      scrRender(true); convSel=null; renderPanel(); } }   // back in the chat: it opens at the latest answer
  // the deck ended: the orchestrator's chat, its text box ready (on a touch screen the keyboard is not pushed up: the
  // panel shows, the box is one tap away)
  function scrDrop(){ if(view!=="screens") return; if(S.threads.ORCH) sel="ORCH"; setView("chat"); render();
    const m=$("msg"); if(m&&!m.disabled&&!matchMedia("(pointer:coarse)").matches) m.focus({preventScroll:true});
    const p=document.querySelector(".panel"); if(p&&p.getBoundingClientRect().top<0) p.scrollIntoView({block:"start"}); }
  // a card's thread, in the chat
  function scrOpen(tid){ if(!S.threads[tid]) return; sel=tid; setView("chat"); render(); }
  // a thread picked in the table while the panel shows cards: its card
  function scrPick(tid){ scrHistory=isOrch(S.threads[tid]); scrPin=scrHistory?null:tid; scrFresh=true; scrResort=true; scrRender(true); scrLoadHistory(); }
  // left and right: one card (right on the last: the orchestrator's chat); home and end: the first and the last card;
  // enter: the preselected button
  function scrStep(d,key){ const f=$("scr-feed"); if(!f) return; const i=scrIndex();
    if(key==="Home") return scrGo(0,true); if(key==="End") return scrGo(scrList.length-1,true);
    if(key==="Enter"){ const b=f.children[i]&&f.children[i].querySelector('.scr-b[aria-current="true"]:not(:disabled)'); if(b) b.click(); return; }
    scrGo(i+d,false); }   // a step lands at once: no run-out to wait for (13 Dec: switching between cards felt slow)
  { const box=$("screens"), feed=$("scr-feed");
    if(box&&feed){
      // the card in view after a swipe is the open thread: the table marks its row
      let settle=null;
      // scrolling inside a card counts as reading: its place is kept, and updates wait until you stop for a moment
      feed.addEventListener("scroll",e=>{ const sc=e.target!==feed&&e.target.closest&&e.target.closest(".scr-scroll"); if(!sc) return;
        scrScrollAt=Date.now(); const c=sc.closest(".scr-c"); if(c) scrReadAt.set(c,sc.scrollTop); },{passive:true,capture:true});
      feed.addEventListener("scroll",()=>{ scrScrollAt=Date.now(); scrPos(); clearTimeout(settle);
        // scrAlign requires 350 ms of quiet: an earlier callback always skips the correction until the watchdog.
        settle=setTimeout(()=>{ if(view!=="screens") return; const i=scrIndex(); if(dataAt&&scrList.length&&i>=scrList.length) scrDrop(); else { scrFollow(i); scrAlign(); } },400); },{passive:true});
      scrWatch(feed);
      // the mouse wheel or a trackpad over the deck: one turn (one swipe, with its run-out) moves one card; a card
      // whose text is longer than the panel scrolls inside itself first
      let wheelAt=0;
      feed.addEventListener("wheel",e=>{ if(e.ctrlKey) return; const dx=Math.abs(e.deltaX)>Math.abs(e.deltaY), v=dx?e.deltaX:e.deltaY;
        const in_=!dx&&e.target.closest&&e.target.closest(".scr-scroll");
        if(in_&&(v>0 ? in_.scrollTop+in_.clientHeight<in_.scrollHeight-2 : in_.scrollTop>2)) return;
        e.preventDefault(); const now=Date.now(), quiet=now-wheelAt>450; wheelAt=now;
        if(quiet&&Math.abs(v)>=4) scrGo(scrIndex()+(v>0?1:-1),true); },{passive:false});
      box.addEventListener("click",e=>{
        const st=e.target.closest("[data-scr-step]"); if(st){ scrGo(scrIndex()+(+st.dataset.scrStep),false); return; }
        const rf=e.target.closest("[data-scr-refresh]"); if(rf){ const sec=rf.closest("section"); scrShown.delete(sec&&sec.dataset.tid); scrRender(true); return; }
        const b=e.target.closest("[data-scr-act]"); if(b){ scrSend(b.closest("section").dataset.key,+b.dataset.scrAct); return; }
        const o=e.target.closest("[data-scr-open]"); if(o) scrOpen(o.dataset.scrOpen); });
    }
    document.addEventListener("click",e=>{ const v=e.target.closest("[data-view]"); if(v){ e.preventDefault(); setView(v.dataset.view); } });
    document.addEventListener("keydown",e=>{ if(view!=="screens"||e.defaultPrevented||e.altKey||e.ctrlKey||e.metaKey) return;
      if(e.target.closest&&e.target.closest("textarea,input,select,dialog,[contenteditable],tbody tr")) return;
      if(e.key==="Enter"&&e.target!==$("scr-feed")) return;   // enter on a button is that button
      const d={ArrowRight:1,PageDown:1,l:1,ArrowLeft:-1,PageUp:-1,h:-1}[e.key]||0; if(!d&&!["Home","End","Enter"].includes(e.key)) return;
      e.preventDefault(); scrStep(d,e.key); });
    scrRender(true); }

  // text that is cut off (an ellipsis, a line clamp: thread rows, screen headers, queued messages, the skill list) shows in full on
  // hover, as the buttons do (13 Dec). only text that really is cut gets the tooltip; what the page wrote itself stays
  const CUT=".scr-name,.scr-full>summary,.clamp,.q-line,.look-t,.sk span,.row-name,.row-id,.panel-heading,.scr-h,.scr-sub";
  function cutTitle(e){ const el=e.target&&e.target.closest&&e.target.closest(CUT); if(!el) return;
    if(el.title&&!el.dataset.cutTitle) return;
    const cut=el.scrollWidth>el.clientWidth+1||el.scrollHeight>el.clientHeight+1;
    if(cut){ el.title=(el.textContent||"").replace(/\s+/g," ").trim(); el.dataset.cutTitle="1"; }
    else if(el.dataset.cutTitle){ el.removeAttribute("title"); delete el.dataset.cutTitle; } }
  document.addEventListener("mouseover",cutTitle,{passive:true});
  // a live update never lands while a button is pressed (11 Dec: "Approved, merge it" under the orchestrator's chat and
  // in the table did nothing, click after click, while the orchestrator worked): each update redraws the table and the
  // chat, a button redrawn between press and release is a new element, and the browser then gives the click to no
  // button at all. while a mouse button or finger is down the newest update waits; it lands right after the click (the
  // click still sees the board it was pressed on), or after 3 s when the release never reaches the page
  // updates carry only what changed (board/payload.py), so none may be dropped: every update that came in while the
  // button was down lands, in order, after the click
  let pressed=false, heldEvs=[], heldTimer=null;
  function holdWhilePressed(ev,land){ if(!pressed) return land(ev); heldEvs.push(ev);
    if(!heldTimer) heldTimer=setTimeout(()=>{ pressed=false; letGo(land); },3000); }
  function letGo(land){ clearTimeout(heldTimer); heldTimer=null; const evs=heldEvs; heldEvs=[]; evs.forEach(ev=>land(ev)); }
  function pressGuard(land){
    document.addEventListener("pointerdown",()=>{ pressed=true; },true);
    const up=()=>{ if(!pressed) return; pressed=false; setTimeout(()=>{ if(!pressed) letGo(land); },0); };   // after the click
    ["pointerup","pointercancel"].forEach(x=>document.addEventListener(x,up,true)); window.addEventListener("blur",up); }

  // a live update (board/payload.py, Feed) applied to the page's state: the whole page state ({full:true}), or only
  // what changed: threads set or gone, messages and permissions set (by id) and, when entries went or moved, their order
  function applyPush(S,d){
    // looking: the thread the user has open in the board's main window (or null), for the floating orchestrator
    if(d.full) return {threads:d.threads||{},messages:d.messages||[],permissions:d.permissions||[],alwaysAllowed:d.alwaysAllowed||{},looking:d.looking||null};
    // an older board sends the whole state every time
    if(Array.isArray(d.messages)) return {threads:d.threads||{},messages:d.messages,permissions:d.permissions||[],alwaysAllowed:d.alwaysAllowed||{},looking:d.looking||null};
    let out={...S};
    if(d.threads){ const th={...S.threads}; Object.entries(d.threads.set||{}).forEach(([k,v])=>{ th[k]=v; }); (d.threads.del||[]).forEach(k=>{ delete th[k]; }); out.threads=th; }
    for(const k of ["messages","permissions"]){ const p=d[k]; if(!p) continue;
      const by=new Map((S[k]||[]).map(x=>[String(x.id),x])), added=[];
      (p.set||[]).forEach(x=>{ const i=String(x.id); if(!by.has(i)) added.push(i); by.set(i,x); });
      out[k]=p.order ? p.order.map(i=>by.get(String(i))).filter(Boolean) : (S[k]||[]).map(x=>by.get(String(x.id))).concat(added.map(i=>by.get(i))); }
    if("alwaysAllowed" in d) out.alwaysAllowed=d.alwaysAllowed||{};
    if("looking" in d) out.looking=d.looking||null;
    return out; }
  // one redraw per frame however many updates come in (several agents writing at once sent many a second)
  let drawSoon=0;
  function renderSoon(){ if(drawSoon) return; drawSoon=requestAnimationFrame(()=>{ drawSoon=0; render(); }); }
  // the connection: the board sends an "event: ping" every 15 s; 40 s without anything means the connection died
  // without closing (the PC slept, a board that hangs): it is opened again. a connection the browser gave up on (an
  // answer that was no stream) is opened again too, after 2 s; a fresh connection starts with the whole page state
  let es=null, heard=0;
  function connect(){
    if(es) es.close();
    es=new EventSource("/api/events"); heard=Date.now();
    es.onopen=()=>{ connected=true; heard=Date.now(); $("notice").hidden=true; tick(); drainAll(); };
    const land=ev=>{ heard=Date.now(); let d; try{ d=JSON.parse(ev.data); }catch(e){ return; }
      S=applyPush(S,d); dataAt=Date.now(); if(d.full) outCheckSent();
      if(!sel){ const h=decodeURIComponent(location.hash.slice(1)); if(h&&S.threads[h]){ sel=h; history.replaceState(null,"",location.pathname); } else if(S.threads.ORCH) sel="ORCH"; else { const first=Object.values(S.threads).sort((a,b)=>a.id.localeCompare(b.id)).find(t=>t.status==="need"); if(first) sel=first.id; } }
      renderSoon(); };
    if(!pressGuard.on){ pressGuard.on=true; pressGuard(ev=>landNow(ev)); }
    landNow=land;
    es.onmessage=ev=>holdWhilePressed(ev,landNow);
    es.addEventListener("ping",()=>{ heard=Date.now(); if(!connected){ connected=true; tick(); } });
    const mine=es;
    es.onerror=()=>{ if(es!==mine) return; connected=false; tick(); renderPanel();
      fetch("/api/state",{cache:"no-store"}).then(r=>{ if(r.status===401||r.status===403) location.reload(); }).catch(()=>{});
      if(mine.readyState===2) setTimeout(()=>{ if(es===mine) connect(); },2000); };
  }
  let landNow=()=>{};
  setInterval(()=>{ if(es&&Date.now()-heard>40000){ connected=false; tick(); connect(); } },5000);
  // ---- stats (GET /api/stats/overview, board/statsview.py): the goal metrics per day with filters and a baseline. read-only.
  // it takes the table's place until a tab is clicked or "stats" is clicked again
  const SV_DIMS=[["engine","engine"],["model","model"],["effort","effort"],["repo","repository"],["kind","thread kind"],["where","local or cloud"]];
  const SV_PERIODS=[["today","today"],["7d","7 days"],["30d","30 days"],["custom","custom"]];
  const SV_WHY=[["engine","decision engine asked","#3b5948"],["orchestrator","orchestrator asked","#c9a54a"],["card","permission card","#ad5c3a"],["failed","failed run","#5a7d9a"],["done","accept as done","#b0b3a6"]];
  const SV_KINDS=[["work","work threads","#3b5948"],["review","reviews","#c9a54a"],["orchestrator","orchestrator","#5a7d9a"],["engine","decision engine","#b0b3a6"],["probe","probes","#8f6f9e"]];
  const SV_REVIEW=[["caught","caught a defect","#3b5948"],["mustFixNoFix","must-fix, no fix followed","#ad5c3a"],["other","only should-fix notes","#c9a54a"],["nothing","found nothing","#b0b3a6"]];
  const SV_LABELS={finishedPerDay:["threads finished per day",""],threadsPerDay:["threads worked on per day",""],decisionsPerThread:["your decisions per thread",""],
    spendPerFinished:["cost per finished thread","$"],spendPerThread:["cost per work thread","$"],spendPerDay:["spend per day, all runs","$"],runsPerThread:["runs per work thread",""],
    turnsPerThread:["agent turns per thread",""],reviewsPerThread:["reviews per thread",""],reviewCostPerDay:["review cost per day","$"],reviewsPassedShare:["reviews passed","%"],
    reviewsNothingShare:["reviews that found nothing","%"],reviewsMustFixShare:["reviews with must-fix items","%"],reviewsSignificantShare:["reviews that caught a defect","%"]};
  function svNum(v,d){ if(v==null||isNaN(v)) return "–"; return (+v).toLocaleString("en-US",{maximumFractionDigits:d==null?1:d}); }
  function svUsd(v){ if(v==null||isNaN(v)) return "–"; const big=Math.abs(v)>=1000; return "$"+(+v).toLocaleString("en-US",{minimumFractionDigits:big?0:2,maximumFractionDigits:big?0:2}); }
  function svUsdShort(v){ return Math.abs(v)>=1000?"$"+(v/1000).toFixed(1)+"k":"$"+Math.round(v); }
  function svPct(v){ return v==null?"–":Math.round(100*v)+"%"; }
  function svFmt(v,unit){ return unit==="$"?svUsd(v):unit==="%"?svPct(v):svNum(v,v!=null&&Math.abs(v)<10?2:1); }
  const svDay=s=>new Date(s*1000).toLocaleDateString("en-GB",{weekday:"short",day:"numeric",month:"short",year:"numeric"});
  const svDays=(a,b)=>{ const f=s=>new Date(s*1000).toLocaleDateString("en-GB",{day:"numeric",month:"short"}); return f(a)===f(b-1)?svDay(a):f(a)+" – "+svDay(b-1); };
  const svSpan=qy=>{ if(qy.period==="today") return "today so far"; const n=Math.max(1,Math.ceil(qy.days-1e-6)); return n+(n===1?" day":" days"); };
  function svTicks(max){ const raw=(max||1)/4, p=Math.pow(10,Math.floor(Math.log10(raw))), f=raw/p, s=(f<=1?1:f<=2?2:f<=5?5:10)*p, top=Math.ceil(max/s-1e-9)*s||s, t=[];
    for(let v=0;v<=top+1e-9;v+=s) t.push(+v.toFixed(6)); return {top,ticks:t}; }
  function svUrl(q){ const p=new URLSearchParams({period:q.period}); if(q.period==="custom"){ p.set("from",q.from||""); p.set("to",q.to||""); }
    for(const [d] of SV_DIMS) for(const v of (q.f||{})[d]||[]) p.append(d,v);
    if(q.baseline) p.set("baseline",q.baseline); if(q.by) p.set("by",q.by); return "/api/stats/overview?"+p.toString(); }
  // one chart: bars (stacked by series) per bucket, the total printed over each bar, optional dots and reference lines,
  // dated x axis, a y axis with its unit. every column is a hover target whose tooltip (svTips) lists exact values
  const svTips={};
  function svBars(c){ const W=640,H=230,L=46,R=12,T=22,B=c.sub?44:34, bs=c.buckets, n=bs.length||1, ser=c.series, fmt=c.fmt;
    const tot=bs.map((_,i)=>ser.reduce((a,s)=>a+(s.vals[i]||0),0)), dots=c.dots?c.dots.vals:[], refs=(c.refs||[]).filter(r=>r.y!=null);
    const {top,ticks}=svTicks(Math.max(0,...tot,...dots.map(v=>v||0),...refs.map(r=>r.y)));
    const y=v=>T+(H-T-B)*(1-v/top), bw=(W-L-R)/n, barw=Math.max(2,Math.min(46,bw*0.66)), hi=Math.max(...tot);
    svTips[c.id]=bs.map((b,i)=>c.tip(i,b));
    let o=`<div class="sv-chart"><svg class="sv-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(c.aria)}"><text class="sv-unit" x="${L}" y="11">${esc(c.unit)}</text>`;
    for(const v of ticks) o+=`<line class="sv-grid" x1="${L}" x2="${W-R}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}"/><text class="sv-ax" x="${L-6}" y="${(y(v)+3).toFixed(1)}" text-anchor="end">${esc(c.axis?c.axis(v):svNum(v,2))}</text>`;
    const every=Math.max(1,Math.ceil(46/bw)), label=n<=31||false;
    bs.forEach((b,i)=>{ const cx=L+i*bw+bw/2; let acc=0;
      ser.forEach(s=>{ const v=s.vals[i]||0; if(v<=0) return; const y0=y(acc+v), h=y(acc)-y0; acc+=v;
        o+=`<rect class="sv-mark" x="${(cx-barw/2).toFixed(1)}" y="${y0.toFixed(1)}" width="${barw.toFixed(1)}" height="${Math.max(1,h).toFixed(1)}" fill="${s.color}"/>`; });
      if(tot[i]>0&&(label||tot[i]===hi||i===n-1)) o+=`<text class="sv-val" x="${cx.toFixed(1)}" y="${(y(tot[i])-4).toFixed(1)}" text-anchor="middle">${esc(fmt(tot[i]))}</text>`;
      else if(!(tot[i]>0)&&label&&!dots[i]) o+=`<text class="sv-val zero" x="${cx.toFixed(1)}" y="${(y(0)-4).toFixed(1)}" text-anchor="middle">0</text>`;
      if(i%every===0){ o+=`<text class="sv-ax" x="${cx.toFixed(1)}" y="${H-B+14}" text-anchor="middle">${esc(b.label)}</text>`;
        if(c.sub&&every===1&&bw>=30) o+=`<text class="sv-ax sub" x="${cx.toFixed(1)}" y="${H-B+26}" text-anchor="middle">${esc(c.sub(b))}</text>`; } });
    dots.forEach((v,i)=>{ if(v==null) return; o+=`<circle class="sv-dot" cx="${(L+i*bw+bw/2).toFixed(1)}" cy="${y(v).toFixed(1)}" r="3.2"/>`; });
    for(const r of refs) o+=`<line class="sv-ref ${r.cls||""}" x1="${L}" x2="${W-R}" y1="${y(r.y).toFixed(1)}" y2="${y(r.y).toFixed(1)}"/><text class="sv-reft" x="${L+4}" y="${(y(r.y)-4).toFixed(1)}">${esc(r.label)}</text>`;
    bs.forEach((b,i)=>{ o+=`<rect class="sv-hit" x="${(L+i*bw).toFixed(1)}" y="${T}" width="${bw.toFixed(1)}" height="${H-T-B}" data-chart="${c.id}" data-tip="${i}"/>`; });
    o+="</svg></div>";
    const legend=[...ser.map(s=>`<span class="dash-key"><i style="background:${s.color}"></i>${esc(s.label)}</span>`),
      ...(c.dots?[`<span class="dash-key"><i class="sv-key-dot"></i>${esc(c.dots.label)}</span>`]:[]),
      ...refs.map(r=>`<span class="dash-key"><i class="sv-key-ref ${r.cls||""}"></i>${esc(r.key||r.label)}</span>`)].join("");
    return o+`<div class="dash-legend">${legend}</div>`; }
  // a change against another number: "▲ +12% vs previous 7 days (13.2)"; green when better, orange when worse
  function svDelta(now,ref,o){ if(ref==null) return o.none===""||o.none==null&&false?"":`<span class="st-trend">${esc(o.none||"no figure to compare with")}</span>`;
    const pre=o.prefix?esc(o.prefix)+" ":"";
    if(now==null) return `<span class="st-trend">${pre}${esc(o.label)} ${esc(svFmt(ref,o.unit))}: nothing to set against it</span>`;
    const same=Math.abs(now-ref)<1e-9, ch=ref?Math.round(100*(now-ref)/Math.abs(ref)):null, up=now>ref, better=up===(o.good>0);
    const cls=same||ch===0?"":(better?" good":" bad");
    const txt=same||ch===0?"= same as":`${up?"▲":"▼"} ${ch==null?"":(ch>0?"+":"")+ch+"% "}${better?"better":"worse"} than`;
    return `<span class="st-trend${cls}">${pre}${txt} ${esc(o.label)} ${esc(svFmt(ref,o.unit))}</span>`; }
  function svCard(o){ return `<section class="sv-card"><div class="sv-h"><h3>${esc(o.title)}</h3></div><div class="sv-big"><span class="sv-val-big">${o.big}</span><span class="sv-unit-big">${esc(o.bigUnit||"")}</span></div>
<div class="sv-deltas">${o.deltas.join("")}</div><div class="sv-sub">${o.sub}</div>${o.chart}<p class="sv-how"><b>how this is counted</b> ${o.how}</p></section>`; }
  function svOverview(d,q){ const t=d.totals, p=d.previous, b=d.baseline, bv=b?(b.values||{}):{}, qy=d.query, ser=d.series, daily=qy.bucket==="day";
    const buckets=ser.map(s=>({label:s.label,tip:s.tip})), per=qy.bucket==="hour"?"hour":qy.bucket==="week"?"week":"day";
    const prevName=qy.period==="today"?"yesterday up to this time":"the equally long period before";
    const prevD=(k,good,unit)=>p?svDelta(t[k],p[k],{good,unit,label:prevName,none:"nothing in the previous period"}):svDelta(t[k],null,{none:"no earlier period to compare with"});
    const bd=(k,good,unit)=>!b?"":svDelta(t[k],bv[k],{good,unit,label:`baseline “${b.name}”`,none:""})+(b.filtered&&bv[k]!=null?` <span class="st-trend">(the baseline is for all threads, not filtered)</span>`:"");
    const tipHead=b=>`<b>${esc(b.tip)}</b>`;
    // 1. finished threads
    const fin={id:"fin",title:"threads finished",unit:"threads finished per "+per,aria:`threads finished per ${per}`,fmt:v=>svNum(v,0),buckets,series:[{key:"finished",label:"threads finished",color:"#3b5948",vals:ser.map(s=>s.finished)}],
      sub:b=>b.tip.slice(0,3),
      tip:(i,b)=>`${tipHead(b)}<br>finished: <b>${ser[i].finished}</b> thread${ser[i].finished===1?"":"s"}<br>work threads that ran: ${ser[i].threads}<br>runs: ${svNum(ser[i].runs,0)}`,
      refs:daily&&t.finishedPerDay!=null?[{y:t.finishedPerDay,label:`average ${svNum(t.finishedPerDay)}`,key:`average ${svNum(t.finishedPerDay)} per day`,cls:"avg"}]:[]};
    // 2. decisions
    const dec={id:"dec",title:"decisions",unit:"decisions that reached you per "+per,aria:`decisions that reached the user per ${per}, by why`,fmt:v=>svNum(v,0),buckets,sub:fin.sub,
      series:SV_WHY.map(([k,l,c])=>({key:k,label:l,color:c,vals:ser.map(s=>(s.decisionsBy||{})[k]||0)})),
      tip:(i,b)=>`${tipHead(b)}<br>`+SV_WHY.filter(([k])=>(ser[i].decisionsBy||{})[k]).map(([k,l])=>`${esc(l)}: <b>${ser[i].decisionsBy[k]}</b>`).join("<br>")+(ser[i].decisions?"":"none")+`<br>total: <b>${ser[i].decisions}</b> on ${ser[i].threads} thread${ser[i].threads===1?"":"s"} worked on${ser[i].decisionsPerThread!=null?` = ${svNum(ser[i].decisionsPerThread)} per thread`:""}`};
    // 3. cost
    const cost={id:"cost",title:"cost",unit:"US dollars per "+per,aria:`API list price dollars per ${per}, by kind of run`,fmt:svUsdShort,axis:svUsdShort,buckets,sub:fin.sub,
      series:SV_KINDS.map(([k,l,c])=>({key:k,label:l,color:c,vals:ser.map(s=>(s.spendByKind||{})[k]||0)})),
      tip:(i,b)=>`${tipHead(b)}<br>`+SV_KINDS.map(([k,l])=>`${esc(l)}: <b>${svUsd((ser[i].spendByKind||{})[k]||0)}</b>`).join("<br>")+`<br>total: <b>${svUsd(ser[i].spend)}</b><br>${ser[i].finished} finished · ${ser[i].runs} runs${ser[i].noCost?` · ${ser[i].noCost} without a logged cost`:""}`,
      refs:daily&&b&&bv.spendPerDay!=null?[{y:bv.spendPerDay,label:`baseline ${svUsdShort(bv.spendPerDay)}`,key:`baseline “${b.name}”: ${svUsd(bv.spendPerDay)} per day`,cls:"base"}]:[]};
    // 4. review value
    const rev={id:"rev",title:"reviews",unit:"answered reviews per "+per,aria:`reviews per ${per}, by what they found`,fmt:v=>svNum(v,0),buckets,sub:fin.sub,
      series:SV_REVIEW.map(([k,l,c])=>({key:k,label:l,color:c,vals:ser.map(s=>(s.reviewClasses||{})[k]||0)})),
      tip:(i,b)=>`${tipHead(b)}<br>`+SV_REVIEW.map(([k,l])=>`${esc(l)}: <b>${(ser[i].reviewClasses||{})[k]||0}</b>`).join("<br>")+`<br>total: <b>${ser[i].reviews}</b>`};
    // 5. how you answer: a click on a button, or words typed (typing is the sign a question was not clear)
    const ans={id:"ans",title:"answers",unit:"your answers per "+per,aria:`your answers per ${per}: clicked or typed`,fmt:v=>svNum(v,0),buckets,sub:fin.sub,
      series:[["answersClicked","clicked a button","#3b5948"],["answersTyped","typed","#b5651d"]].map(([k,l,c])=>({key:k,label:l,color:c,vals:ser.map(s=>s[k]||0)})),
      tip:(i,b)=>`${tipHead(b)}<br>clicked a button: <b>${ser[i].answersClicked||0}</b><br>typed: <b>${ser[i].answersTyped||0}</b>`};
    const nAns=(t.answersClicked||0)+(t.answersTyped||0);
    const rc=t.reviewClasses||{}, caught=rc.caught||0;
    const cards=[
      svCard({title:"threads finished per day",big:svNum(t.finishedPerDay),bigUnit:"per day",deltas:[prevD("finishedPerDay",1,""),bd("finishedPerDay",1,"")],
        sub:`<b>${svNum(t.finished,0)}</b> finished ${qy.period==="today"?"today so far":"in "+svSpan(qy)} · ${svNum(t.threads,0)} work threads worked on`,chart:svBars(fin),
        how:`a thread is finished when the decision engine judged its goal reached; counted once, on the day of its first such verdict in the period. Hover a bar for the work threads that ran that day.`}),
      svCard({title:"your decisions per thread",big:svNum(t.decisionsPerThread,2),bigUnit:"per thread",deltas:[prevD("decisionsPerThread",-1,""),bd("decisionsPerThread",-1,"")],
        sub:`<b>${svNum(t.decisions,0)}</b> decisions reached you on ${svNum(t.threads,0)} work threads · ${svNum(t.runsPerThread)} runs per thread`,chart:svBars(dec),
        how:`decisions that reached you (the engine asked or paused, the orchestrator asked, a permission card you answered, a failed run, accept as done) on the work threads that ran in the period, divided by those threads. Less is better.`}),
      svCard({title:"cost per finished thread",big:svUsd(t.spendPerFinished),bigUnit:"per finished thread",deltas:[prevD("spendPerFinished",-1,"$"),bd("spendPerFinished",-1,"$")],
        sub:`work cost <b>${svUsd(t.workSpend)}</b> ÷ ${svNum(t.finished,0)} finished · all runs together <b>${svUsd(t.spend)}</b> (${svUsd(t.spendPerDay)} per day)`,chart:svBars(cost),
        how:`<span class="uc">US</span> dollars at <span class="uc">API</span> list prices, summed from each run's per-result costs (never running totals), on the day the run started. The big number is the work runs and the decision engine's calls on work threads ÷ threads finished; the board's own probe runs are in the bars and the total but not in it. ${t.noCost?`${svNum(t.noCost,0)} runs logged no cost (<span class="uc">Codex</span>, <span class="uc">Pi</span>, or ended early) and count as $0.`:""}`}),
      svCard({title:"review value",big:caught?svUsd(t.reviewCostPerCatch):"–",bigUnit:caught?"per defect caught":"no defect caught",deltas:[prevD("reviewCostPerCatch",-1,"$"),
        b?svDelta(t.reviewsNothingShare,bv.reviewsNothingShare,{good:-1,unit:"%",prefix:`found nothing ${svPct(t.reviewsNothingShare)}:`,label:`baseline “${b.name}”`,none:""}):""],
        sub:`<b>${caught}</b> of ${svNum(t.reviews,0)} reviews caught a defect (${svPct(t.reviewsSignificantShare)}) · ${svNum(rc.nothing||0,0)} found nothing (${svPct(t.reviewsNothingShare)}) · reviews cost ${svUsd(t.reviewCost)}`,chart:svBars(rev),
        how:`a review caught a defect when it listed must-fix items and a fix run on that thread followed. Cost per defect is what those reviews' runs cost ÷ defects caught.${t.reviewsEstimated?` ${t.reviewsEstimated} older reviews are estimates: the board did not yet record whether a fix followed.`:""}`}),
      svCard({title:"how you answer",big:t.typedShare==null?"–":svPct(t.typedShare),bigUnit:t.typedShare==null?"no answers recorded":"typed",deltas:[prevD("typedShare",-1,"%")],
        sub:`<b>${svNum(t.answersClicked||0,0)}</b> answers by a click on a button · <b>${svNum(t.answersTyped||0,0)}</b> typed · ${svNum(nAns,0)} in all`,chart:svBars(ans),
        how:`every message you send is recorded as a click on one of the board's buttons or as words you typed. Typing where a button was offered is the sign that a question or its buttons were not clear, so a lower typed share is better. Older messages carry no mark and are not counted.`})];
    return `<div class="sv-grid2">${cards.join("")}</div>`; }
  function svBaseline(d){ const b=d.baseline; if(!b) return d.baselineMissing?`<p class="dash-note">the baseline “${esc(d.baselineMissing)}” is not recorded here.</p>`:"";
    const rows=(b.rows||[]).map(r=>{ const def=SV_LABELS[r.metric]||[r.metric,""], ch=r.change==null?"–":(r.change>0?"+":"")+Math.round(100*r.change)+"%";
      return `<tr><td>${esc(def[0])}</td><td>${svFmt(r.now,def[1])}</td><td>${svFmt(r.baseline,def[1])}</td><td class="${r.verdict==="better"?"good":r.verdict==="worse"?"bad":""}">${ch}${r.verdict?" "+r.verdict:""}</td></tr>`; }).join("");
    const win=b.from?`${esc(b.from.replace("T"," ").replace(/Z$/,""))} to ${esc(String(b.to||"").replace("T"," ").replace(/Z$/,""))} UTC`:"";
    return `<section class="sv-sec"><h3>against the baseline “${esc(b.name)}”</h3><p class="dash-note">baseline window: ${win||"not recorded"}${b.days?`, ${svNum(b.days,2)}${b.days===1?" day":" days"}`:""}${b.byHand?` · ${esc(b.note||"written by hand")}`:""}${b.filtered?" · the baseline covers all threads: it is not filtered like the period":""}. The period's numbers are rates per day or per thread, so periods of different length compare. “better” and “worse” show only for changes of 5% or more.</p>
${rows?`<div class="sv-scroll"><table class="cmp-tab sv-tab"><thead><tr><th>metric</th><th>this period</th><th>baseline</th><th>change</th></tr></thead><tbody>${rows}</tbody></table></div>`:`<p class="dash-note">the baseline has none of the numbers the stats compare.</p>`}</section>`; }
  function svBreakdown(d){ const rows=d.breakdown||[], by=d.query.by, lab=(SV_DIMS.find(x=>x[0]===by)||[by,by])[1], mx=Math.max(1e-9,...rows.map(r=>r.spend||0));
    const sel=`<label class="dash-by">by <select data-sv-by>${SV_DIMS.map(([k,l])=>`<option value="${k}"${k===by?" selected":""}>${l}</option>`).join("")}</select></label>`;
    const body=rows.length?`<div class="sv-scroll"><table class="dash-tab sv-tab"><thead><tr><th>${esc(lab)}</th><th>cost</th><th>runs</th><th>work threads</th><th>cost per work thread</th></tr></thead><tbody>${rows.map(r=>`<tr data-sv-pick="${esc(r.value)}" title="show only ${esc(r.value)}"><td><span class="dash-bar" style="width:${(100*(r.spend||0)/mx).toFixed(1)}%"></span><span class="dash-v">${esc(r.value)}</span></td><td>${svUsd(r.spend)}</td><td>${svNum(r.runs,0)}</td><td>${svNum(r.workThreads,0)}</td><td>${svUsd(r.spendPerThread)}</td></tr>`).join("")}</tbody></table></div>`:"";
    return `<section class="sv-sec"><div class="dash-head"><h3>where the money and runs went</h3>${sel}</div>${body}<p class="dash-note">cost is what the runs cost at API list prices; click a row to filter to it. A run counts under the ${esc(lab)} it was started with.</p></section>`; }
  // tokens and spend per engine and model, last 24 hours and 7 days (GET /api/stats/tokens, board/tokenstats.py)
  function svTok(n){ if(n==null) return "–"; n=+n; if(n>=1e9) return (n/1e9).toFixed(2)+"B"; if(n>=1e6) return (n/1e6).toFixed(n>=1e8?0:1)+"M"; if(n>=1e4) return Math.round(n/1e3)+"k"; return svNum(n,0); }
  function svTokRow(r,first){ return `<tr><td>${first}</td><td>${esc(r.model||"")}</td><td title="${svNum(r.new,0)}">${svTok(r.new)}</td><td title="${svNum(r.cacheWrite,0)}">${svTok(r.cacheWrite)}</td><td title="${svNum(r.output,0)}">${svTok(r.output)}</td><td title="${svNum(r.cacheRead,0)}">${svTok(r.cacheRead)}</td><td>${r.spend==null?"–":svUsd(r.spend)}${r.unpriced&&r.spend!=null?"+":""}</td><td>${svNum(r.runs,0)}</td></tr>`; }
  function svTokens(d){ const head=`<thead><tr><th>engine</th><th>model</th><th>new input</th><th>cache writes</th><th>output</th><th>cache reads</th><th>spend</th><th>runs</th></tr></thead>`;
    const parts=(d.windows||[]).map(w=>{ const t=w.totals||{}, rows=(w.rows||[]).map(r=>svTokRow(r,esc(r.engine))).join(""), hl=(w.helpers||[]);
      const hrows=hl.map(r=>svTokRow(r,esc(r.kind)+` <span class="dash-note">(${esc(r.engine)})</span>`)).join("");
      const tot=`<tr class="sv-total"><td><b>all</b></td><td></td><td>${svTok(t.new)}</td><td>${svTok(t.cacheWrite)}</td><td>${svTok(t.output)}</td><td>${svTok(t.cacheRead)}</td><td>${t.spend==null?"–":svUsd(t.spend)}${t.unpriced?"+":""}</td><td>${svNum(t.runs,0)}</td></tr>`;
      const notes=[]; if(w.runsWithoutFigures) notes.push(`${svNum(w.runsWithoutFigures,0)} run${w.runsWithoutFigures===1?"":"s"} ended with no token figures in the log (counted in “runs”, not in the tokens)`);
      if(w.helperCalls>w.helperCallsWithFigures) notes.push(`${svNum(w.helperCalls-w.helperCallsWithFigures,0)} of ${svNum(w.helperCalls,0)} helper calls report no tokens`);
      if(t.unpriced) notes.push(`a + after a spend means some of those tokens have no price (Codex reports tokens, not dollars), so the spend is more than shown`);
      return `<div class="sv-scroll"><h4>${esc(w.label)}</h4>${rows||hrows?`<table class="dash-tab sv-tab">${head}<tbody>${rows}${tot}</tbody></table>`:`<p class="dash-note">no run ended in this period.</p>`}${hl.length?`<table class="dash-tab sv-tab"><thead><tr><th>helper call</th><th>model</th><th>new input</th><th>cache writes</th><th>output</th><th>cache reads</th><th>spend</th><th>calls</th></tr></thead><tbody>${hrows}</tbody></table>`:""}${notes.length?`<p class="dash-note">${notes.join(". ")}.</p>`:""}</div>`; }).join("");
    return `<div class="dash-head"><h3>tokens and spend</h3></div>${parts}<p class="dash-note">Each figure is the runs' own share, never a running total. Spend is at API list prices (Pi: the provider's own cost). Not filtered by the choices above.</p>`; }
  async function svTokensLoad(){ const box=document.getElementById("sv-tokens"); if(!box) return;
    try{ const r=await fetch("/api/stats/tokens",{cache:"no-store"}); const j=await r.json().catch(()=>({})); if(!r.ok) throw new Error(j.error||"no answer"); if(document.getElementById("sv-tokens")===box) box.innerHTML=svTokens(j); }
    catch(e){ box.innerHTML=`<p class="dash-note">couldn't load the token figures: ${esc(e.message||String(e))}</p>`; } }
  const SV_METHOD=`<section class="sv-sec sv-method"><h3>how the numbers are counted</h3><ul>
<li><b>Source.</b> One line per agent run in the board's run ledger, written when the run starts and ends, plus the decision engine's log and the threads' messages. Nothing is re-read per request: the board keeps these numbers ready and adds what is new.</li>
<li><b>Dollars.</b> <span class="uc">API</span> list prices (<span class="uc">Opus</span> $4 in / $20 out per million tokens, <span class="uc">Sonnet</span> $2 / $10; cache reads a tenth of input, cache writes 1.25× or 2× input), taken from the run logs. A run's cost is the <em>sum of its per-result deltas</em> (<code>model_usage_since_last_result</code>); for an older log without it, the last running total of the log. Running totals are never added together: that counts every earlier result again. A run counts on the day it <em>started</em>; a run still going has no cost yet. Tokens and spend per engine and model (below the table) add each run's <em>own</em> share by model: new input, cache writes, output and cache reads apart. <span class="uc">Pi</span> reports its provider's cost; <span class="uc">Codex</span> reports tokens only, so its spend is left out of the dollars above (a “+” says so) and counts as $0 in the cost figures.</li>
<li><b>Threads.</b> A work thread counts in a period when one of its work runs started in it. A total counts a thread once; a day's bar counts it on every day it worked, so bars can add up to more than the total.</li>
<li><b>Finished.</b> The decision engine judged the thread's goal reached (“complete”). Counted once per thread per period, on the day of its first verdict in it.</li>
<li><b>Your decisions.</b> Times the board needed you: the decision engine asked or paused, the orchestrator asked something, a permission card you answered (or that waited for you), a run that failed, “accept as done”. Not counted: a park on something outside you, a repeated decision on the same run, a question the orchestrator dropped as a repeat.</li>
<li><b>Reviews.</b> Answered reviews, each once. “Caught a defect”: the review listed must-fix items and a fix run on that thread followed. “Must-fix, no fix”: items, but no fix followed. “Found nothing”: no must-fix and no should-fix notes. Review cost is what the review runs started in the period cost, each run once.</li>
<li><b>Filters.</b> A filter keeps the runs that match, and the work, finished, decision and review numbers of the threads that have a matching run in the period (or, with none in it, whose latest run before it matches). A run is filtered by what it was <em>started</em> with: the engine, model and effort of its command line, local or cloud, the repository of its folder, and its kind (work, review, orchestrator, probe). A review is a thread of its own, so it follows its own runs (its reviewer's model and effort, kind “review”): “kind: work” leaves no reviews. Cloud runs show no effort: the board cannot set or read one there.</li>
<li><b>Baseline.</b> A baseline is a recorded set of numbers (data/baselines). Its period's numbers are set against the shown period's rates; it is never filtered. One written by hand holds only the numbers its window had.</li>
</ul></section>`;
  function svFilters(d,q){ const o=d.options||{}, f=q.f||{};
    const sels=SV_DIMS.map(([k,l])=>{ const cur=(f[k]||[])[0]||"", opts=(o[k]||[]).slice();
      if(cur&&!opts.some(x=>x.value===cur)) opts.push({value:cur,runs:0});
      return `<label class="dash-f${cur?" on":""}">${l}<select data-sv-f="${k}"><option value="">all</option>${opts.map(x=>`<option value="${esc(x.value)}"${x.value===cur?" selected":""}>${esc(x.value)} (${svNum(x.runs,0)} runs)</option>`).join("")}</select></label>`; }).join("");
    const bl=(d.baselines||[]).map(x=>`<option value="${esc(x.id)}"${x.id===q.baseline?" selected":""}>${esc(x.name)}${x.recorded?` (${esc(String(x.recorded).slice(0,10))})`:""}</option>`).join("");
    const active=SV_DIMS.filter(([k])=>(f[k]||[]).length).length;
    return `<div class="dash-filters">${sels}<label class="dash-f${q.baseline?" on":""}">compare with<select data-sv-baseline><option value="">no baseline</option>${bl}</select></label>${active?`<button class="dash-chip" data-sv-clear>clear filters</button>`:""}</div>`; }
  function svHtml(d,q){ const qy=d.query, t=d.totals;
    const per=SV_PERIODS.map(([k,l])=>`<button class="dash-chip" data-sv-period="${k}" aria-pressed="${q.period===k}">${l}</button>`).join("");
    const custom=q.period==="custom"?`<label class="dash-f">from<input type="date" data-sv-date="from" value="${esc(q.from||"")}"></label><label class="dash-f">to<input type="date" data-sv-date="to" value="${esc(q.to||"")}"></label>`:"";
    const asOf=d.asOf?new Date(d.asOf*1000).toLocaleTimeString("en-GB"):"";
    const filtered=Object.keys(qy.filters||{}).length;
    const head=`<div class="dash-head"><strong class="dash-title">stats</strong><div class="dash-per">${per}</div>${custom}<button class="dash-chip sv-save" data-sv-record title="save this period's numbers as a baseline to compare later periods against">save as baseline</button></div>`;
    const range=`<p class="sv-range"><b>${esc(svDays(qy.from,qy.to))}</b> · ${svSpan(qy)}${qy.period==="7d"||qy.period==="30d"?" up to now":""}, one bar per ${qy.bucket} · ${svNum(t.runs,0)} runs${filtered?" matching the filters":""} · numbers as of ${esc(asOf)}${d.stale?" <span class=\"sv-fresh\">updating…</span>":""}</p>`;
    const empty=!t.runs?`<div class="empty"><strong>no agent runs</strong><p>nothing ran in this period${filtered?" with these filters":""}.</p></div>`:"";
    const bn=d.baseline?`<p class="sv-bnote">comparing with the baseline <b>“${esc(d.baseline.name)}”</b>${d.baseline.byHand?` (${esc(d.baseline.note)}: it has ${(d.baseline.rows||[]).length} of the numbers shown)`:""}. A card shows a baseline line where the baseline has that number; the table below the charts lists all it has.</p>`:"";
    const fo=t.failovers?`<p class="sv-bnote">moved to another engine because an account ran out: <b>${Object.entries(t.failoversBy||{}).map(([k,v])=>`${v} ${esc(k.replace(">"," → "))}`).join(" · ")}</b> in this period.</p>`:"";
    const c=d.cleanup, cl=c?`<p class="sv-bnote">cleanup (hourly: old test folders in Temp, test boards of done threads): ${c.rounds?`<b>${svNum(c.folders,0)} test folder${c.folders===1?"":"s"} removed, ${esc(c.freed||"0 B")} freed, ${svNum(c.boards,0)} test board${c.boards===1?"":"s"} stopped</b> since ${esc((c.since||"").slice(0,16).replace("T"," "))}`:"nothing to clean up so far"}.</p>`:"";
    return head+svFilters(d,q)+bn+range+fo+cl+(empty||svOverview(d,q)+svBaseline(d)+svBreakdown(d))+`<section class="sv-sec" id="sv-tokens"><p class="dash-note">loading the token figures…</p></section>`+SV_METHOD; }
  function svBuilding(p){ const step=p.step||1, steps=p.steps||4;
    return `<div class="sv-build"><strong>preparing the numbers</strong><p>${p.phase?`reading ${esc(p.phase)}`:"starting"} · step ${step} of ${steps}</p><div class="sv-prog"><i style="width:${Math.round(100*(step-1)/steps)}%"></i></div><p class="dash-note">the board does this once when it starts; after that the stats open at once.</p></div>`; }
  const svTip=()=>{ let e=document.getElementById("sv-tip"); if(!e){ e=document.createElement("div"); e.id="sv-tip"; e.hidden=true; document.body.appendChild(e); } return e; };
  function svHover(e){ const h=e.target.closest&&e.target.closest("[data-tip]"), tip=svTip(); if(!h){ tip.hidden=true; return; }
    const html=(svTips[h.dataset.chart]||[])[+h.dataset.tip]; if(!html){ tip.hidden=true; return; }
    tip.innerHTML=html; tip.hidden=false; const w=tip.offsetWidth, x=Math.min(e.clientX+14,innerWidth-w-8);
    tip.style.left=Math.max(4,x)+"px"; tip.style.top=Math.max(4,Math.min(e.clientY+14,innerHeight-tip.offsetHeight-8))+"px"; }
  let dashOn=false, dashSeq=0, svNote="";
  const dashQ={period:"7d",from:"",to:"",by:"model",f:{},baseline:null};
  // the page reloads itself when the board's files change (checkPage below): the stats stay open across it, with their
  // period, breakdown and filters (13 Dec: "until I clicked on it once again, it did nothing")
  const DASH_KEY="board-stats";
  function dashKeep(){ try{ sessionStorage.setItem(DASH_KEY,JSON.stringify({on:dashOn,q:dashQ})); }catch(_){} }
  function dashKept(){ try{ const k=JSON.parse(sessionStorage.getItem(DASH_KEY)||"null"); return k&&typeof k==="object"?k:null; }catch(_){ return null; } }
  const svSleep=ms=>new Promise(r=>setTimeout(r,ms));
  async function dashLoad(){ const box=$("dash-body"); if(!box) return; const seq=++dashSeq; dashKeep(); let refresh=0;
    if(!box.firstChild) box.innerHTML=`<div class="sv-build"><strong>loading the numbers</strong></div>`;
    box.setAttribute("aria-busy","true");
    try{ for(let tries=0;tries<240;tries++){
        const r=await fetch(svUrl(dashQ),{cache:"no-store"}); const j=await r.json().catch(()=>({}));
        if(seq!==dashSeq) return;
        if(!r.ok) throw new Error(r.status===404?"this board doesn't have the new stats yet: restart it from the menu":(j.error||"no answer"));
        if(j.building){ box.innerHTML=svBuilding(j); await svSleep(500); continue; }
        if(dashQ.baseline===null){ dashQ.baseline=(j.baselines&&j.baselines[0]&&j.baselines[0].id)||""; dashKeep(); if(dashQ.baseline){ continue; } }
        const sy=window.scrollY; box.innerHTML=svHtml(j,dashQ); if(refresh) window.scrollTo(0,sy);
        svTokensLoad();
        if(j.stale&&refresh<3){ refresh++; await svSleep(1500); continue; }
        break; } }
    catch(e){ if(seq===dashSeq) box.innerHTML=`<div class="empty"><strong>couldn't load the numbers</strong><p>${esc(e.message||String(e))}</p></div>`; }
    finally{ if(seq===dashSeq) box.removeAttribute("aria-busy"); } }
  async function svRecord(){ const name=prompt("name for this baseline (e.g. a week on Sonnet)","");
    if(!name) return;
    try{ const o=await (await fetch(svUrl(dashQ),{cache:"no-store"})).json();
      const j=await post("/api/stats/baseline",{name,from:String(o.query.from),to:String(o.query.to)}); dashQ.baseline=j.id||""; }
    catch(e){ alert("couldn't record the baseline: "+(e.message||e)); }
    dashLoad(); }
  function dashShow(on){ dashOn=!!on&&!SOLO; const s=$("dash"), b=$("dash-open"); if(!s) return;
    s.hidden=!dashOn; document.body.classList.toggle("in-dash",dashOn);
    if(b){ b.setAttribute("aria-pressed",String(dashOn)); b.textContent=dashOn?"table":"stats"; b.title=dashOn?"back to the table of all threads":"stats: threads finished, your decisions, cost and what reviews caught"; }
    dashKeep();
    // opened from far down the table, the page would stay scrolled into the stats' lower half: it starts at its top
    if(dashOn){ const top=s.getBoundingClientRect().top; if(top<0||top>innerHeight*0.6) (($("dash-open")||{}).closest?.(".tabs")||s).scrollIntoView({block:"start"}); dashLoad(); } }
  { const b=$("dash-open"), s=$("dash");
    if(b) b.addEventListener("click",()=>dashShow(!dashOn));
    const kept=dashKept();
    if(kept&&kept.on){ const q=kept.q||{};
      if(SV_PERIODS.some(p=>p[0]===q.period)) dashQ.period=q.period;
      if(typeof q.from==="string") dashQ.from=q.from; if(typeof q.to==="string") dashQ.to=q.to;
      if(SV_DIMS.some(d=>d[0]===q.by)) dashQ.by=q.by;
      if(typeof q.baseline==="string"||q.baseline===null) dashQ.baseline=q.baseline;
      for(const [k] of SV_DIMS) if(q.f&&Array.isArray(q.f[k])) dashQ.f[k]=q.f[k].filter(x=>typeof x==="string");
      dashShow(true); }
    const tabs=document.querySelector(".tabs"); if(tabs) tabs.addEventListener("click",e=>{ if(dashOn&&e.target.closest(".tab")) dashShow(false); },true);
    if(s){ s.addEventListener("mousemove",svHover); s.addEventListener("click",svHover);       // a tap has no mousemove: it shows the tip too
      s.addEventListener("mouseleave",()=>{ svTip().hidden=true; });
      s.addEventListener("click",e=>{ if(e.target.closest("[data-sv-record]")){ svRecord(); return; }
        const p=e.target.closest("[data-sv-period]"); if(p){ dashQ.period=p.dataset.svPeriod;
          if(dashQ.period==="custom"&&!dashQ.from){ const t=new Date(), a=new Date(); a.setDate(a.getDate()-6); const f=x=>`${x.getFullYear()}-${String(x.getMonth()+1).padStart(2,"0")}-${String(x.getDate()).padStart(2,"0")}`; dashQ.from=f(a); dashQ.to=f(t); }
          dashLoad(); return; }
        if(e.target.closest("[data-sv-clear]")){ dashQ.f={}; dashLoad(); return; }
        const r=e.target.closest("[data-sv-pick]"); if(r){ dashQ.f[dashQ.by]=[r.dataset.svPick]; dashLoad(); } });
      s.addEventListener("change",e=>{ const dt=e.target.closest("[data-sv-date]"); if(dt){ dashQ[dt.dataset.svDate]=dt.value; if(dashQ.from&&dashQ.to) dashLoad(); return; }
        const by=e.target.closest("[data-sv-by]"); if(by){ dashQ.by=by.value; dashLoad(); return; }
        const bl=e.target.closest("[data-sv-baseline]"); if(bl){ dashQ.baseline=bl.value; dashLoad(); return; }
        const f=e.target.closest("[data-sv-f]"); if(f){ dashQ.f[f.dataset.svF]=f.value?[f.value]:[]; dashLoad(); } }); } }
  // the board page reloads itself when static/index.html, board.js or board.css changes, so an open tab never runs old code.
  // it waits while you're typing, editing a waiting message, selecting text, using the right-click menu or the "who decides" panel.
  let pageSig=null, noPageSig=false;
  const sigOf=s=>{ let x=0; for(let i=0;i<s.length;i++) x=(x*31+s.charCodeAt(i))|0; return s.length+":"+x; };
  const PAGE_FILES=["/","/static/board.js","/static/board.css"];
  async function checkPage(){
    try{
      // a file that doesn't answer (being written, server restarting) skips this round instead of reloading into a broken page.
      // the board says in one short line whether the page's files changed (GET /api/page-sig); only an older board without
      // it makes the page fetch its three files (about 240 KB) every 4 s to compare them (13 Dec: on a phone that load
      // competed with everything else the page asks for)
      let sig=null;
      if(!noPageSig){ const r=await fetch("/api/page-sig",{cache:"no-store"}); if(r.status===404) noPageSig=true; else if(!r.ok) throw new Error("page-sig"); else sig="s:"+String((await r.json()).sig||""); }
      if(sig==null){ const texts=await Promise.all(PAGE_FILES.map(async u=>{ const r=await fetch(u,{cache:"no-store"}); if(!r.ok) throw new Error(u); return r.text(); }));
        sig=texts.map(sigOf).join("|"); }
      if(pageSig===null){ pageSig=sig; return; }
      if(sig===pageSig) return;
      const busy=$("msg").value.trim()||$("q-edit")||ctx||selInConv()||($("who")||{}).open||($("rs")||{}).open||($("nt")||{}).open;
      if(busy) return;
      if(sel&&!SOLO) history.replaceState(null,"","#"+sel);   // come back to the same thread
      location.reload();
    }catch(e){}
  }
  checkPage(); setInterval(checkPage,4000);
  setInterval(()=>{ if(connected) showNews(); },3000);
  connect(); tick();
})();
