(function(){
  const $=id=>document.getElementById(id);
  const bootHash=location.hash;   // syncView drops an app link that does not match the view it draws first; the link on load is opened from this copy

  // The head script applies the saved theme before paint; the dark-mode switch lives in the settings app (appearance tab).
  {
    const sw=$("theme-toggle"), root=document.documentElement;
    const syncTheme=()=>{
      const dark=root.classList.contains("dark");
      if(sw) sw.checked=dark;
      document.querySelector('meta[name="theme-color"]').content=dark?"#090b09":"#f4f2eb";
    };
    if(sw) sw.addEventListener("change",()=>{
      const dark=root.classList.toggle("dark",sw.checked);
      try{localStorage.setItem("theme",dark?"dark":"light");}catch(e){/* blocked storage: this page still switches */}
      syncTheme();
    });
    syncTheme();
  }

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
  let S={threads:{},messages:[],permissions:[]}, threads=[], filter="need", tagFilter="", repoFilter="", sel=null, connected=false, dataAt=null, sending=false;
  let mainView="threads";   // the workspace view the hairline bridge picks: boards, threads, stats or settings (setMainView)
  let fleet={role:"off",nodes:[],threads:[]};   // a master board's nodes and their threads (fleetRows, loadFleet)
  const loadedTabs=typeof Set!=="undefined"?new Set():{has:()=>false,add:()=>{},delete:()=>{},clear:()=>{}};
  const hydrating=typeof Set!=="undefined"?new Set():{has:()=>false,add:()=>{},delete:()=>{},clear:()=>{}};
  let loadingTab="";
  const LABEL={need:"needs you",working:"working",paused:"paused",waiting:"waiting",done:"done"};
  // the line above a tab's rows that says what the tab holds (no tab has one now)
  const TAB_NOTE={};
  const SNOOZE=[["1 hour",1],["1 day",24],["3 days",72],["1 week",168],["1 month",720]];
  let snoozeOpen=null;
  const snoozed=t=>!!(t&&t.snoozeUntil&&Date.parse(t.snoozeUntil)>Date.now());
  // a thread on hold (moved to the cloud, or stopped on an order): nothing starts it until you write to it. it stays
  // waiting, including user holds. It sinks to the bottom, dimmed.
  const onHold=t=>!!(t&&t.hold&&t.status!=="done");
  // a wait the board never skips, as Run All doesn't: an independent review, a probe, Windows verification, the merge queue
  const waitFixed=t=>!!(t&&(t.waitingReview||t.waitingProbe||t.waitingWinVerify||(t.trunkQueue&&t.trunkQueue.state==="queued")));
  // who holds it: you (the page, your stop) or the orchestrator (relaying an order, or parking a thread until
  // something else happens, such as an experiment's judge). a hold the orchestrator set is not yours: its row sits
  // under "waiting" and says so; a hold you set waits there too. neither is a card in the deck: a hold waits
  // for what its reason says, and you lift it whenever you write to the thread (12 Dec: 13 parked experiment threads
  // filled the deck as "kept for you")
  const heldByYou=t=>onHold(t)&&t.hold.by==="user";
  const holdWho=t=>heldByYou(t)?"held by you":"held by the orchestrator";
  // a held thread whose cloud task asked a question waits for the user's written answer, whoever holds it
  const holdLine=t=>`<div class="row-dim clamp"><b>${holdWho(t)}</b> ${esc(t.hold.why||"")}${cloudAsks(t)?" · its cloud task waits for your written answer: write it to go on":heldByYou(t)?" · write to it to go on":" · nothing needed from you"}</div>`;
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
    return `<div class="screen"><div class="sc-h">result</div>`
      +(f.found?`<p><b>found</b> ${esc(f.found)}</p>`:"")+(f.recommends?`<p><b>recommends</b> ${esc(f.recommends)}</p>`:"")+(f.costs?`<p><b>costs</b> ${esc(f.costs)}</p>`:"")
      +(acts?`<ol class="fu-list">${acts}</ol>`:`<p class="sc-now">no recommended actions</p>`)+`</div>`; };
  const reviewLine=t=>{ const r=t&&t.waitingReview&&S.threads[t.waitingReview];
    return r&&t.status!=="done"&&!r.reviewDone&&r.status!=="done" ? `<div class="row-snooze">in review by <a href="#${esc(r.id)}" data-go="${esc(r.id)}">${esc(r.id)}</a> · its verdict comes back here</div>` : ""; };
  // a thread that waits to start (made with a start condition): its agent runs once the board sees the condition hold
  const waitStart=t=>!!(t&&t.startWhen&&t.status!=="done");
  // parked (server word): not finished, and the board cannot take it further. It belongs in waiting;
  // its row says what is open (the server's own line, or this note from an older server)
  const parked=t=>!!(t&&t.parked&&t.status==="need"&&!t.complete&&nothing(t.needs));
  // its cloud task asked a question (cloudPaused): only the user's own written answer goes on, so no surface offers
  // "continue", which the server refuses there
  const cloudAsks=t=>!!(t&&t.cloudPaused&&t.run!=="running");
  // a queued message the server takes on while its cloud task's question waits (delivery.answers_question,
  // /api/send-now): the user's own, written after the question, or a review beside the thread
  const answersAsk=(t,m)=>m.principal==="user"&&!(m.by_orch||m.from_agent||m.auto||m.review||m.event||m.compact||m.from_thread||m.from_orch)&&!(t.cloudPaused&&m.beforeQuestion===t.cloudPaused);
  const sendsNow=(t,m)=>!t.cloudPaused||(!!m.review&&t.kind!=="review")||answersAsk(t,m);
  // a thread the board moved to another engine because its account ran out (board/continuity.py row_note)
  const movedLine=t=>{ const m=t&&t.movedFrom; return m&&m.from&&m.to ? `<div class="row-snooze" title="${esc((m.at||"")+(m.when?" · resets "+m.when:""))}">${m.note ? esc(m.note) : `moved from ${esc(m.from)} to ${esc(m.to)}: ${esc(m.why||"")}`}</div>` : ""; };
  // what a parked thread waits for, in its note's own words; "" when that is just its LEFT line (shown on the row anyway)
  const parkOwn=t=>{ const n=((t.parked||{}).note||"").trim(); return n&&n!==(t.left||"").trim() ? n : ""; };
  // the same, or the plain words when it has no note of its own
  const parkNote=t=>parkOwn(t)||"not finished · nothing is needed from you now";
  function untilText(iso){ const d=new Date(iso); const sameDay=d.toDateString()===new Date().toDateString();
    return sameDay ? hm(iso) : d.toLocaleString([],{weekday:"short",day:"numeric",month:"short",hour:"2-digit",minute:"2-digit",hourCycle:"h23"}); }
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
  let snoozeSeen=""; setInterval(()=>{ const k=threads.map(t=>snoozed(t)?"1":"0").join(""); if(k!==snoozeSeen){ snoozeSeen=k; renderTable(); scrRender(true); } },30000);
  // live view: only the last few lines of what the agent is doing; strip raw PowerShell wrapper paths so ORCH stays readable
  const cleanDoing=s=>{ s=String(s||"").replace(/^running:\s*/i,"").trim();
    if(/["']?[A-Za-z]:\\[^"']*?(?:pwsh|powershell)(?:\.exe)?["']?\s+-NoProfile/i.test(s)) return "running PowerShell check…";
    return s; };
  const displayTitle=t=>{ if(!t) return ""; const raw=String(t.title||t.id||"");
    const m=raw.match(/^((?:deep\s+)?(?:quality|security|approach)\s+review\s+of\s+(T\d+))$/i);
    if(m){ const p=(S.threads||{})[m[2].toUpperCase()]; const pt=(p&&p.title)||t.parentTitle; if(pt) return `${raw} — ${pt}`; }
    return raw; };
  const lastLines=(s,n)=>{ const l=String(s||"").split(/\r?\n/).map(x=>x.trim()).filter(Boolean); return (l.length>n?"…\n":"")+l.slice(-n).join("\n"); };
  const isOrch=t=>!!t&&t.id==="ORCH";
  const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"}[c]));
  const safeUri=(u,allowApp=false)=>{ const s=String(u||"").trim(); if(!s||/[\x00-\x1f\x7f\s]/.test(s)) return ""; if(/^https?:\/\//i.test(s)) return s; if(allowApp&&/^(?:claude|codex):\/\//i.test(s)) return s; return ""; };
  // bare links in already-escaped text: http(s) URLs open in a new tab, Windows paths use the "open" action.
  // a link ends before a trailing . , ; : ! ? or a ) it didn't open; text already inside a link is left alone
  const trimTail=u=>{ let m; while((m=u.match(/[.,;:!?)]$/))){ if(m[0]===")"&&u.split("(").length>=u.split(")").length) break; u=u.slice(0,-1); } return u; };
  // a link or path stops at a backtick (inline code); a path that goes on after a space (C:\Program Files\x) is left as text
  const linkBare=h=>h.replace(/(<a\b[^>]*>[\s\S]*?<\/a>)|\bhttps?:\/\/(?:[^\s<>"&`]|&amp;)+|(?<![\w\/\\:])[A-Za-z]:\\(?:[^\s<>"&*?|`]|&amp;)+/g,(m,a,off,all)=>{ if(a) return a; const u=trimTail(m), rest=m.slice(u.length); if(!u||/^(https?:\/\/|[A-Za-z]:\\)$/i.test(u)) return m;
    if(!/^https?:/i.test(u)&&/^ [^\n`]*?(?<![A-Za-z]:)\\/.test(all.slice(off+m.length).split("\n")[0])) return m;
    return (/^https?:/i.test(u)?`<a href="${u}" target="_blank" rel="noopener noreferrer">${u}</a>`:`<a href="#" class="loc" data-open="${u}" title="${u}">${u}</a>`)+rest; });
  // Parse source tokens before generating HTML: raw HTML is always text, never markup.
  const md=s=>{
    const src=String(s??"");
    const plain=t=>linkBare(esc(t)).replace(/<a href="([^"]+)" target="_blank" rel="noopener noreferrer">([^<]+)<\/a>/g,(all,u,label)=>u.startsWith(location.origin+"/#")?`<a href="${u}" data-go="${u.split("#")[1]}">${label}</a>`:all).split(/(<a\b[^>]*>[\s\S]*?<\/a>)/g).map((part,i)=>i%2?part:part.replace(/(^|[^\w])#(T\d+)\b/g,'$1<a href="/#$2" data-go="$2">#$2</a>')).join('');
    // Recognize destinations before Markdown escapes or emphasis can alter them.
    const bareAt=(text,i)=>{
      const prev=text[i-1]||'', rest=text.slice(i);
      if(!/[\w]/.test(prev)&&/^https?:\/\//i.test(rest)) return rest.match(/^https?:\/\/[^\s<>"'`]+/i)?.[0]||'';
      if(!/[\w/\\:]/.test(prev)&&/^[A-Za-z]:[\\/]/.test(rest)){
        const token=rest.match(/^[A-Za-z]:[\\/][^\s<>"'*?|`]+/)?.[0]||'';
        // Preserve the established behavior for paths containing spaces: inert text.
        if(/^ [^\n`]*?(?<![A-Za-z]:)\\/.test(rest.slice(token.length).split('\n')[0])) return rest.split(/[\n`]/)[0];
        return token;
      }
      return '';
    };
    const closeMark=(text,start,mark)=>{
      const char=mark[0], nested=[]; let j=start;
      while(j<text.length){
        const rest=text.slice(j), code=rest.match(/^(`+)([^\n]*?)\1(?!`)/), link=rest.match(/^\[[^\]\n]+\]\([^\n]*?\)/), bare=bareAt(text,j);
        if(code||link){ j+=(code?.[0]||link[0]).length; continue; }
        if(bare){ let size=bare.length; while(size&&bare[size-1]===char) size--; j+=size; continue; }
        if(text[j]==='\\'&&j+1<text.length){ j+=2; continue; }
        if(text[j]!==char){ j++; continue; }
        let count=1; while(text[j+count]===char) count++;
        const prev=text[j-1]||'', next=text[j+count]||'', canClose=prev&&!/\s/.test(prev)&&!(char==='_'&&/\w/.test(next)), canOpen=next&&!/\s/.test(next)&&!(char==='_'&&/\w/.test(prev));
        let used=0;
        if(canClose){
          while(nested.length&&count-used>=nested[nested.length-1]) used+=nested.pop();
          if(!nested.length&&count-used>=mark.length) return j+used;
        }
        if(canOpen&&count>used) nested.push(Math.min(3,count-used));
        j+=count;
      }
      return -1;
    };
    const format=(text,depth=0)=>{
      if(depth>32) return esc(text);
      let out="", i=0, buf="";
      const flush=()=>{ out+=plain(buf); buf=""; };
      while(i<text.length){
        const rest=text.slice(i), bare=bareAt(text,i); let m;
        if(bare){ flush(); out+=plain(bare); i+=bare.length; continue; }
        if((m=rest.match(/^\\([\\`*_[\]~])/))){ flush(); out+=esc(m[1]); i+=m[0].length; continue; }
        if((m=rest.match(/^(`+)([^\n]*?)\1(?!`)/))){ flush(); out+='<code class="ic">'+linkBare(esc(m[2]))+'</code>'; i+=m[0].length; continue; }
        if((m=rest.match(/^\[([^\]\n]+)\]\(([^\n]*?)\)/))){
          flush(); const label=esc(m[1]), url=m[2].trim();
          if(/^https?:\/\/[^\s<>"']+$/i.test(url)){
            const go=url.startsWith(location.origin+'/#')?url.split('#')[1]:null;
            out+=`<a href="${esc(url)}" ${go?`data-go="${esc(go)}"`:'target="_blank" rel="noopener noreferrer"'}>${label}</a>`;
          }else if(/^(?:[A-Za-z]:[\\/]|\\\\)[^<>"']+$/.test(url)) out+=`<a href="#" class="loc" data-open="${esc(url)}" title="${esc(url)}">${label}</a>`;
          else if(/^(?!\/\/)(?![A-Za-z][\w+.-]*:)[\w.@+~/#% -]+(?:\.[\w]+|#L\d+)(?:#L\d+(?:-L?\d+)?)?$/.test(url)) out+=`<span class="fpath" data-fpath="${esc(url)}">${label}</span>`;
          else out+=esc(m[0]);
          i+=m[0].length; continue;
        }
        const mark=['***','___','**','__','~~','*','_'].find(x=>rest.startsWith(x));
        if(mark){
          const prev=text[i-1]||'', next=text[i+mark.length]||'';
          if(next&&!/\s/.test(next)&&!(mark.includes('_')&&/\w/.test(prev))){
            const end=closeMark(text,i+mark.length,mark);
            if(end>i+mark.length){ flush(); const content=format(text.slice(i+mark.length,end),depth+1), tag=mark==='~~'?'del':mark.length===2?'b':'em'; out+=mark.length===3?`<b><em>${content}</em></b>`:`<${tag}>${content}</${tag}>`; i=end+mark.length; continue; }
          }
        }
        buf+=text[i++];
      }
      flush(); return out;
    };
    return format(src);
  };

  const inl=t=>fileMark(md(t));
  // Block parsing is recursive for list items and quotes, and never accepts HTML.
  function mdb(src,depth=0){
    if(depth>32) return `<div class="md-p">${esc(src)}</div>`;
    const lines=String(src||"").replace(/\t/g,'    ').split(/\r?\n/), out=[]; let i=0, para=[];
    const li=/^( *)([-+*]|\d{1,9}[.)]) +(.*)$/;
    const hr=l=>/^ {0,3}([-*_])(?:\s*\1){2,}\s*$/.test(l);
    const cells=r=>r.trim().replace(/^\||\|$/g,'').split(/(?<!\\)\|/).map(c=>c.trim().replace(/\\\|/g,'|'));
    const flush=()=>{ if(para.length){ out.push(`<div class="md-p">${inl(para.join("\n"))}</div>`); para=[]; } };
    while(i<lines.length){
      const l=lines[i]; let m;
      if(!l.trim()){ flush(); i++; continue; }
      if((m=l.match(/^ {0,3}(`{3,}|~{3,})(.*)$/))){
        flush(); const fence=m[1], lang=m[2].trim().split(/\s/)[0], body=[]; i++;
        while(i<lines.length&&!new RegExp('^ {0,3}'+fence[0]+'{'+fence.length+',}\\s*$').test(lines[i])) body.push(lines[i++]);
        if(i<lines.length) i++;
        out.push(`${lang?`<div class="md-lang">${esc(lang)}</div>`:''}<pre class="md-code"><code>${esc(body.join('\n'))}</code></pre>`); continue;
      }
      if((m=l.match(/^ {0,3}(#{1,4})\s+(.*?)\s*#*\s*$/))){ flush(); const n=m[1].length; out.push(`<h${n+2} class="md-h${n}">${inl(m[2])}</h${n+2}>`); i++; continue; }
      if(hr(l)){ flush(); out.push('<hr class="md-hr">'); i++; continue; }
      if(/^ {0,3}>/.test(l)){ flush(); const q=[]; while(i<lines.length&&/^ {0,3}>/.test(lines[i])) q.push(lines[i++].replace(/^ {0,3}> ?/,'')); out.push(`<blockquote class="md-quote">${mdb(q.join('\n'),depth+1)}</blockquote>`); continue; }
      if(l.includes('|')&&i+1<lines.length&&cells(lines[i+1]).every(c=>/^:?-{3,}:?$/.test(c))&&cells(l).length===cells(lines[i+1]).length){
        flush(); const head=cells(l), aligns=cells(lines[i+1]).map(c=>c.startsWith(':')&&c.endsWith(':')?'center':c.endsWith(':')?'right':'left'); i+=2;
        const row=(cs,tag)=>'<tr>'+head.map((_,k)=>`<${tag} class="md-align-${aligns[k]}">${inl(cs[k]||'')}</${tag}>`).join('')+'</tr>', rows=[];
        while(i<lines.length&&lines[i].trim()&&lines[i].includes('|')) rows.push(row(cells(lines[i++]),'td'));
        out.push(`<div class="md-tw"><table class="md-t"><thead>${row(head,'th')}</thead><tbody>${rows.join('')}</tbody></table></div>`); continue;
      }
      if((m=l.match(li))){
        flush(); const indent=m[1].length, ordered=/\d/.test(m[2]), tag=ordered?'ol':'ul', items=[], start=ordered?parseInt(m[2],10):1;
        while(i<lines.length){
          const item=lines[i].match(li);
          if(!item||item[1].length!==indent||/\d/.test(item[2])!==ordered||hr(lines[i])) break;
          const content=[item[3]], pad=item[0].length-item[3].length; i++;
          while(i<lines.length){
            const next=lines[i], match=next.match(li);
            if(match&&match[1].length<=indent) break;
            if(!next.trim()){
              let k=i+1; while(k<lines.length&&!lines[k].trim()) k++;
              if(k===lines.length||lines[k].search(/\S/)<pad) break;
              content.push(''); i++; continue;
            }
            if(next.search(/\S/)<pad) break;
            content.push(next.slice(pad)); i++;
          }
          items.push(`<li>${mdb(content.join('\n'),depth+1)}</li>`);
          if(!lines[i]?.trim()&&lines[i+1]?.match(li)?.[1].length===indent) i++;
        }
        out.push(`<${tag} class="md-list"${ordered&&start!==1?` start="${start}"`:''}>${items.join('')}</${tag}>`); continue;
      }
      para.push(l); i++;
    }
    flush(); return out.join("");
  }
  // file links (board/filelinks.py, 14 Dec: on a phone the user couldn't open docs/design/remote-boards.md named in an
  // answer). every path in an answer (docs/x.md, board/drivers.py, C:/x/y.py, path:line) is marked here; the board says
  // which of them are files of that thread (POST /api/files/check), and only those become links. a tap opens the file in
  // the board's own reader (a dialog over the page: closing it leaves you on the same card or message)
  const FILE_RE=/(?<![\w.\/\\:@~#$%-])(?:[A-Za-z]:\/|\/|\.{1,2}[\\/])?(?:[\w@+~-][\w.@+~-]*[\\/])+[\w@+~-][\w.@+~-]*\.[A-Za-z0-9]{1,10}(?::\d{1,7}(?:[:-]\d{1,7})?|#L\d{1,7}(?:-L?\d{1,7})?)?(?![\w\\/])/g;
  const BARE_RE=/^[\w@+~-][\w.@+~-]*\.[A-Za-z][A-Za-z0-9]{0,9}(?::\d{1,7}(?:[:-]\d{1,7})?|#L\d{1,7}(?:-L?\d{1,7})?)?$/;
  const fspan=p=>`<span class="fpath" data-fpath="${p}">${p}</span>`;
  // in already-escaped html: text outside links and code blocks gets its paths marked; inside `inline code` a lone file
  // name (server.py) counts too. a path that is already a link (a C:\ path's "open" link) gets its mark on the link
  function fileMark(h){ let inA=0, inPre=0, inCode=0;
    // A bare Windows path is inert until discovery. Explicit Markdown links retain their destination.
    return String(h).replace(/<a href="#" class="loc" data-open="([^"]*)" title="[^"]*">([^<]*)<\/a>/g,
      (all,path,label)=>path===label?fspan(path):all).split(/(<[^>]*>)/).map(tok=>{
      if(tok.startsWith("<")){ const m=tok.match(/^<(\/?)(a|pre|code|span)\b/i); if(m){ const d=m[1]?-1:1, k=m[2].toLowerCase(); if(k==="a"||k==="span") inA+=d; else if(k==="pre") inPre+=d; else inCode+=d; } return tok; }
      if(!tok||inA>0||inPre>0) return tok;
      if(inCode>0&&(BARE_RE.test(tok.trim())||/^[A-Za-z]:[\\/][^<>]+[.][a-z0-9]+(:\d+)?$/i.test(tok.trim()))&&!/^\d/.test(tok.trim())) return tok.replace(tok.trim(),fspan(tok.trim()));
      return tok.replace(FILE_RE,m=>/^\.{1,2}\/?$/.test(m)?m:fspan(m)); }).join(""); }
  const fileKnown=new Map();       // "thread|path" -> {at, hit (the board's answer) or null}
  let fileAsking=false, fileTimer=null;
  const fileTid=el=>{ const s=el.closest("[data-tid]"); return s?s.dataset.tid:(typeof sel==="string"&&sel?sel:"ORCH"); };
  function fileApply(el,hit){ el.dataset.fok=hit?"1":"0"; if(!hit) return;
    el.classList.add("flink"); if(el.tagName!=="A"){ el.setAttribute("role","link"); el.tabIndex=0; }
    el.title="open "+hit.rel+(hit.line?" at line "+hit.line:"")+(hit.where&&hit.where!=="the thread's folder"?" ("+hit.where+")":""); }
  function fileHydrate(root=document){
    const want=new Map();
    (root||document).querySelectorAll("[data-fpath]:not([data-fok])").forEach(el=>{ const tid=fileTid(el), k=tid+"|"+el.dataset.fpath, kn=fileKnown.get(k);
      if(kn&&(kn.hit||Date.now()-kn.at<60000)) return fileApply(el,kn.hit);
      if(!want.has(tid)) want.set(tid,new Set()); want.get(tid).add(el.dataset.fpath); });
    return want; }
  async function fileScan(){ fileTimer=null;
    const want=fileHydrate(document);
    if(!want.size||fileAsking) return;
    fileAsking=true;
    try{ for(const [tid,ps] of want){ const paths=[...ps].slice(0,200);
        let j; try{ j=await post("/api/files/check",{thread:tid,paths}); }catch(e){ j={found:{}}; }   // an older board: no links
        paths.forEach(p=>fileKnown.set(tid+"|"+p,{at:Date.now(),hit:(j.found||{})[p]||null})); } }
    finally{ fileAsking=false; }
    if(fileHydrate(document).size) fileSoon(); }
  const fileSoon=()=>{ if(!fileTimer) fileTimer=setTimeout(fileScan,60); };
  if(typeof MutationObserver!=="undefined") new MutationObserver(fileSoon).observe(document.documentElement,{childList:true,subtree:true});
  // the reader: markdown drawn (headings, lists, quotes, tables, code), any other text as numbered lines with the named
  // line in view. ✕ (or the phone's back) closes it
  function mdFile(src){
    // Only generate structural tags. No URLs, images, HTML or board actions from documents.
    const inl=text=>esc(text).replace(/\*\*([^*]+)\*\*/g,"<strong>$1</strong>").replace(/`([^`]+)`/g,"<code>$1</code>");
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
      if(/^\s*>/.test(l)){ flush(); const q=[]; while(i<lines.length&&/^\s*>/.test(lines[i])) q.push(lines[i++].replace(/^\s*>\s?/,"")); out.push(`<blockquote>${inl(q.join("\n"))}</blockquote>`); continue; }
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
  function fileLines(text,line){ return `<div class="fv-text">${String(text).split(/\r?\n/).map((l,k)=>`<div class="fv-l${k+1===line?" fv-hit":""}" data-n="${k+1}"><span class="fv-n">${k+1}</span><span class="fv-t">${esc(l)||" "}</span></div>`).join("")}</div>`; }
  let fileOpen=null, fileBacking=false, fileBackTimer=null, fileSeq=0; const fileBackDone=[];
  function fileBackFinish(){ clearTimeout(fileBackTimer); fileBackTimer=null; fileBacking=false; fileBackDone.splice(0).forEach(f=>f()); }
  function fileDlg(){ let d=$("fv"); if(d) return d;
    d=document.createElement("dialog"); d.id="fv"; d.className="fv"; d.setAttribute("aria-labelledby","fv-h");
    d.innerHTML=`<div class="fv-head"><button class="fv-btn fv-x" id="fv-x" aria-label="back" title="back to where you were">‹ back</button><div class="fv-tl"><strong id="fv-h"></strong><span class="fv-where" id="fv-where"></span></div><button class="fv-btn fv-mode" id="fv-mode" hidden></button></div><div class="fv-body" id="fv-body" tabindex="0"></div>`;
    document.body.appendChild(d);
    d.addEventListener("cancel",e=>{ e.preventDefault(); fileClose(); });
    $("fv-x").addEventListener("click",()=>fileClose());
    $("fv-mode").addEventListener("click",()=>{ if(fileOpen){ fileOpen.raw=!fileOpen.raw; fileDraw(); } });
    // the phone's back closes the reader; the back the reader itself took on ✕ is only waited for (fileBacking)
    window.addEventListener("popstate",()=>{ if(fileBacking){ fileBackFinish(); return; }
      if(fileOpen&&!(history.state&&history.state.fv)) fileClose(true); });
    return d; }
  function fileDraw(){ const f=fileOpen, d=fileDlg(), body=$("fv-body"), j=f.j;
    $("fv-h").textContent=j.rel; $("fv-where").textContent=j.where+(j.revision?" · "+(j.where.includes(" on ")?j.revision.slice(0,10):dt(new Date(Number(j.revision)/1e6).toISOString())):"")+(j.line?" · line "+j.line:"")+(j.cut?" · only the first 1 MB":"");
    const md=j.kind==="markdown"; $("fv-mode").hidden=!md; $("fv-mode").textContent=f.raw?"rendered":"as text";
    body.innerHTML=md&&!f.raw?`<div class="fv-md">${mdFile(j.text)}</div>`:fileLines(j.text,j.line);
    if(!d.open) d.showModal();
    body.scrollTop=0; const hit=body.querySelector(".fv-hit"); if(hit) hit.scrollIntoView({block:"center"});
  }
  async function fileShow(tid,path,from){
    const seq=++fileSeq;
    let j; try{ const r=await fetchWithin("/api/file?thread="+encodeURIComponent(tid)+"&path="+encodeURIComponent(path),{cache:"no-store"},30000);
      j=await r.json().catch(()=>({})); if(!r.ok) throw new Error(j.error||"couldn't open it"); }
    catch(e){ if(seq===fileSeq) status(e.message,true); return; }
    if(seq!==fileSeq) return;
    if(fileBacking) await new Promise(ok=>{ fileBackDone.push(ok); setTimeout(ok,600); });   // the last close's back first
    if(seq!==fileSeq) return;
    const d=fileDlg(), again=!!fileOpen; d.dataset.tid=tid;
    const fromPath=again?fileOpen.fromPath:(from&&from.dataset?from.dataset.fpath:"");
    fileOpen={j, raw:j.kind==="markdown"&&!!j.line, from:again?fileOpen.from:from, tid:again?fileOpen.tid:tid, fromPath};
    if(!again){ try{ history.pushState({...(history.state||{}),fv:1},""); }catch(e){} }
    fileDraw(); }
  function fileClose(popped){ ++fileSeq; const d=$("fv"); if(!fileOpen) return; const {from,tid,fromPath}=fileOpen; fileOpen=null;
    if(d&&d.open) d.close();
    if(!popped&&history.state&&history.state.fv){ try{ fileBacking=true; clearTimeout(fileBackTimer); fileBackTimer=setTimeout(fileBackFinish,600); history.back(); }catch(e){ fileBackFinish(); } }
    const target=from&&from.isConnected?from:(fromPath&&[...document.querySelectorAll('[data-fpath][data-fok="1"]')].find(el=>el.dataset.fpath===fromPath&&fileTid(el)===tid&&el.getClientRects().length));
    if(target) try{ target.focus({preventScroll:true}); }catch(e){} }
  const fileHit=e=>{ const el=e.target.closest&&e.target.closest('[data-fpath][data-fok="1"]'); if(!el) return;
    e.preventDefault(); e.stopPropagation(); fileShow(fileTid(el),el.dataset.fpath,el); };
  document.addEventListener("click",fileHit,true);
  document.addEventListener("keydown",e=>{ if(e.key==="Enter"&&e.target.matches&&e.target.matches('span[data-fpath][data-fok="1"]')) fileHit(e); },true);
  function since(ms){ if(ms==null||isNaN(ms)) return "—"; const s=Math.max(0,Math.round((Date.now()-ms)/1000)); if(s<30) return "just now"; if(s<60) return s+" s ago"; const m=Math.round(s/60); if(m<60) return m+" min ago"; return Math.round(m/60)+" h ago"; }
  // one local clock for every time on the page: 24-hour, never AM/PM or 24:00; a missing or invalid time shows nothing
  const hm=iso=>{try{ if(!iso) return ""; const d=new Date(iso); if(isNaN(d)) return ""; return String(d.getHours()).padStart(2,"0")+":"+String(d.getMinutes()).padStart(2,"0"); }catch(e){return ""}};
  // a message header's time: local date and 24-hour time, e.g. "20 Dec 2026 · 06:18"
  const dt=iso=>{try{ if(!iso) return ""; const d=new Date(iso); if(isNaN(d)) return "";
    const p={}; new Intl.DateTimeFormat([], {day:"numeric",month:"short",year:"numeric"}).formatToParts(d).forEach(x=>{p[x.type]=x.value;});
    return `${p.day} ${p.month} ${p.year} · ${hm(iso)}`; }catch(e){return ""}};
  const whenSuffix=iso=>{ const x=dt(iso); return x?" · "+x:""; };
  const nothing=v=>!v||/^(nothing|none|-)\.?$/i.test(v.trim());
  // the orchestrator is deciding the thread (or its row still says so): working, never a question for the user
  const DECIDING_NOTE="the orchestrator is deciding this…";
  const deciding=t=>!!t&&(!!t.deciding||(t.needs||"")===DECIDING_NOTE);
  // an "OPTION: none" line is no button: an option whose label or text is none, nothing, n/a or empty is never shown
  const junkOpt=o=>!o||[o.label,o.text||o.label].some(v=>/^\s*[("'\[]?\s*(?:none|nothing|n\/?a|empty|-+)?\s*[)"'\]]?\s*\.?\s*$/i.test(String(v??"")));
  // a complete thread gets the board's own "accept as done": an agent's or engine's button that only closes the thread
  // ("Accept as done", "Close thread", "Move to done") would be the same click twice, so it is not drawn then
  const closeOpt=o=>!!o&&/^(accept( it| this( thread)?| the thread)? as (done|complete[d]?|finished)|close( it| this( thread)?| the thread| thread)|move( it| this( thread)?| the thread)? to done|mark( it| this( thread)?| the thread)?( as)? (done|complete[d]?)|done)$/i.test(String(o.label||"").replace(/[\s.!]+$/,"").replace(/\s+/g," ").trim());
  // while a cloud task's question waits (cloudAsks), the board's own "continue" and "where did you stop?" would only
  // queue its words behind the question, and the server refuses the hold's "continue here": only the user's written
  // answer goes on there, and it lifts a hold as well
  const recoverOpt=o=>!!o&&(o.label==="continue"||o.label==="where did you stop?"||o.label==="continue here");
  const dropOpt=(t,o)=>junkOpt(o)||(!!t&&!!t.complete&&closeOpt(o))||(cloudAsks(t)&&recoverOpt(o));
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
  const decWords=d=>d.kind==="park-returned" ? "not put aside: no ground" : (d.handoff||d.words==="with the orchestrator") ? "with the orchestrator" : d.kind==="park"||d.words==="parked" ? "asks you" : (d.words||d.kind);
  const shortWhy=(r,n=120)=>{ r=String(r||"").replace(/\s+/g," ").trim(); if(r.length<=n) return r; const s=r.slice(0,n), e=Math.max(s.lastIndexOf(". "),s.lastIndexOf("; ")), sp=s.lastIndexOf(" ");
    return s.slice(0, e>=40 ? e+1 : sp>=40 ? sp : n).trim()+"…"; };
  function decLine(t){ const d=t.lastDecision; if(!d||isOrch(t)) return "";
    if(openWhy.has(t.id)&&openWhy.get(t.id)!==decKey(d)){ openWhy.delete(t.id); moreWhy.delete(t.id); }
    const open=openWhy.has(t.id)&&!!d.reason, full=String(d.reason||"").replace(/\s+/g," ").trim(), s=shortWhy(full), all=moreWhy.has(t.id);
    return `<div class="row-dec clamp">orchestrator: ${esc(decWords(d))}${d.short?" · "+esc(d.short):""}${d.reason?`<button class="why" data-why="${esc(t.id)}" data-dec="${esc(decKey(d))}" aria-expanded="${open}">why</button>`:""}</div>`
      + (open?`<div class="row-dec-why">${esc(all?full:s)}${s!==full?` <button class="why" data-why-more="${esc(t.id)}" aria-expanded="${all}">${all?"less":"more"}</button>`:""}</div>`:""); }
  // "always" on a card: a card the policy names a kind of step for allows that kind for good (its words in
  // p.policy.always); a card without one allows its tool. Either here only, or in every thread. A card for a file that
  // holds keys has no "always": it is asked every time
  function alwaysBtns(p,d){ const pol=p.policy||{}, kinds=pol.always, named=(pol.classes||[]).length;
    if(named&&!kinds) return "";
    const what=kinds?"always allow "+kinds:d.always;
    return `<button class="button" data-perm="${esc(p.id)}" data-allow="1" data-always="1" title="${esc(what)} in this thread">${esc(what)} here</button>`
      +`<button class="button" data-perm="${esc(p.id)}" data-allow="1" data-always="1" data-scope="all" title="${esc(what)} in every thread">… in every thread</button>`; }
  // applyPush replaces changed collections. Reuse each index until its source changes.
  function waitingPerms(tid){
    if(waitingPerms.source!==S.permissions){
      const by=new Map(), deciding=new Set();
      for(const p of S.permissions){
        if(p.state==="deciding") deciding.add(p.thread);
        if(p.state!=="waiting") continue;
        if(!by.has(p.thread)) by.set(p.thread,[]);
        by.get(p.thread).push(p);
      }
      Object.assign(waitingPerms,{source:S.permissions,by,deciding});
    }
    return waitingPerms.by.get(tid)||[];
  }
  // why a step comes to you: the policy's own words for it (p.policy.why), shown on its card above the buttons
  const permWhy=p=>String(((p||{}).policy||{}).why||"").trim();
  // a step the orchestrator is still deciding (state "deciding") is no card: the thread only says that it is being checked
  const checking=tid=>{ waitingPerms(tid); return waitingPerms.deciding.has(tid); };
  // your standing no (t.refused, by: "your no"): the server still refuses such a step by itself until you write to the
  // thread, but the page draws no note for it (11 Dec: "your no stands: <command>…" under answers read as nonsense)
  // a request answered without you, in a thread's history: a step whose card nobody answered in time (by: "no answer").
  // it was not run, and its thread asks for it again. it is said under the message it was tried in (the latest one sent
  // or started before it): one quiet line per step, with how often it was tried and when last
  const permBy=p=>(p||{}).by==="your no" ? "refused by your earlier no" : (p||{}).by==="no answer" ? "no answer on its card in time, not run" : "";
  // a message the board itself sent to a thread, in a few words: a review request (also one a review button sent) and
  // the must-fix items a review found. the conversation shows it as one muted "board" line, never as "you" (11 Dec)
  const boardSent=m=>!m ? "" : m.review ? `asked for an independent ${m.review} review`
    : m.by_orch&&m.orch_kind==="review-fix" ? `passed on the ${m.orch_reason||"must-fix items of a review"}`
    : m.by_orch&&m.orch_kind==="events" ? `news from ${newsFrom(m).join(", ")||"the threads"}`
    : m.by_orch&&m.orch_kind==="review-round" ? `review round: ${newsFrom(m).join(", ")||"the threads"} need attention`
    : m.by_orch&&m.orch_kind==="ci-watch" ? `CI watch: red ${newsFrom(m).length?`for ${newsFrom(m).join(", ")}`:"main or pull requests"}` : "";
  // the threads a board-events message is about, in order (11 Dec: an answer to them didn't say which thread it was from)
  const newsFrom=m=>[...new Set(String((m||{}).text||"").match(/\bT\d+\b/g)||[])];
  function principalLabel(p){
    if(p==="user") return "you";
    if(p==="decision-engine") return "decision engine";
    if(p==="orchestrator"||p==="board") return p;
    if(/^thread:T\d+$/.test(p)) return p.slice(7)+" (note)";
    if(/^supervisor:.+/.test(p)) return "Supervisor ("+p.slice(11)+")";
    if(/^agent:.+/.test(p)) return p==="agent:unknown"?"agent":"agent ("+p.slice(6)+")";
    return "unknown sender";
  }
  const sender=m=>principalLabel(m.principal);
  // a held step the orchestrator or a supervisor approved in its own name (never the user's yes): who approved it
  const heldApprovedLine=m=>m.heldApproved&&m.heldApproved.by?`<div class="orch-why held-approved">approved the held step in its own name: ${esc(m.heldApproved.by==="ORCH"?"orchestrator":principalLabel(m.heldApproved.by))}${(m.heldApproved.classes||[]).length?" · "+esc(m.heldApproved.classes.join(", ")):""}</div>`:"";
  // who wrote an answer: the orchestrator in its own chat (and what it answered, when that was the threads' news)
  const answerBy=(t,m)=>!isOrch(t) ? (m.answerPrincipal?principalLabel(m.answerPrincipal):"agent") : m.orch_kind==="events"&&newsFrom(m).length ? `orchestrator · on news from ${newsFrom(m).join(", ")}`
    : m.orch_kind==="review-round"&&newsFrom(m).length ? `orchestrator · review round of ${newsFrom(m).join(", ")}`
    : m.orch_kind==="ci-watch" ? "orchestrator · on the CI watch" : "orchestrator";
  const permOwner=(p,msgs)=>{ let o=""; for(const m of msgs) if(m.state!=="queued"&&(m.startedAt||m.at||"")<=(p.at||"")) o=m.id; return o; };
  const byLines=ps=>{ const g=new Map();
    (ps||[]).forEach(p=>{ const d=describe(p), k=String(d.detail||d.what).replace(/\s+/g," ").trim(), x=g.get(k)||{by:permBy(p),n:0,at:""}; x.n++; if((p.at||"")>x.at) x.at=p.at; g.set(k,x); });
    return [...g].map(([step,x])=>`<span class="perm-by">${esc(x.by)}${x.n>1?` ${x.n}×`:""}${x.at?` · ${x.n>1?"last ":""}${esc(hm(x.at))}`:""}: <code>${esc(clip(step,160))}</code></span>`).join(""); };

  // a row's action buttons: permission answers first, otherwise the thread's own next-step buttons, sent straight to it
  function rowActs(t,perms,tab=t.tab||t.status){ perms=perms||waitingPerms(t.id);
    const onBoard = t.driver==="board";
    // action: permission answers first, otherwise the next-step buttons from the last answer, sent straight to this thread
    // action: there is always something for you to confirm
    const rowOff = rowHide(t);   // the orchestrator's row: no button its latest answer closed or a thread's row asks
    // a button already sent (or on its way) says so and can't be sent twice, here as in the chat (optMark)
    const optBtns = (t.options||[]).map((o,i)=>{ if(dropOpt(t,o)||rowOff.has(i)) return ""; const mk=optMark(t.id,o.text||o.label);
      return `<button class="act${o.rec&&!t.complete&&!mk?" primary":""}${o.review?" review":""}${mk?" sent":""}" data-act-opt="${i}" data-thread="${esc(t.id)}" title="${esc(o.text||o.label)}"${(onBoard||o.deep_link)&&!mk?"":" disabled"}>${mk?esc(mk)+" ":""}${esc(o.label)}${o.grants&&o.grants.length?` <span class="grants">· ${esc(o.grants.join(", "))}</span>`:""}</button>`; }).join("");
    const doneBtn = `<button class="act${t.complete?" primary accept-button":""}" data-act-status="done" data-thread="${esc(t.id)}" title="${t.complete?"the goal is reached; accept it (the other buttons are optional extras)":"close this thread"}">${t.complete?"accept":"move to done"}</button>`;
    const acts = perms.length
      ? `<button class="act primary" data-act-perm="${esc(perms[0].id)}" data-allow="1">allow</button><button class="act" data-act-perm="${esc(perms[0].id)}" data-allow="0">deny</button>`
      : t.run==="running" ? (stopping(t.id) ? `<span class="number">stopping…</span>` : `<button class="act" data-act-stop="${esc(t.id)}">stop</button>`)
      : deciding(t) ? `<span class="number">orchestrator deciding…</span>`
      : summarizing(t) ? `<span class="number">summarizing…</span>`
      : tab==="done" ? `<button class="act" data-act-status="need" data-thread="${esc(t.id)}">reopen</button>`
      : tab==="working" ? `<span class="number">working</span>`
      : tab==="waiting"&&t.waitingProbe ? `<span class="number">waiting for probe ${esc(t.waitingProbe)}</span>`
      : tab==="waiting"&&waitFixed(t) ? `<span class="number">${t.waitingReview?"waiting for its review":t.waitingWinVerify?"waiting for Windows verification":"in the merge queue"}</span>`
      : t.federationHeld&&t.status!=="done"&&onBoard&&!isOrch(t) ? `<button class="act primary" data-act-fed="${esc(t.id)}" title="run the message another board sent on this machine">run it here</button>`
      : isOrch(t) ? optBtns
      : (tab==="need"&&t.complete ? doneBtn+optBtns : optBtns || (cloudAsks(t) ? `<span class="number">waits for your written answer</span>`
        : onBoard&&!t.startWhen&&!t.held&&(tab!=="waiting"||(!onHold(t)&&!t.complete)) ? `<button class="act${parked(t)?"":" primary"}" data-act-cont="${esc(t.id)}">continue</button>` : ""));
    // a row also offers "decide again", quietly, after its own buttons, exactly where the server takes the thread
    // (redecidable); a waiting row keeps its question's buttons (a snooze or a wait never hides them), and only
    // "accept" belongs to "needs you" alone
    return {acts,again:redecidable(t)?againBtn(t.id):""}; }
  // a master board's nodes (board/federation.py): their threads, read-only, each tagged with the board it runs on and
  // how old this board's copy of it is; nothing here starts, answers or moves them
  const fleetTab=st=>st==="done"?"done":st==="working"||st==="running"?"working":st==="paused"?"paused":"need";
  const ageText=s=>s==null?"never mirrored":s<60?`mirror ${Math.round(s)} s old`:s<3600?`mirror ${Math.round(s/60)} min old`:`mirror ${Math.round(s/3600)} h old`;
  function fleetRows(){ if(fleet.role!=="master"&&fleet.role!=="hybrid") return "";
    return fleet.threads.filter(r=>filter==="all"||fleetTab(r.status)===filter).map(r=>{ const tab=fleetTab(r.status);
      return `<tr data-remote="${esc(r.board+"/"+r.thread)}" tabindex="0">
      <td><div class="row-id">${esc(r.thread)}</div></td>
      <td><div class="row-name" title="${esc(r.title)}">${esc(r.title||r.thread)}</div><div class="row-meta"><span class="pill ${esc(tab)}">${esc(LABEL[tab])}</span><span class="row-where" data-place="${esc(r.board)}" title="${esc(`runs on board ${r.board}; this board last copied its threads ${r.mirrored_at||"never"}`)}">on ${esc(r.board)} · ${esc(ageText(r.mirror_age_s))}</span></div><div class="row-now clamp">read-only here: open board ${esc(r.board)} to work in it</div></td>
      <td>${r.needs&&!nothing(r.needs)?`<div class="row-wait clamp"><b>${tab==="need"?"you":"next"}</b> ${esc(r.needs)}</div>`:"—"}</td>
      <td>—</td>
      <td><span class="number">${r.updated_at?esc(since(Date.parse(r.updated_at))):""}</span></td></tr>`; }).join(""); }
  function fleetOptions(){ const box=$("nt-runs"); if(!box) return;
    box.querySelectorAll("option[data-node]").forEach(o=>o.remove());
    if(fleet.role!=="master"&&fleet.role!=="hybrid") return;
    fleet.nodes.forEach(n=>{ if(n.self) return; const o=document.createElement("option"); o.value="board:"+n.board; o.dataset.node=n.board;
      o.textContent=`board ${n.board} · its cloud`+(n.healthy?"":" (not reached yet)"); box.appendChild(o); }); }
  let fleetAvailable=false;
  async function loadFleet(){ try{ const r=await fetchWithin("/api/fleet/threads",{cache:"no-store"},5000); if(!r.ok) throw Error();
      const was=JSON.stringify(fleet); fleet=await r.json();
      fleetAvailable=true;
      refreshPeers();
       if(JSON.stringify(fleet)!==was){ fleetOptions(); renderTable(); if(typeof fcRender==="function") fcRender(); } }catch(_){ fleetAvailable=false; refreshPeers(); } }
  function renderTable(){ const _y=window.scrollY, _tc=document.querySelector(".table-container"), _ty=_tc?_tc.scrollTop:0, _tx=_tc?_tc.scrollLeft:0; try{ renderTable0(); } finally { if(_tc){ _tc.scrollTop=_ty; _tc.scrollLeft=_tx; } if(Math.abs(window.scrollY-_y)>1) window.scrollTo(window.scrollX,_y); } }
  function renderTable0(){
    const c={need:0,working:0,paused:0,waiting:0,done:0};
    threads.filter(t=>!isOrch(t)).forEach(t=>{ const k=tabOf(t); c[k]=(c[k]||0)+1; });
    const tc=S.tabCounts;
    const lazyDone=!!(tc&&!loadedTabs.has("done")&&!loadedTabs.has("all"));
    $("n-need").textContent=c.need||0; $("n-working").textContent=c.working||0; $("n-paused").textContent=c.paused||0; $("n-waiting").textContent=c.waiting||0;
    $("n-done").textContent=lazyDone?(tc.done||0):(c.done||0);
    $("n-all").textContent=lazyDone?(tc.all||0):threads.filter(t=>!isOrch(t)).length;
    syncPrimaryAction();
    syncWaitingBar();
    renderFilterBar();
    document.querySelectorAll(".toolbar .threads-tabs .tab").forEach(b=>b.setAttribute("aria-selected",String(b.dataset.f===filter)));
    renderBoards();
    const tn=$("tab-note"); if(tn){ tn.textContent=TAB_NOTE[filter]||""; tn.hidden=!TAB_NOTE[filter]; }
    // snoozed threads stay in their tab but sink to the bottom, dimmed, and don't count as "needs you"
    const shown=visibleThreads();
    if(!threads.length) return;
    if((filter==="done"||filter==="all")&&tc&&!loadedTabs.has("all")&&!loadedTabs.has(filter)&&loadingTab===filter){
      $("rows").innerHTML='<tr><td colspan="5"><div class="empty"><strong>loading…</strong><p>reading archived threads from the store.</p></div></td></tr>'; $("rows")._h=null; return;
    }
    const remote=fleetRows();
    if(!shown.length&&!remote){ $("rows").innerHTML=`<tr><td colspan="5"><div class="empty"><strong>nothing here</strong><p>${tagFilter||repoFilter||searchQ.trim()?"no thread matches this search or filter in this tab.":"no thread is in this state right now."}</p></div></td></tr>`; $("rows")._h=null; return; }
    const html=groupRows(shown).map(t=>{
      if(t.head) return batchHead(t.head);
      const perms=waitingPerms(t.id);
      const d0 = perms.length ? describe(perms[0]) : null;
      const tab=tabOf(t);
      const you = perms.length ? d0.what : ((tab!=="need"&&!(tab==="waiting"&&snoozed(t)&&!t.complete))||nothing(t.needs)||deciding(t)||summarizing(t)||(t.startWhen&&t.startWhen.blocked)?"":t.needs);   // a blocked start says so on its own line   // not "you" when done, working, paused or waiting (a wait's own note is no question; a snoozed question still shows), or while the orchestrator decides or the answer is summarized
      const next=you||(t.status==="done"?"":t.startWhen?.blocked||t.waitFor?.text||t.slotWait?.text||t.startWhen?.text||
        (parked(t)&&parkOwn(t))||(t.left&&!nothing(t.left)?t.left:""));
      const youWhy = perms.length ? permWhy(perms[0]) : "";   // why this step is yours to decide
      const withOrch = !isOrch(t) && t.run!=="running" && t.status!=="done" && (!!t.handoff || (t.parked && t.parked.on==="orchestrator"));
      const nowRaw = (t.done||t.now||"");
      const nowText = perms.length ? "waiting for your answer on the step below" : t.run==="running" ? (!perms.length&&checking(t.id) ? "the orchestrator is checking a step…" : "working now…") : (withOrch && /press play to continue/i.test(nowRaw) ? "handed to the orchestrator for review" : nowRaw);
      const {acts,again}=rowActs(t,perms,tab);
      const act = lastAct[t.id];
      const zz = snoozed(t), hold = onHold(t), ws = waitStart(t);
      const dTitle = displayTitle(t);
      return `<tr data-t="${esc(t.id)}" class="${isOrch(t)?"orch":""}${t.isBatchMember?" in-batch":""}${t.isBatchLast?" in-batch-last":""}${zz?" snoozed":""}${t.pinned?" pinned":""}" tabindex="0">
      <td><div class="row-id">${esc(t.displayId||t.id)}</div>${rowIcons(t)}</td>
      <td><div class="row-name" title="${esc(dTitle)}">${esc(dTitle)}</div><div class="row-meta">${tab==="paused"&&hold&&!busy(t)?`<span class="pill paused">${holdWho(t)}</span>`:tab==="waiting"?`<span class="pill parked">${withOrch?"with orchestrator":t.slotWait?"waiting for slot":waitsQuietly(t)?"waiting to start":"waiting"}</span>`:`<span class="pill ${esc(tab)}">${esc(tab==="need"&&t.complete&&!perms.length?"complete · accept":LABEL[tab])}</span>`}${t.kind==="probe"?`<span class="pill probe" title="${esc(t.probeQuestion||"")}">probe for ${esc(t.spawned_by||"?")}</span>`:""}${t.whereShort?`<button type="button" class="row-where" data-repo-filter="${esc(t.whereShort)}" aria-pressed="${repoFilter===t.whereShort}" title="${esc((t.where||t.cwd||"")+" · click to show only this repository")}">${esc(t.whereShort)}</button>`:""}${tagPills(t)}${engineTag(t)}</div><div class="row-now clamp">${esc(nowText)}</div>${decLine(t)}${next?`<div class="row-next-mobile"><b>${you?"you":"next"}</b> ${esc(clip(next,100))}</div>`:""}</td>
      <td>${movedLine(t)}${reviewLine(t)}${followLine(t)}${(t.waitFor&&t.status!=="done")?`<div class="row-snooze">waits for: ${esc(t.waitFor.text||"")}</div>`:""}${(t.slotWait&&tab==="waiting")?`<div class="row-snooze">${esc(t.slotWait.text||"waits for a free local slot")}</div>`:""}${ws?(t.startWhen.blocked?`<div class="row-wait clamp"><b>blocked</b> ${esc(t.startWhen.blocked)}</div><div class="row-why clamp">was waiting to start: ${esc(t.startWhen.text||"")}</div>`:`<div class="row-snooze">waiting to start: ${esc(t.startWhen.text||"")}</div>`):""}${hold?holdLine(t):""}${zz?`<div class="row-dim clamp"><b>snoozed</b> until ${esc(untilText(t.snoozeUntil))} · back in its tab then</div>`:""}${you?`<div class="row-wait clamp"><b>you</b> ${esc(you)}</div>`:""}${youWhy?`<div class="row-why clamp">${esc(youWhy)}</div>`:""}${parked(t)&&!you?parkLine(t):""}${(t.left&&!nothing(t.left))?`<div class="row-miss clamp"><b>left</b> ${esc(t.left)}</div>`:""}${(!you&&!hold&&!ws&&!t.slotWait&&!parked(t)&&!reviewLine(t)&&(!t.left||nothing(t.left)))?"—":""}</td>
      <td>${acts||again?`<div class="acts">${acts}${again}</div>`:"—"}</td>
      <td><span class="number">${act?esc(since(act)):""}</span></td></tr>`;}).join("")+remote;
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

  let groupBatches=(()=>{ try{ return localStorage.getItem("groupBatches")==="1"; }catch(e){ return false; } })();
  function syncGroupButton(){
    const button=$("group-batches");
    button.setAttribute("aria-pressed",String(groupBatches));
    button.classList.toggle("on",groupBatches);
  }
  syncGroupButton();
  $("group-batches").addEventListener("click",()=>{
    groupBatches=!groupBatches;
    try{ localStorage.setItem("groupBatches",groupBatches?"1":"0"); }catch(e){}
    syncGroupButton();
    renderTable(); scrRender(true);
  });

  const batchMembers=bid=>{
    if(batchMembers.source!==S.threads){
      const by=new Map();
      for(const t of Object.values(S.threads)){
        if(!t.batch||isOrch(t)||t.kind==="probe") continue;
        if(!by.has(t.batch)) by.set(t.batch,[]);
        by.get(t.batch).push(t);
      }
      Object.assign(batchMembers,{source:S.threads,by});
    }
    return batchMembers.by.get(bid)||[];
  };
  // the batch a row is grouped under ("" for none): a batch needs a known record and two threads; a probe goes with its parent
  const batchOf=t=>{ if(!t) return ""; if(t.kind==="probe") return t.spawned_by&&S.threads[t.spawned_by]?batchOf(S.threads[t.spawned_by]):"";
    return t.batch&&S.batches&&S.batches[t.batch]&&batchMembers(t.batch).length>1?t.batch:""; };
  function batchProgress(bid){ const c={n:0,done:0,accept:0,working:0,paused:0,need:0,wait:0};
    batchMembers(bid).forEach(t=>{ const tab=tabOf(t); c.n++;
      if(tab==="need"&&t.complete&&!waitingPerms(t.id).length) c.accept++;
      else if(tab==="waiting") c.wait++; else c[tab]++; });
    return c; }
  function batchLine(bid){ const p=batchProgress(bid);
    return [`${p.done} of ${p.n} done`, p.accept?`${p.accept} to accept`:"", p.working?`${p.working} working`:"",
            p.paused?`${p.paused} paused`:"", p.need?`${p.need} needs you`:"", p.wait?`${p.wait} waiting`:""].filter(Boolean).join(" · "); }
  const batchFold=(()=>{ try{ return JSON.parse(localStorage.getItem("batchFold")||"{}")||{}; }catch(e){ return {}; } })();
  const folded=bid=>{ if(bid in batchFold) return !!batchFold[bid]; const p=batchProgress(bid); return p.n>0&&p.done===p.n; };
  function foldBatch(bid){ batchFold[bid]=!folded(bid); try{ localStorage.setItem("batchFold",JSON.stringify(batchFold)); }catch(e){} }
  function groupRows(list){
    if(!groupBatches) return list;
    // Reserve each batch's place at its first visible thread, keeping the tab's order within it.
    const out=[], groups=new Map();
    for(const t of list){
      const bid=batchOf(t);
      if(!bid){ out.push(t); continue; }
      if(!groups.has(bid)){
        const members=folded(bid)?null:[];
        groups.set(bid,members);
        out.push({head:bid});
        if(members) out.push(members);
      }
      groups.get(bid)?.push({...t,isBatchMember:true});
    }
    for(const members of groups.values()) if(members) members[members.length-1].isBatchLast=true;
    return out.flat();
  }
  function batchHead(bid){ const b=(S.batches||{})[bid]||{}, open=!folded(bid);
    return `<tr class="batch-head" data-batch="${esc(bid)}"><td colspan="5"><button class="batch-toggle" data-batch-toggle="${esc(bid)}" aria-expanded="${open}" title="${open?"fold":"show"} this topic's threads"><span class="batch-caret" aria-hidden="true">${open?"▾":"▸"}</span><span class="batch-topic">${esc(b.topic||"batch "+bid)}</span><span class="batch-prog">${esc(batchLine(bid))}</span></button></td></tr>`; }

  // the table's list. a snoozed thread that needs you sits at the bottom of "waiting" until the snooze ends
  // the latest answer still waits for its summary (stopped and failed runs get none; a failed summary ends the wait)
  // the summary times out after 3 minutes; an answer older than 4 minutes without one waits no longer (a failure may not reach the page)
  const sumWait=m=>m.state==="answered"&&m.summary==null&&!m.summaryError&&(!m.answeredAt||Date.now()-Date.parse(m.answeredAt)<=240000);
  // the board's own review placeholders and "compacted" lines never get a summary: no "summary coming" for them
  const summarizing=t=>{ for(let i=S.messages.length-1;i>=0;i--){ const m=S.messages[i]; if(m.thread===t.id&&m.answer&&m.state!=="deleted"&&!m.compact&&!(m.review&&!m.title)) return sumWait(m); } return false; };
  // running, deciding or summarizing: the thread is working, whatever its status says
  // Idle waits belong to waiting; only active or runnable queued work counts as working.
  // a permission card waiting for you: the thread stands still until you answer, so it needs you, run or not
  const cloudBlocked=t=>/^Cloud (launch interrupted: no session ID|request (unresolved:|already collected\/retired))/.test(String((t&&t.needs)||""));
  const busy=t=>!waitingPerms(t.id).length&&(t.run==="running"||deciding(t)||summarizing(t)||S.messages.some(m=>m.thread===t.id&&["running","steering","intake",...(t.status!=="done"&&!t.startWhen&&!t.waitFor&&!onHold(t)&&!t.held&&!t.slotWait&&!t.limit&&!t.localWorktreePending&&!t.cloudPaused&&!cloudBlocked(t)?["queued"]:[])].includes(m.state)&&!(m.federationHeld&&!m.federationReleasedBy)));
  // a message that waits or runs (or waits to start): it counts as sent until it is answered
  const ACTIVE_ST=["queued","running","steering","pending","held","intake"];
  // a thread's messages the board hasn't answered yet: those after its latest answer, and every one still waiting or
  // running. the same rule as the server's refusal of a repeat (board/payload.py, repeat)
  const sinceAnswer=(tid,msgs)=>{ const ms=(msgs||S.messages).filter(m=>m.thread===tid&&m.state!=="deleted"), a=ms.map(m=>!!m.answer).lastIndexOf(true);
    return ms.filter((m,i)=>i>a||ACTIVE_ST.includes(m.state)); };
  // what a button whose text went to the thread says on itself: on its way, waiting in the queue, running, or sent.
  // the row, the chat and the cards all say it the same way, and none sends it twice (11 Dec: the same button was grey
  // in the chat and live in the row, and the row's click was refused with only a small line)
  const optSent=(tid,text,msgs)=>{ const x=String(text||"").trim(), m=sinceAnswer(tid,msgs).find(m=>String(m.text||"").trim()===x);
    return !m ? "" : m.state==="queued"||m.state==="pending"||m.state==="held" ? "queued ✓" : m.state==="running"||m.state==="steering"||m.state==="intake" ? "running ✓" : "sent ✓"; };
  const optKey=(tid,text)=>tid+"\n"+String(text||"").trim();
  const optOnWay=new Map();   // optKey -> when its request went out, until the board answered it
  const optMark=(tid,text,msgs)=>optOnWay.has(optKey(tid,text)) ? "sending…" : optSent(tid,text,msgs);
  // a stop asked for: the row says "stopping…" until the run has ended (a runner ends its turn softly: up to 20 s)
  const stopAsked=new Map();
  const markStopping=tid=>{ const t=S.threads[tid]||{}; stopAsked.set(tid,{at:Date.now(),runId:String(t.runId||"")}); };
  const stopping=tid=>{ const t=S.threads[tid]; if(t&&t.stopping) return true; const s=stopAsked.get(tid); if(!s) return false; if(!t||t.run!=="running"||Date.now()-s.at>=30000||(s.runId&&t.runId&&String(t.runId)!==s.runId)){ stopAsked.delete(tid); return false; } return true; };
  // Every thread belongs to one of needs you, working, paused, waiting or done.
  // a thread's own icons: move to done (or reopen), snooze, pin. the table's rows and the screens both carry them
  function rowIcons(t){ if(isOrch(t)) return ""; const zz=snoozed(t);
    const snoozeBtn = (isOrch(t)||t.status==="done") ? "" : `<div class="snooze-wrap"><button class="done-ico${zz?" is-snoozed":""}" data-snooze-open="${esc(t.id)}" title="${zz?"snoozed until "+esc(untilText(t.snoozeUntil))+" · click to change":"snooze"}" aria-label="snooze ${esc(t.id)}" aria-haspopup="menu" aria-expanded="${snoozeOpen===t.id}"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="13" r="7"/><path d="M12 9.5V13l2.5 1.8M5 4.5L3 6.5M19 4.5l2 2"/></svg></button>${snoozeOpen===t.id?`<div class="snooze-menu" role="menu"><div class="snooze-head">snooze for</div>${SNOOZE.map(([l,h])=>`<button role="menuitem" data-snooze="${h}" data-thread="${esc(t.id)}">${l}</button>`).join("")}${zz?`<button role="menuitem" data-snooze="0" data-thread="${esc(t.id)}">wake now</button>`:""}</div>`:""}</div>`;
    const pinBtn = isOrch(t) ? "" : `<button class="done-ico pin-ico${t.pinned?" is-pinned":""}" data-pin="${esc(t.id)}" data-on="${t.pinned?0:1}" title="${t.pinned?"pinned to the top · click to unpin":"pin to the top"}" aria-label="${t.pinned?"unpin":"pin"} ${esc(t.id)}" aria-pressed="${!!t.pinned}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M9 4h6l-1 6 3 3H7l3-3zM12 13v7"/></svg></button>`;
    return (t.status==="done"
        ? `<button class="done-ico is-done" data-act-status="need" data-thread="${esc(t.id)}" title="done · click to reopen" aria-label="reopen ${esc(t.id)}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg></button>`
        : `<button class="done-ico" data-act-status="done" data-thread="${esc(t.id)}" title="move to done" aria-label="move ${esc(t.id)} to done"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.5 4.5L19 7"/></svg></button>`)+snoozeBtn+pinBtn; }
  // A thread waiting to start belongs to waiting while its condition can still happen.
  // ("waiting to start"); a blocked one asks you (start anyway or discard) and stays under "needs you"
  const waitsQuietly=t=>waitStart(t)&&!t.startWhen.blocked&&!heldByYou(t);
  const tabOf=t=>{
    if(waitingPerms(t.id).length) return snoozed(t)?"waiting":"need";
    if(busy(t)) return "working";
    if(t.status==="done") return "done";
    if(snoozed(t)) return "waiting";
    if(onHold(t)||t.held) return "paused";
    if(t.startWhen&&t.startWhen.blocked) return "need";
    if(t.startWhen||t.waitFor||t.slotWait||t.handoff||t.waitingReview||t.waitingProbe||t.waitingWinVerify||(t.trunkQueue&&t.trunkQueue.state==="queued")) return "waiting";
    const lim=t.limit&&typeof t.limit==="object"?t.limit:null;
    if(lim&&lim.rest){
      const w=String(lim.why||"").toLowerCase();
      const contBrake=lim.rest==="brake"&&w.includes("continues")&&(w.includes("brake")||w.includes("in a row")||w.includes("without you"));
      if(!contBrake) return "waiting";
      if(Date.parse(lim.until||"")>Date.now()) return "waiting";   // the brake's rest still runs: the board goes on by itself
    }
    return "need";
  };
  let stopConfirmOpen=false;
  // only the threads the server's bulk accept closes now (acceptable: status.bulk_acceptable): never a review or probe
  // thread, nor one whose own question waits for the user
  const needAcceptable=()=>threads.filter(t=>!!t.acceptable&&!isOrch(t)&&tabOf(t)==="need"&&t.complete&&t.status==="need"&&!busy(t)&&!waitingPerms(t.id).length);
  const workingStoppable=()=>threads.filter(t=>!isOrch(t)&&tabOf(t)==="working"&&t.run==="running"&&!stopping(t.id));
  // never a held thread whose cloud task asked a question: the server leaves it to the user's written answer
  const resumableHeld=()=>threads.filter(t=>!isOrch(t)&&tabOf(t)==="paused"&&t.status!=="done"&&t.driver==="board"&&(onHold(t)||t.held)&&!t.holdHard&&!snoozed(t)&&!cloudAsks(t));
  const waitingStartable=()=>threads.filter(t=>!isOrch(t)&&tabOf(t)==="waiting"&&((waitStart(t)&&!t.startWhen.blocked&&!onHold(t)&&!t.held)||snoozed(t)));
  function primaryActionSpec(tab){
    if(tab==="need"){
      const list=needAcceptable();
      return {show:true,kind:"accept",targets:list,label:list.length?`accept (${list.length})`:"accept",disabled:!list.length,
              title:list.length?`Close ${list.length} thread${list.length>1?"s":""} marked complete`:"Close threads marked complete"};
    }
    if(tab==="working"){
      const list=workingStoppable();
      return {show:true,kind:"stop",targets:list,label:list.length?`stop (${list.length})`:"stop",disabled:!list.length,
              title:list.length?`Stop ${list.length} running agent${list.length>1?"s":""} and move to Paused`:"No running agents to stop"};
    }
    if(tab==="paused"){
      const list=resumableHeld();
      return {show:true,kind:"resume",targets:list,label:list.length?`resume (${list.length})`:"resume",disabled:!list.length,
              title:list.length?`Lift board holds and resume ${list.length} paused thread${list.length>1?"s":""}`:"No held threads the board may resume"};
    }
    if(tab==="waiting"){
      const list=waitingStartable();
      return {show:true,kind:"start",targets:list,label:list.length?`start (${list.length})`:"start",disabled:!list.length,
              title:list.length?`Start scheduled threads and wake snoozed (${list.length}); keeps slot and dependency waits queued`:"No scheduled or snoozed threads to start"};
    }
    return {show:false,kind:"",targets:[],label:"",disabled:true,title:""};
  }
  function syncPrimaryAction(){
    const btn=$("accept-done"), conf=$("stop-confirm"), msg=$("stop-confirm-msg");
    if(!btn) return;
    const spec=primaryActionSpec(filter);
    if(!spec.show){
      stopConfirmOpen=false;
      btn.hidden=true; btn.disabled=true; btn.dataset.action="";
      if(conf) conf.hidden=true;
      return;
    }
    if(spec.kind!=="stop"||!spec.targets.length) stopConfirmOpen=false;
    if(stopConfirmOpen&&spec.kind==="stop"&&conf){
      btn.hidden=true;
      conf.hidden=false;
      if(msg) msg.textContent=`stop ${spec.targets.length} running?`;
      return;
    }
    if(conf) conf.hidden=true;
    btn.hidden=false;
    btn.dataset.action=spec.kind;
    btn.textContent=spec.label;
    btn.disabled=spec.disabled;
    btn.title=spec.title;
  }
  // Waiting tab's own controls (#962): Release Hold lifts holds on snoozed held threads still on Waiting, Run All force-starts
  // every runnable Waiting thread after a warning. They sit beside the contextual primary action (start).
  // as on the server (status._waiting_eligible), never a thread whose cloud task asked a question
  const waitingEligible=t=>!!t&&!isOrch(t)&&t.status!=="done"&&t.driver==="board"&&!t.localWorktreePending&&!waitingPerms(t.id).length&&tabOf(t)==="waiting"&&!cloudAsks(t);
  const isWaitingDep=t=>waitingEligible(t)&&!!(t.startWhen||t.waitFor);
  const isWaitingHeld=t=>waitingEligible(t)&&!t.startWhen&&!t.waitFor&&!!(t.held||onHold(t));
  const isWaitingRunnable=t=>{
    if(!waitingEligible(t)) return false;
    if(t.held||onHold(t)||t.startWhen||t.waitFor) return true;
    if(waitFixed(t)) return false;
    return true;
  };
  const waitingHeldThreads=()=>threads.filter(isWaitingHeld);
  const waitingDepThreads=()=>threads.filter(isWaitingDep);
  const waitingRunnableThreads=()=>threads.filter(isWaitingRunnable);
  let waitingBusy=false;
  function syncWaitingBar(){
    const bar=$("waiting-bar"), rel=$("waiting-release-hold"), run=$("waiting-run-all");
    if(!bar||!rel||!run) return;
    bar.hidden=filter!=="waiting";
    const heldN=waitingHeldThreads().length, runN=waitingRunnableThreads().length;
    rel.textContent=heldN?`Release Hold (${heldN})`:"Release Hold";
    rel.disabled=waitingBusy||!heldN;
    run.textContent=runN?`Run All (${runN})`:"Run All";
    run.disabled=waitingBusy||!runN;
  }
  async function ensureTabLoaded(tab){
    if(tab!=="done"&&tab!=="all") return;
    if(loadedTabs.has("all")||loadedTabs.has(tab)) return;
    if(loadingTab===tab) return;
    loadingTab=tab; renderTable();
    try{
      const r=await fetchWithin("/api/threads?tab="+encodeURIComponent(tab),{cache:"no-store"},SLOW_WAIT);
      if(!r.ok) return;
      const d=await r.json();
      S={...S, threads:{...(S.threads||{}),...(d.threads||{})}, batches:{...(S.batches||{}),...(d.batches||{})}, ...(d.tabCounts?{tabCounts:d.tabCounts}:{})};
      loadedTabs.add(tab);
    }catch(e){ status("could not load "+tab+" threads: "+e.message,true); }
    finally{ if(loadingTab===tab) loadingTab=""; render(); }
  }
  async function hydrateThread(tid){
    if(!tid||hydrating.has(tid)) return;
    const requested=tid;
    hydrating.add(requested);
    try{
      const r=await fetchWithin("/api/threads?thread="+encodeURIComponent(tid),{cache:"no-store"},POST_WAIT);
      if(r.status===404&&S.threads&&tid in S.threads){ const th={...S.threads}; delete th[tid]; S={...S,threads:th}; return; }
      if(!r.ok) return;
      const d=await r.json();
      const code=Object.keys(d.threads||{}).find(k=>d.threads[k].uuid===tid.toLowerCase());
      if(code){
        if(sel===tid) sel=code;
        if(scrPin===tid) scrPin=code;
        tid=code;
      }
      const t=(d.threads||{})[tid];
      if(!t) return;
      const wasMissing=!(S.threads&&tid in S.threads)||Boolean(S.threads[tid]&&S.threads[tid].lazyStub);
      const byM=new Map((S.messages||[]).map(x=>[String(x.id),x]));
      (d.messages||[]).forEach(x=>byM.set(String(x.id),x));
      const byP=new Map((S.permissions||[]).map(x=>[String(x.id),x]));
      (d.permissions||[]).forEach(x=>byP.set(String(x.id),x));
      S={...S, threads:{...(S.threads||{}),[tid]:t}, messages:[...byM.values()], permissions:[...byP.values()]};
      if(wasMissing&&view==="screens"&&(sel===tid||scrPin===tid)) scrFresh=true;
    }catch(_){} finally{ hydrating.delete(requested); render(); }
  }
  // "decide again": the orchestrator looks at a thread once more under the rules as they are now (POST /api/redecide).
  // it is offered exactly where the server takes the thread: the page data marks it (redecidable), worked out with
  // the server's own checks (decisions.waiting_threads). A question the orchestrator put to you stays yours until you
  // answer it (status.asks_user): its own buttons answer it, and nothing decides it again
  const againBtn=id=>`<button class="again" data-redecide="${esc(id)}" title="ask the orchestrator to decide this thread again under your current rules">decide again</button>`;
  // the row's and the open chat's one rule: the server's mark, nothing narrower and nothing wider
  const redecidable=t=>!!t&&!isOrch(t)&&!!t.redecidable;
  // pinned threads stay at the top of every tab they are in (under the orchestrator); snoozed ones sink to the bottom
  // project tags (board/tags.py): pills on each row, the filter bar above the list, and the panel's inline editor. A filter
  // is a tag or a repository (the row's folder badge); it composes with the status tabs
  const tagsOf=t=>Array.isArray(t&&t.tags)?t.tags.filter(x=>typeof x==="string"&&x):[];
  // the search box in the action bar: every word must appear in the thread's id, title, goal, tags or repository
  let searchQ="", filterOpen=false;
  const searchHay=t=>[t.id,t.displayId,displayTitle(t),t.title,t.goal,t.whereShort,...tagsOf(t)].filter(Boolean).join(" ").toLowerCase();
  const searchMatch=t=>{ const q=searchQ.trim().toLowerCase(); if(!q) return true; const h=searchHay(t); return q.split(/\s+/).every(w=>h.includes(w)); };
  const projectMatch=t=>(!tagFilter||tagsOf(t).includes(tagFilter))&&(!repoFilter||t.whereShort===repoFilter)&&searchMatch(t);
  const tagPills=t=>tagsOf(t).map(x=>`<button type="button" class="pill tag-pill" data-tag-filter="${esc(x)}" aria-pressed="${tagFilter===x}" title="project tag: click to show only ${esc(x)}">${esc(x)}</button>`).join("");
  function renderFilterBar(){
    const bar=$("filter-bar"); if(!bar) return;
    const counts=new Map(); threads.filter(t=>!isOrch(t)).forEach(t=>tagsOf(t).forEach(x=>counts.set(x,(counts.get(x)||0)+1)));
    if(tagFilter&&!counts.has(tagFilter)) counts.set(tagFilter,0);
    const on=!!(tagFilter||repoFilter);
    // the tags and repository filter opens from its trigger in the action bar, as a small popover: never a row of its own
    const trig=$("filter-open"), badge=$("filter-n");
    if(trig){ trig.setAttribute("aria-pressed",String(on)); trig.setAttribute("aria-expanded",String(filterOpen)); trig.disabled=!counts.size&&!on;
      trig.title=on?`filtered by ${[tagFilter,repoFilter&&"repo "+repoFilter].filter(Boolean).join(" and ")}: click to change`:counts.size?"filter by project tag or repository":"no project tags yet"; }
    if(badge){ const n=(tagFilter?1:0)+(repoFilter?1:0); badge.textContent=n?String(n):""; badge.hidden=!n; }
    if(filterOpen&&!counts.size&&!on) filterOpen=false;
    bar.hidden=!filterOpen;
    const html=[...counts].sort((a,b)=>b[1]-a[1]||(a[0]<b[0]?-1:1)).map(([x,n])=>`<button type="button" class="pill tag-pill" data-tag-filter="${esc(x)}" aria-pressed="${tagFilter===x}" title="show only threads tagged ${esc(x)}">${esc(x)}<span class="n">${n}</span></button>`).join("")
      +(repoFilter?`<button type="button" class="pill tag-pill repo-chip" data-repo-filter="${esc(repoFilter)}" aria-pressed="true" title="showing only ${esc(repoFilter)}: click to stop">repo: ${esc(repoFilter)} ×</button>`:"")
      +(on?`<button type="button" class="act panel-chip" data-filter-clear title="show every thread of the tab again">clear filter</button>`:"");
    if(bar._h!==html){ bar.innerHTML=html; bar._h=html; }
  }
  const setProjectFilter=(tag,repo)=>{ tagFilter=tag; repoFilter=repo; render(); };
  let tagEdit=null;
  function renderPanelTags(t){
    const box=$("panel-tags"); if(!box) return;
    if(!t||isOrch(t)||t.kind==="probe"){ box.hidden=true; box._h=""; tagEdit=null; return; }
    if(tagEdit&&tagEdit!==t.id) tagEdit=null;
    const can=connected&&!t.lazyStub, key=[t.id,tagsOf(t).join(","),!!tagEdit,can].join("|");
    box.hidden=false; if(box._h===key) return; box._h=key;
    box.innerHTML=tagsOf(t).map(x=>`<span class="pill tag-pill">${esc(x)}${can?`<button type="button" class="tag-x" data-tag-remove="${esc(x)}" aria-label="remove tag ${esc(x)}" title="remove tag ${esc(x)}">×</button>`:""}</span>`).join("")
      +(!can?"":tagEdit?`<input class="tag-input" id="panel-tag-input" maxlength="40" autocomplete="off" spellcheck="false" aria-label="new project tag" placeholder="tag, enter to add">`:`<button type="button" class="act panel-chip" data-tag-add title="add a project tag to this thread">+ tag</button>`);
    const inp=$("panel-tag-input"); if(inp) inp.focus();
  }
  async function changeTags(tid,action,list){
    try{ const j=await post("/api/threads/tags",{thread:tid,action,tags:list}); if(S.threads[tid]) S.threads[tid].tags=j.tags; tagEdit=null; render(); }
    catch(err){ status(err.message,true); } }
  const rank=t=>isOrch(t)?0:t.pinned?1:snoozed(t)||onHold(t)?3:2;
  function visibleThreads(){
    const list=threads.filter(t=>isOrch(t)||(filter==="all"||tabOf(t)===filter)&&projectMatch(t)).sort((a,b)=>rank(a)-rank(b) || (a.pinned&&b.pinned ? String(a.pinned).localeCompare(String(b.pinned)) : 0));
    // probes sit right under their parent (when the parent is in the list); otherwise where they are
    const ids=new Set(list.map(t=>t.id)), out=[];
    const probes=new Map();
    for(const t of list) if(t.kind==="probe"){
      if(!probes.has(t.spawned_by)) probes.set(t.spawned_by,[]);
      probes.get(t.spawned_by).push(t);
    }
    const under=p=>probes.get(p.id)||[];
    list.forEach(t=>{ if(t.kind==="probe"&&ids.has(t.spawned_by)) return; out.push(t); under(t).forEach(c=>out.push(c)); });
    return out; }

  // copy buttons on your messages and the agent's answers (the full answer, without the board's status lines)
  const cpBtn=(id,k)=>`<button class="cp" data-copy="${esc(id)}" data-kind="${k}" title="${k==="a"?"copy the agent's full answer":"copy this message"}" aria-label="${k==="a"?"copy answer":"copy message"}">copy</button>`;
  async function copyText(t){ try{ await navigator.clipboard.writeText(t); return true; }catch(e){
    const ta=document.createElement("textarea"); ta.value=t; ta.style.position="fixed"; ta.style.opacity="0"; document.body.appendChild(ta); ta.select();
    let ok=false; try{ ok=document.execCommand("copy"); }catch(_){} ta.remove(); return ok; } }

  const openFull=new Set();
  // a thread's earlier messages, fetched when you ask for them (GET /api/history): {messages, permissions, next}. the live
  // updates carry only the latest of each thread's messages (board/payload.py); what was fetched stays while the
  // thread is open and is never wiped by an update
  const fetched={}, loadingOlder=new Map(), olderAutoTried=new Set();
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
  async function loadOlder(tid,btn){ if(loadingOlder.has(tid)||fetched[tid]?.next===null) return; const request={}; loadingOlder.set(tid,request); if(btn){ btn.disabled=true; btn.textContent="loading…"; }
    try{ const r=await fetchWithin("/api/history?thread="+encodeURIComponent(tid)+(fetched[tid]?.next?"&before="+encodeURIComponent(fetched[tid].next):""),{cache:"no-store"},POST_WAIT); const j=await r.json().catch(()=>({}));
      if(!r.ok) throw new Error(r.status===404?(S.threads[tid]?OLD_SERVER:"no such thread"):(j.error||"failed"));
      if(loadingOlder.get(tid)!==request) return;
      const prev=fetched[tid], by=new Map((prev?.messages||[]).map(m=>[m.id,m]));
      (j.messages||[]).forEach(m=>by.set(m.id,m));
      fetched[tid]={messages:[...by.values()].sort((a,b)=>String(a.at).localeCompare(String(b.at))||a.id.localeCompare(b.id)),permissions:j.permissions||[],next:j.next};
      loadingOlder.delete(tid);
      if(sel===tid&&view==="chat"){
        const all=threadMsgs(tid), i=all.findIndex(m=>m.id===convFirst);
        convGrow=readingChat&&i>0;
        convFirst=all[Math.max(0,(convGrow?i:all.length)-PAGE)]?.id||null;
        renderPanel(); }
      if(view==="screens"&&(sel===tid||scrPin===tid)) scrRender(true); }
    catch(e){ if(loadingOlder.get(tid)!==request) return; loadingOlder.delete(tid); status(e.timeout?"the board didn't answer: try again.":e.message,true); if(btn&&btn.isConnected){ btn.disabled=false; btn.textContent="earlier messages"; } else if(sel===tid) renderPanel(); } }
  async function clearHistory(tid){
    await post("/api/clear",{thread:tid},SLOW_WAIT);
    loadingOlder.delete(tid); delete fetched[tid]; olderAutoTried.delete(tid);
    clearAttachments(tid); scrRender(true);
  }
  // the height of the text box's bar, for the page to leave room for it where it is pinned to the window's bottom
  { const foot=$("panel-foot"); if(foot&&window.ResizeObserver) new ResizeObserver(()=>document.documentElement.style.setProperty("--foot-h",foot.offsetHeight+"px")).observe(foot); }
  // the text typed per thread (swapDraft), kept in this tab across a reload (a restart from the menu reloads the page)
  const DRAFT_KEY="board.drafts"; let drafts={}, draftFor=null;
  try{ drafts=JSON.parse(sessionStorage.getItem(DRAFT_KEY)||"{}")||{}; }catch(e){ drafts={}; }
  function saveDrafts(){ try{ const ta=$("msg"); if(ta&&draftFor!=null){ if(ta.value.trim()) drafts[draftFor]=ta.value; else delete drafts[draftFor]; } sessionStorage.setItem(DRAFT_KEY,JSON.stringify(drafts)); }catch(e){} }
  document.addEventListener("input",e=>{ if(e.target&&e.target.id==="msg") saveDrafts(); });
  document.addEventListener("toggle",e=>{ const d=e.target; if(d.matches&&d.matches("details[data-full]")){ if(d.open) openFull.add(d.dataset.full); else openFull.delete(d.dataset.full); } },true);
  // left-hand triage shortcuts: A, S, D, Y/Z (QWERTZ Y and QWERTY Z both trigger slot 4), X, C; Q/W/E remain unbound
  const OPT_KEYS=["A","S","D","Y/Z","X","C"];
  const optKeyIndex=key=>{ const k=String(key||"").toLowerCase(); return k==="a"?0:k==="s"?1:k==="d"?2:(k==="y"||k==="z")?3:k==="x"?4:k==="c"?5:-1; };
  const isTypingTarget=el=>!!el&&(el.isContentEditable===true||!!(el.closest&&el.closest('textarea,input,select,[contenteditable],dialog,[role="menu"]')));

  function renderPanel(){
    const t=S.threads[sel];
    renderRchat();
    const ta=$("msg"), orb=$("orb");
    const running=t?.run==="running";
    orb.dataset.mode=running?"stop":"play";
    orb.setAttribute("aria-label", running?"Stop run":"Send message");
    const meta=$("panel-meta"), pth=$("panel-thread");
    if(!t){ if(meta) meta.hidden=true; if(typeof syncPanelExtras==="function") syncPanelExtras(null); $("p-sub").textContent="pick a thread on the right."; $("conv").innerHTML=""; convDrawn=""; convSel=null; ta.disabled=true; orb.disabled=true; return; }
    // a different thread: start again at its last PAGE messages and open at its latest answer
    const sw=t.id!==convSel;
    if(sw){
      convFirst=null; convGrow=false; readingChat=false; userScrollAt=0;
      // The hidden chat never reaches the scroll code that normally records the selection.
      if(view==="screens") convSel=t.id;
      const keep=id=>id===t.id||(view==="screens"&&id===scrPin);
      for(const id of Object.keys(fetched)) if(!keep(id)) delete fetched[id];
      for(const id of olderAutoTried) if(!keep(id)) olderAutoTried.delete(id);
      for(const id of loadingOlder.keys()) if(!keep(id)) loadingOlder.delete(id);
    }
    const all=threadMsgs(t.id), olderN=fetched[t.id]?(fetched[t.id].next?1:0):Number(t.olderCount||0);
    let from=convFirst?all.findIndex(m=>m.id===convFirst):-1;
    if(from<0){ from=Math.max(0,all.length-PAGE); convFirst=all[from]?all[from].id:null; }
    convMore=from>0||!!olderN;
    const perms=waitingPerms(t.id);
    showNote(perms.length ? "it's waiting for your permission." : running&&checking(t.id) ? "the orchestrator is checking a step." : "");   // what status() says shows here first, for a few seconds
    const onBoard=t.driver==="board";
    ta.disabled=!onBoard; orb.disabled=!onBoard||sending;
    const hasConv=!!(t&&(t.engine==="codex"?t.codex_sid:t.engine==="pi"?t.pi_sid:t.engine==="antigravity"?t.agy_sid:t.ccid));
    const ck=$("cleankey"); if(ck) ck.disabled=!connected||!onBoard||t.run==="running"||(!hasConv&&!all.length&&!olderN); ta.placeholder= onBoard ? "write to "+t.id+"'s agent" : "not run from the board yet";
    if(meta&&pth){
      const orchRow=isOrch(t);
      meta.hidden=false;
      pth.textContent=(orchRow?"ORCH":t.id)+(t.cloud?" · cloud":"");
      pth.title=t.title?(orchRow?"ORCH · "+t.title:t.id+" · "+t.title):pth.textContent;
      if(typeof syncPanelExtras==="function") syncPanelExtras(t);
    }
    // the primary Super channel: the same chat and text box, talking to Super instead of ORCH
    if(typeof superChannelOn==="function"&&superChannelOn(t)){
      showNote("");   // ORCH's "waiting for your permission" is not Super's line
      swapDraft("SUPER"); ta.placeholder="write to Super"; const cb=$("composer"); if(cb) cb.classList.remove("to-thread");
      ta.disabled=false; orb.disabled=sending;
      if(view!=="screens") renderSuperChannel(sw);
      return;
    }
    swapDraft(t.id);   // the text box holds what you typed for this thread, nothing typed for another one
    renderTo(t);   // who gets what you type: said at the text box
    // while the cards show, the chat is hidden: it is not built (an update used to rebuild it, unseen, several times a second);
    // setView("chat") forgets convSel, so the chat is drawn whole when it comes back
    if(view==="screens") return;
    const html=[];
    if(!onBoard) html.push(`<div class="driver-note">${esc(t.driverNote||"")}</div>`);
    // screens, in the style of the Bot Maker bots: a welcome screen on top, a "your call" or "done" screen at the end
    const orchT=isOrch(t), stands=t.done||t.now||"";
    const icoWelcome='<svg class="sc-ico" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6"/><circle cx="8" cy="8" r="2" fill="currentColor" stroke="none"/></svg>';
    const icoArrow='<svg class="sc-ico" viewBox="0 0 16 16" aria-hidden="true"><path d="M3 8h10M9.5 4.5L13 8l-3.5 3.5"/></svg>';
    const icoCheck='<svg class="sc-ico" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6"/><path d="M5.5 8.2l1.8 1.8 3.4-3.8"/></svg>';
    const autoLoading=olderN&&!fetched[t.id]&&typeof loadingOlder!=="undefined"&&typeof olderAutoTried!=="undefined"&&(loadingOlder.has(t.id)||!olderAutoTried.has(t.id));
    if(autoLoading&&!olderAutoTried.has(t.id)){ olderAutoTried.add(t.id); loadOlder(t.id); }
    if(convMore) html.push(`<div class="older">earlier messages load as you scroll up</div>`);
    else if(autoLoading) html.push(`<div class="older">loading conversation…</div>`);
    // the page has only the latest of a thread's messages (board/payload.py): the rest come when you ask for them
    else if(olderN) html.push(`<div class="older"><button class="older-btn" data-older="${esc(t.id)}" title="load this thread's earlier messages">earlier messages (${olderN})</button></div>`);
    else html.push(`<div class="screen welcome"><div class="sc-h">${icoWelcome}<span>welcome to ${esc(orchT?"the orchestrator":t.id)}</span></div>`
      +`<div class="sc-title">${esc(t.title||"")}</div>`
      +`<p>${orchT?"hi, i'm the orchestrator — i watch every thread, decide what i'm allowed to, and bring you the rest.":"hi, i'm "+esc(t.id)+"'s agent — i work on: "+esc(t.goal||t.title||"")}</p>`
      +(stands&&!orchT?`<p class="sc-now">where it stands: ${esc(stands)}</p>`:"")
      +(orchT?`<p class="sc-now rounds-line">${esc(roundsLine())}</p>`:"")
      +`<div class="sc-cta">${icoArrow}<span>write a message, type / for a skill, or pick an action below</span></div></div>`);
    // each agent answer is a screen: the open one (nothing sent after it yet) carries the buttons inside its own box,
    // sticky to the bottom while it is on screen; an answer that got a reply or a newer message carries none
    let ansIdx=-1, ansRec=-1, ansRaw=false; const ansPos={};
    // steps nobody answered in time: each is said under the message it was tried in (a step refused because your no
    // stands gets no note: 11 Dec)
    const tried={}; permsOf(t.id).forEach(p=>{ if(p.thread===t.id&&permBy(p)&&p.by!=="your no"){ const o=permOwner(p,all); if(o) (tried[o]=tried[o]||[]).push(p); } });
    all.slice(from).forEach((m,k)=>{
      const lead=m.state==="merged"&&m.mergedInto?msgById(m.mergedInto):null;
      const st = m.state==="intake" ? "taken now by the intake run, next to the main run · since "+hm(m.startedAt) : m.state==="merged" ? "read together with the message of "+(lead?hm(lead.at):"before")+": one answer for both" : m.state==="queued" ? (t.slotWait&&t.slotWait.msg===m.id&&t.run!=="running" ? t.slotWait.text : "waiting for the current run to finish") : m.state==="running" ? (t.run==="running" ? "running since "+hm(m.startedAt) : "stopped") : m.state==="answered" ? (m.cost!=null?"$"+Number(m.runCost!=null?m.runCost:m.cost).toFixed(2):"") : m.state==="stopped" ? "stopped" : m.state==="failed" ? "failed" : m.state==="pending" ? "waits to start: "+((t.startWhen||{}).text||"its start condition") : m.state==="steering" ? "passing it into the running turn…" : m.state==="steered" ? (m.reply ? "sent into the running turn ✓ "+hm(m.steeredAt) : m.noReply ? "sent into the running turn "+hm(m.steeredAt)+" · the run ended without a reply" : "sent into the running turn ✓ "+hm(m.steeredAt)+" · waiting for its reply") : m.state;
      if(m.state==="queued"){
        if(editing===m.id){ html.push(`<div class="message user"><span class="who">${esc(sender(m))}${esc(whenSuffix(m.at))} · waiting</span><textarea class="q-edit" id="q-edit" data-id="${esc(m.id)}">${esc(m.text)}</textarea><div class="q-acts"><button class="button primary" data-qsave="${esc(m.id)}">save</button><button class="button" data-qcancel>cancel</button></div></div>`); }
        else html.push(`<div class="message user queued" title="${esc(m.text)}"><span class="who">${esc(sender(m))}${esc(whenSuffix(m.at))} · ${m.resent?"no reply in the last run: it goes next":"waiting"}</span>${m.compact?`<span class="q-chip" title="compacts the conversation when its turn comes; what is queued after it runs on the compacted conversation">compact</span>`:""}<span class="q-line">${esc(clip((m.compact?(m.compactWith||"the conversation"):m.text).replace(/\s+/g," "),30))}</span><span class="q-btns">${m.principal==="user"?`<button class="qb" data-qedit="${esc(m.id)}" title="edit while it waits" aria-label="edit">✎</button>`:""}${sendsNow(t,m)?`<button class="qb" data-qnow="${esc(m.id)}" title="send now: steer it into the running turn (where that can't be done: stop the run and start this)" aria-label="send now">➤</button>`:""}<button class="qb" data-del="${esc(m.id)}" title="remove: it won't run" aria-label="remove">✕</button></span></div>`);
        return;
      }
      const no=tried[m.id]?byLines(tried[m.id]):"";
      const fromBoard=boardSent(m);
      const internalPrompt=!orchT&&(!!fromBoard||!!m.by_orch||(!!m.from_agent&&(m.decider==="orchestrator"||m.decider==="intake")));
      if(!internalPrompt){
        if(fromBoard){   // a message the board sent (ORCH only): one muted line
          html.push(`<div class="message board"><details data-full="${esc(m.id)}:board"${openFull.has(m.id+":board")?" open":""}><summary><span class="who">${esc(sender(m))}${esc(whenSuffix(m.at))}</span> ${esc(fromBoard)} · ${esc(st)}</summary>${inl(m.text.replace(/^(?:Orchestrator(?: \(from [^)]*\))?|Decision):\s*/,""))}</details>${no}</div>`);
        } else if(m.by_orch){
          const verb={continue:"sent the next step",events:"sent board events",probe:"passed on a probe result",approve:"approved",answer:"answered",review:"started a review",notify:"passed on"}[m.orch_kind]||"decided";
          const bodyTxt=m.text.replace(/^(?:Orchestrator(?: \(from [^)]*\))?|Decision):\s*/,"");
          const sumHint=clip((m.orch_reason||bodyTxt).replace(/\s+/g," "),80);
          html.push(`<div class="message orch"><details data-full="${esc(m.id)}:orch"${openFull.has(m.id+":orch")?" open":""}><summary><span class="who">${esc(sender(m))} ${esc(verb)}${esc(whenSuffix(m.at))}${m.ref?` · ${m.decider==="engine"?"decision":"order"} ${esc(m.ref)}`:""}</span>${sumHint?" · "+esc(sumHint):""} · ${esc(st)}</summary>${cpBtn(m.id,"q")}${inl(bodyTxt)}${m.orch_reason?`<div class="orch-why">why: ${esc(m.orch_reason)}</div>`:""}<span class="st">${esc(st)}${m.state==="running"||m.state==="queued"?` · <button class="del" data-override="${esc(m.thread)}" data-mid="${esc(m.id)}">override</button>`:""}</span></details>${no}</div>`);
        } else if(m.text)
        html.push(`<div class="message user"><span class="who">${esc(sender(m))}${esc(whenSuffix(m.at))}${cpBtn(m.id,"q")}</span>${withAtt(m.text)}${m.startedBecause?`<div class="orch-why">${esc(m.startedBecause)}</div>`:""}${heldApprovedLine(m)}<span class="st">${esc(st)}</span>${no}</div>`);
      }
      if(m.state==="steered" && m.reply){
        // a reply that came as the run's report shows that report's summary (11 Dec: it showed raw, closing lines and
        // all, as the last thing on the page); its closing lines never show here
        const rp=m.replyIn?msgById(m.replyIn):null, rep=rp&&rp.summary?rp:null, said=mdb(stripSummary(m.reply)||m.reply);
        html.push(rep
          ? `<div class="message" data-tid="${esc(m.thread)}" data-mid="${esc(m.id)}"><span class="who">${esc(answerBy(t,m))} · replied in its report${esc(whenSuffix(m.repliedAt))}</span>${rep.title?`<div class="sum-title">${esc(rep.title)}</div>`:""}${rep.subtitle?`<div class="sum-sub">${inl(rep.subtitle)}</div>`:""}<div class="sum-body">${mdb(rep.summary)}</div><details class="full" data-full="${esc(m.id)}:reply"${openFull.has(m.id+":reply")?" open":""}><summary>full reply</summary>${said}</details></div>`
          : `<div class="message" data-tid="${esc(m.thread)}" data-mid="${esc(m.id)}"><span class="who">${esc(answerBy(t,m))} · replied while it works${esc(whenSuffix(m.repliedAt))}</span>${said}</div>`);
      }
      if(((m.state==="running" && t.run==="running") || m.state==="intake") && m.live){
        const {words,doing}=liveParts(m.live);
        html.push(`<div class="message"><span class="who">${esc(answerBy(t,m))} · ${m.state==="intake"?"intake run, working":"working"}</span>${words?mdb(words):""}${doing?`<div class="doing">now: ${esc(cleanDoing(doing.slice(2)))}</div>`:""}</div>`);
      }
      if(m.answer){
        const full=mdb(stripSummary(m.answer)||m.answer);
        html.push(m.summary
          ? `<div class="message" data-tid="${esc(m.thread)}" data-mid="${esc(m.id)}"><span class="who">${m.review?"independent reviewer · "+esc(m.review):esc(answerBy(t,m))}${esc(whenSuffix(m.answeredAt))}${cpBtn(m.id,"a")}</span>${m.title?`<div class="sum-title">${esc(m.title)}</div>`:""}${m.subtitle?`<div class="sum-sub">${inl(m.subtitle)}</div>`:""}<div class="sum-body">${mdb(m.summary)}</div><details class="full" data-full="${esc(m.id)}"${openFull.has(m.id)?" open":""}><summary>full answer</summary><div class="full-cp">${cpBtn(m.id,"a")}</div>${full}</details></div>`
          : (m.state==="stopped"||m.state==="failed")
            ? (m.cloudInput
              // the question its cloud task asked; while it waits (cloudPaused names it), how it is answered
              ? `<div class="message" data-tid="${esc(m.thread)}" data-mid="${esc(m.id)}"><span class="who">${esc(answerBy(t,m))}${esc(whenSuffix(m.answeredAt))} · asks you</span><div class="sum-sub">${esc(m.answer||"its cloud task asked a question.")}${cloudAsks(t)&&t.cloudPaused===m.id?" write your answer below: only that goes on.":""}</div></div>`
              : `<div class="message" data-tid="${esc(m.thread)}" data-mid="${esc(m.id)}"><span class="who">${esc(answerBy(t,m))} · ${m.state==="stopped"?"stopped":m.stalled?"went silent":"broke off"}</span><div class="sum-sub">${m.state==="stopped"?"you stopped this run.":m.stalled?`no output for ${esc(m.stalled)} min: the board closed this run so what waits could go on.`:(m.answer&&!m.brokeOff?esc(m.answer):"this run ended without an answer.")}${cloudAsks(t)?" its cloud task still waits for your written answer: write it below.":" pick continue below, or ask where it stood."}</div></div>`)
            : sumWait(m)
              ? `<div class="message" data-tid="${esc(m.thread)}" data-mid="${esc(m.id)}"><span class="who">${esc(answerBy(t,m))}${esc(whenSuffix(m.answeredAt))} · summarizing…</span>${full}</div>`
              : `<div class="message" data-tid="${esc(m.thread)}" data-mid="${esc(m.id)}"><span class="who">${esc(answerBy(t,m))}${esc(whenSuffix(m.answeredAt))}${cpBtn(m.id,"a")}</span>${full}</div>`);
        ansIdx=html.length-1; ansRec=from+k; ansPos[m.id]=ansIdx; ansRaw=!m.summary&&m.state!=="stopped"&&m.state!=="failed";
        if(isOrch(t)) html.push(sinceLine(m));
      }
    });
    // the same buttons as the thread's row: "move to done" first when the agent says the goal is reached
    let qSlot=0;
    const doneQ = (t.complete && !isOrch(t) && tabOf(t)==="need" && !perms.length) ? (qSlot=1,`<button class="button primary accept-button" data-act-status="done" data-thread="${esc(t.id)}" data-kbd-idx="0" data-kbd="A" title="the goal is reached; accept it (the other buttons are optional extras)"><kbd class="kbd-hint" aria-hidden="true">A</kbd>accept</button>`) : "";
    const hideOpt=orchT?dupOpts(t.options):new Set();
    // a wait the board never skips (its review, Windows verification, a probe, the merge queue): its row and card offer
    // no button, so neither does its chat; "decide again" shows only where the server takes the thread (redecidable)
    const fixedWait=tabOf(t)==="waiting"&&waitFixed(t);
    const qBtns=doneQ+(fixedWait?[]:t.options||[]).map((o,i)=>{ if(dropOpt(t,o)||hideOpt.has(i)) return ""; const u=optMark(t.id,o.text||o.label,all);
      const idx=qSlot<OPT_KEYS.length?qSlot++:-1, hint=idx>=0&&!u&&onBoard?OPT_KEYS[idx]:"";
      return `<button class="button${o.rec&&!u&&!doneQ?" primary":""}${o.review?" review":""}${u?" sent":""}" data-i="${i}" title="${esc(o.text||o.label)}"${idx>=0?` data-kbd-idx="${idx}" data-kbd="${esc(OPT_KEYS[idx])}"`:""} ${u||!(onBoard||o.deep_link)?"disabled":""}>${hint?`<kbd class="kbd-hint" aria-hidden="true">${esc(hint)}</kbd>`:""}${u?esc(u)+" ":""}${esc(o.label)}${o.grants&&o.grants.length?` <span class="grants">· ${esc(o.grants.join(", "))}</span>`:""}</button>`; }).join("")
      +(redecidable(t)?againBtn(t.id):"");   // where its row has it: "decide again", quietly, after the thread's own buttons
    // the orchestrator's buttons can be hidden when you dealt with them elsewhere
    const notNow=orchT&&ansRec>=0 ? `<button class="qb" data-dismiss="${esc(all[ansRec].id)}" title="hide these buttons: you've dealt with it">not now ✕</button>` : "";
    // nothing to click while the orchestrator decides; only "decide again", where the server takes the thread all the
    // same (its row still says it is being decided while nothing decides it), as its row offers it
    const qHtml=qBtns&&!deciding(t)&&!summarizing(t) ? `<div class="quick" id="quick">${qBtns}${notNow}</div>`
      : redecidable(t) ? `<div class="quick" id="quick">${againBtn(t.id)}</div>` : "";
    // a work thread: a newer message (yours, the orchestrator's or an agent's) answers its latest question.
    // the orchestrator's chat (4 Dec): it relays questions from many threads, and its own events and check-ins answer none
    // of them, so every answer keeps its buttons until you click one or dismiss it, or the thread it asks about moves on
    // 5 Dec: the orchestrator's latest answer keeps its buttons until you click one, write to it, dismiss them or every
    // thread they act on moves on; a work thread's latest answer until anything newer comes in
    // its cloud task's question (cloudPaused names it) waits for the user's answer written after it: nothing queued
    // behind it answers it, so nothing says so under it until the server ends the pause
    const asksStill = ansRec>=0 && cloudAsks(t) && t.cloudPaused===all[ansRec].id;
    const fate = ansRec<0 || asksStill ? "" : outbox.some(o=>o.tid===t.id) ? "answered"
               : orchT ? qFate(all[ansRec], t.options, false) : ansRec<all.length-1 ? "answered" : "";
    const answeredSince = !!fate;
    if(qHtml&&ansIdx>=0&&!answeredSince) html[ansIdx]=html[ansIdx].replace(/<\/div>$/, (ansRaw?qHtml.replace('class="quick"','class="quick flat"'):qHtml)+"</div>");
    else if(ansIdx>=0&&answeredSince&&(t.options||[]).some(o=>!junkOpt(o))) html[ansIdx]=html[ansIdx].replace(/<\/div>$/, qGone(fate)+"</div>");
    // earlier orchestrator answers (the buttons the board saved with each one, m.options): a newer answer in the same row
    // replaces them, so they are closed; each says why where its buttons were
    if(orchT) all.slice(from).forEach((m,k)=>{
      if(from+k===ansRec||ansPos[m.id]==null||!(m.options||[]).some(o=>!junkOpt(o))) return;
      html[ansPos[m.id]]=html[ansPos[m.id]].replace(/<\/div>$/, qGone(qFate(m, m.options, true))+"</div>");
    });
    // what you allowed for good: tools and kinds of step, in this thread and in every thread; ✕ takes one back
    const toolName=x=>x==="Bash"||x==="PowerShell"?"commands":x==="Write"?"writing files":x==="Edit"?"file changes":x;
    const forGood=Object.entries(((t.goAheads||{}).user)||{}).filter(([,g])=>g&&g.always);
    const everyCls=Object.entries((S.alwaysAllowed||{}).classes||{}), everyTools=(S.alwaysAllowed||{}).tools||[];
    if((t.allowed||[]).length||forGood.length){
      const autoN=t.autoAllowed!=null ? t.autoAllowed : S.permissions.filter(p=>p.thread===t.id && p.auto && !permBy(p)).length;   // a step refused by your standing no is no use of these
      html.unshift(`<div class="allowed-line">always allowed here: ${(t.allowed||[]).map(x=>`<button class="del" data-revoke="${esc(x)}" title="stop always allowing this">${esc(toolName(x))} ✕</button>`).concat(forGood.map(([c,g])=>`<button class="del" data-revoke-class="${esc(c)}" title="stop always allowing this">${esc(g.title||c)} ✕</button>`)).join(" ")}${autoN?` · used ${autoN}×`:""}</div>`);
    }
    if(everyCls.length||everyTools.length)
      html.unshift(`<div class="allowed-line">always allowed in every thread: ${everyTools.map(x=>`<button class="del" data-revoke-all="${esc(x)}" title="stop allowing this in every thread">${esc(toolName(x))} ✕</button>`).concat(everyCls.map(([c,g])=>`<button class="del" data-revoke-all="${esc(c)}" data-kind="class" title="stop allowing this in every thread">${esc((g&&g.title)||c)} ✕</button>`)).join(" ")}</div>`);
    perms.forEach(p=>{
      const d=describe(p), why=permWhy(p);
      html.push(`<div class="perm"><b>${esc(d.what)}</b>${d.detail?`<code>${esc(d.detail)}</code>`:""}${why?`<div class="perm-why">${esc(why)}</div>`:""}<div class="row"><button class="button primary" data-perm="${esc(p.id)}" data-allow="1">allow</button>${alwaysBtns(p,d)}<button class="button" data-perm="${esc(p.id)}" data-allow="0">don't allow</button></div></div>`);
    });
    // 11 Dec: no "your no stands" note here, and the orchestrator's chat no longer lists the waiting threads' buttons
    // under its answer (they pushed the answer out of sight; the needs-you list shows those threads)
    const idleNow=t.run!=="running"&&!deciding(t)&&!S.messages.some(m=>m.thread===t.id&&(m.state==="queued"||m.state==="running"));
    if(idleNow&&!orchT&&t.status==="done"&&!summarizing(t))
      html.push(`<div class="screen done"><div class="sc-h">${icoCheck}<span>done</span></div><p>${esc(stands||"the goal is reached.")}</p>${t.left&&!/^(nothing|none|-)\b/i.test(t.left)?`<p class="sc-now">left: ${esc(t.left)}</p>`:""}<div class="sc-cta">${icoArrow}<span>write a message to reopen it</span></div></div>`);
    const conv=$("conv");
    outbox.filter(o=>o.tid===t.id).forEach(o=>html.push(`<div class="message user queued" title="${esc(o.text)}"><span class="who">outbox${esc(whenSuffix(o.at))} · not sent yet: no board connection</span><span class="q-line">${esc(clip(o.text.replace(/\s+/g," "),30))}</span></div>`));
    if(qHtml&&ansIdx<0) html.push(qHtml);           // no answer yet at all (a run that broke off before answering)
    const qd=$("q-edit"), qv=qd&&qd.value, qf=qd&&document.activeElement===qd, qs=qd&&qd.selectionStart;
    // don't wipe the user's text selection or an open right-click menu; catch up once they're gone
    const newHtml=html.join("");
    // live updates from any thread redraw the panel several times a second; replacing the chat mid-scroll cancels the
    // wheel's scrolling, so: skip redraws that change nothing, and wait while you are scrolling
    // a thread switch or loading older messages always redraws at once; the old thread's scroll offset never carries over
    const force=sw||convGrow, scrolling=!force&&Date.now()-userScrollAt<1200;
    if(scrolling && !convTimer) convTimer=setTimeout(()=>{ convTimer=null; renderPanel(); },1300);
    if(!sw&&pressed){ convPending=true; }
    else if(!force&&(ctx||selInConv()||scrolling)){ convPending=true; }
    else if(!force&&newHtml===convDrawn && conv.childElementCount){ convPending=false; }
    else { convPending=false; const prevTop=conv.scrollTop, h0=conv.scrollHeight;
      const af=document.activeElement, focusPath=af&&conv.contains(af)&&af.matches&&af.matches('[data-fpath]')?af.dataset.fpath:null;
      conv.innerHTML=newHtml; convDrawn=newHtml;
      fileHydrate(conv);
      if(focusPath){ const next=[...conv.querySelectorAll('[data-fpath][data-fok="1"]')].find(el=>el.dataset.fpath===focusPath); if(next) try{ next.focus({preventScroll:true}); }catch(e){} }
      convSel=t.id;
      if(readingChat) conv.scrollTop=prevTop+(convGrow?conv.scrollHeight-h0:0);
      else toLatest();
      convGrow=false; chatTop=conv.scrollTop; }
    updateDock();
    const qn=$("q-edit"); if(qn&&qd){ qn.value=qv; if(qf){ qn.focus({preventScroll:true}); qn.setSelectionRange(qs,qs); } }   // keep an edit in progress across live updates
  }
  // buttons you dismissed on an earlier orchestrator answer (kept in this browser)
  const DISMISS_KEY="board.dismissed"; let dismissed=new Set();
  try{ dismissed=new Set(JSON.parse(localStorage.getItem(DISMISS_KEY)||"[]")); }catch(e){}
  function saveDismissed(){ try{ localStorage.setItem(DISMISS_KEY,JSON.stringify([...dismissed].slice(-300))); }catch(e){} }
  // the threads a set of orchestrator buttons acts on: "Send T07: …" or a "T07: …" label
  const optTargets=opts=>[...new Set((opts||[]).map(o=>((o.text||"").match(/^Send\s+(T\d+)\b/)||(o.label||"").match(/^(T\d+)\b/)||[])[1]).filter(Boolean))];
  // a question's words without times, numbers and punctuation: "Independent architecture review (20:21)" and "(20:45)"
  // are the same ask
  const askKey=s=>String(s||"").toLowerCase().replace(/^send\s+t\d+\s*:\s*/,"").replace(/\d{1,2}:\d{2}/g,"").replace(/[^a-z0-9]+/g," ").trim();
  // near-identical: the same words, or nine in ten of them shared
  const sameAsk=(a,b)=>{ const x=askKey(a), y=askKey(b); if(!x||!y) return false; if(x===y) return true;
    const A=new Set(x.split(" ")), B=new Set(y.split(" ")); let n=0; A.forEach(w=>{ if(B.has(w)) n++; });
    return n/Math.max(A.size,B.size)>=0.9; };
  // what you write yourself in a row (not the orchestrator's events, an agent's message or a scheduled check-in)
  const ownMsg=x=>x.principal==="user"||(x.principal==="board"&&x.via==="button");
  // the fate of a set of buttons under answer m (5 Dec): "" while it is open, otherwise why it is closed:
  //   "dismissed" you hid it · "answered" you clicked one of its buttons or wrote to the row after it · "answered in T07"
  //   every thread its buttons act on got a newer message · "superseded" a newer answer in the same row replaced it (newer)
  function qFate(m, opts, newer){
    if(!m) return "superseded";
    if(dismissed.has(m.id)) return "dismissed";
    const since=m.answeredAt||m.at||"", after=S.messages.filter(x=>x.thread===m.thread&&ownMsg(x)&&(x.at||"")>=since&&x.id!==m.id);
    if((opts||[]).some(o=>after.some(x=>sameAsk(x.text,o.text||o.label)))) return "answered";
    const tg=optTargets(opts);
    if(tg.length && tg.every(id=>S.threads[id]?.status==="done"||S.messages.some(x=>x.thread===id&&(x.at||"")>since))) return "answered in "+tg.join(", ");
    return newer ? "superseded" : after.length ? "answered" : "";
  }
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
  const qGone=f=>f&&f!=="dismissed" ? `<div class="q-gone">${esc(f==="superseded"?"superseded by a newer answer":f)} ✓</div>` : "";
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
  // Keep following late media and dock resizes until the reader scrolls up.
  function toLatest(){ const c=$("conv"); c.scrollTop=c.scrollHeight; chatTop=c.scrollTop; }
  function followLate(){ if(view==="chat"&&convSel===sel&&!readingChat) toLatest(); }
  if(window.ResizeObserver) new ResizeObserver(followLate).observe($("conv"));
  $("conv").addEventListener("load",followLate,true);
  if(document.fonts) document.fonts.ready.then(followLate);
  // load the PAGE messages before the first one shown
  function older(){ const t=S.threads[sel]; if(view!=="chat"||!t||!convMore||convGrow) return;
    readingChat=true;
    const all=threadMsgs(t.id), i=all.findIndex(m=>m.id===convFirst); if(i<=0){ loadOlder(t.id); return; }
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
  // ---- hairline bridge (owner-approved Option A): the 40px middle bar between the panel and the workspace picks the
  // workspace's view: boards, threads (the list) or stats; settings sits at its bottom. its icons rest invisible and
  // appear on hover or keyboard focus; the active view keeps a small green dot
  const MAIN_VIEW_KEY="board.mainView";
  function syncView(){
    document.body.dataset.mainView=mainView;
    document.querySelectorAll("#bridge [data-view-go]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.viewGo===mainView)));
    if(mainView==="boards") renderBoards();
    const app=$("who"); if(app){ const was=!app.hidden; app.hidden=mainView!=="settings";
      if(mainView==="settings"&&!was) settingsEnter(); }
  }
  function setMainView(v){
    if(!["boards","threads","stats","settings"].includes(v)) v="threads";
    // leaving the app an app link named drops the link from the address (openDeepLink sets it again when it opens one)
    if(location.hash.startsWith("#app/")&&!location.hash.startsWith("#app/"+v+"/")&&location.hash!=="#app/"+v) history.replaceState(null,"",sel?"#"+sel:location.pathname+location.search);
    mainView=v;
    try{ localStorage.setItem(MAIN_VIEW_KEY,v==="stats"||v==="settings"?"threads":v); }catch(_){}   // the stats keep their own memory (dashKeep)
    if(typeof dashShow==="function"&&(v==="stats")!==!!dashOn){ dashShow(v==="stats"); return; }   // dashShow syncs the view
    syncView();
  }
  // ---- boards view: this board and the boards federated with it, as cards left to right (one card when it stands alone).
  // threads never appear here; they stay in the threads view
  function boardsList(){
    const fed=typeof fleet==="object"&&fleet&&(fleet.role==="master"||fleet.role==="hybrid")&&Array.isArray(fleet.nodes)&&fleet.nodes.length>0;
    const local=threads.filter(t=>!isOrch(t)), me=fed?fleet.nodes.find(n=>n.self):null;
    const count=k=>local.filter(t=>tabOf(t)===k).length;
    const mine={board:String((me&&me.board)||(fleet&&fleet.board)||"this board"),self:true,healthy:connected,role:fed?String(fleet.role):"standalone",
      threads:local.length,working:count("working"),need:count("need")};
    return [mine,...(fed?fleet.nodes.filter(n=>!n.self):[])];
  }
  function boardCard(n){
    const tone=n.healthy?"ok":"err", role=n.self?`this board · ${n.role}`:"federated peer";
    const meta=n.self?(connected?"live":"offline"):[ageText(n.mirror_age_s),n.carrier,!n.healthy&&n.error?String(n.error).slice(0,60):""].filter(Boolean).join(" · ");
    return `<article class="board-card" data-board="${esc(n.board)}" data-self="${n.self?"1":"0"}" data-tone="${tone}">`
      +`<header class="board-card-h">${fcDot(tone)}<b>${esc(n.board)}</b><span class="board-role">${esc(role)}</span></header>`
      +`<dl class="board-nums"><div><dt>threads</dt><dd>${esc(n.threads||0)}</dd></div><div><dt>working</dt><dd>${esc(n.working||0)}</dd></div><div><dt>needs you</dt><dd>${esc(n.need||0)}</dd></div></dl>`
      +`<p class="board-meta">${esc(meta)}</p>`
      +(n.self?`<button type="button" class="act board-open" data-view-go="threads">open threads</button>`:"")+`</article>`;
  }
  function renderBoards(){
    const list=boardsList(), n=$("n-boards"); if(n) n.textContent=String(list.length);
    const row=$("boards-row"); if(!row||mainView!=="boards") return;
    const html=list.map(boardCard).join("");
    if(row._h!==html){ row.innerHTML=html; row._h=html; }
  }
  // ---- fleet canvas (owner-approved Option A+B hybrid): the left panel stays the fixed Supervisor anchor; right of it the
  // canvas shows the list (the table, unchanged), fractal tiles (A: root 4x on the left, 2x active/alert, 1x quiet leaves to
  // the right), vertical orchestrator chat columns that collapse sideways into slim rails, or both (split). a tile, a
  // column's thread or result card opens the right-side inspection drawer (B); the Supervisor panel never moves.
  const FC_RAIL_KEY="board.canvas.rails";
  const fc={view:"list",rails:new Set(),orchs:[],orchAt:0,orchSig:"",orchBusy:false,orchMissing:false,
    ins:{open:false,kind:"",id:"",cards:null,cardsFor:"",note:"",err:"",busy:false}};
  try{ const r=JSON.parse(localStorage.getItem(FC_RAIL_KEY)||"[]"); if(Array.isArray(r)) fc.rails=new Set(r.filter(x=>typeof x==="string").slice(0,32)); }catch(_){}
  // a thread's quiet status tone: green carries "fine" with no word; amber wants you; terracotta is stopped or failing
  const fcTone=t=>{ if(!t) return "ok";
    if(t.outage||t.run==="error"||t.run==="failed"||t.status==="error"||(t.limit&&t.limit.rest==="outage")) return "err";
    const tab=tabOf(t); return tab==="need"||tab==="paused"?"warn":"ok"; };
  const fcName=(t,n=60)=>{ const s=String(displayTitle(t)||t.id||"").replace(/\s+/g," ").trim(); return s.length>n?s.slice(0,n-1).replace(/\s+\S*$/,"")+"…":s; };
  const fcDot=tone=>`<i class="fc-dot fc-${tone==="err"?"err":tone==="warn"?"warn":"ok"}" aria-hidden="true"></i>`;
  const fcActiveOrchs=()=>fc.orchs.filter(o=>o&&o.orch_id&&o.orch_id!=="base"&&o.role!=="base"&&o.status!=="retired");
  async function fcLoadOrchs(force=false){
    if(fc.orchBusy||fc.orchMissing||(!force&&Date.now()-fc.orchAt<10000)) return;
    fc.orchBusy=true;
    try{ const r=await fetchWithin("/api/orchestrators",{cache:"no-store"},10000);
      if(r.status===404){ fc.orchMissing=true; fc.orchs=[]; }
      else if(r.ok){ const j=await r.json().catch(()=>({})); fc.orchs=Array.isArray(j.orchestrators)?j.orchestrators:[]; }
      fc.orchAt=Date.now();
    }catch(_){} finally{ fc.orchBusy=false; }
    fcRender();
  }
  // the tiles: ORCH is the 4x root; active scoped orchestrators and threads that need you are 2x; the rest are 1x leaves.
  // done and archived threads stay in the list, not the canvas
  function fcTiles(){
    const list=Object.values(S.threads||{}).filter(t=>t&&t.id);
    const orch=list.find(isOrch), out={four:[],two:[],one:[]};
    const open_=list.filter(t=>!isOrch(t)&&t.status!=="done"&&tabOf(t)!=="done");
    if(orch) out.four.push({kind:"thread",id:orch.id,tone:fcTone(orch),name:"supervisor orch",badge:String(list.filter(t=>!isOrch(t)&&busy(t)).length||""),dots:open_.slice(0,48).map(fcTone)});
    for(const o of fcActiveOrchs()){ const p=o.progress&&typeof o.progress==="object"?o.progress:null;
      out.two.push({kind:"orch",id:String(o.orch_id),tone:o.status==="active"?"ok":"warn",name:String(o.summary||o.orch_id),badge:p?`${p.finished||0}/${p.total||0}`:"",dots:(Array.isArray(o.scope_thread_ids)?o.scope_thread_ids:[]).slice(0,24).map(tid=>fcTone(S.threads[tid]))}); }
    const rest=list.filter(t=>!isOrch(t)&&t.status!=="done"&&tabOf(t)!=="done")
      .sort((a,b)=>((tabOf(a)==="need")===(tabOf(b)==="need")?0:tabOf(a)==="need"?-1:1)||(lastAct[b.id]||0)-(lastAct[a.id]||0)||a.id.localeCompare(b.id));
    for(const t of rest){ const tone=fcTone(t), tile={kind:"thread",id:t.id,tone,name:fcName(t),badge:tone==="warn"&&tabOf(t)==="need"?"you":""};
      if((tone!=="ok")&&out.two.length<6) out.two.push(tile); else if(out.one.length<24) out.one.push(tile); }
    return out;
  }
  function fcTile(x,size){
    const sel_=fc.ins.open&&fc.ins.kind===x.kind&&fc.ins.id===x.id;
    return `<button type="button" class="fc-tile fc-${size}" data-fc-tile="${esc(x.id)}" data-fc-kind="${esc(x.kind)}" data-tone="${esc(x.tone)}" aria-pressed="${sel_?"true":"false"}" title="${esc(x.id+" · "+x.name)}">`
      +`<span class="fc-tile-h">${fcDot(x.tone)}<b>${esc(x.id)}</b>${x.badge?`<span class="fc-badge">${esc(x.badge)}</span>`:""}</span>`
      +(size==="x1"?"":`<span class="fc-tile-n">${esc(x.name)}</span>`)
      +(Array.isArray(x.dots)&&x.dots.length?`<span class="fc-matrix" aria-hidden="true">${x.dots.map(fcDot).join("")}</span>`:"")+`</button>`;
  }
  // federated boards as a calm read-only strip under the tiles (not tiles: they open no inspector)
  function fcPeerBand(){
    if(typeof fleet!=="object"||!fleet||(fleet.role!=="master"&&fleet.role!=="hybrid")||!Array.isArray(fleet.nodes)) return "";
    const peers=fleet.nodes.filter(n=>!n.self); if(!peers.length) return "";
    return `<div class="fc-band fc-bandpeers" aria-label="federated boards">`+peers.map(n=>`<span class="fc-peer" data-fc-peer="${esc(n.board)}" data-tone="${n.healthy?"ok":"err"}" title="${esc("board "+n.board+" · "+(n.carrier||""))}">${fcDot(n.healthy?"ok":"err")}<b>${esc(n.board)}</b> <span>${esc(`${n.threads||0} threads · ${n.working||0} working`)}</span></span>`).join("")+`</div>`; }
  function fcTilesHtml(){
    const t=fcTiles();
    if(!t.four.length&&!t.two.length&&!t.one.length) return `<div class="fc-tiles" id="fc-tiles"><p class="fc-empty">no boards or threads yet</p></div>`;
    return `<div class="fc-tiles" id="fc-tiles" aria-label="fleet tiles">`
      +`<div class="fc-band fc-band4">${t.four.map(x=>fcTile(x,"x4")).join("")}</div>`
      +(t.two.length?`<div class="fc-band fc-band2">${t.two.map(x=>fcTile(x,"x2")).join("")}</div>`:"")
      +(t.one.length?`<div class="fc-band fc-band1">${t.one.map(x=>fcTile(x,"x1")).join("")}</div>`:"")+fcPeerBand()+`</div>`;
  }
  // a message as one calm line (no streaming details): the answer's first sentence, or what was asked
  const fcLine=m=>{ const s=String((m&&(m.answer||m.text))||"").replace(/\s+/g," ").trim(); return s.length>220?s.slice(0,219).replace(/\s+\S*$/,"")+"…":s; };
  function fcColumns(){
    const cols=[], orch=Object.values(S.threads||{}).find(isOrch);
    const isFed=typeof fleet==="object"&&fleet&&(fleet.role==="master"||fleet.role==="hybrid")&&Array.isArray(fleet.nodes);
    const me=isFed?fleet.nodes.find(n=>n.self):null;
    if(orch) cols.push({id:"base",title:isFed?"master "+String((me&&me.board)||fleet.board||"")+" · self":"base orch",tone:fcTone(orch),kind:"base",n:me||null});
    for(const o of fcActiveOrchs()) cols.push({id:String(o.orch_id),title:String(o.orch_id),tone:o.status==="active"?"ok":"warn",kind:"scoped",o});
    if(isFed)
      for(const n of fleet.nodes.filter(x=>!x.self).slice(0,4)) cols.push({id:"peer:"+String(n.board),title:"peer "+String(n.board),tone:n.healthy?"ok":"err",kind:"peer",n});
    return cols;
  }
  // compact health line of a board: mirror age, thread/working counts and the quota throttle state when it has one
  function fcMeta(n){ if(!n) return "";
    const q=n.quota&&typeof n.quota==="object"?n.quota:null, thr=q&&(q.throttle_state||q.throttle||q.state);
    const bits=[n.self?"live":ageText(n.mirror_age_s), `${n.threads||0} threads`, `${n.working||0} working`];
    if(n.need) bits.push(`${n.need} need`);
    if(thr&&thr!==false&&thr!=="ok"&&thr!=="green") bits.push("quota "+(thr===true?"throttled":String(thr)));
    if(!n.healthy&&n.error) bits.push(String(n.error).slice(0,60));
    return `<p class="fc-meta">${bits.map(esc).join(" · ")}</p>`; }
  function fcColBody(c){
    if(c.kind==="base"){
      const msgs=threadMsgs("ORCH").filter(m=>!m.compact).slice(-6);
      return fcMeta(c.n)+(msgs.length?msgs.map(m=>`<p class="fc-msg${m.by==="you"?" fc-you":""}">${esc(fcLine(m))}</p>`).join(""):`<p class="fc-empty">quiet</p>`);
    }
    if(c.kind==="scoped"){
      const scope=Array.isArray(c.o.scope_thread_ids)?c.o.scope_thread_ids:[];
      return (c.o.summary?`<p class="fc-msg">${esc(c.o.summary)}</p>`:"")
        +scope.map(tid=>{ const t=S.threads[tid]; return `<button type="button" class="fc-chip" data-fc-tile="${esc(tid)}" data-fc-kind="thread">${fcDot(fcTone(t))}<b>${esc(tid)}</b><span>${esc(t?fcName(t,40):"")}</span></button>`; }).join("");
    }
    const rows=(fleet.threads||[]).filter(r=>String(r.board)===String(c.n.board)).slice(0,8);
    return fcMeta(c.n)+(rows.length?rows.map(r=>`<p class="fc-msg"><b>${esc(r.thread)}</b> ${esc(r.title||"")}</p>`).join(""):`<p class="fc-empty">quiet</p>`);
  }
  function fcColumnsHtml(){
    const cols=fcColumns();
    if(!cols.length) return `<div class="fc-cols" id="fc-cols"><p class="fc-empty">no orchestrators yet</p></div>`;
    return `<div class="fc-cols" id="fc-cols" aria-label="orchestrator chat columns">`+cols.map(c=>{ const rail=fc.rails.has(c.id);
      return `<section class="fc-col${rail?" fc-rail":""}" data-fc-col="${esc(c.id)}" aria-label="${esc(c.title)}">`
        +`<header class="fc-col-h">${fcDot(c.tone)}<b class="fc-col-t">${esc(c.title)}</b>`
        +`<button type="button" class="fc-col-x" data-fc-collapse="${esc(c.id)}" aria-expanded="${rail?"false":"true"}" aria-label="${esc((rail?"expand ":"collapse ")+c.title)}" title="${rail?"expand":"collapse"}">${rail?"›":"‹"}</button></header>`
        +(rail?"":`<div class="fc-col-b">${fcColBody(c)}</div>`)+`</section>`; }).join("")+`</div>`;
  }
  function fcRender(){
    const box=$("fleet-canvas"); if(!box) return;
    document.body.dataset.fleetCanvas=fc.view;
    const on=fc.view!=="list";
    box.hidden=!on;
    if(on){
      const html=(fc.view==="tiles"||fc.view==="split"?fcTilesHtml():"")+(fc.view==="columns"||fc.view==="split"?fcColumnsHtml():"");
      if(box.dataset.drawn!==html){ const sc=[...box.querySelectorAll(".fc-col-b")].map(e=>e.scrollTop); box.innerHTML=html; box.dataset.drawn=html;
        box.querySelectorAll(".fc-col-b").forEach((e,i)=>{ if(sc[i]!=null) e.scrollTop=sc[i]; }); }
      // a thread moving into or out of a scoped orchestrator asks for the orchestrators again at once
      const sig=Object.values(S.threads||{}).map(t=>t&&t.orchId?t.id+":"+t.orchId:"").filter(Boolean).sort().join(",");
      if(connected) fcLoadOrchs(sig!==fc.orchSig); fc.orchSig=sig;
    }else if(box.innerHTML){ box.innerHTML=""; box.dataset.drawn=""; }
    fcRenderInspect();
  }
  setInterval(()=>{ if(fc.view!=="list"&&connected&&!document.hidden) fcLoadOrchs(false); },15000);
  function fcToggleRail(id){ if(fc.rails.has(id)) fc.rails.delete(id); else fc.rails.add(id);
    try{ localStorage.setItem(FC_RAIL_KEY,JSON.stringify([...fc.rails])); }catch(_){} fcRender(); }
  // ---- the inspection drawer (Option B)
  function fcInspectHtml(){
    const s=fc.ins;
    const head=(tone,title,sub)=>`<header class="fc-ins-h">${fcDot(tone)}<b>${esc(title)}</b><button type="button" class="fc-ins-x" id="fc-ins-close" aria-label="close inspection" title="close">✕</button></header>`+(sub?`<p class="fc-ins-sub">${esc(sub)}</p>`:"");
    if(s.kind==="orch"){
      const o=fc.orchs.find(x=>String(x.orch_id)===s.id);
      if(!o) return head("warn",s.id,"no longer reported");
      const scope=Array.isArray(o.scope_thread_ids)?o.scope_thread_ids:[], p=o.progress&&typeof o.progress==="object"?o.progress:null;
      return head(o.status==="active"?"ok":"warn",String(o.orch_id),String(o.summary||""))
        +`<div class="fc-ins-meta">${esc(o.role||"batch")}${p?" · "+esc(`${p.finished||0}/${p.total||0} done`):""}${o.pending_event_count?" · "+esc(o.pending_event_count)+" pending":""}</div>`
        +`<div class="fc-ins-list">${scope.map(tid=>{ const t=S.threads[tid]; return `<button type="button" class="fc-chip" data-fc-tile="${esc(tid)}" data-fc-kind="thread">${fcDot(fcTone(t))}<b>${esc(tid)}</b><span>${esc(t?fcName(t,40):"")}</span></button>`; }).join("")}</div>`;
    }
    const t=S.threads[s.id];
    if(!t) return head("warn",s.id,"not on this board");
    const tab=tabOf(t), msgs=threadMsgs(t.id).filter(m=>!m.compact).slice(-5);
    const cards=Array.isArray(s.cards)&&s.cardsFor===t.id?s.cards:null;
    const cardHtml=isOrch(t)?"":cards==null?`<p class="fc-empty">${s.busy?"loading cards…":""}</p>`:cards.length?cards.map(c=>{
      const st=String(c.status||"open"), open=st==="open", arts=Array.isArray(c.artifacts)?c.artifacts:[];
      const links=arts.map(a=>{ const href=safeUri(a.ref||a.url||"",false), lbl=esc(a.label||a.kind||"artifact"); return href?`<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${lbl}</a>`:`<span>${lbl}</span>`; }).join(" · ");
      return `<div class="fc-card" data-fc-card="${esc(c.card_id)}"><b>${esc(c.title||"result card")}</b>${c.summary?`<p>${esc(c.summary)}</p>`:""}${links?`<div class="fc-ins-meta">${links}</div>`:""}`
        +(open?`<div class="fc-row"><button type="button" class="fc-btn fc-primary" data-fc-settle="${esc(c.card_id)}" data-fc-status="settled">settle</button><button type="button" class="fc-btn" data-fc-settle="${esc(c.card_id)}" data-fc-status="dismissed">dismiss</button></div>`:`<div class="fc-ins-meta">${esc(st)}</div>`)+`</div>`; }).join(""):"";
    return head(fcTone(t),t.id,fcName(t,140))
      +`<div class="fc-ins-meta">${esc(LABEL[tab]||tab)}${t.engine?" · "+esc(t.engine):""}</div>`
      +(t.goal?`<p class="fc-ins-goal">${esc(String(t.goal).slice(0,400))}</p>`:"")
      +`<div class="fc-ins-feed">${msgs.map(m=>`<p class="fc-msg${m.by==="you"?" fc-you":""}">${esc(fcLine(m))}</p>`).join("")||`<p class="fc-empty">quiet</p>`}</div>`
      +(cardHtml?`<div class="fc-ins-cards">${cardHtml}</div>`:"")
      +(s.err?`<p class="fc-ins-err">${esc(s.err)}</p>`:"")+(s.note?`<p class="fc-ins-note">${esc(s.note)}</p>`:"")
      +`<form class="fc-steer" id="fc-steer"><label class="fc-sr" for="fc-steer-msg">steer ${esc(t.id)}</label><textarea id="fc-steer-msg" rows="2" placeholder="steer ${esc(t.id)}" autocomplete="off"></textarea>`
      +`<div class="fc-row"><button type="submit" class="fc-btn fc-primary">send</button><button type="button" class="fc-btn" data-fc-open="${esc(t.id)}">open in supervisor</button></div></form>`;
  }
  /* the drawer docks below the header bar so every top-right control stays visible and clickable */
  function fcDockDrawer(){
    const tb=document.querySelector(".toolbar"); if(!tb) return;
    const b=tb.getBoundingClientRect().bottom;
    document.documentElement.style.setProperty("--fc-ins-top",Math.max(23,Math.ceil(b)+8)+"px");
  }
  window.addEventListener("resize",()=>{ if(fc.ins.open) fcDockDrawer(); });
  window.addEventListener("scroll",()=>{ if(fc.ins.open) fcDockDrawer(); },{passive:true});
  function fcRenderInspect(){
    const dr=$("fc-inspect"); if(!dr) return;
    dr.hidden=!fc.ins.open; document.body.classList.toggle("fc-inspecting",fc.ins.open);
    if(fc.ins.open) fcDockDrawer();
    if(!fc.ins.open){ if(dr.innerHTML) dr.innerHTML=""; dr.dataset.drawn=""; return; }
    const html=fcInspectHtml();
    if(dr.dataset.drawn===html) return;
    const ta=$("fc-steer-msg"), keep=ta?ta.value:"", focused=document.activeElement===ta;
    dr.innerHTML=html; dr.dataset.drawn=html;
    const nta=$("fc-steer-msg"); if(nta&&keep){ nta.value=keep; } if(nta&&focused) nta.focus({preventScroll:true});
  }
  async function fcLoadCards(tid){
    fc.ins={...fc.ins,busy:true}; fcRenderInspect();
    try{ const r=await fetchWithin("/api/threads/"+encodeURIComponent(tid)+"/cards",{cache:"no-store"},10000);
      const j=await r.json().catch(()=>({}));
      if(fc.ins.id!==tid) return;
      fc.ins={...fc.ins,busy:false,cards:r.ok&&Array.isArray(j.cards)?j.cards:[],cardsFor:tid,err:r.ok||r.status===404?"":(j.error||("HTTP "+r.status))};
    }catch(e){ if(fc.ins.id===tid) fc.ins={...fc.ins,busy:false,cards:[],cardsFor:tid,err:e.message||String(e)}; }
    fcRenderInspect();
  }
  function fcInspect(kind,id){
    if(fc.ins.open&&fc.ins.kind===kind&&fc.ins.id===id){ fcClose(); return; }
    fc.ins={open:true,kind,id,cards:null,cardsFor:"",note:"",err:"",busy:false};
    const t=kind==="thread"?S.threads[id]:null;
    if(t&&t.lazyStub) hydrateThread(id);
    fcRender();
    if(t&&!isOrch(t)) fcLoadCards(id);
    const x=$("fc-ins-close"); if(x) x.focus({preventScroll:true});
  }
  function fcClose(){ fc.ins={open:false,kind:"",id:"",cards:null,cardsFor:"",note:"",err:"",busy:false}; fcRender(); }
  async function fcSteer(){
    const ta=$("fc-steer-msg"), tid=fc.ins.id; if(!ta||!tid) return;
    const text=ta.value.trim(); if(!text){ ta.focus(); return; }
    const request_id=crypto.getRandomValues(new Uint32Array(4)).join("-");
    try{ const j=await post("/api/send",{thread:tid,text,by:"you",via:"typed",request_id});
      applySent(tid,j); ta.value=""; fc.ins={...fc.ins,note:j.steered?"sent into the running turn.":"sent.",err:""}; render();
    }catch(e){ fc.ins={...fc.ins,err:e.message||String(e)}; fcRenderInspect(); }
  }
  async function fcSettle(cid,st){
    const tid=fc.ins.id;
    try{ await post("/api/cards/"+encodeURIComponent(cid)+"/settle",{action_id:st==="dismissed"?"dismiss":"settle",status:st},15000);
      fc.ins={...fc.ins,note:st==="dismissed"?"dismissed.":"settled.",err:""}; await fcLoadCards(tid);
    }catch(e){ fc.ins={...fc.ins,err:"settle failed: "+(e.message||String(e))}; fcRenderInspect(); }
  }
  document.addEventListener("click",e=>{
    const c=e.target.closest("[data-fc-collapse]"); if(c){ fcToggleRail(c.dataset.fcCollapse); return; }
    const tl=e.target.closest("[data-fc-tile]"); if(tl){ fcInspect(tl.dataset.fcKind==="orch"?"orch":"thread",tl.dataset.fcTile); return; }
    if(e.target.closest("#fc-ins-close")){ fcClose(); return; }
    const op=e.target.closest("[data-fc-open]"); if(op){ if(S.threads[op.dataset.fcOpen]){ selectThread(op.dataset.fcOpen); revealPhonePanel("smooth"); } return; }
    const st=e.target.closest("[data-fc-settle]"); if(st){ st.disabled=true; fcSettle(st.dataset.fcSettle,st.dataset.fcStatus); }
  });
  document.addEventListener("submit",e=>{ if(e.target.id==="fc-steer"){ e.preventDefault(); fcSteer(); } });
  document.addEventListener("keydown",e=>{ if(e.key==="Escape"&&fc.ins.open&&!document.querySelector("dialog[open]")){ fcClose(); }
    if(e.key==="Enter"&&!e.shiftKey&&e.target&&e.target.id==="fc-steer-msg"){ e.preventDefault(); fcSteer(); } });
  function render(){ const act={}, key={}, msgAt={};
    // the stamps the list is ordered by, parsed once each: every live update redraws, and most stamps never change
    const stampMs=render.stamps||(render.stamps=new Map());
    const parseStamp=s=>{ if(!s) return NaN; let v=stampMs.get(s); if(v===undefined){ v=Date.parse(s); if(stampMs.size>50000) stampMs.clear(); stampMs.set(s,v); } return v; };
    for(const x of (S.messages||[])){ let mx=msgAt[x.thread]||0; for(const k of ["at","startedAt","answeredAt"]){ const v=parseStamp(x[k]); if(v>mx) mx=v; } if(mx) msgAt[x.thread]=mx; }
    Object.values(S.threads).forEach(t=>{ const v=Math.max(parseStamp(t.updated)||0, parseStamp(t.lastOutputAt)||0, msgAt[t.id]||0); act[t.id]=v; key[t.id]=v; }); lastAct=act;
    const fresh=Object.values(S.threads).sort((a,b)=>(isOrch(b)-isOrch(a)) || (key[b.id]-key[a.id]) || a.id.localeCompare(b.id));
    if(listHover&&listOrder.length){ const pos=new Map(listOrder.map((id,i)=>[id,i])), at=t=>pos.has(t.id)?pos.get(t.id):listOrder.length;
      threads=fresh.sort((a,b)=>at(a)-at(b)); }
    else threads=fresh;
    listOrder=threads.map(t=>t.id);
    renderTable(); renderPanel(); renderTray(); tick();
    scrRender();   // the screens view, when it is the one shown
    if(typeof fcRender==="function") fcRender();   // the fleet canvas (tiles / columns) and the inspection drawer, when shown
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
    if(note) errTimer=setTimeout(()=>{ note=null; showNote(); },note.until-Date.now()); showNote();
    // On a phone the table is below the panel. Bring a failed row action into view.
    if(note?.err&&view==="screens"&&matchMedia("(max-width:820px)").matches)
      document.querySelector(".panel").scrollIntoView({block:"start"}); }
  function showNote(base){ const v=$("p-sub"); if(!v) return; if(base!=null) v.dataset.base=base;
    const n=note&&Date.now()<note.until?note:null; v.textContent=n?n.text:(v.dataset.base||""); v.style.color=n&&n.err?"var(--warn-ink)":""; v.classList.toggle("said",!!n); v.classList.toggle("error",!!n&&n.err); }

  // first-sight notes: the first time a control the board added is on the page, one line under the panel's title says
  // what it is and why. each shows once, then the browser remembers it. a new control adds one entry here (its id, the
  // sentence, and when the control is there)
  const NEWS_KEY="board.news.seen";
  const NEWS=[
    {id:"queue", text:"New: a message you send while an agent is working waits in a queue you can see; edit it, send it now or remove it.",
     when:()=>S.messages.some(m=>m.state==="queued"&&m.principal==="user")},
    {id:"screens", text:"New: the screens show each question as one small card; the switch beside the panel's title shows the chat again.",
     when:()=>!!$("panel-view")},
  ];
  const newsDue=(seen)=>NEWS.find(n=>!seen.includes(n.id)&&n.when());
  function showNews(){ if(note&&Date.now()<note.until) return;   // never over what a click just said
    let seen=[]; try{ seen=JSON.parse(localStorage.getItem(NEWS_KEY)||"[]"); }catch(e){}
    const n=newsDue(seen);
    if(NEWS.every(item=>seen.includes(item.id)||item===n)) clearInterval(newsTimer);
    if(!n) return;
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
    catch(e){
      if(ac.signal.aborted) throw Object.assign(new Error("no answer in time"),{timeout:true}); throw e; }
    finally{ clearTimeout(timer); }
  }
  async function post(path, body, wait=POST_WAIT, ac=new AbortController()){
    const uid=body?.thread&&S.threads?.[body.thread]?.uuid;
    if(uid) body={...body,thread:uid};
    const timer=setTimeout(()=>ac.abort(),wait);
    let r, j;
    try{
      r=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json","X-Board-Token":BOARD_TOKEN},body:JSON.stringify(body),signal:ac.signal});
      j=await r.json().catch(()=>({}));
    }catch(e){
      if(ac.signal.reason==="stopped") throw new Error("Stopped waiting. Super may finish the current action.");
      if(ac.signal.aborted) throw Object.assign(new Error(wait===POST_WAIT?NO_ANSWER:"the board didn't answer in time. it may still have done it: look before trying again."),{timeout:true});
      throw e;
    }finally{ clearTimeout(timer); }
    if(r.status===401) throw new Error(SIGNED_OUT);
    if(!r.ok) throw Object.assign(new Error(j.error||"failed"),{status:r.status});   // .status: a 404 is a route this server doesn't have yet
    return j;
  }

  $("accept-done").addEventListener("click",async e=>{
    const button=e.currentTarget, spec=primaryActionSpec(filter);
    if(!spec.show||!spec.targets.length){
      return status(spec.kind==="accept"?"No completed threads to accept.":spec.kind==="resume"?"No paused threads to resume.":spec.kind==="stop"?"No running agents to stop.":"No waiting threads to start.");
    }
    if(spec.kind==="stop"){
      stopConfirmOpen=true;
      syncPrimaryAction();
      const go=$("stop-confirm-go"); if(go) try{ go.focus(); }catch(_){}
      return;
    }
    button.disabled=true;
    try{
      if(spec.kind==="accept"){
        const result=await post("/api/accept-done",{threads:Object.fromEntries(spec.targets.map(t=>[t.id,t.updated]))},SLOW_WAIT);
        // a row that changed since the page counted it is named, never left alone without a word
        const left=spec.targets.map(t=>t.id).filter(id=>!result.closed.includes(id));
        status((result.closed.length ? "Accepted "+result.closed.join(", ") : "No completed threads to accept.")+(left.length?" · Left alone: "+left.join(", ")+" (changed since the page counted it)":""));
      }else if(spec.kind==="resume"){
        const result=await post("/api/resume-held",{tab:"paused",threads:spec.targets.map(t=>t.id)},SLOW_WAIT);
        const r=result.resumed||[];
        status((r.length ? "Resumed "+r.join(", ") : "No paused threads to resume.")+leftAlone(result.skipped));
      }else if(spec.kind==="start"){
        const result=await post("/api/start-waiting",{threads:spec.targets.map(t=>t.id)},SLOW_WAIT);
        const parts=[];
        if((result.started||[]).length) parts.push("Started "+result.started.join(", "));
        if((result.woken||[]).length) parts.push("Woke "+result.woken.join(", "));
        status(parts.length ? parts.join(" · ") : "No scheduled or snoozed threads to start.");
      }
    }catch(err){ status(err.message,true); }
    finally{ renderTable(); }
  });
  // the selected rows a bulk stop or resume left alone, each with the server's reason: a row that changed since the
  // page drew it is named, never dropped without a word
  const leftAlone=skipped=>{ const e=Object.entries(skipped||{}); if(!e.length) return "";
    return " · Left alone: "+e.slice(0,3).map(([id,why])=>`${id} (${why})`).join(", ")+(e.length>3?` and ${e.length-3} more`:""); };
  if($("stop-confirm-no")) $("stop-confirm-no").addEventListener("click",()=>{
    stopConfirmOpen=false; syncPrimaryAction();
    const btn=$("accept-done"); if(btn&&!btn.hidden) try{ btn.focus(); }catch(_){}
  });
  if($("stop-confirm-go")) $("stop-confirm-go").addEventListener("click",async e=>{
    const btn=e.currentTarget, targets=workingStoppable();
    if(!targets.length){ stopConfirmOpen=false; syncPrimaryAction(); return status("No running agents to stop."); }
    btn.disabled=true;
    try{
      const result=await post("/api/stop-all",{threads:targets.map(t=>t.id)},SLOW_WAIT);
      const stopped=result.stopped||[];
      stopped.forEach(id=>markStopping(id));
      stopConfirmOpen=false;
      status((stopped.length ? `Stopping ${stopped.join(", ")} (moving to Paused).` : "No running agents to stop.")+leftAlone(result.skipped));
    }catch(err){ status(err.message,true); }
    finally{ btn.disabled=false; render(); }
  });
  document.addEventListener("keydown",e=>{ if(e.key==="Escape"&&stopConfirmOpen){ stopConfirmOpen=false; syncPrimaryAction(); } });

  { const relBtn=$("waiting-release-hold"), runBtn=$("waiting-run-all"), dlg=$("run-all-confirm"),
          desc=$("run-all-desc"), detail=$("run-all-detail"), cancelBtn=$("run-all-cancel"),
          closeBtn=$("run-all-x"), goBtn=$("run-all-go");
    const fmtIds=list=>{ const ids=list.map(t=>t.id); return ids.length>8?ids.slice(0,8).join(", ")+` (+${ids.length-8} more)`:ids.join(", "); };
    if(relBtn) relBtn.addEventListener("click",async()=>{
      if(waitingBusy) return;
      if(!waitingHeldThreads().length) return status("No held threads on the Waiting tab.");
      waitingBusy=true; syncWaitingBar();
      try{
        const res=await post("/api/waiting/release-hold",{},SLOW_WAIT);
        const r=res.released||[];
        status(r.length?`Released hold on ${r.length} thread(s): ${r.join(", ")}.`:"No held threads on the Waiting tab.");
        render();
      }catch(err){ status(err.message,true); }
      finally{ waitingBusy=false; renderTable(); }
    });
    const shutConfirm=()=>{ if(dlg&&dlg.open) dlg.close(); };
    if(runBtn&&dlg) runBtn.addEventListener("click",()=>{
      if(waitingBusy) return;
      const runnable=waitingRunnableThreads(), deps=waitingDepThreads(), held=waitingHeldThreads();
      if(!runnable.length) return status("No waiting threads to run.");
      desc.textContent=deps.length
        ? `Warning: continuing will also force-start ${deps.length} thread${deps.length===1?"":"s"} waiting on startWhen or upstream dependencies before their conditions are met.`
        : "Warning: Run All force-starts every runnable thread on the Waiting tab, including any threads waiting on startWhen or upstream dependencies.";
      const parts=[];
      if(deps.length) parts.push(`startWhen / dependency (${deps.length}): ${fmtIds(deps)}`);
      if(held.length) parts.push(`held (${held.length}): ${fmtIds(held)}`);
      const other=runnable.filter(t=>!isWaitingDep(t)&&!isWaitingHeld(t));
      if(other.length) parts.push(`other waiting (${other.length}): ${fmtIds(other)}`);
      detail.textContent=parts.join(" · ");
      detail.hidden=!parts.length;
      if(goBtn) goBtn.disabled=false;
      if(!dlg.open) dlg.showModal();
      if(cancelBtn) cancelBtn.focus();
    });
    if(cancelBtn) cancelBtn.addEventListener("click",shutConfirm);
    if(closeBtn) closeBtn.addEventListener("click",shutConfirm);
    if(dlg) dlg.addEventListener("click",e=>{ if(e.target===dlg) shutConfirm(); });
    if(goBtn) goBtn.addEventListener("click",async()=>{
      if(waitingBusy) return;
      waitingBusy=true; goBtn.disabled=true; syncWaitingBar();
      try{
        const res=await post("/api/waiting/run-all",{confirm:true},SLOW_WAIT);
        shutConfirm();
        const s=res.started||[];
        status(s.length?`Started ${s.length} waiting thread(s): ${s.join(", ")}.`:"No waiting threads to run.");
        render();
      }catch(err){ status(err.message,true); }
      finally{ waitingBusy=false; if(goBtn) goBtn.disabled=false; renderTable(); }
    });
  }

  // the orchestrator's review round (board/rounds.py): its setting and its last result, one line
  const roundsOf=()=>((S.threads||{}).ORCH||{}).rounds||{};   // sent on ORCH's thread (board/payload.py)
  const roundsCfg=()=>{ const r=roundsOf(); return {on:r.on!==false, every:r.every_min||15}; };
  function roundsLine(){ const r=roundsOf(), c=roundsCfg(), l=r.last;
    return !c.on ? "review round: off (settings menu)" : `review round every ${c.every} min · `+(l?`last ${hm(l.at)}: ${l.result}`:"none yet"); }
  function roundsLabel(){ const c=roundsCfg(); return c.on?`review round: every ${c.every} min`:"review round: off"; }

  // board actions (settings app, general tab): restart the board, update and restart
  { const menu=$("board-menu"), note=$("menu-note");
    const say=t=>{ note.textContent=t; note.hidden=false; };
    menu.addEventListener("click",async e=>{ const it=e.target.closest("[data-menu]"); if(!it) return; e.stopPropagation();
      if(it.dataset.menu==="update"){
        // the board's folder takes main now (a fast-forward) and restarts when Python code changed
        say("updating…");
        let j; try{ j=await post("/api/update-now",{},SLOW_WAIT); }catch(err){ say(err.message); return; }
        showUpdate(j);
        if(j.state!=="restarting"){ say(j.state==="current"?"up to date.":`not updated: ${j.why||j.state}`); return; }
        say("restarting…"); await backAfterRestart(); return; }
      if(it.dataset.menu==="restart"){
        try{ await post("/api/restart",{},SLOW_WAIT); }catch(err){ say(err.message); return; }
        say("restarting…"); await backAfterRestart();
      } });
    // the new board has a new page token: reload once it answers again
    async function backAfterRestart(){
      const t0=Date.now(); await new Promise(r=>{setTimeout(r,1500);});
      while(Date.now()-t0<60000){ try{ const r=await fetchWithin("/api/state",{cache:"no-store"},3000); if(r.ok||r.status===401||r.status===403){ saveDrafts(); if(sel) history.replaceState(null,"","#"+sel); location.reload(); return; } }catch(_){}   // a check that hangs is dropped after 3 s, so the loop keeps its minute
        await new Promise(r=>{setTimeout(r,1000);}); }
      say("the board didn't come back within a minute: start it with start-board.cmd.");
    }
  }

  // keeping the board current (board/selfupdate.py): only show pending/held/disabled update state (never running commit SHA)
  function updateText(u){ if(!u) return "";
    return u.state==="ready"?`update ready: ${u.why}`:u.state==="held"?`update held: ${u.why}`:u.state==="off"?`no self-update: ${u.why}`:""; }
  function showUpdate(u){
    const v=$("menu-ver"), n=$("upd-note"), b=$("menu-update"); if(!v||!u) return;
    const notice=$("notice");
    notice.textContent=u.saveProblem||"";
    notice.hidden=!u.saveProblem;
    const txt=updateText(u);
    v.textContent=txt; v.hidden=!txt;
    const pend=u.state==="ready"||u.state==="held";
    n.hidden=!pend; n.textContent=u.state==="held"?"update held":"update ready"; n.title=pend?u.why:"";
    b.hidden=!pend; }
  async function loadUpdate(){ try{ const r=await fetchWithin("/api/update",{cache:"no-store"},5000); if(r.ok) showUpdate(await r.json()); }catch(_){} }
  loadUpdate(); setInterval(loadUpdate,60000);
  loadFleet(); setInterval(loadFleet,10000);
  // the user is here: a click or a key tells the board (once a minute at most), so no update restarts under them
  { let sent=0; const seen=()=>{ const t=Date.now(); if(t-sent<60000) return; sent=t; post("/api/seen",{}).catch(()=>{}); };
    ["pointerdown","keydown","wheel"].forEach(ev=>document.addEventListener(ev,seen,{capture:true,passive:true})); }

  let settingsData=null;
  // the settings app's tabs (the shared canvas tab skeleton) and where each server group of settings is drawn
  const settingsPanels={general:"settings-general",engines:"settings-engines",federation:"settings-federation",plugins:"settings-plugins",appearance:"settings-appearance"};
  const settingsGroups={"Runs":"settings-runs","Reviews":"settings-reviews","Limits & Safety":"settings-limits"};
  const settingsOn=()=>mainView==="settings";
  const engineOptions=(value)=>["codex","claude","antigravity","pi"].map(e=>`<option${e===value?" selected":""}>${e}</option>`).join("");
  function routeRow(from="codex",to="claude") { return `<div class="settings-route"><select aria-label="From engine">${engineOptions(from)}</select><span>→</span><select aria-label="To engine">${engineOptions(to)}</select><button type="button" class="qb" data-remove-route aria-label="Remove route">×</button></div>`; }
  function envOverrideHtml(it){
    const ov=it&&it.env_override;
    if(!ov) return "";
    const eff=ov.effective===0?"off":`${ov.effective} min`;
    return `Overridden by <code>${esc(ov.var)}=${esc(ov.value)}</code> (effective: ${esc(eff)}). Saved value applies when unset.`;
  }
  function settingField(it){
    const attrs=`data-setting="${esc(it.key)}" id="setting-${esc(it.key)}"`;
    let input;
    if(it.type==="choice") input=`<select ${attrs}>${it.options.map(v=>`<option value="${esc(v)}"${v===it.value?" selected":""}>${esc(v==="local"?"this pc":v==="auto"&&it.key==="self_update.mode"?"auto with canary":v==="manual"?"manual — Update & Restart":v)}</option>`).join("")}</select>`;
    else if(it.type==="bool") input=`<input ${attrs} type="checkbox"${it.value?" checked":""}>`;
    else if(it.type==="routes") input=`<div ${attrs}>${Object.entries(it.value).map(([f,t])=>routeRow(f,t)).join("")}<button class="button" type="button" data-add-route>Add route</button></div>`;
    else if(it.type==="mapping") input=`<textarea ${attrs} rows="3" placeholder='{"owner/repo":"trunk"}'>${esc(JSON.stringify(it.value,null,2))}</textarea>`;
    else input=`<input ${attrs} type="${["int","number"].includes(it.type)?"number":"text"}" ${it.min!==undefined?`min="${it.min}"`:""} ${it.max!==undefined?`max="${it.max}"`:""} value="${esc(it.type==="order"?it.value.join(" → "):it.value)}">`;
    const envHtml=envOverrideHtml(it);
    const hintHtml=envHtml?`<p class="who-note settings-env-hint" data-env-override="${esc(it.key)}">${envHtml}</p>`:"";
    return `<div class="settings-field"><label for="setting-${esc(it.key)}">${esc(it.title)}</label>${input}${hintHtml}</div>`;
  }

  function renderDecisionSettings(){
    if(!settingsData) return;
    const presets=settingsData.decision_presets||[], active=settingsData.decision_preset||"";
    const box=$("decisions-presets");
    if(box){
      box.innerHTML=presets.map(p=>`<button type="button" class="decisions-preset" data-decision-preset="${esc(p.id)}" aria-pressed="${p.id===active}"><b>${esc(p.title)}</b><span>${esc(p.about)}</span></button>`).join("");
      box.querySelectorAll("[data-decision-preset]").forEach(btn=>btn.onclick=async()=>{
        const pid=btn.dataset.decisionPreset;
        box.querySelectorAll("button").forEach(b=>{b.disabled=true;});
        $("settings-status").textContent="Applying preset…";
        try{
          const d=await post("/api/decision-preset",{preset:pid});
          if(d.settings) settingsData=d.settings;
          if(d.policy&&Array.isArray(d.policy.groups)){ whoPol=d.policy; whoAsk=null; whoDraw(); }
          renderDecisionSettings();
          const chosen=(settingsData.decision_presets||[]).find(x=>x.id===pid);
          $("settings-status").textContent=`Applied "${chosen?chosen.title:pid}" preset`;
        }catch(e){
          $("settings-status").textContent="Preset failed: "+e.message;
        }finally{
          box.querySelectorAll("button").forEach(b=>{b.disabled=false;});
        }
      });
    }
    const fields=settingsData.groups.filter(g=>g.name==="Decisions").flatMap(g=>g.items).map(settingField).join("");
    $("settings-events").innerHTML=fields;
    const autoEl=$("setting-auto_accept_complete"), minsEl=$("setting-auto_accept_complete_after_minutes");
    if(autoEl&&minsEl){
      minsEl.addEventListener("input",()=>{ if(Number(minsEl.value)>0) autoEl.checked=true; });
      autoEl.addEventListener("change",()=>{ if(!autoEl.checked&&Number(minsEl.value)>0) minsEl.value="0"; });
    }
  }

  let handoverState={loaded:false,busy:false,unavailable:false,data:null,err:"",note:""};
  function handoverCardHtml(st=handoverState){
    const d=st.data&&typeof st.data==="object"?st.data:null;
    const dec=(d&&d.decision&&typeof d.decision==="object")?d.decision:d;
    const lock=(d&&d.lock_state&&typeof d.lock_state==="object")?d.lock_state:(d&&d.lock&&typeof d.lock==="object")?d.lock:null;
    const order=Array.isArray(d?.order)?d.order:Array.isArray(d?.supervisor_order)?d.supervisor_order:[];
    const pill=st.busy?`<span class="panel-drawer-pill">checking…</span>`
      :st.unavailable?`<span class="panel-drawer-pill">unavailable</span>`
      :dec&&dec.trigger?`<span class="panel-drawer-pill warn">handover ready</span>`
      :(lock&&lock.next_allowed_at)||(dec&&dec.next_allowed_at)?`<span class="panel-drawer-pill">lock active</span>`
      :d?`<span class="panel-drawer-pill active">standing by</span>`
      :`<span class="panel-drawer-pill">on demand</span>`;
    let body="";
    if(st.err) body=`<p class="plugin-err">${esc(st.err)}</p>`;
    else if(st.unavailable) body=`<p class="handover-reason">${esc(st.note||"Supervisor handover endpoint is not enabled on this server yet.")}</p>`;
    else if(!d) body=`<p class="handover-reason">Inspect supervisor quota handover readiness or run a live check against the configured supervisor order.</p>`;
    else{
      const parts=[];
      const activeEng=d.active_engine||dec?.from_engine||"";
      if(activeEng) parts.push(`active: ${activeEng}`);
      if(dec&&dec.to_engine) parts.push(`next: ${dec.to_engine}`);
      if(dec&&dec.remaining_pct!=null&&Number.isFinite(Number(dec.remaining_pct))) parts.push(`remaining: ${Number(dec.remaining_pct).toFixed(1).replace(/\.0$/,"")}%`);
      if(d.threshold_pct!=null&&Number.isFinite(Number(d.threshold_pct))) parts.push(`threshold: ${Number(d.threshold_pct)}%`);
      if(order.length) parts.push(`order: ${order.join(" → ")}`);
      const nextAt=dec?.next_allowed_at||lock?.next_allowed_at||"";
      if(nextAt) parts.push(`lock until: ${nextAt}`);
      if(lock?.last_fired_at) parts.push(`last handover: ${lock.last_fired_at}`);
      body=(parts.length?`<div class="handover-meta">${parts.map(p=>`<span>${esc(p)}</span>`).join("")}</div>`:"")
        +(dec?.reason?`<p class="handover-reason">${esc(dec.reason)}</p>`:"")
        +(d.brief?`<details class="handover-brief"><summary>Handover brief</summary><pre>${esc(d.brief)}</pre></details>`:"");
    }
    return `<article class="settings-card handover-card" data-supervisor-handover><div class="handover-head"><h3>Supervisor handover</h3><div class="handover-acts">${pill}<button type="button" class="button" data-handover-refresh${st.busy?" disabled":""}>Status</button><button type="button" class="button" data-handover-check${st.busy?" disabled":""}>Check handover</button></div></div>${body}</article>`;
  }
  function syncHandoverCards(){
    const el=$("settings-handover"); if(el) el.innerHTML=handoverCardHtml(handoverState);
    const statEl=$("dash-handover"); if(statEl) statEl.innerHTML=handoverCardHtml(handoverState);
  }
  async function loadHandover(check){
    handoverState={...handoverState,busy:true,err:"",unavailable:false,note:""}; syncHandoverCards();
    try{
      const url=check?"/api/supervisor/handover/check":"/api/supervisor/handover";
      const opts=check?{method:"POST",headers:{"Content-Type":"application/json"},body:"{}",cache:"no-store"}:{cache:"no-store"};
      const r=await fetchWithin(url,opts,15000);
      const j=await r.json().catch(()=>({}));
      if(r.status===404||r.status===405){
        handoverState={loaded:true,busy:false,unavailable:true,data:null,err:"",note:"Supervisor handover endpoint is not enabled on this server yet."};
      }else if(!r.ok){
        handoverState={...handoverState,loaded:true,busy:false,err:j.error||("HTTP "+r.status)};
      }else{
        handoverState={loaded:true,busy:false,unavailable:false,data:j,err:"",note:""};
      }
    }catch(e){
      handoverState={...handoverState,loaded:true,busy:false,err:e.message||String(e)};
    }
    syncHandoverCards();
  }

  let pluginsState={loaded:false,busy:false,data:null,err:"",status:"",installStatus:"",installBusy:false};
  function renderPlugins(){
    const box=$("settings-plugins"); if(!box) return;
    const prevSpec=$("plugin-install-spec")?$("plugin-install-spec").value:pluginsState.installDraft||"";
    pluginsState.installDraft=prevSpec;
    const d=pluginsState.data, list=Array.isArray(d?.plugins)?d.plugins:[], sum=d?.summary||{total:list.length,enabled:list.filter(p=>p.enabled).length,running:list.filter(p=>p.running).length};
    const rows=list.length?list.map(p=>{
      const card=p.card&&typeof p.card==="object"?p.card:null;
      const details=Array.isArray(card?.details)?card.details.filter(Boolean).slice(0,3):[];
      const caps=Array.isArray(p.capabilities)?p.capabilities.filter(Boolean):[];
      return `<div class="plugin-row" data-plugin-id="${esc(p.id)}"><div class="plugin-head"><div class="plugin-title"><strong>${esc(p.name||p.id)}</strong><span class="plugin-id">${esc(p.id)}${p.version?" · v"+esc(p.version):""}</span><span class="panel-drawer-pill">${esc(p.source||"builtin")}</span><span class="panel-drawer-pill${p.running?" active":""}">${p.running?"running":p.enabled?"enabled":"stopped"}</span></div><label class="plugin-toggle"><input type="checkbox" data-plugin-toggle="${esc(p.id)}"${p.enabled?" checked":""}${pluginsState.busy?" disabled":""}><span>${p.enabled?"enabled":"disabled"}</span></label></div>`
        +(p.description?`<p class="plugin-desc">${esc(p.description)}</p>`:"")
        +(caps.length?`<div class="plugin-caps">${caps.map(c=>`<span class="panel-drawer-pill">${esc(c)}</span>`).join("")}</div>`:"")
        +(card&&card.headline?`<div class="plugin-card-line">${esc(card.headline)}${details.length?" · "+details.map(x=>esc(x)).join(" · "):""}</div>`:"")
        +(Object.keys(p.settingsSchema?.properties||{}).length?`<button type="button" class="button" data-configure${pluginsState.busy?" disabled":""}>Configure</button><div class="plugin-fields"></div>`:"")
        +(p.lastError?`<p class="plugin-err">${esc(p.lastError)}</p>`:"")
        +`</div>`;
    }).join("") : `<p class="who-note">${pluginsState.busy?"Loading plugins…":pluginsState.err?"":"No plugins registered."}</p>`;
    box.innerHTML=`<article class="settings-card"><div class="handover-head"><h3>Installed plugins</h3><div class="handover-acts"><button type="button" class="button" data-open-routes>Routes</button><span class="panel-drawer-pill">${esc(sum.total||0)} total · ${esc(sum.enabled||0)} enabled · ${esc(sum.running||0)} running</span><button type="button" class="button" id="plugins-reload" data-plugin-reload${pluginsState.busy?" disabled":""}>Reload plugins</button></div></div>`
      +(pluginsState.err?`<p class="plugin-err" role="alert">${esc(pluginsState.err)}</p>`:"")
      +(pluginsState.status?`<p class="who-note" id="plugins-status" role="status">${esc(pluginsState.status)}</p>`:`<p class="who-note" id="plugins-status" role="status">Toggle built-in or discovered plugins. External plugins stay disabled until enabled here.</p>`)
      +`<div class="plugin-list">${rows}</div></article>`
      +`<form class="settings-card" id="plugin-install-form"><h3>Install plugin</h3><p class="who-note">Install a plugin from a local path or package spec (optional server capability).</p><div class="settings-inline"><input id="plugin-install-spec" name="spec" autocomplete="off" spellcheck="false" aria-label="Plugin path or package spec" placeholder="path/to/plugin.py or package spec" value="${esc(pluginsState.installDraft||"")}"><button type="submit" class="button" id="plugin-install-btn"${pluginsState.installBusy?" disabled":""}>Install</button></div><p class="who-note" id="plugin-install-status" role="status">${esc(pluginsState.installStatus||"")}</p></form>`;
    for(const button of box.querySelectorAll("[data-configure]")){
      const row=button.closest(".plugin-row");
      button.onclick=()=>configurePlugin(button,list.find(p=>p.id===row.dataset.pluginId));
    }
    const form=$("plugin-install-form");
    if(form) form.onsubmit=async e=>{
      e.preventDefault();
      const inp=$("plugin-install-spec"), spec=(inp?.value||"").trim();
      pluginsState.installDraft=spec;
      if(!spec){ pluginsState.installStatus="Enter a plugin path or package spec first."; renderPlugins(); return; }
      pluginsState.installBusy=true; pluginsState.installStatus="Installing…"; renderPlugins();
      try{
        const r=await fetchWithin("/api/plugins/install",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({source:spec,spec,path:spec}),cache:"no-store"},SLOW_WAIT);
        const j=await r.json().catch(()=>({}));
        if(r.status===404||r.status===405){
          pluginsState.installStatus="Install endpoint (/api/plugins/install) is not enabled on this server yet.";
        }else if(!r.ok){
          pluginsState.installStatus=j.error||("Install failed (HTTP "+r.status+")");
        }else{
          pluginsState.installStatus=j.message||("Installed "+(j.plugin?.name||j.id||spec));
          pluginsState.installDraft="";
          const curInp=$("plugin-install-spec"); if(curInp) curInp.value="";
          pluginsState.installBusy=false;
          await loadPlugins();
          return;
        }
      }catch(err){
        pluginsState.installStatus="Install failed: "+(err.message||String(err));
      }
      pluginsState.installBusy=false; renderPlugins();
    };
  }
  async function configurePlugin(button,plugin){
    const area=button.nextElementSibling;
    button.disabled=true;
    area.textContent="Loading…";
    try{
      const {values}=await post("/api/plugins/configure",{id:plugin.id});
      const form=document.createElement("form");
      const inputs=new Map();
      for(const [key,value] of Object.entries(values)){
        const spec=plugin.settingsSchema.properties[key];
        const label=document.createElement("label");
        label.className="settings-field";
        label.textContent=spec.title||key;
        const field=document.createElement("input");
        field.type=spec.type==="boolean"?"checkbox":spec.type==="string"?"text":"number";
        if(field.type==="checkbox") field.checked=value===true;
        else field.value=value??"";
        if(field.type==="number"){
          field.required=true;
          field.step=spec.type==="integer"?"1":"any";
        }
        inputs.set(key,field);
        label.append(field);
        form.append(label);
      }
      const save=document.createElement("button"), note=document.createElement("output");
      save.className="button";
      save.textContent="Save settings";
      form.append(save,note);
      form.onsubmit=async event=>{
        event.preventDefault();
        save.disabled=true;
        note.textContent="Saving…";
        try{
          const changes=Object.fromEntries(Array.from(inputs,([key,f])=>[key,f.type==="checkbox"?f.checked:f.type==="number"?f.valueAsNumber:f.value]));
          await post("/api/plugins/configure",{id:plugin.id,changes});
          note.textContent="Saved";
        }catch(error){ note.textContent=error.message; }
        finally{ save.disabled=false; }
      };
      area.replaceChildren(inputs.size?form:"No editable settings");
    }catch(error){ area.textContent=error.message; button.disabled=false; }
  }
  async function loadPlugins(statusMsg){
    pluginsState={...pluginsState,busy:true,err:""}; if(statusMsg!==undefined) pluginsState.status=statusMsg;
    renderPlugins();
    try{
      const r=await fetchWithin("/api/plugins",{cache:"no-store"},15000);
      const j=await r.json().catch(()=>({}));
      if(r.status===404) pluginsState={...pluginsState,loaded:true,busy:false,data:{plugins:[],summary:{total:0,enabled:0,running:0}},err:"Plugins endpoint is not available on this server yet."};
      else if(!r.ok) pluginsState={...pluginsState,loaded:true,busy:false,err:j.error||("HTTP "+r.status)};
      else pluginsState={...pluginsState,loaded:true,busy:false,data:j,err:""};
    }catch(e){
      pluginsState={...pluginsState,loaded:true,busy:false,err:e.message||String(e)};
    }
    renderPlugins();
  }
  async function togglePlugin(pid,enabled){
    pluginsState.busy=true; pluginsState.err=""; renderPlugins();
    try{
      const j=await post("/api/plugins/toggle",{id:pid,enabled:!!enabled},15000);
      const p=j.plugin;
      pluginsState.status=`${p?.name||pid} ${enabled?"enabled":"disabled"}.`;
      await loadPlugins(pluginsState.status);
    }catch(e){
      pluginsState.busy=false; pluginsState.err="Toggle failed: "+(e.message||String(e)); renderPlugins();
    }
  }
  async function reloadPlugins(){
    pluginsState.busy=true; pluginsState.err=""; pluginsState.status="Reloading plugins…"; renderPlugins();
    try{
      const j=await post("/api/plugins/reload",{},15000);
      const added=(j.added||[]).length, removed=(j.removed||[]).length, errs=Object.keys(j.errors||{}).length;
      const msg=`Reloaded plugins (${added} added, ${removed} removed${errs?", "+errs+" error"+(errs===1?"":"s"):""}).`;
      await loadPlugins(msg);
    }catch(e){
      pluginsState.busy=false; pluginsState.err="Reload failed: "+(e.message||String(e)); renderPlugins();
    }
  }

  async function settingsOpen(){
    const [r,u,pol]=await Promise.all([fetchWithin("/api/run-settings",{cache:"no-store"},15000),
      fetchWithin("/api/usage",{cache:"no-store"},15000),whoLoad()]);
    if(!r.ok) throw new Error("Could not load Settings");
    if(!u.ok) throw new Error("Could not load usage ledger");
    settingsData=await r.json();
    const isFed=it=>String(it.key).startsWith("federation.");
    for(const [name,id] of Object.entries(settingsGroups)){
      const fields=settingsData.groups.filter(g=>g.name===name).flatMap(g=>g.items).filter(it=>!isFed(it)).map(settingField).join("");
      $(id).innerHTML=fields;
    }
    drawFederation(settingsData.groups.flatMap(g=>g.items).filter(isFed));
    renderDecisionSettings();
    $("settings-runs").insertAdjacentHTML("afterbegin",`<p id="settings-local-count">${settingsData.local_running} active local runs on this PC</p><p class="who-note" id="settings-runs-note"></p>`);
    const syncRunsSummary=()=>{
      const eng=$("setting-agents")?.value||"codex", where=$("setting-default_where")?.value||"cloud";
      const note=$("settings-runs-note"); if(!note) return;
      const base=where==="cloud"?"New work threads default to subscription cloud unless the folder needs this PC.":"New work threads default to this PC (local concurrency cap applies).";
      const piNote=eng==="pi"&&where==="cloud"?" Note: Pi has no subscription cloud runner and always runs on this PC.":"";
      note.textContent=`${base}${piNote} Size routing applies across all engines; explicit thread models take priority.`;
    };
    syncRunsSummary();
    $("setting-agents")?.addEventListener("change",()=>{
      const eng=$("setting-agents").value, ordEl=$("setting-continuity.order.work");
      if(ordEl){
        const cur=ordEl.value.split(/\s*(?:→|,)\s*/).filter(Boolean);
        ordEl.value=[eng,...cur.filter(x=>x!==eng)].join(" → ");
      }
      syncRunsSummary();
    });
    $("setting-default_where")?.addEventListener("change",syncRunsSummary);
    $("settings-reviews").insertAdjacentHTML("afterbegin",`<p>Auto chooses a different available subscription engine. On quota or failure, subscriptions are tried first; Pi is the last resort.</p>`);
    $("settings-reviews").insertAdjacentHTML("beforeend",`<p>Reviews match the coding tier and effort. Vision runs in the order above; Pi is disabled for vision.</p>`);
    const uJson=await u.json();
    if(uJson&&(uJson.supervisor_handover||uJson.handover)&&!handoverState.data) handoverState={...handoverState,loaded:true,data:uJson.supervisor_handover||uJson.handover};
    $("settings-limits").insertAdjacentHTML("afterbegin",usageHtml(uJson)+`<div id="settings-handover">${handoverCardHtml(handoverState)}</div><p>Enforced caps: Pi stops before its next run when recorded paid usage reaches either cap. Codex and Antigravity are subscriptions: their USD is an API-equivalent estimate, not a bill, and is capped only if you set cost_caps_usd for them.</p>`);
    settingsRules=(pol.never_touch||[]).map(r=>({...r})); drawRules();
    $("settings-status").textContent=settingsData.problem||"Changes apply to the next run.";
    const heldN=resumableHeld().length;
    $("settings-runs").insertAdjacentHTML("beforeend",`<div class="settings-actions"><button class="button" type="button" id="settings-stop-all">Stop all agents</button><button class="button" type="button" id="settings-resume-held">${heldN?`Resume all held (${heldN})`:"Resume all held"}</button><button class="button" type="button" id="settings-update" title="Fetch origin/main, run canary health check, fast-forward, and restart if needed">Update &amp; Restart (pull main)</button></div><p class="who-note">Update &amp; Restart pulls origin/main and runs the canary before restarting. Restart Board (in the menu) restarts on the same code without pulling.</p>`);
    $("settings-stop-all").onclick=async()=>{
      const n=Object.values(S.threads).filter(t=>t.run==="running").length;
      if(!n){ $("settings-status").textContent="No agent is running right now."; return; }
      try{ const j=await post("/api/stop-all",{},SLOW_WAIT); (j.stopped||[]).forEach(id=>markStopping(id)); render(); $("settings-status").textContent=`Stopped ${(j.stopped||[]).length} agent(s): ${(j.stopped||[]).join(", ")||"none"}.`; }
      catch(e){ $("settings-status").textContent=e.message; }
    };
    $("settings-resume-held").onclick=async()=>{
      const btn=$("settings-resume-held"); btn.disabled=true;
      $("settings-status").textContent="Resuming held threads…";
      try{ const j=await post("/api/resume-held",{},SLOW_WAIT); render(); const r=j.resumed||[]; $("settings-status").textContent=r.length?`Resumed ${r.length} held thread(s): ${r.join(", ")}.`:"No held threads waiting to resume."; }
      catch(e){ $("settings-status").textContent=e.message; }
      finally{ btn.disabled=false; }
    };
    $("settings-update").onclick=async()=>{try{const d=await post("/api/update-now",{},SLOW_WAIT);$("settings-status").textContent=d.why||d.state;if(d.state==="restarting")setTimeout(()=>location.reload(),3000);}catch(e){$("settings-status").textContent=e.message;}};
    return pol;
  }
  setInterval(async()=>{if(!settingsOn())return;try{const r=await fetchWithin("/api/run-settings",{cache:"no-store"},5000);if(r.ok){const d=await r.json();const lc=$("settings-local-count"); if(lc) lc.textContent=`${d.local_running} active local runs on this PC`;}}catch(_){}},5000);
  // federation tab: this board's role (a setting) and the boards it is federated with (the fleet, as loadFleet keeps it)
  function drawFederation(items){
    const box=$("settings-federation"); if(!box) return;
    box.innerHTML=`<article class="settings-card"><h3>Fleet federation</h3><p id="fed-mode"></p>`+items.map(settingField).join("")+`</article>
      <article class="settings-card"><h3>Boards</h3><ul class="fed-list" id="fed-health"></ul></article>
      <article class="settings-card"><h3>Pre-flight</h3><p id="fed-check" role="status"></p></article>`;
    refreshPeers();
  }
  function refreshPeers(){
    if(!$("fed-health")) return;
    const nodes=fleetAvailable && Array.isArray(fleet.nodes)?fleet.nodes:[];
    const peers=nodes.filter(n=>!n.self);
    const healthy=peers.filter(n=>n.healthy===true).length;
    $("fed-mode").textContent="Active mode · "+(fleetAvailable?fleet.role:"unknown");
    $("fed-health").innerHTML=nodes.map(n=>`<li class="fed-node"><b>${esc(n.board)}</b> · ${n.self?"this board":"peer"} · ${n.healthy===true?"connected":n.healthy===false?"unreachable":"unknown"}</li>`).join("") || "<li>No peer data</li>";
    $("fed-check").textContent=!fleetAvailable?"Fleet status unavailable":fleet.role==="off"?"Federation off":
      !peers.length?"No peers to check":(healthy===peers.length?"Ready":"Check peers")+" · "+healthy+" of "+peers.length+" peers healthy";
  }
  function selectSettingsTab(name){ if(!settingsPanels[name]) name="general";
    for(const [n,id] of Object.entries(settingsPanels)) $(id).hidden=n!==name;
    document.querySelectorAll("[data-settings-tab]").forEach(b=>{b.setAttribute("aria-selected",String(b.dataset.settingsTab===name)); b.tabIndex=b.dataset.settingsTab===name?0:-1;});
    $("settings-status").classList.remove("err");
    if(name==="general"&&whoPol) whoFoot();
    else if(name==="plugins"){ $("settings-status").textContent="Plugin changes apply immediately."; loadPlugins(); }
    else if(name==="appearance") $("settings-status").textContent="Appearance applies at once and is saved in this browser.";
    else $("settings-status").textContent="Changes apply to the next run.";
  }
  // entering the settings view loads the settings (never blocks the page: a failure is said in the status line)
  async function settingsEnter(){
    selectSettingsTab(document.querySelector('[data-settings-tab][aria-selected="true"]')?.dataset.settingsTab||"general");
    try{ await whoOpen(); }
    catch(err){ const st=$("settings-status"); st.textContent=err.message||String(err); st.classList.add("err"); }
  }
  document.querySelectorAll("[data-settings-tab]").forEach(b=>{
    b.addEventListener("click",()=>selectSettingsTab(b.dataset.settingsTab));
    b.addEventListener("keydown",e=>{if(!["ArrowLeft","ArrowRight","Home","End"].includes(e.key))return; e.preventDefault(); const tabs=[...document.querySelectorAll("[data-settings-tab]")], n=tabs.length; const i=e.key==="Home"?0:e.key==="End"?n-1:(tabs.indexOf(b)+(e.key==="ArrowRight"?1:n-1))%n; tabs[i].click(); tabs[i].focus();});
  });
  document.addEventListener("click",e=>{
    if(e.target.closest("[data-handover-refresh]")){ loadHandover(false); return; }
    if(e.target.closest("[data-handover-check]")){ loadHandover(true); return; }
    if(e.target.closest("[data-open-routes]")){ location.hash="#plugin/routes"; return; }
    if(e.target.closest("[data-plugin-reload]")){ reloadPlugins(); return; }
  });
  document.addEventListener("change",e=>{
    const tog=e.target.closest("[data-plugin-toggle]");
    if(tog) togglePlugin(tog.dataset.pluginToggle,tog.checked);
  });
  $("who").addEventListener("click",e=>{if(e.target.closest("[data-remove-route]"))e.target.closest(".settings-route").remove(); if(e.target.closest("[data-add-route]"))e.target.insertAdjacentHTML("beforebegin",routeRow());});
  let settingsRules=[];
  function drawRules(){
    let box=$("settings-paths"); if(!box){box=document.createElement("article");box.id="settings-paths";box.className="settings-card";$("settings-limits").append(box);}
    box.innerHTML=`<h3>Never Touch Paths</h3><p>Protect matching paths from agent writes. Use **/ for every repository, for example **/.env* or **/secrets/**.</p><div class="rule-chips">${settingsRules.map((r,i)=>`<button class="button" type="button" data-remove-rule="${i}" aria-label="Remove ${esc(r.glob)}">${esc(r.glob)} ×</button>`).join("")}</div>${settingsRules.map((r,i)=>`<div class="settings-rule-examples"><strong>${esc(r.glob)}</strong><label>Example protected path<input data-rule-match="${i}" value="${esc((r.match||[])[0]||"")}" placeholder="/repo/secrets/key.pem"></label><label>Example unprotected path<input data-rule-not-match="${i}" value="${esc((r.not_match||[])[0]||"")}" placeholder="/repo/src/app.py"></label></div>`).join("")}<div class="settings-inline"><input id="settings-path-new" aria-label="New protected path" placeholder="**/.env* or /absolute/path/**"><button class="button" id="settings-path-add" type="button">Add rule</button></div><div class="rule-chips">${[".env*","secrets/","*.pem","prod/"].map(p=>`<button class="button" type="button" data-preset="${p}">${p}</button>`).join("")}</div><label for="settings-path-test">Test a path against your rules</label><input id="settings-path-test" placeholder="/repo/secrets/key.pem"><p id="settings-path-result" role="status">Enter a path to verify protection before saving.</p>`;
    box.querySelectorAll("[data-rule-match]").forEach(i=>i.oninput=()=>{settingsRules[Number(i.dataset.ruleMatch)].match=[i.value];});
    box.querySelectorAll("[data-rule-not-match]").forEach(i=>i.oninput=()=>{settingsRules[Number(i.dataset.ruleNotMatch)].not_match=[i.value];});
    box.querySelectorAll("[data-remove-rule]").forEach(b=>b.onclick=()=>{settingsRules.splice(Number(b.dataset.removeRule),1);drawRules();});
    const add=v=>{if(v&&!/^(?:\*\*\/|\/|~\/|[A-Za-z]:)/.test(v))v="**/"+v;if(v.endsWith("/"))v+="**";if(v&&!settingsRules.some(r=>r.glob===v))settingsRules.push({glob:v});drawRules();};
    box.querySelectorAll("[data-preset]").forEach(b=>b.onclick=()=>(()=>{const p=b.dataset.preset;const glob="**/"+p+(p.endsWith("/")?"**":"");if(!settingsRules.some(r=>r.glob===glob))settingsRules.push({glob,match:["/repo/"+(p===".env*"?".env.local":p==="*.pem"?"key.pem":p+"example.txt")],not_match:["/repo/src/app.py"]});drawRules();})());
    $("settings-path-add").onclick=()=>add($("settings-path-new").value.trim());
    let seq=0; $("settings-path-test").oninput=async()=>{const n=++seq;try{const d=await post("/api/never-touch-test",{rules:settingsRules,path:$("settings-path-test").value});if(n===seq)$("settings-path-result").textContent=d.problems.length?d.problems.join("; "):d.matches.length?"Protected by "+d.matches.join(", "):"No matching rule";}catch(e){if(n===seq)$("settings-path-result").textContent=e.message;}};
  }
  $("settings-save").addEventListener("click",async()=>{
    const button=$("settings-save");button.disabled=true;
    try{
      let latest=settingsData;
      for(const it of settingsData.groups.flatMap(g=>g.items)){
        const el=document.querySelector(`[data-setting="${it.key}"]`); if(!el) continue;
        let value=el.value;
        if(it.type==="bool") value=Boolean(el.checked);
        else if(it.type==="routes"){value={};for(const row of el.querySelectorAll(".settings-route")){const [f,t]=row.querySelectorAll("select");if(value[f.value])throw new Error("Each From engine may appear only once");value[f.value]=t.value;}}
        else if(it.type==="mapping")value=JSON.parse(value);
        else if(it.type==="order")value=value.split(/\s*(?:→|,)\s*/).filter(Boolean);
        else if(["int","number"].includes(it.type))value=String(value).trim()===""?"":Number(value);
        if(JSON.stringify(value)!==JSON.stringify(it.value)){ latest=await post("/api/run-settings",{key:it.key,value}); it.value=value; }
      }
      if(latest&&latest.groups){
        settingsData=latest;
        for(const it of latest.groups.flatMap(g=>g.items)){
          const el=document.querySelector(`[data-setting="${it.key}"]`); if(!el) continue;
          if(it.type==="bool") el.checked=Boolean(it.value);
          else if(it.type==="order") el.value=Array.isArray(it.value)?it.value.join(" → "):String(it.value||"");
          else if(it.type==="mapping") el.value=JSON.stringify(it.value,null,2);
          else if(it.type!=="routes") el.value=String(it.value??"");
          const hintEl=document.querySelector(`[data-env-override="${it.key}"]`);
          const hintHtml=envOverrideHtml(it);
          if(hintEl){ if(hintHtml) hintEl.innerHTML=hintHtml; else hintEl.remove(); }
          else if(hintHtml&&el.closest(".settings-field")) el.closest(".settings-field").insertAdjacentHTML("beforeend",`<p class="who-note settings-env-hint" data-env-override="${esc(it.key)}">${hintHtml}</p>`);
        }
        renderDecisionSettings();
      }
      const d=await post("/api/policy",{never_touch:settingsRules}); if(d.policy)whoPol=d.policy;
      $("settings-status").textContent="Settings saved";
    }catch(e){$("settings-status").textContent="Save stopped: "+e.message+". Earlier changes may be saved.";}finally{button.disabled=false;}
  });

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
  const whoRuleBy=r=>[r.added_by&&"added by "+r.added_by,r.added_at&&r.added_at.slice(0,10),r.changed_by&&"changed by "+r.changed_by].filter(Boolean).join(" · ");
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
      +`<h3 class="who-h">starting point</h3><p class="who-note">Authority rules only: a ready answer for every kind of step (leaves auto-accept and delays unchanged). Pick one, then change single lines below.</p>`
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
    const ac=new AbortController(), timer=setTimeout(()=>ac.abort(),15000);
    let r;
    try{ r=await fetch("/api/policy",{cache:"no-store",signal:ac.signal}); }
    catch(e){
      if(ac.signal.aborted) throw Object.assign(new Error("no answer in time"),{timeout:true}); throw new Error("no board connection."); }
    finally{ clearTimeout(timer); }
    if(r.status===401) throw new Error(SIGNED_OUT);
    const j=r.ok ? await r.json().catch(()=>null) : null;
    if(!j||!Array.isArray(j.groups)||!j.limits) throw new Error(OLD_SERVER);   // a 404: this server knows no policy yet
    return j; }
  async function syncDecisionPresetHighlight(){
    if(typeof $!=="function"||typeof fetchWithin!=="function") return;
    const box=$("decisions-presets"); if(!box) return;
    try{
      const r=await fetchWithin("/api/run-settings",{cache:"no-store"},5000);
      if(!r.ok) return;
      const d=await r.json();
      if(d&&Array.isArray(d.groups)){
        settingsData=d;
        const active=d.decision_preset||"";
        box.querySelectorAll("[data-decision-preset]").forEach(b=>b.setAttribute("aria-pressed",String(b.dataset.decisionPreset===active)));
      }
    }catch{ /* ignore transient refresh errors */ }
  }
  async function whoOpen(){ const dlg=$("who"), body=$("who-body"); if(!dlg||!body) return;
    whoPol=await settingsOpen(); whoAsk=null; whoLooked=null; whoNote={again:[]};
    body.innerHTML=""; whoDraw(); }
  // the line at the bottom always says whether what you see is saved: a request on its way, a change the server
  // refused, a number or a name typed and not entered yet, or everything saved (with the time of the last save)
  const whoState=(saving,note,typing)=>saving ? ["","saving…"] : note.err ? ["err","not saved: "+note.err] : typing ? ["err","not saved yet: press enter"]
    : note.at ? ["ok","saved ✓ "+hm(note.at)] : ["","saved · every change here saves at once"];
  function whoFoot(){ const f=$("who-foot"), body=$("who-body"); if(!f||!body) return;
    const [cls,line]=whoState(whoSaving,whoNote,!!body.querySelector("[data-dirty]")), again=whoSaving?"":whoAgain(whoNote.again);
    if($("tab-general").getAttribute("aria-selected")==="true"){
      $("settings-status").textContent=line; $("settings-status").classList.toggle("err",cls==="err");
    }
    f.className="who-foot"; f.innerHTML=again?`<span class="who-again">${esc(again)}</span>`:""; }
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
        whoNote.at=Date.now(); (j.redeciding||[]).forEach(id=>{ if(!whoNote.again.includes(id)) whoNote.again.push(id); }); if(then) then();
        if(typeof syncDecisionPresetHighlight==="function") await syncDecisionPresetHighlight(); }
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
      dlg.addEventListener("click",e=>{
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

  // outbox: messages typed while the board is unreachable; kept in this browser and sent when it's back
  const OUT_KEY="board.outbox"; let outbox=[];
  try{ outbox=JSON.parse(localStorage.getItem(OUT_KEY)||"[]"); }catch(e){}
  function saveOut(){ try{ localStorage.setItem(OUT_KEY,JSON.stringify(outbox)); }catch(e){} }
  function queueOffline(tid,text,items,request_id,typed){
    const waiting=outbox.length;
    outbox.push({tid,text,request_id,at:new Date().toISOString()}); saveOut();
    if(sel===tid&&draftFor===tid&&$("msg").value===typed){ $("msg").value=""; delete drafts[tid]; saveDrafts(); }
    clearAttachments(tid,items); status("",false); renderPanel();
    if(connected&&!waiting) setTimeout(flushOutbox,15000);
  }
  let flushing=false;
  async function flushOutbox(){
    if(flushing||!outbox.length||!connected) return; flushing=true;
    try{ while(outbox.length&&connected){ const o=outbox[0];
        if(!o.request_id){ o.request_id=crypto.getRandomValues(new Uint32Array(4)).join("-"); saveOut(); }
        try{ await post("/api/send",{thread:o.tid,text:o.text,by:"you",via:"typed",request_id:o.request_id}); }
        catch(e){ if(e instanceof TypeError||e.timeout||e.status>=500){ setTimeout(flushOutbox,15000); break; }
          status(o.tid+": "+e.message,true); }   // refused: drop it, say why
        outbox.shift(); saveOut(); }
    } finally{ flushing=false; renderPanel(); }
  }
  // attachments
  function attUrl(path){ const i=path.replace(/\\/g,"/").lastIndexOf("/uploads/"); return i<0?null:path.replace(/\\/g,"/").slice(i); }
  function withAtt(text){
    return String(text||"").split(/(\[attached: [^\]\n]+\])/g).map((part,i)=>{
      if(i%2===0) return mdb(part);
      const raw=part.slice(11,-1), u=attUrl(raw); if(!u) return mdb(part);
      const name=raw.split(/[\\/]/).pop().replace(/^\d{8}-\d{6}_/,""), img=/\.(png|jpe?g|gif|webp)$/i.test(raw);
      return `<a class="att" href="${esc(u)}" target="_blank" rel="noopener">${img?`<img src="${esc(u)}" alt="">`:"📎"} ${esc(name)}</a>`;
    }).join("");
  }
  // pending attachments per thread, shown as thumbnails above the box until the message is sent
  const pendingAtt={};
  function clearAttachments(tid,items=[...(pendingAtt[tid]||[])]){
    for(const a of items) a.remove();
    renderTray();
  }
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
      a.remove=()=>{
        const i=list.indexOf(a); if(i<0) return;
        list.splice(i,1);
        if(a.preview){ URL.revokeObjectURL(a.preview); delete a.preview; }
      };
      if(a.img) a.preview=URL.createObjectURL(f);
      list.push(a); renderTray();
      try{
        // a hung upload must not leave the attachment "busy" for good (send() refuses while one is)
        const r=await fetchWithin("/api/upload?thread="+encodeURIComponent(t.id)+"&name="+encodeURIComponent(a.name),{method:"POST",headers:{"Content-Type":f.type||"application/octet-stream","X-Board-Token":BOARD_TOKEN},body:f},SLOW_WAIT)
          .catch(e=>{ throw e.timeout?new Error("the board didn't answer within a minute: attach it again"):e; });
        const j=await r.json().catch(()=>({})); if(!r.ok) throw new Error(j.error||"upload failed");
        Object.assign(a,{path:j.path,url:j.url,busy:false});
      }catch(e){ a.remove(); status(a.name+": "+e.message,true); }
      renderTray();
    }
    $("msg").focus();
  }
  document.addEventListener("click",e=>{ const x=e.target.closest("[data-att-x]"); if(!x) return; const list=pendingAtt[sel]||[]; list[+x.dataset.attX]?.remove(); renderTray(); });
  document.addEventListener("paste",e=>{ if(e.target.id!=="msg") return; const files=[...(e.clipboardData&&e.clipboardData.files||[])]; if(files.length){ e.preventDefault(); uploadFiles(files); } });
  document.addEventListener("dragover",e=>{ if(e.target.closest&&e.target.closest(".panel,.rchat")&&[...(e.dataTransfer&&e.dataTransfer.types||[])].includes("Files")){ e.preventDefault(); $("composer").classList.add("drop"); } });
  document.addEventListener("dragleave",e=>{ if(!e.relatedTarget) $("composer").classList.remove("drop"); });
  document.addEventListener("drop",e=>{ $("composer").classList.remove("drop"); if(e.target.closest&&e.target.closest(".panel,.rchat")&&e.dataTransfer&&e.dataTransfer.files.length){ e.preventDefault(); uploadFiles([...e.dataTransfer.files]); } });
  // a next-step button (in a row or under an answer): its text goes to the thread. the button says "sending…" at once,
  // and after that what became of it ("queued ✓", "running ✓", "sent ✓": optMark), through every redraw; a refusal
  // or no answer says why under the panel's title and the button can be clicked again
  function applySent(tid,j){
    if(!j||typeof j!=="object") return;
    if(j.message&&j.message.id){
      // The admission snapshot predates any streamed update for this message.
      // Keep both the message and thread intact if SSE or history arrived first.
      if(msgById(j.message.id)) return;
      S.messages.push(j.message);
      const cached=fetched[tid];
      if(Array.isArray(cached?.messages)) cached.messages.push(j.message);
      // a message the board just accepted is not answered yet, and the server never decides a thread again whose
      // latest message is not answered: "decide again" goes at once
      if(S.threads[tid]) delete S.threads[tid].redecidable;
      // nor does the bulk accept close a thread with a message waiting: it leaves the count at once
      if(S.threads[tid]) delete S.threads[tid].acceptable;
    }
    // A probe can return the new work thread's ID instead of a snapshot.
    if(j.thread&&typeof j.thread==="object"&&!Array.isArray(j.thread)&&S.threads[tid]){
      Object.assign(S.threads[tid],j.thread);
      if("hold" in j.thread && !j.thread.hold) delete S.threads[tid].hold;
    }
  }
  async function sendOpt(tid,text){ const k=optKey(tid,text); if(optOnWay.has(k)||optSent(tid,text)) return;
    if(!connected){ status("no board connection: try again when it's back.",true); return; }
    optOnWay.set(k,Date.now()); render();
    try{ const j=await scrPost(tid,"/api/send",{thread:tid,text,by:"you",via:"button"});
      applySent(tid,j);
      status(j.queued?tid+": queued. it starts when the current run ends.":j.held?tid+": not sent: see the thread.":tid+": sent. it runs now."); }
    catch(e){ status(tid+": not sent: "+(e instanceof TypeError?"no board connection":e.message),true); }
    finally{ optOnWay.delete(k); render(); } }
  async function send(text,fromBox){
    text=(text||"").trim();
    if(!sel) return;
    if(typeof superChannelOn==="function"&&superChannelOn(S.threads[sel])) return sendSuper(text,fromBox);
    if(sending){ status("still sending your last message: a moment.",true); return; }   // what you typed stays in the box
    const typed=fromBox?$("msg").value:null;
    const atts=fromBox?[...(pendingAtt[sel]||[])]:[];
    if(atts.some(a=>a.busy)){ status("wait a moment: the attachment is still uploading",true); return; }
    const sentAtts=atts.length;
    if(sentAtts) text=(text?text+"\n":"")+atts.map(a=>"[attached: "+a.path+"]").join("\n");
    if(!text){ const ta=$("msg"), ph=ta.placeholder; ta.placeholder="type a message first"; ta.classList.add("need-text"); ta.focus({preventScroll:true}); setTimeout(()=>{ ta.placeholder=ph; ta.classList.remove("need-text"); },2500); return; }
    // Keep the same admission key if the reply is lost after the server saves the message.
    const request_id=crypto.getRandomValues(new Uint32Array(4)).join("-");
    if(!connected||outbox.some(o=>o.tid===sel)){ queueOffline(sel,text,atts,request_id,typed); return; }
    const tid=sel, backToOrch=view!=="screens"&&scrNeeds(S.threads[tid]);   // answered from needs you: the thread works on its own now (the deck moves on by itself)
    sending=true; $("orb").dataset.state="sending"; renderPanel(); status("sending…");
    try{
      let j;
      try{ j=await post("/api/send",{thread:tid,text,by:"you",via:"typed",request_id}); }
      catch(e){ if(e instanceof TypeError||e.timeout){ queueOffline(tid,text,atts,request_id,typed); return; } throw e; }   // network failure, not a refusal
      applySent(tid,j);
      // the box empties only when it still holds what was sent, in the same thread: words typed while it was on its
      // way stay (11 Dec: they were wiped)
      const ta=$("msg"); if(fromBox&&sel===tid&&draftFor===tid&&ta.value===typed){ ta.value=""; delete drafts[tid]; saveDrafts(); }
      if(sentAtts) clearAttachments(tid,atts); $("orb").dataset.state="sent"; $("orb-dot").textContent="✓";
      scrWritten(tid,text);
      render();
      if(backToOrch&&sel===tid) $("msg").focus({preventScroll:true});
      status(j.steered ? "sent into the running turn." : j.intake ? "taken by parallel intake." : (j.queued && S.threads[tid]?.run==="running") ? "it's busy; this starts as soon as the current run ends." : "started.");
      setTimeout(()=>{ $("orb").dataset.state="idle"; $("orb-dot").textContent=""; },2000);
    }catch(e){ $("orb").dataset.state="idle"; status(e.message,true); }
    finally{ sending=false; renderPanel(); }
  }

  // right-click on selected text (or a whole message) -> new orchestrator thread from it
  let editing=null;
  let ctx=null, convPending=false, convDrawn="", convTimer=null, userScrollAt=0, pressed=false, heldEvs=[], heldTimer=null;
  // the chat shows the last PAGE messages; scrolling to the top loads PAGE more. convSel: the thread the chat shows now
  const PAGE=20; let convSel=null, convFirst=null, convMore=false, convGrow=false, readingChat=false, chatTop=0;
  $("conv").addEventListener("scroll",()=>{
    if(view!=="chat"||convSel!==sel) return;
    const c=$("conv"), up=c.scrollTop<chatTop;
    chatTop=c.scrollTop;
    if(c.scrollHeight-c.clientHeight-chatTop<=1) readingChat=false;
    else if(up){ readingChat=true; if(chatTop<80) older(); }
  },{passive:true});
  let touchY=0;
  $("conv").addEventListener("touchstart",e=>{ touchY=e.touches[0].clientY; },{passive:true});
  $("conv").addEventListener("touchmove",e=>{ const y=e.touches[0].clientY; if(y>touchY&&$("conv").scrollTop<80) older(); touchY=y; },{passive:true});
  $("conv").addEventListener("wheel",e=>{ if(e.deltaY<0 && $("conv").scrollTop<80) older(); },{passive:true});   // already at the very top: no scroll event
  // your own scrolling in the chat (wheel, touch, scrollbar drag, keys) holds back redraws for a moment
  ["wheel","touchmove","pointerdown","keydown"].forEach(ev=>document.addEventListener(ev,e=>{ const c=$("conv"); if(!c||!c.contains(e.target)) return; if(ev==="keydown"&&!/^(Arrow|Page|Home|End| )/.test(e.key)) return; if(ev==="pointerdown"&&!(e.target===c&&e.clientX>c.getBoundingClientRect().left+c.clientWidth)) return; userScrollAt=Date.now(); },{passive:true,capture:true}));
  function selInConv(){ const s=window.getSelection(); if(!s||s.isCollapsed||!s.rangeCount) return false; const c=$("conv"); return !!c&&c.contains(s.getRangeAt(0).commonAncestorContainer); }
  function closeCtx(){ if(ctx){ ctx.remove(); ctx=null; } if(convPending&&!selInConv()) renderPanel(); }
  // which agent runs a thread: claude, codex, pi or antigravity (with its model, if the thread has its own), shown in the row
  // (then the model and effort its latest run asked for: a local run's command line, a cloud session's own; "haiku · low")
  const engineTag=t=>(t&&t.engine?`<span class="row-engine" title="${esc(t.model?"agent "+t.engine+" · model "+t.model:"agent "+t.engine)}">${esc(t.engine)}</span>`+
    (()=>{ const m=String((t.cloud?t.cloudModel:t.runModel)||"").replace(/^claude-/,"").replace(/-\d[\d.-]*$/,""), e=String((t.cloud?t.cloudEffort:t.runEffort)||"");
      return m||e?`<span class="row-engine row-run" title="${esc("latest run: model "+(m||"?")+" · effort "+(e||"?")+(t.ultracode?" · ultracode asked by the brief":""))}">${esc([m,e].filter(Boolean).join(" · "))}</span>`:""; })():"")+
    (t&&t.cloud?(typeof t.cloudUrl==="string"&&/^https:\/\//i.test(t.cloudUrl)?`<a class="row-engine row-cloud" href="${esc(t.cloudUrl)}" target="_blank" rel="noopener" title="runs in the cloud: open its provider's session">cloud<svg viewBox="0 0 10 10" aria-hidden="true"><path d="M2 8L8 2M3.5 2H8v4.5"/></svg></a>`:`<span class="row-engine row-cloud" title="runs in the cloud through its provider subscription">cloud</span>`):"")+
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
  function newThreadBody(f){ const b={via:"typed",first_message:String(f.first_message||"").trim()};
    if(String(f.runs||"").startsWith("board:")){ b.board=String(f.runs).slice(6); return b; }   // one of this master's nodes
    const cwd=String(f.cwd||"").trim(); if(cwd) b.cwd=cwd;
    const projectTags=String(f.tags||"").trim(); if(projectTags) b.tags=projectTags;   // the server cleans them (board/tags.py)
    if(f.runs==="local"){ b.cloud=false; b.local_why="you picked this pc in the form"; }   // empty: the board's default
    else if(f.runs){ b.cloud=true; if(f.runs==="codex"||f.runs==="antigravity"){ b.engine=String(f.runs); } else if(f.runs!=="cloud"){ b.engine="claude"; b.cloud_model=String(f.runs); } // an explicit cloud engine or named Claude model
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
          if(body.board){ const j=await post("/api/threads/place",body,SLOW_WAIT); form.reset(); dlg.close();
            status(`${j.thread} placed on board ${j.board}`+(j.delivered?"":": it gets there once that board answers"),false); loadFleet(); return; }
          const j=await post("/api/threads/new",body,SLOW_WAIT); if(body.cwd) try{ localStorage.setItem(NT_FOLDER,body.cwd); }catch{}
          form.reset(); dlg.close(); selectThread(j.thread); }
        catch(err){ say(err.message,true); } finally{ starting=false; go.disabled=false; } }; } }
  // a thread's row: right-click offers "rename" (only the title changes), and, while it's idle, another agent for it
  function rowMenu(e,tid){
    const t=S.threads[tid]; if(!t||isOrch(t)) return;
    e.preventDefault();
    ctx=document.createElement("div"); ctx.className="ctx"; ctx.setAttribute("role","menu");
    const others=t.kind==="probe"||t.run==="running"?[]:["claude","codex","pi","antigravity"].filter(x=>x!==t.engine);
    const where=t.kind==="probe"||t.run==="running"?"":t.cloud?`<button role="menuitem" data-cloud="0">run on this PC</button>`:["claude","codex","antigravity"].includes(t.engine||"claude")?`<button role="menuitem" data-cloud="1">run in the cloud</button>`:"";
    ctx.innerHTML=`<button role="menuitem" data-rename>rename</button>`+others.map(x=>`<button role="menuitem" data-engine="${x}">run on ${x}</button>`).join("")+where;
    if(t.cloud&&(t.cloudProvider||t.engine)==="codex"&&t.run!=="running"&&t.status!=="done"&&!t.held){
      const menu=ctx;
      fetch("/api/threads/cloud-request?thread="+encodeURIComponent(tid),{cache:"no-store"}).then(r=>r.ok?r.json():null).then(info=>{
        if(ctx!==menu||!info||!info.available) return;
        const b=document.createElement("button"); b.setAttribute("role","menuitem"); b.dataset.cloudAbandon="";
        b.textContent="abandon local cloud wait";
        b.onclick=async()=>{ closeCtx();
          try{
            const r=await fetch("/api/threads/cloud-request?thread="+encodeURIComponent(tid),{cache:"no-store"});
            const fresh=await r.json(); if(!r.ok||!fresh.can_abandon) throw new Error(fresh.error||"No unresolved local request");
            const reason=prompt(tid+": abandon local result collection. Remote work may still be running. Queued work will stop and the thread will stay on hold. Reason:","");
            if(reason===null) return; if(!reason.trim()) throw new Error("A reason is required");
            if(!confirm("Abandon this local wait? This does not cancel remote work. Old messages cannot be retried; fresh work requires separately releasing the hold.")) return;
            await post("/api/threads/cloud-request/abandon",{thread:tid,run:fresh.run,version:fresh.version,reason:reason.trim(),acknowledge_remote_unknown:true},SLOW_WAIT);
            status(tid+": local wait abandoned; remote status unknown; thread held",false);
          }catch(err){ status(err.message,true); }
        };
        menu.appendChild(b);
        const r=menu.getBoundingClientRect(); menu.style.top=Math.min(e.clientY,innerHeight-r.height-8)+"px";
      }).catch(()=>{});
    }
    ctx.querySelectorAll("[data-cloud]").forEach(b=>b.onclick=async()=>{ closeCtx(); const on=b.dataset.cloud==="1";
      let repos, model;
      if(on){ const got=prompt(tid+" runs through its provider's cloud subscription with its folder's GitHub repository. Other repositories it needs (owner/repo, comma-separated), or leave empty:", (t.cloudRepos||[]).map(u=>u.replace("https://github.com/","")).join(", "));
        if(got===null) return;
        repos=got.split(/[,\s]+/).filter(Boolean).map(x=>x.includes("github.com")?x:"https://github.com/"+x);
        const native=["codex","antigravity"].includes(t.engine);
        const m=prompt(native?"Model for its cloud session; leave empty to use its configured model.":"Model for its cloud session: opus, sonnet or haiku (the cloud takes no effort setting).", native?(t.cloudPick||t.model||""):(t.cloudPick?t.cloudPick.replace(/^claude-|-[\d-]+$/g,""):"opus"));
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
      try{ const j=await post("/api/threads/from-text",{source:src,text},SLOW_WAIT); selectThread(j.thread); }
      catch(err){ if(!/not found/.test(err.message)){ status(err.message,true); return; }
        // older board server without the endpoint: hand it to the orchestrator instead
        try{ await post("/api/send",{thread:"ORCH",text:"make a thread from this: "+text+String.fromCharCode(10,10)+"(from "+src+": "+((st&&st.title)||"")+" · "+location.origin+"/#"+src+")"}); selectThread("ORCH"); }catch(e2){ status(e2.message,true); } } };
  });
  document.addEventListener("keydown",e=>{ if(e.key!=="Escape") return; closeCtx(); if(snoozeOpen){ snoozeOpen=null; renderTable(); scrRender(true); } });
  // close only on the user's own scrolling (wheel / resize), not on the board's own scrollTop updates
  window.addEventListener("wheel",closeCtx,{passive:true});
  // The selected button grows. Move only the phone strip, never the page
  // or a user's in-progress swipe during a background state refresh.
  function revealPhoneTab(){
    if(!matchMedia("(max-width:820px)").matches) return;
    const tab=document.querySelector('.toolbar .threads-tabs .tab[aria-selected="true"]');
    if(!tab) return;
    const strip=tab.parentElement, box=strip.getBoundingClientRect(), r=tab.getBoundingClientRect();
    if(r.left<box.left) strip.scrollLeft-=Math.ceil(box.left-r.left);
    else if(r.right>box.right) strip.scrollLeft+=Math.ceil(r.right-box.right);
  }
  window.addEventListener("resize",revealPhoneTab);
  window.addEventListener("resize",closeCtx);
  document.addEventListener("selectionchange",()=>{ if(convPending&&!ctx&&!selInConv()) renderPanel(); });
  // ---- the right canvas: every chat the user opens (a thread row, ORCH, a link to a thread) gets a tab there, next to
  // the bridge; the left panel never leaves Super. closing the last tab folds the canvas away
  let rchatOpen=false; const rchatTabs=[];
  function openRchat(tid){ if(!tid) return; if(!rchatTabs.includes(tid)) rchatTabs.push(tid); rchatOpen=true; }
  function closeRchatTab(tid){
    const i=rchatTabs.indexOf(tid); if(i>=0) rchatTabs.splice(i,1);
    if(tid!==sel&&rchatOpen) return renderRchat();
    if(rchatTabs.length) return selectThread(rchatTabs[Math.min(i,rchatTabs.length-1)]);
    rchatOpen=false; history.replaceState(null,"",location.pathname+location.search); renderRchat();
  }
  function renderRchat(){
    const pane=$("rchat"); if(!pane) return;
    for(let i=rchatTabs.length-1;i>=0;i--) if(!S.threads[rchatTabs[i]]&&!/^(?:T\d+|[a-f0-9-]{36})$/i.test(rchatTabs[i])) rchatTabs.splice(i,1);
    const show=rchatOpen&&!!sel&&view!=="screens";
    if(pane.hidden===show) pane.hidden=!show;
    document.querySelector(".frame")?.classList.toggle("rchat-open",show);
    const tabs=$("rchat-tabs"); if(!tabs) return;
    const html=rchatTabs.map(id=>{ const t=S.threads[id], on=id===sel, name=t&&isOrch(t)?"ORCH":id;
      return `<span class="rchat-tab${on?" on":""}" role="presentation"><button type="button" role="tab" aria-selected="${on}" data-rchat-tab="${esc(id)}" title="${esc(t&&t.title?name+" · "+t.title:name)}">${esc(name)}</button><button type="button" class="rchat-x" data-rchat-close="${esc(id)}" aria-label="close ${esc(name)}'s chat">×</button></span>`; }).join("");
    if(tabs._h!==html){ tabs._h=html; tabs.innerHTML=html; }
  }
  document.addEventListener("click",e=>{
    const op=e.target.closest("[data-rchat-open]"); if(op){ const id=op.dataset.rchatOpen; if(view==="screens") setView("chat"); if(S.threads[id]) selectThread(id); return; }
    const tb=e.target.closest("[data-rchat-tab]"); if(tb){ selectThread(tb.dataset.rchatTab); return; }
    const cx=e.target.closest("[data-rchat-close]"); if(cx){ e.stopPropagation(); closeRchatTab(cx.dataset.rchatClose); return; }
    if(e.target.closest("#rchat-close")){ closeRchatTab(sel); }
  });
  function selectThread(tid){ sel=tid; if(view!=="screens") openRchat(tid);
    history.replaceState(null,"","#"+tid);
    if(S.threads[tid]&&S.threads[tid].lazyStub) hydrateThread(tid);
    else if(!S.threads[tid]&&S.tabCounts) hydrateThread(tid);
    if(view==="screens"){ scrPin=isOrch(S.threads[tid])?null:tid; scrFresh=true; }
    render(); }
  function hashThread(){
    const h=decodeURIComponent(location.hash.slice(1));
    return Object.values(S.threads).find(t=>t.uuid===h.toLowerCase())?.id||h;
  }
  // Native restoration can scroll back to the phone table even after the first render.
  if(location.hash&&matchMedia("(max-width:820px)").matches) history.scrollRestoration="manual";
  function revealPhonePanel(behavior="auto"){
    if(!matchMedia("(max-width:820px)").matches) return;
    const pane=$("rchat"); (pane&&!pane.hidden?pane:document.querySelector(".panel")).scrollIntoView({block:"start",behavior});
  }
  function goHash(){ if(deepLinkTarget(location.hash)){ openDeepLink(location.hash); return; } const h=hashThread(); if(h&&(S.threads[h]||(/^(?:T\d+|[a-f0-9-]{36})$/i.test(h)&&S.tabCounts))){ selectThread(h); revealPhonePanel(); } }
  window.addEventListener("hashchange",goHash);
  // Plugin canvases share hash navigation and the native modal focus boundary.
  const canvases = new Map();
  const canvas = document.createElement("dialog");
  canvas.className = "plugin-canvas";
  canvas.innerHTML = '<header><h2></h2><button class="button">Close</button></header><section></section>';
  canvas.querySelector("button").onclick = ()=>canvas.close();
  canvas.onclose = ()=>{ if(location.hash.startsWith("#plugin/")) location.hash=""; };
  function openCanvas(){
    const [,plugin,id=""] = location.hash.split("/");
    if(!location.hash.startsWith("#plugin/") || !canvases.has(plugin)){
      if(canvas.open) canvas.close();
      return;
    }
    const app = canvases.get(plugin);
    canvas.querySelector("h2").textContent = app.name;
    if(!canvas.isConnected) document.body.append(canvas);
    if(!canvas.open) canvas.showModal();
    app.render(id);
  }

  const pane = canvas.querySelector("section");
  const endpoint = "/api/plugins/routes";
  let revision = 0;
  let saving = false;
  let snapshot = "";
  let dirty = false;
  pane.oninput = ()=>{ dirty = true; };
  async function renderRoutes(id, action=null, refresh=false){
    const request = ++revision;
    if(action) saving = true;
    try{
      const data = action ? await post(endpoint,action) : await fetchWithin(endpoint,{cache:"no-store"},POST_WAIT).then(async response=>{
        if(!response.ok) throw new Error("Cannot load routes");
        return response.json();
      });
      if(request!==revision || !canvas.open) return;
      if(action?.action==="create" && data.createdId){
        location.hash = "#plugin/routes/"+encodeURIComponent(data.createdId);
        return;
      }
      const routes = data.routes;
      const next = JSON.stringify([id,routes]);
      if(refresh && (dirty || snapshot===next || pane.contains(document.activeElement))) return;
      dirty = false;
      snapshot = next;
      const route = id ? routes.find(item=>item.id===id) : routes[0];
      const links = routes.map(item=>`<a href="#plugin/routes/${encodeURIComponent(item.id)}"
        aria-current="${item===route}">${esc(item.name)}<br><code>${esc(item.id)}</code> · ${item.paused?"Paused":"Active"}</a>`).join("");
      const create = `<details ${routes.length?"":"open"}><summary>New route</summary>
        <form data-action="create"><input required name="name" aria-label="Route name" placeholder="Route name" maxlength="120">
        <textarea required name="stations" aria-label="Stations" placeholder="One station per line"></textarea>
        <button class="button">Create route</button></form></details>`;
      pane.innerHTML = `<nav aria-label="Routes">${links}${create}</nav><article></article>`;
      const detail = pane.querySelector("article");
      if(!route){
        detail.textContent = id?"Route not found":"Create a route to start your first run.";
        return;
      }
      const latest = route.runs[0];
      const running = latest && !latest.finished;
      const stations = route.stations.map((station,index)=>{
        let state = "Waiting";
        if(index<latest?.completed) state="Done";
        if(index===latest?.completed) state=route.paused?"Paused":"Current";
        return `<li data-state="${state}">${esc(station)} · ${state}</li>`;
      });
      const history = route.runs.map(run=>`<p>${esc(new Date(run.started*1000).toLocaleString())} ·
        ${run.finished?"Complete":route.paused?"Paused":"Running"} · ${run.completed}/${route.stations.length}
        <br><code>${esc(run.id)}</code><br>${esc(run.feedback)}</p>`);
      detail.innerHTML = `<h3>${esc(route.name)}</h3><code>${esc(route.id)}</code>
        <ol>${stations.join("")}</ol>
        <button class="button" data-action="${route.paused?"resume":"pause"}">${route.paused?"Resume":"Pause"}</button>
        <button class="button" data-action="${running?"advance":"trigger"}" ${route.paused?"disabled":""}>${running?"Complete station":"Trigger"}</button>
        <form data-action="adapt"><label>Feedback for next run<textarea required maxlength="2000" name="feedback">${esc(route.feedback)}</textarea></label>
        <button class="button">Adapt next run</button></form>
        <h3>Run history</h3>${history.join("")||"No runs yet"}`;
      pane.onclick = event=>{
        const actionName = event.target.closest("button")?.dataset.action;
        if(actionName && !saving) renderRoutes(route.id,{action:actionName,id:route.id,run:latest?.id,station:latest?.completed});
      };
    }catch(error){
      if(request!==revision) return;
      let alert = pane.querySelector('[role="alert"]');
      if(!alert){
        alert = document.createElement("p");
        alert.role = "alert";
        pane.prepend(alert);
      }
      alert.textContent = error.message;
    }finally{
      if(action) saving = false;
    }
  }
  pane.onsubmit = event=>{
    event.preventDefault();
    if(saving) return;
    const form = event.target;
    const fields = Object.fromEntries(new FormData(form));
    if(fields.stations) fields.stations = fields.stations.split("\n").filter(line=>line.trim());
    const id = location.hash.split("/")[2] || pane.querySelector('[aria-current=true]')?.hash.split("/")[2];
    renderRoutes(id,{action:form.dataset.action,id,...fields});
  };
  canvases.set("routes",{name:"Routes",render:renderRoutes});
  window.addEventListener("hashchange",openCanvas);
  openCanvas();
  setInterval(()=>{
    if(canvas.open && !document.hidden && !saving && !pane.contains(document.activeElement)
      && !pane.querySelector("details[open]") && !dirty){
      renderRoutes(location.hash.split("/")[2]||"",null,true);
    }
  },5000);

  document.addEventListener("click",e=>{ const g=e.target.closest("[data-goto]"); if(!g) return; e.preventDefault(); if(S.threads[g.dataset.goto]){ selectThread(g.dataset.goto); } });
  document.addEventListener("click",async e=>{
    if(ctx&&!e.target.closest(".ctx")) closeCtx();
    const cp=e.target.closest("[data-copy]"); if(cp){ e.stopPropagation(); const m=msgById(cp.dataset.copy); if(!m) return;
      const txt = cp.dataset.kind==="a" ? answerBy(S.threads[m.thread],m)+": "+(stripSummary(m.answer)||m.answer||"") : sender(m)+": "+(m.text||"");
      if(await copyText(txt)){ cp.textContent="copied ✓"; cp.classList.add("done"); setTimeout(()=>{ cp.textContent="copy"; cp.classList.remove("done"); },1500); } else status("couldn't copy",true);
      return; }
    const wm=e.target.closest("[data-why-more]"); if(wm){ e.stopPropagation(); const id=wm.dataset.whyMore; moreWhy.has(id)?moreWhy.delete(id):moreWhy.add(id); renderTable(); return; }
    const wy=e.target.closest("[data-why]"); if(wy){ e.stopPropagation(); const id=wy.dataset.why; if(openWhy.has(id)){ openWhy.delete(id); moreWhy.delete(id); } else openWhy.set(id,wy.dataset.dec); renderTable(); return; }
    const tf=e.target.closest("[data-tag-filter]"); if(tf){ e.stopPropagation(); const x=tf.dataset.tagFilter; setProjectFilter(tagFilter===x?"":x,repoFilter); return; }
    const rf=e.target.closest("[data-repo-filter]"); if(rf){ e.stopPropagation(); const x=rf.dataset.repoFilter; setProjectFilter(tagFilter,repoFilter===x?"":x); return; }
    if(e.target.closest("[data-filter-clear]")){ e.stopPropagation(); setProjectFilter("",""); return; }
    const ta_=e.target.closest("[data-tag-add]"); if(ta_){ e.stopPropagation(); tagEdit=sel; renderPanelTags(S.threads[sel]); return; }
    const tx=e.target.closest("[data-tag-remove]"); if(tx&&sel){ e.stopPropagation(); changeTags(sel,"remove",[tx.dataset.tagRemove]); return; }
    const pn=e.target.closest("[data-pin]"); if(pn){ e.stopPropagation(); try{ await post("/api/pin",{thread:pn.dataset.pin,on:pn.dataset.on==="1"}); }catch(err){ status(err.message,true); } return; }
    const so=e.target.closest("[data-snooze-open]"); if(so){ e.stopPropagation(); snoozeOpen = snoozeOpen===so.dataset.snoozeOpen ? null : so.dataset.snoozeOpen; renderTable(); scrRender(true); return; }
    const sz=e.target.closest("[data-snooze]"); if(sz){ e.stopPropagation(); snoozeOpen=null; if(Number(sz.dataset.snooze)>0){ scrSnoozedAway.add(sz.dataset.thread); if(scrPin===sz.dataset.thread) scrPin=null; } else scrSnoozedAway.delete(sz.dataset.thread); renderTable(); scrRender(true); try{ await post("/api/snooze",{thread:sz.dataset.thread,hours:Number(sz.dataset.snooze)}); }catch(err){ scrSnoozedAway.delete(sz.dataset.thread); scrRender(true); status(err.message,true); } return; }
    if(snoozeOpen){ snoozeOpen=null; renderTable(); }
    const as=e.target.closest("[data-act-status]"); if(as){ e.stopPropagation(); as.disabled=true; try{ await scrPost(as.dataset.thread,"/api/status",{thread:as.dataset.thread,status:as.dataset.actStatus,by:"you"}); }catch(err){ as.disabled=false; status(err.message,true); } return; }
    const af=e.target.closest("[data-act-fed]"); if(af){ e.stopPropagation(); af.disabled=true; try{ await scrPost(af.dataset.actFed,"/api/threads/federation-run",{thread:af.dataset.actFed}); }catch(err){ af.disabled=false; status(err.message,true); } return; }
    const ac=e.target.closest("[data-act-cont]"); if(ac){ e.stopPropagation(); ac.disabled=true; try{ await scrPost(ac.dataset.actCont,"/api/continue",{thread:ac.dataset.actCont}); }catch(err){ ac.disabled=false; status(err.message,true); } return; }
    const ast=e.target.closest("[data-act-stop]"); if(ast){ e.stopPropagation(); const tid=ast.dataset.actStop; ast.disabled=true; markStopping(tid); renderTable();
      try{ await scrPost(tid,"/api/stop",{thread:tid},SLOW_WAIT); status(tid+": stopping. it ends its turn first."); }catch(err){ stopAsked.delete(tid); renderTable(); status(err.message,true); } return; }
    const ap=e.target.closest("[data-act-perm]"); if(ap){ e.stopPropagation(); ap.disabled=true; try{ await scrPost(ap.closest("[data-t]")?.dataset.t,"/api/permission",{id:ap.dataset.actPerm,allow:ap.dataset.allow==="1",always:false}); }catch(err){ ap.disabled=false; status(err.message,true); } return; }
    const ao=e.target.closest("[data-act-opt]"); if(ao){ e.stopPropagation(); const t=S.threads[ao.dataset.thread]; const o=t&&(t.options||[])[+ao.dataset.actOpt]; if(!o) return;
      if(o.deep_link){ followDeepLink(o); return; }
      if(sel!==t.id){ selectThread(t.id); } sendOpt(t.id,o.text||o.label); return; }
    // "decide again" on a waiting row or under an open thread's answer; an older server has no /api/redecide (404)
    const rd=e.target.closest("[data-redecide]"); if(rd){ e.stopPropagation(); const id=rd.dataset.redecide; rd.disabled=true;
      try{ const j=await post("/api/redecide",{threads:[id]}); if(!(j.redeciding||[]).includes(id)){ rd.disabled=false; status("the orchestrator has nothing to decide again in "+id+" right now.",true); } }
      catch(err){ rd.disabled=false; status(err.status===404?OLD_SERVER:err.message,true); } return; }
    const go=e.target.closest("a[data-go]"); if(go){ e.preventDefault(); if(S.threads[go.dataset.go]){ selectThread(go.dataset.go); } return; }
    const lo=e.target.closest("a[data-open]"); if(lo){ e.preventDefault(); e.stopPropagation(); post("/api/open",{path:lo.dataset.open}).catch(err=>status(err.message,true)); return; }
    const ov=e.target.closest("[data-override]"); if(ov){ e.preventDefault(); e.stopPropagation(); const qm=S.messages.find(x=>x.id===ov.dataset.mid);
      try{ if(qm&&qm.state==="queued") await post("/api/delete",{id:qm.id}); else await post("/api/stop",{thread:ov.dataset.override},SLOW_WAIT); status("overridden: write what you want instead."); $("msg").focus({preventScroll:true}); }catch(err){ status(err.message,true); } return; }
    const bt=e.target.closest("[data-batch-toggle]"); if(bt){ foldBatch(bt.dataset.batchToggle); render(); return; }
    const tab=e.target.closest(".toolbar .tab[data-f]"); if(tab){ filter=tab.dataset.f; stopConfirmOpen=false; scrPin=null; scrFresh=true; render(); revealPhoneTab(); if(filter==="done"||filter==="all") ensureTabLoaded(filter); return; }
    const row=e.target.closest("tbody tr[data-t]"); if(row){ status(""); selectThread(row.dataset.t);
      if(view==="chat"&&!$("msg").disabled) $("msg").focus({preventScroll:true});
      revealPhonePanel("smooth");
      return; }
    const qb=e.target.closest(".quick .button"); if(qb&&(qb.dataset.i!=null||qb.dataset.oi!=null)){ const t=S.threads[sel]; if(!t) return;
      const m=qb.dataset.oi!=null&&msgById(qb.dataset.mid);
      const o=qb.dataset.oi!=null ? m&&(m.options||[])[+qb.dataset.oi] : (t.options||[])[+qb.dataset.i];
      if(o&&o.deep_link){ followDeepLink(o); return; }
      if(o) sendOpt(t.id,o.text||o.label); return; }
    const ol=e.target.closest("[data-older]"); if(ol){ loadOlder(ol.dataset.older,ol); return; }
    const dx=e.target.closest("[data-dismiss]"); if(dx){ dismissed.add(dx.dataset.dismiss); saveDismissed(); renderPanel(); return; }
    if(e.target.closest("[data-dock-next]")){ dockNext(); return; }
    const del=e.target.closest("[data-del]"); if(del){ try{ await post("/api/delete",{id:del.dataset.del}); status("removed. it won't run."); }catch(err){ status(err.message,true); } return; }
    const qe=e.target.closest("[data-qedit]"); if(qe){ editing=qe.dataset.qedit; renderPanel(); const ta=$("q-edit"); if(ta){ ta.focus({preventScroll:true}); ta.setSelectionRange(ta.value.length,ta.value.length); } return; }
    if(e.target.closest("[data-qcancel]")){ editing=null; renderPanel(); return; }
    const qs=e.target.closest("[data-qsave]"); if(qs){ const ta=$("q-edit"); try{ await post("/api/edit",{id:qs.dataset.qsave,text:ta?ta.value:""}); editing=null; renderPanel(); }catch(err){ status(err.message,true); } return; }
    const qn=e.target.closest("[data-qnow]"); if(qn){ qn.disabled=true; try{ await post("/api/send-now",{id:qn.dataset.qnow}); }catch(err){ qn.disabled=false; status(err.message,true); } return; }
    const rvc=e.target.closest("[data-revoke-class]"); if(rvc){ try{ await post("/api/revoke",{thread:sel,class:rvc.dataset.revokeClass}); status("it will ask again for this."); }catch(err){ status(err.message,true); } return; }
    const rva=e.target.closest("[data-revoke-all]"); if(rva){ try{ await post("/api/revoke",{scope:"all",[rva.dataset.kind==="class"?"class":"tool"]:rva.dataset.revokeAll}); status("every thread will ask again for this."); }catch(err){ status(err.message,true); } return; }
    const rv=e.target.closest("[data-revoke]"); if(rv){ try{ await post("/api/revoke",{thread:sel,tool:rv.dataset.revoke}); status("it will ask again for this."); }catch(err){ status(err.message,true); } return; }
    const pb=e.target.closest("[data-perm]"); if(pb){ pb.disabled=true; try{ await post("/api/permission",{id:pb.dataset.perm,allow:pb.dataset.allow==="1",always:pb.dataset.always==="1",...(pb.dataset.scope?{scope:pb.dataset.scope}:{})}); status(pb.dataset.allow==="1"?"allowed.":"denied."); }catch(err){ pb.disabled=false; status(err.message,true); } return; }
    // in the screens the keys act on the card in view, also right after a swipe that has not settled yet; the last
    // card names no thread, so there they do nothing
    if(view==="screens"&&e.target.closest("#cleankey")){ const i=scrIndex(); if(!scrList[i]) return; scrFollow(i); }
    const cb=e.target.closest("#cleankey"); if(cb){ const t=S.threads[sel]; if(!t) return;
      if(!confirm("Clean "+t.id+"'s history?\n\nIts board messages are archived and its next message starts a fresh conversation. The old conversation stays saved on disk.")) return;
      cb.disabled=true; try{ await clearHistory(t.id); }catch(err){ status(err.message,true); } finally{ renderPanel(); } return; }
    if(e.target.closest("#orb")){
      const tid=sel;
      if(S.threads[tid]?.run!=="running") return send($("msg").value,true);
      $("orb").disabled=true;
      try{ await post("/api/stop",{thread:tid},SLOW_WAIT); status("stopped."); }
      catch(err){ status(err.message,true); }
      finally{ renderPanel(); }
    }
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
    if(e.target.id==="panel-tag-input"){
      if(e.key==="Enter"&&!e.isComposing){ e.preventDefault(); const v=e.target.value.trim(); if(v&&sel) changeTags(sel,"add",[v]); else { tagEdit=null; renderPanelTags(S.threads[sel]); } }
      else if(e.key==="Escape"){ e.preventDefault(); tagEdit=null; renderPanelTags(S.threads[sel]); }
      return;
    }
    if(e.target.matches("tbody tr[data-t]")&&(e.key==="Enter"||e.key===" ")){ e.preventDefault(); e.target.click(); }
    if(e.target.id==="msg"&&e.key==="Enter"&&!e.shiftKey&&!e.isComposing){ e.preventDefault(); send(e.target.value,true); }
  });

  // ---- who gets what you type: the empty text box says it ("write to the orchestrator", or "write to T65 · its
  // title"), its frame in the accent colour on a thread so a message for the orchestrator doesn't land in a thread by
  // mistake. no label above the box (8 Dec, the user: not needed; the box already says it), and no "send to the
  // orchestrator instead" link (8 Dec, the user: not needed; pick the orchestrator on the right). no "sent to ..."
  // line after a send either (9 Dec, the user: not wanted)
  const toLabel=t=>{ if(!t) return ""; if(isOrch(t)) return "to the orchestrator"; const s=String(t.title||"").replace(/\s+/g," ").trim(); return "to "+t.id+(s?" · "+(s.length>40?s.slice(0,39).trimEnd()+"…":s):""); };
  // in the Super channel the box writes to Super: a state update (render) must not put the orchestrator's name back
  const toPlace=t=>!t ? "pick a thread on the right" : typeof superChannelOn==="function"&&superChannelOn(t) ? "write to Super" : t.driver!=="board"&&!isOrch(t) ? "not run from the board yet" : "write "+toLabel(t);
  function renderTo(t){ const box=$("composer"); if(box) box.classList.toggle("to-thread",!!t&&!isOrch(t));
    const ta=$("msg"); if(ta&&ta.placeholder!==toPlace(t)) ta.placeholder=toPlace(t); }
  // ---- drafts, one per thread (8 Dec: words typed for one thread stayed in the box on every other thread and read
  // like a suggestion from nowhere). opening another thread keeps the text typed so far for the one you left and shows
  // the one typed for this thread, if any
  function swapDraft(tid){ const ta=$("msg"); if(!ta||tid===draftFor) return;
    if(draftFor!=null){ if(ta.value.trim()) drafts[draftFor]=ta.value; else delete drafts[draftFor]; }
    ta.value=drafts[tid]||""; draftFor=tid; }

  // ---- the primary Super channel. In ORCH's row the pill switches the left rail between ORCH's conversation and the
  // user's own conversation with Super (GET/POST /api/super/chat): a calm header (mode, real escalations in Needs You,
  // orchestrator updates kept out of sight), critical Tier 2 alerts, then the direct chat. var: read before this runs
  let fullSuperLoaded=false;
  let saveFullSuper=Promise.resolve();
  function setFullSuper(on,persist=true){
    if(persist){
      fullSuperLoaded=true;
      saveFullSuper=saveFullSuper.then(()=>post("/api/super/full-screen",{enabled:on}))
        .catch(err=>status(err.message,true));
    }
    document.body.classList.toggle("full-super",on);
    $("full-super").setAttribute("aria-pressed",String(on));
    try{ localStorage.setItem("board.fullSuper",String(on)); }catch{}
    if(on) $("super-msg").focus();
  }
  try{ if(localStorage.getItem("board.fullSuper")==="true") setFullSuper(true,false); }catch{}
  document.addEventListener("click",e=>{
    if(e.target.closest("#full-super")) setFullSuper(!document.body.classList.contains("full-super"));
    if(e.target.closest("#bridge [data-view-go]")) setFullSuper(false);
  });
  document.addEventListener("keydown",e=>{
    if(e.altKey&&e.shiftKey&&e.code==="KeyF"&&!e.repeat){
      e.preventDefault();
      $("full-super").click();
    }
  });
  let superRequest;
  var superChat=null, superChatAt=0, superChatBusy=false, superSending=false;
  // the left panel always talks to Super: no thread's chat takes its place (the thread chats open in the right canvas)
  function superChannelOn(){ return false; }
  async function loadSuperChat(){
    if(superChatBusy) return;
    superChatBusy=true;
    try{
      const r=await fetchWithin("/api/super/chat?limit=60",{cache:"no-store"},10000);
      if(r.status===404){ superAvailable=false; }
      else{ const j=await r.json().catch(()=>null); if(r.ok&&j){ superChat=j;
        if(!fullSuperLoaded&&typeof j.fullScreen==="boolean"){
          fullSuperLoaded=true;
          setFullSuper(j.fullScreen,false);
        }
        if(j.mode==="shadow"||j.mode==="active"){ superMode=j.mode; updateSuperPill(); } } }
    }catch(_){}
    finally{ superChatAt=Date.now(); superChatBusy=false; renderSuperChannel(); }
  }
  let superDrawn="";
  function renderSuperChannel(force){
    const conv=$("super-conv"); if(!conv) return;
    if(superAvailable===false){ const off=`<div class="screen welcome"><div class="sc-h"><span>Super is not available</span></div><p>this board's server has no Super channel yet (no /api/super/chat). open ORCH's chat on the right instead.</p></div>`;
      if(superDrawn!==off){ superDrawn=off; conv.innerHTML=off; } const sm=$("super-msg"), so=$("super-orb"); if(sm) sm.disabled=true; if(so) so.disabled=true; return; }
    if(!superChatBusy&&(!superChat||Date.now()-superChatAt>20000)) loadSuperChat();
    const c=superChat||{}, tri=c.needs_you_triage||{}, os=c.orchestrators_summary||{};
    const real=Number(tri.real_escalations||0), routine=Number(tri.routine_settleable||0), noise=Number(c.noise_filtered||0);
    const mode=c.mode||superMode, orchN=1+Number(os.active_scoped||0), plural=(n,w)=>n+" "+w+(n===1?"":"s");
    const head=`<div class="super-head" id="super-head"><span class="panel-drawer-pill${mode==="active"?" active":""}">super · ${esc(mode)}</span>`
      +`<span class="super-head-need" id="super-need">Needs You: ${esc(plural(real,"real escalation"))}</span>`
      +(routine?`<button type="button" class="panel-drawer-btn" data-super-settle title="settle the finished threads that ask you nothing">Settle routine (${esc(routine)})</button>`:"")
      +`<span class="super-head-noise" id="super-noise">${esc(plural(noise,"orchestrator update"))} tucked away</span>`
      +`<span class="super-head-orchs">${esc(plural(orchN,"orchestrator"))}${os.cloud?" · "+esc(os.cloud)+" cloud":""}</span></div>`;
    const alerts=(Array.isArray(c.critical_alerts)?c.critical_alerts:[]).map(a=>`<div class="super-alert" data-super-alert="${esc(a.id||"")}"><b>${esc(a.title||"critical")}</b><span>${esc(a.message||"")}</span></div>`).join("");
    const msgs=Array.isArray(c.messages)?c.messages:[];
    const ico='<svg class="sc-ico" viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6"/><circle cx="8" cy="8" r="2" fill="currentColor" stroke="none"/></svg>';
    const body=msgs.length?msgs.map(m=>`<div class="message ${m.role==="user"?"user":"super"} super-turn"><span class="who">${m.role==="user"?"you":"super"}${esc(whenSuffix(m.at))}</span>${esc(m.text||"")}</div>`).join("")
      :`<div class="screen welcome super-welcome"><div class="sc-h">${ico}<span>welcome to Super</span></div><p>i sit above every orchestrator, keep their chatter out of your way and bring you only what needs your decision.</p><p class="sc-now">ask for status, say spawn 3 cloud orchestrators, settle routine, or task: … to hand work to ORCH.</p></div>`;
    const html=head+alerts+`<div class="super-chat" id="super-chat">${body}</div>`+(superChatBusy&&!superChat?`<div class="older">loading Super…</div>`:"");
    if(!force&&html===superDrawn&&conv.childElementCount) return;
    superDrawn=html; conv.innerHTML=html; conv.scrollTop=conv.scrollHeight;
  }
  // Messages written while Super is still answering queue up here and go out one by one, in the order typed:
  // the box clears at once, so the user keeps typing short follow-ups without waiting or losing any.
  const superQueue=[];
  let pendingSuper="", superSentTimer;
  function delivery(label,body=""){
    clearTimeout(superSentTimer);
    const note=$("super-delivery");
    note.hidden=!label;
    note.textContent=label+(body?"\n"+body:"");
    note.scrollTop=0;
  }
  function showDelivery(){
    const count=superQueue.length;
    const waiting=superQueue.map(text=>"Queued: "+text);
    delivery("Sending"+(count?" · "+count+" queued":""),[pendingSuper,...waiting].join("\n"));
  }
  async function sendSuper(text,fromBox){
    text=(text||"").trim();
    if(!text){ if(!superSending) delivery("Type a message for Super first."); return; }
    const box=$("super-msg"), orb=$("super-orb");
    if(fromBox&&box&&box.value.trim()===text){ box.value=""; delete drafts.SUPER; saveDrafts(); }
    if(superSending){ superQueue.push(text); showDelivery(); return; }
    const dot=orb.querySelector(".orb-dot");
    if(dot) dot.textContent="";
    superSending=true;
    orb.dataset.mode="stop";
    orb.title="Stop waiting and clear queued messages. Actions already accepted by Super can still finish.";
    orb.setAttribute("aria-label",orb.title);
    try{
      for(let next=text; next!==undefined; next=superQueue.shift()){
        pendingSuper=next;
        showDelivery();
        orb.dataset.state="sending";
        try{
          superRequest=new AbortController();
          const j=await post("/api/super/chat",{text:next},20000,superRequest);
          if(j&&j.chat){ superChat=j.chat; superChatAt=Date.now(); if(j.chat.mode==="shadow"||j.chat.mode==="active"){ superMode=j.chat.mode; updateSuperPill(); } }
          renderSuperChannel(true);
        }catch(e){
          const stopped=superRequest.signal.reason==="stopped";
          superQueue.length=0;
          delivery(stopped ? "Stopped waiting. Super may still finish. Queue cleared." : e.message||String(e), next);
          orb.dataset.state="idle"; return; }
      }
      orb.dataset.state="sent"; if(dot) dot.textContent="✓"; delivery("Super answered.");
      superSentTimer=setTimeout(()=>{ delivery(""); orb.dataset.state="idle"; if(dot) dot.textContent=""; },1500);
    }
    finally{
      orb.dataset.mode="play";
      orb.title="Send to Super";
      orb.setAttribute("aria-label",orb.title);
      pendingSuper=""; superSending=false; renderSuperChannel(true); }
  }
  document.addEventListener("keydown",e=>{ if(e.target&&e.target.id==="super-msg"&&e.key==="Enter"&&!e.shiftKey&&!e.isComposing){ e.preventDefault(); sendSuper(e.target.value,true); } });
  document.addEventListener("click",e=>{ if(!e.target.closest("#super-orb")) return;
    if(superSending){
      superQueue.length=0;
      superRequest.abort("stopped");
      return;
    }
    sendSuper(($("super-msg")||{}).value,true); });
  // Super's chat stays current while the page is open
  setInterval(()=>{ if(!document.hidden&&superAvailable!==false&&!superSending&&Date.now()-superChatAt>20000) loadSuperChat(); },5000);
  setTimeout(()=>{ renderSuperChannel(true); updateSuperPill(); },0);
  async function spawnFromDrawer(btn){
    const n=Math.max(1,Math.min(64,parseInt(($("orch-spawn-count")||{}).value||"1",10)||1));
    const cloud=(($("orch-spawn-where")||{}).value)==="cloud", summary=((($("orch-spawn-summary")||{}).value)||"").trim();
    btn.disabled=true;
    try{
      const j=await post("/api/super/orchestrators/spawn",{count:n,cloud,summary},20000);
      superChatAt=0;
      await loadOrchDrawer(`Spawned ${j.count||n} ${cloud?"cloud":"local"} orchestrator(s).`);
    }catch(e){ orchDrawerState.err="Spawn failed: "+(e.message||String(e)); btn.disabled=false; renderOrchDrawer(); }
  }

  // ---- quiet additive thread & orchestrator drawers: Super mode & Scoped Orchestrators
  let superMode="shadow", superFeedLoadedAt=0, superFeedData=null, superAvailable=true;
  let orchDrawerState={open:false,busy:false,orchs:null,feed:null,err:"",note:""};
  function closePanelDrawers(){
    orchDrawerState={open:false,busy:false,orchs:null,feed:null,err:"",note:""};
    for(const [k,d] of [["orchdrawer-key","panel-orch-drawer"]]){
      const btn=$(k), dr=$(d);
      if(btn) btn.setAttribute("aria-expanded","false");
      if(dr){ dr.hidden=true; dr.innerHTML=""; }
    }
  }
  function updateSuperPill(){
    const pill=$("supermode-pill"); if(!pill) return;
    const active=superMode==="active";
    pill.textContent="super: "+superMode;
    pill.setAttribute("aria-pressed",String(active));
    pill.title=`Super supervisor mode is ${superMode} — click to switch to ${active?"shadow":"active"}`;
  }
  async function loadSuperFeed(force=false){
    if(!superAvailable&&!force) return null;
    if(!force&&Date.now()-superFeedLoadedAt<15000&&superFeedData) return superFeedData;
    try{
      const r=await fetchWithin("/api/super/feed?limit=8",{cache:"no-store"},10000);
      if(r.status===404){ superAvailable=false; return null; }
      const j=await r.json().catch(()=>({}));
      if(r.ok&&j){
        superFeedData=j; superFeedLoadedAt=Date.now();
        if(j.mode==="shadow"||j.mode==="active") superMode=j.mode;
        updateSuperPill();
        return j;
      }
    }catch(_){}
    return null;
  }
  function syncPanelExtras(t){
    renderPanelTags(t||null);
    const sp=$("supermode-pill"); if(sp){ sp.hidden=!superAvailable; updateSuperPill(); }
  }
  function renderOrchDrawer(){
    const dr=$("panel-orch-drawer"), btn=$("orchdrawer-key"); if(!dr) return;
    if(btn) btn.setAttribute("aria-expanded",String(orchDrawerState.open));
    dr.hidden=!orchDrawerState.open;
    if(!orchDrawerState.open){ dr.innerHTML=""; return; }
    if(orchDrawerState.busy){ dr.innerHTML=`<div class="panel-drawer-head"><strong>Scoped Orchestrators &amp; Super</strong><span class="panel-drawer-pill">loading…</span></div>`; return; }
    const feed=orchDrawerState.feed, orchs=Array.isArray(orchDrawerState.orchs?.orchestrators)?orchDrawerState.orchs.orchestrators:[];
    const items=Array.isArray(feed?.feed)?feed.feed.slice(0,4):[];
    const feedHtml=feed?`<div class="panel-drawer-meta">mode: ${esc(feed.mode||superMode)} · ticks: ${esc(feed.tick_count||0)} · noise filtered: ${esc(feed.noise_filtered||0)}</div>`
      +(items.length?items.map(it=>{
        const head=it.title||it.summary||it.headline||it.kind||"update";
        const msg=it.message&&it.message!==head?` — ${it.message}`:"";
        return `<div class="panel-drawer-meta">T${esc(it.tier??0)} · ${esc(head)}${esc(msg)}</div>`;
      }).join(""):""):"";
    const orchHtml=orchs.length?orchs.map(o=>{
      const oid=String(o.orch_id||""), isBase=oid==="base"||o.role==="base", status=String(o.status||"active");
      const scope=Array.isArray(o.scope_thread_ids)?o.scope_thread_ids:[];
      const prog=o.progress&&typeof o.progress==="object"?`${o.progress.finished||0}/${o.progress.total||0} done`:"";
      const canRetire=!isBase&&status!=="retired";
      return `<div class="panel-drawer-item" data-orch-row="${esc(oid)}"><div class="panel-drawer-item-h"><b>${esc(oid)}</b><span><span class="panel-drawer-pill${status==="active"?" active":""}">${esc(status)}</span>${canRetire?` <button type="button" class="panel-drawer-btn warn" data-retire-orch="${esc(oid)}">Retire</button>`:""}</span></div>`
        +(o.summary?`<div class="panel-drawer-note">${esc(o.summary)}</div>`:"")
        +`<div class="panel-drawer-meta">${esc(o.role||"batch")}${!isBase&&o.where?" · "+esc(o.where):""}${prog?" · "+esc(prog):""}${scope.length?" · scope: "+esc(scope.join(", ")):""}${o.pending_event_count?" · "+esc(o.pending_event_count)+" pending":""}</div></div>`;
    }).join(""):`<p class="panel-drawer-note">No orchestrators reported.</p>`;
    dr.innerHTML=`<div class="panel-drawer-head"><strong>Scoped Orchestrators &amp; Super</strong><span class="panel-drawer-pill${superMode==="active"?" active":""}">super: ${esc(superMode)}</span></div>`
      +(orchDrawerState.err?`<p class="panel-drawer-err">${esc(orchDrawerState.err)}</p>`:"")
      +(orchDrawerState.note?`<p class="panel-drawer-note">${esc(orchDrawerState.note)}</p>`:"")
      +feedHtml
      +`<div class="panel-drawer-spawn" id="orch-spawn"><input type="number" id="orch-spawn-count" min="1" max="64" value="1" aria-label="how many orchestrators"><select id="orch-spawn-where" aria-label="where they run"><option value="local">local</option><option value="cloud">cloud</option></select><input type="text" id="orch-spawn-summary" maxlength="240" placeholder="summary (optional)" aria-label="summary"><button type="button" class="panel-drawer-btn primary" data-spawn-orch>+ spawn orchestrator</button></div>`
      +`<div class="panel-drawer-sub">Orchestrators (${esc(orchs.length)})</div>`+orchHtml;
  }
  async function loadOrchDrawer(note=""){
    orchDrawerState={...orchDrawerState,open:true,busy:true,err:"",note}; renderOrchDrawer();
    try{
      const [oRes,fData]=await Promise.all([fetchWithin("/api/orchestrators?include_retired=1",{cache:"no-store"},10000),loadSuperFeed(true)]);
      const oJson=await oRes.json().catch(()=>({}));
      if(!orchDrawerState.open) return;
      if(oRes.status===404) orchDrawerState={open:true,busy:false,orchs:{orchestrators:[]},feed:fData,err:"Orchestrators endpoint is not available on this server yet.",note};
      else if(!oRes.ok) orchDrawerState={open:true,busy:false,orchs:{orchestrators:[]},feed:fData,err:oJson.error||("HTTP "+oRes.status),note};
      else orchDrawerState={open:true,busy:false,orchs:oJson,feed:fData,err:"",note};
    }catch(e){
      if(!orchDrawerState.open) return;
      orchDrawerState={...orchDrawerState,busy:false,err:e.message||String(e)};
    }
    renderOrchDrawer();
  }
  async function toggleOrchDrawer(){
    if(orchDrawerState.open){ closePanelDrawers(); return; }
    closePanelDrawers();
    await loadOrchDrawer();
  }
  async function toggleSuperMode(){
    const pill=$("supermode-pill"); if(!pill) return;
    const next=superMode==="active"?"shadow":"active";
    if(next==="active"&&!confirm("Switch Super supervisor from shadow to active mode?\n\nIn active mode, Super executes autonomous supervisor actions instead of logging counterfactuals.")) return;
    pill.disabled=true;
    try{
      const r=await fetchWithin("/api/super/mode",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({mode:next}),cache:"no-store"},10000);
      const j=await r.json().catch(()=>({}));
      if(r.status===404){ superAvailable=false; pill.hidden=true; }
      else if(r.ok&&(j.mode==="shadow"||j.mode==="active")){
        superMode=j.mode; superFeedLoadedAt=0; updateSuperPill();
        if(orchDrawerState.open) await loadOrchDrawer(`Switched Super mode to ${superMode}.`);
      }else{
        status(j.error||"Couldn't switch Super mode",true);
      }
    }catch(e){ status(e.message||String(e),true); }
    finally{ pill.disabled=false; }
  }
  async function retireOrchestrator(oid){
    if(!oid||oid==="base") return;
    try{
      const j=await post("/api/orchestrators/"+encodeURIComponent(oid)+"/retire",{reason:"retired from UI"},15000);
      await loadOrchDrawer(`Retired ${j.orchestrator?.orch_id||oid}.`);
    }catch(e){
      orchDrawerState.err="Retire failed: "+(e.message||String(e)); renderOrchDrawer();
    }
  }
  document.addEventListener("click",async e=>{
    if(e.target.closest("#orchdrawer-key")){ toggleOrchDrawer(); return; }
    if(e.target.closest("#supermode-pill")){ toggleSuperMode(); return; }
    const settle=e.target.closest("[data-super-settle]");
    if(settle){ settle.disabled=true; sendSuper("settle routine",false); return; }
    const spawn=e.target.closest("[data-spawn-orch]");
    if(spawn){ spawnFromDrawer(spawn); return; }
    const ret=e.target.closest("[data-retire-orch]");
    if(ret){ ret.disabled=true; await retireOrchestrator(ret.dataset.retireOrch); return; }
  });

  // ---- screens: the panel as small decision cards, one at a time, the way a phone shows them. the first card is the
  // orchestrator's, then the thread opened from the table (when it has no card of its own below), then every thread
  // that needs you, newest request first. a card: a two- or three-word title, at most three sentences (the latest
  // answer's DONE, LEFT and NEEDS YOU lines), two to five buttons with one preselected, and the full answer one tap away.
  // swiping sideways, the arrow keys or the ‹ › buttons move one card; a long card scrolls up and down inside itself.
  // a choice grays the card's buttons out and moves on to the next card that still needs you. the switch in the tab
  // bar turns the panel from the chat to the screens and back; the table stays the table. the choice is kept here
  const VIEW_KEY="board.view";
  // a thread's latest message, and its latest answer (what its card shows)
  const scrLastMsg=tid=>{ for(let i=S.messages.length-1;i>=0;i--){ const m=S.messages[i]; if(m.thread===tid&&m.state!=="deleted") return m; } return null; };
  // the board's own placeholders ("the quality review runs independently in T287 …", "compacted: …") are no answer:
  // the card keeps the agent's last real one, with its summary
  // the newest by when it was answered, not by its place in the list: the intake run answers a later message while an earlier
  // one still runs, so the earlier one (listed first) is answered last, and its answer is the newest (13 Dec: the card kept
  // the later-listed, older answer under the thread's newer subtitle and buttons)
  const scrLast=tid=>{
    const t=S.threads[tid];
    if(t&&view==="screens"&&(scrPin===tid||sel===tid)&&Number(t.olderCount||0)>0&&!fetched[tid]&&!olderAutoTried.has(tid)){
      olderAutoTried.add(tid); loadOlder(tid);
    }
    let best=null; for(const m of threadMsgs(tid)){ if(m.thread!==tid||!m.answer||m.state==="deleted"||m.compact||(m.review&&!m.title)) continue;
    if(!best||String(m.answeredAt||m.at||"")>=String(best.answeredAt||best.at||"")) best=m; } return best; };
  // Keep block structure intact; the card viewport bounds previews, full answer stays available.
  const scrBody=(s,n=240)=>{ const text=String(s||"");
    if(/^(?: {0,3}(?:#{1,4}\s|[-*+]\s|\d+[.)]\s|>|`{3,}|~{3,}|\|)|\s*[-*_]{3,}\s*$)/m.test(text)) return [text.slice(0,n*12)];
    return text.split(/\n+/).map(l=>l.replace(/\s+/g," ").trim()).filter(Boolean).slice(0,3).map(l=>l.length>n?l.slice(0,n-1).replace(/\s+\S*$/,"")+"…":l);
  };
  // the board's fixed "the goal looks reached: accept as done" is no news: the tag and the accept button say it
  const FIXED_NEED=/^the goal looks reached\b/i;
  // a message that deletes or removes something (the same list as DESTRUCTIVE in board/buttons.py)
  const DESTRUCTIVE=/\b(delet\w*|remov\w*|clean(?:s|ed|ing)?[\s-]*up|cleanup|purg\w*|drop(?:s|ped|ping)?|wip(?:e|es|ed|ing)|prun\w*|eras\w*|destroy\w*|discard\w*|truncat\w*|rm\s+\S+|rmdir|del\s+\/\w*|unlink\w*|uninstall\w*|overwrit\w*|revert\w*|roll(?:s|ed|ing)?[\s-]*back|rollback|reset\w*|git\s+clean|branch\s+-D|tag\s+-d|push\s+--delete|\s--force\w*|force[\s-]*push\w*|get(?:s|ting)?\s+rid\s+of|throw(?:s|ing|n)?\s+(?:away|out)|clear(?:s|ed|ing)?\s+(?:out|all|the|every)|empty(?:ing)?\s+the|tear(?:s|ing)?\s+down|teardown|deprovision\w*|decommission\w*|nuk(?:e|es|ed|ing)|trash\w*|kill\w*|archiv\w*|revok\w*|deactivat\w*|disabl\w*|unpublish\w*|close\s+(?:the\s+)?(?:pr|pull\s+requests?|issues?)|tags?|(?:branch(?:es)?|worktrees?|folders?|threads?|work)\s+of\s+other\s+threads)\b/i;
  // a thread needs you: it is under the "needs you" tab (including non-done holds, outages, brakes and parked threads; not snoozed)
  // Optimistically hide a thread as soon as its snooze is requested.
  const scrSnoozedAway=new Set();
  const scrHidden=t=>snoozed(t)||scrSnoozedAway.has(t.id);
  const scrNeeds=t=>!!t&&!isOrch(t)&&!scrHidden(t)&&tabOf(t)==="need";
  // one sentence: the first one of a text, cut at about n characters
  const scrLine=(s,n=180)=>{ s=String(s||"").replace(/\s+/g," ").trim(); if(!s) return ""; const f=s.match(/^.+?[.!?](?=\s|$)/); s=f?f[0]:s;
    return s.length>n ? s.slice(0,n-1).replace(/\s+\S*$/,"")+"…" : s; };
  // one card: which thread, a short title, its sentences and its buttons, each with the request it sends ("local":
  // done on the page). the key names the request: a new request in the same thread is a new card
  function scrOf(t){
    const dTitle=typeof displayTitle==="function"?displayTitle(t):String(t.title||"");
    const p=waitingPerms(t.id)[0], onBoard=t.driver==="board", base={tid:t.id, name:dTitle, on:onBoard, orch:isOrch(t), zz:snoozed(t)?t.snoozeUntil:""};
    const chat={label:"open the chat", local:"chat", title:"the whole conversation, in the panel"};
    // the card's headline is the chat's own title of the thread's latest answer (the summary's title), else the
    // thread's title: never a status word. where it stands goes in the small line above it
    const m=scrLast(t.id), head=(m&&m.title)||dTitle||t.id;
    if(p){ const d=describe(p), pol=p.policy||{};
      const always=pol.always?"always allow "+pol.always:(pol.classes||[]).length?"":d.always;
      return {...base, key:t.id+"|p:"+p.id, at:p.at||t.updated||"", kind:"perm", tag:"permission needed", title:head,
        sub:scrLine(d.what), lines:[scrLine(permWhy(p))].filter(Boolean), code:d.detail||"", full:"", fullHead:"",
        // a step the agent wants to take is never one enter away: the chat is preselected, "allow" is a click
        acts:[{label:"allow", path:"/api/permission", body:{id:p.id,allow:true,always:false}},
              ...(always?[{label:always, path:"/api/permission", body:{id:p.id,allow:true,always:true}}]:[]),
              {label:"don't allow", path:"/api/permission", body:{id:p.id,allow:false,always:false}}, {...chat, primary:true}]}; }
    const lm=scrLastMsg(t.id), broke=!!lm&&(lm.state==="stopped"||lm.state==="failed");
    const running=t.run==="running", waiting=deciding(t)||summarizing(t), ask=nothing(t.needs)||waiting||FIXED_NEED.test(String(t.needs).trim())?"":String(t.needs).trim();
    const held=onHold(t)&&!running, stuck=!base.orch&&parked(t), tab=tabOf(t);
    const tag = held ? (heldByYou(t)?"held by you":"orchestrator holds it") : broke ? (lm.state==="stopped"?"run stopped":lm.cloudInput?"asks you":"run broke off") : running ? "working now" : deciding(t) ? "orchestrator deciding"
      : waiting ? "summary coming" : tab==="done" ? "thread done" : tab==="waiting" ? "waiting" : tab==="working" ? "working" : t.complete&&!base.orch&&tab==="need" ? "goal reached" : ask ? "your call" : stuck ? "not finished" : base.orch ? "where it stands" : "your next step";
    const doing=running&&lm&&lm.state==="running"&&lm.live ? liveParts(lm.live).doing.slice(2).replace(/^running: /,"") : "";
    // the subtitle: what is being decided (the NEEDS YOU line), else the answer's own subtitle; the body: the answer's
    // summary (what works, what is still open or risky, where it is), else its DONE and LEFT lines
    const sub=scrLine(held ? t.hold.why||"" : ask||(stuck?"Waits for: "+(parkOwn(t).replace(/^(?:it\s+)?(?:waits|is\s+waiting|waiting)\s+(?:for|on)\s+(?=\S)/i,"")||"nothing from you now"):"")||(m&&!broke&&m.subtitle)||"");
    const note=m&&!broke ? scrBody(m.summary || stripSummary(m.answer) || m.answer) : [];
    const lines=[held ? (cloudAsks(t) ? "Its cloud task asked a question: only your written answer goes on, and it lifts the hold." : heldByYou(t) ? "Nothing starts it until you write to it or press continue here." : "Nothing is needed from you: the orchestrator lifts the hold.") : "",
                 ...(note.length ? note : [scrLine(doing ? "Now: "+doing : t.done||t.now||t.goal),
                                           nothing(t.left)?"":scrLine("Left: "+t.left)])].filter(Boolean);
    if(!base.orch&&t.followups&&!running){ const f=t.followups, fs=followSum(t);
      if(f.found) lines.push(scrLine("Found: "+f.found));
      if(f.recommends) lines.push(scrLine("Recommends: "+f.recommends));
      if(f.costs) lines.push(scrLine("Costs: "+f.costs));
      if(fs) lines.push(fs.charAt(0).toUpperCase()+fs.slice(1)+"."); }
    const acts=[], warn=[];
    // a message from another board waits for this click: nothing from federation starts a run on this machine alone,
    // and not while the thread waits on what the board never skips (its row offers nothing either)
    if(t.federationHeld&&!running&&!base.orch&&onBoard&&!(tab==="waiting"&&waitFixed(t))) acts.push({label:"run it here", primary:true, title:"run the message another board sent on this machine", path:"/api/threads/federation-run", body:{thread:t.id}});
    if(running) acts.push({label:"stop", quiet:true, path:"/api/stop", body:{thread:t.id}});
    else if(tab==="done"&&!base.orch) acts.push({label:"reopen", quiet:true, path:"/api/status", body:{thread:t.id,status:"need",by:"you"}});
    // a waiting card keeps its question's buttons, as its row does; a wait the board never skips has none
    else if(!waiting&&tab!=="working"&&!(tab==="waiting"&&waitFixed(t))){
      // the orchestrator's answer names threads whose goal is reached: accepting them is the real step, so each gets
      // its own button here, by its title, instead of "go to their rows" (never "reopen" the orchestrator itself)
      if(base.orch&&m&&!broke){ const seen=new Set();
        (String(m.answer||"").match(/\bT\d{1,4}\b/g)||[]).forEach(id=>{ const r=S.threads[id];
          if(seen.has(id)||seen.size>=3||!r||isOrch(r)||!r.complete||tabOf(r)!=="need"||waitingPerms(id).length) return; seen.add(id);
          const nm=String(r.title||id).replace(/\s+/g," ").trim(), short=nm.length>34?nm.slice(0,33).replace(/\s+\S*$/,"")+"…":nm;
          acts.push({accept:true, label:"accept “"+short+"”", title:"accept "+id+" as done: "+nm, primary:seen.size===1, path:"/api/status", body:{thread:id,status:"done",by:"you"}}); }); }
      if(t.complete&&!base.orch&&tab==="need") acts.push({label:"accept", accept:true, primary:true, path:"/api/status", body:{thread:t.id,status:"done",by:"you"}});
      const hide=base.orch?dupOpts(t.options):new Set();
      // a button the summary writer made (gen), and one whose message deletes or removes something, shows its whole
      // message on the card and is never preselected: its short label alone could hide what it sends
      (t.options||[]).forEach((o,i)=>{ if(dropOpt(t,o)||hide.has(i)) return; const mk=optMark(t.id,o.text||o.label);
        const risky=DESTRUCTIVE.test((o.label||"")+" "+(o.text||"")); if((risky||o.gen)&&!mk) warn.push(`“${o.label}” sends: ${o.text||o.label}`);
        acts.push({grants:o.grants, label:(mk?mk+" ":"")+o.label, title:o.text||o.label, primary:!!o.rec&&!t.complete&&!mk&&!risky&&!o.gen, off:!(onBoard||o.deep_link)||!!mk, path:"/api/send", body:{thread:t.id,text:o.text||o.label,by:"you",via:"button"}, ...(o.deep_link?{deep:o}:{})}); });
      // a cloud task's question: no "continue" (the server refuses it), the chat takes the written answer
      if(!acts.length&&onBoard&&!base.orch&&!t.startWhen&&!t.held&&!cloudAsks(t)&&(tab!=="waiting"||(!onHold(t)&&!t.complete))) acts.push({label:"continue", primary:tab!=="waiting", path:"/api/continue", body:{thread:t.id}}); }
    // "open the chat" only when the card has no other button: the thread's id at the card's top already opens it
    const out=acts.length ? acts.slice(0,6) : [chat];
    // at most one preselected: the recommended button (or the board's own accept or continue), else the lone chat;
    // a step nobody recommended is never one enter away
    let pre=out.findIndex(a=>a.primary&&!a.off); if(pre<0&&out.length===1&&out[0]===chat) pre=0;
    out.forEach((a,i)=>{ a.primary=i===pre; });
    return {...base, key:t.id+"|m:"+(lm?lm.id:t.updated||""), at:(lm&&(lm.answeredAt||lm.at))||t.updated||"", kind:"ask",
      tag, author:m&&!broke&&!base.orch?answerBy(t,m):"", title:head, sub, lines, warn, code:"", fullId:m&&!broke?m.id:null, full:m&&!broke?stripSummary(m.answer)||m.answer:"", fullHead:m&&!broke?m.title||"":"", acts:out}; }
  // The caller supplies the table's grouped, unfolded rows. An explicit link
  // outside the tab gets its own card without displacing any visible row.
  function scrFeed(list,done,pin,tab="need"){
    list.forEach(t=>{ if(snoozed(t)) scrSnoozedAway.delete(t.id); });
    const rows=list.filter(t=>isOrch(t)||(tab==="need"?scrNeeds(t):!scrSnoozedAway.has(t.id)));
    if(pin&&!rows.some(t=>t.id===pin.id)) rows.push(pin);
    const cards=rows.map(t=>{
      const s=scrOf(t), choice=done.get(s.key);
      const head=isOrch(t)||t===pin&&!list.includes(t);
      return choice?{...choice,head,state:"answered"}:{...s,head,state:"open"}; });
    const keys=new Set(cards.map(s=>s.key));
    for(const key of done.keys()) if(!keys.has(key)) done.delete(key);
    return cards; }
  // Capture the following thread IDs before a request can change the table.
  const scrNext=(feed,i)=>feed.slice(i+1).filter(s=>s.state==="open"&&!s.head).map(s=>s.tid);
  // a card's content; its text box is drawn once beside it and kept, so live updates never wipe what you type
  // your own messages to a card's thread that wait or run: said on the thread's newest card, outside its gray, so a
  // message you sent is never shown nowhere (13 Dec: sent from the deck while the thread ran, it was on no card at all)
  const scrMineSt=m=>m.state==="queued"?"waits for the current run":m.state==="merged"?"merged into the running request":m.state==="intake"?"a second run is answering it now":m.state==="running"?"running now":m.state==="steering"?"passing it into the running turn…":"sent into the running turn · waiting for its reply";
  // what still waits for an answer: queued, taken by the intake run, running, being steered in. a message steered into a
  // run that gave no reply counts only while that run goes (or within the last 5 minutes): an old one whose run is long over has no answer
  // coming (13 Dec: seven such messages, days old, stood on their threads' cards for good)
  const scrMine=tid=>{ const t=S.threads[tid]||{}; return S.messages.filter(m=>m.thread===tid&&m.principal==="user"&&!m.review&&!m.compact
    &&(m.state==="queued"||m.state==="running"||m.state==="intake"||m.state==="steering"
      ||(m.state==="merged"&&m.mergedInto&&S.messages.some(x=>x.id===m.mergedInto&&["queued","running","intake","steering"].includes(x.state)))
      ||(m.state==="steered"&&!m.reply&&!m.noReply&&(t.run==="running"||Date.now()-(Date.parse(m.steeredAt||m.at)||0)<300000)
      &&!S.messages.some(x=>x!==m&&x.thread===tid&&x.answer&&(x.answeredAt||"")>(m.steeredAt||m.at||""))))); };
  // under the answer, set off from it: a box of its own that says these wait, so they never read as part of the answer
  const scrMineHtml=ms=>ms.length?`<div class="scr-mine" role="status"><div class="scr-mine-h">${ms.length>1?"your "+ms.length+" messages wait":"your message waits"} for an answer</div>${ms.map(m=>`<p><span class="scr-mine-who">${esc(sender(m))}${esc(whenSuffix(m.at))}</span> ${esc(clip(String(m.text||"").replace(/\s+/g," "),90))} <span class="scr-mine-st">· ${esc(scrMineSt(m))}</span></p>`).join("")}</div>`:"";
  function scrButtons(s){
    const off=s.state!=="open", pick=s.state==="answered"?s.chosen:-2, keys=typeof OPT_KEYS!=="undefined"?OPT_KEYS:["A","S","D","Y/Z","X","C"];
    let slot=0;
    return s.acts.map((a,k)=>{
      const bind=!off&&s.kind!=="perm"&&!a.local&&!a.quiet&&slot<keys.length, idx=bind?slot++:-1, hint=idx>=0&&!a.off?keys[idx]:"";
      return `<button class="scr-b${a.accept?" accept-button":""}${a.primary&&!off?" primary":""}${pick===k?" chosen":""}${a.local?" local":""}" data-scr-act="${k}" title="${esc(a.title||a.label)}"${a.primary&&!off?' aria-current="true"':""}${idx>=0?` data-kbd-idx="${idx}" data-kbd="${esc(keys[idx])}"`:""}${(off&&!a.local)||a.off?" disabled":""}>${hint?`<kbd class="kbd-hint" aria-hidden="true">${esc(hint)}</kbd>`:""}${pick===k?"✓ ":""}${esc(a.label)}${a.grants&&a.grants.length?` <span class="grants">· ${esc(a.grants.join(", "))}</span>`:""}</button>`;
    }).join("");
  }
  function scrHtml(s,i,n,err,icons,open,mine,histOpen){
    const sent=s.state==="answered", pick=sent?s.chosen:-2;
    const note=sent ? (pick>=0?"you chose: "+((s.acts[pick]||{}).label||""):"you answered: "+clip(s.said||"",140)) : s.state==="gone" ? "no longer needs you" : "";
    return `<div class="scr-top"><button class="scr-id" data-scr-open="${esc(s.tid)}" title="open this thread">${esc(s.orch?"orchestrator":s.tid)}</button><span class="scr-name" title="${esc(s.orch?(s.nameText||"every thread"):s.name)}">${s.orch?esc(s.nameText||"every thread"):esc(s.name)}</span>${s.zz?`<span class="scr-n scr-zz" title="snoozed: it waits for you once the snooze ends">snoozed until ${esc(untilText(s.zz))}</span>`:""}${s.tag?`<span class="scr-n">${s.author?esc(s.author)+" · ":""}${esc(s.tag)}</span>`:""}</div>`
      +`<div class="scr-scroll" data-tid="${esc(s.tid)}"><h2 class="scr-h">${esc(s.title)}</h2>`
      +(s.sub?`<p class="scr-sub">${inl(s.sub)}</p>`:"")
      +(s.lines.length?`<div class="scr-body">${mdb(s.lines.join("\n"))}</div>`:"")
      +((s.warn||[]).length?`<div class="scr-warn">${s.warn.map(x=>`<p>${esc(x)}</p>`).join("")}</div>`:"")
      +(s.code?`<code class="scr-code">${esc(s.code)}</code>`:"")
      +(s.full?`<details class="scr-full" data-full="scr:${esc(s.key)}"${open?" open":""}><summary title="full answer${s.fullHead?": "+esc(s.fullHead):""}">full answer${s.fullHead?": "+esc(s.fullHead):""}</summary><div class="scr-fulltext">${mdb(s.full)}</div></details>`:"")
      // earlier messages on a card: omit internal decision-engine/orchestrator/board coordination prompts
      +(()=>{ const hist=threadMsgs(s.tid), hk="scr-hist:"+s.tid;
        const hidePrompt=m=>!s.orch&&(!!m.by_orch||!!boardSent(m)||(!!m.from_agent&&(m.decider==="orchestrator"||m.decider==="intake")));
        const items=hist.slice().reverse().map(m=>{
          const showQ=m.text&&!hidePrompt(m), showA=m.answer&&m.id!==s.fullId, showR=!!m.reply;
          if(!showQ&&!showA&&!showR) return "";
          return `<div class="message" data-history-id="${esc(m.id)}">${showQ?`<div class="user"><span class="who">${esc(sender(m))}${esc(whenSuffix(m.at))}</span>${mdb(m.text)}</div>`:""}${showA?`<span class="who">${esc(answerBy(S.threads[s.tid],m))}${esc(whenSuffix(m.answeredAt))}</span>${mdb(m.answer)}`:""}${showR?`<span class="who">${esc(answerBy(S.threads[s.tid],m))}${esc(whenSuffix(m.repliedAt))}</span>${mdb(m.reply)}`:""}</div>`;
        }).filter(Boolean);
        if(!items.length) return "";
        return `<details class="scr-earlier" data-full="${esc(hk)}"${histOpen?" open":""}><summary>earlier messages (${items.length})</summary>`
          +`<div class="scr-history" data-history="${esc(s.tid)}">${items.join("")}</div></details>`; })()
      +`</div>`
      +(err?`<p class="scr-err" role="alert">not sent: ${esc(err)}</p>`:"")
      +(note?`<p class="scr-note">${esc(note)}</p>`:"")
      +scrMineHtml(mine||[]); }
  let view="screens", scrList=[], scrTimer=null, scrScrollAt=0, scrFresh=true, scrPin=null;
  const scrDone=new Map(), scrPending=new Set(), scrFollowing=new Map();
  // the panel opens as the deck: the orchestrator's panel is where every thread that waits for you shows. the chat
  // only when you chose it
  try{ if(localStorage.getItem(VIEW_KEY)==="chat") view="chat"; }catch(e){}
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
  // the text box under the cards writes to the thread of the card in view
  function scrTop(i){ const c=$("scr-feed").children[i]?.firstElementChild;
    if(c){ scrReadAt.delete(c); c.querySelector(".scr-scroll").scrollTop=0; } }
  function scrFollow(i){ if(view!=="screens") return; const s=scrList[i]; if(s&&s.tid!==sel&&S.threads[s.tid]){ scrTop(i); sel=s.tid; history.replaceState(null,"","#"+sel); markSel(); renderPanel(); } }   // the table redraws no row (markSel); the panel swaps the draft: what is typed goes to this thread
  function scrGo(i,smooth){ i=Math.max(0,Math.min(scrList.length-1,i));
    const f=$("scr-feed"), el=f&&f.children[Math.max(0,Math.min(f.children.length-1,i))]; if(!el) return;
    scrFollow(i); scrActions(i);
    f.scrollTo({left:el.offsetLeft,behavior:smooth&&!matchMedia("(prefers-reduced-motion:reduce)").matches?"smooth":"auto"}); }
  // the card a fresh look starts at: the open thread's (its open request first), else the first
  const scrStart=(feed,tid)=>{ let i=feed.findIndex(s=>s.tid===tid&&s.state==="open"); if(i<0) i=feed.findIndex(s=>s.tid===tid); return Math.max(0,i); };
  // drawn on every update of the board; only cards that changed are redrawn, and the card you look at stays put when
  // cards come or go before it. while you swipe, the update waits a moment
  // where you read inside each card (its text scrolls up and down): a redraw of the card (a live update, or opening
  // its full answer, which changes the card's html) puts the text back where it was instead of at its top
  const scrReadAt=new WeakMap();
  function scrKeepPlace(c){ const sc=c.querySelector(".scr-scroll"), top=scrReadAt.get(c)||0; if(sc&&top) sc.scrollTop=top; }
  function scrRender(force){
    const box=$("screens"), feed=$("scr-feed"); if(!box||!feed) return;
    const on=view==="screens"; box.hidden=!on; $("scr-actions").hidden=!on; document.body.classList.toggle("in-screens",on);
    // the status line and the text box go with the cards into the left panel, and back to the right canvas after
    { const foot=$("panel-foot"), sub=$("p-sub"), home=on?document.querySelector(".panel"):$("rchat");
      if(home&&typeof home.insertBefore==="function"){
        if(foot&&foot.parentElement!==home) home.appendChild(foot);
        if(sub&&sub.parentElement!==home) home.insertBefore(sub,on?$("screens"):$("conv")); }
      const sp=$("super-pane"); if(sp) sp.hidden=on; renderRchat(); }
    // the panel's own key: an icon, always called "screens"; pressed while the screens show
    { const sw=$("panel-view"); if(sw){ sw.setAttribute("aria-pressed",String(on)); sw.dataset.view=on?"chat":"screens"; } }
    for(const id of scrSnoozedAway) if(snoozed(S.threads[id])) scrSnoozedAway.delete(id);
    if(!on) return;
    if(!force&&!scrFresh&&scrTouch&&Date.now()-scrScrollAt<500){ if(!scrTimer) scrTimer=setTimeout(()=>{ scrTimer=null; scrRender(); },550); return; }
    const at=scrIndex(), anchor=scrList[at], aKey=anchor?.key;
    const following=scrFollowing.get(anchor?.tid)||scrNext(scrList,at);
    // Use current state even when a history response precedes the next table redraw.
    const rows=groupRows(visibleThreads()).filter(t=>t.id).map(t=>S.threads[t.id]).filter(Boolean);
    if(!scrFresh&&scrPin&&(scrPin!==sel||scrList.some(s=>s.tid===scrPin&&!s.head))) scrPin=null;
    const pin=scrPin&&S.threads[scrPin];
    scrList=scrFeed(rows,scrDone,pin,filter);
    // Reload must not turn a dismissed card back into an explicit selection.
    if(!scrFresh&&location.hash==="#"+sel&&!scrList.some(s=>s.tid===sel&&s.state==="open"))
      history.replaceState(null,"",location.pathname+location.search);
    const n=scrList.length;
    const want=scrList.map((s,i)=>{ const mine=scrMine(s.tid);
      return {key:s.key, cls:"scr "+s.state, html:scrHtml(s,i,n,"","",openFull.has("scr:"+s.key),mine,openFull.has("scr-hist:"+s.tid))}; });
    const have=new Map([...feed.children].map(x=>[x.dataset.key,x]));
    want.forEach((w,i)=>{ let el=have.get(w.key);
      if(el) have.delete(w.key);
      else { el=document.createElement("section"); el.dataset.key=w.key; el.innerHTML=`<div class="scr-c"></div>`; }
      if(el.className!==w.cls) el.className=w.cls;
      const c=el.firstElementChild; if(c._h!==w.html){ c.innerHTML=w.html; c._h=w.html; scrKeepPlace(c); }
      fileHydrate(c);
      if(feed.children[i]!==el) feed.insertBefore(el,feed.children[i]||null); });
    have.forEach(el=>el.remove());
    if(scrFresh&&scrPin&&!S.threads[scrPin]) return;   // the create response can arrive before its SSE update
    if(scrFresh&&dataAt){ scrFresh=false; const i=scrStart(scrList,sel); scrTop(i); scrGo(i,false); }   // scrGo also points the text box at that card's thread
    else if(anchor&&scrList.length){
      let i=scrList.findIndex(s=>s.key===aKey);
      if(i<0) i=scrList.findIndex(s=>s.tid===anchor.tid);
      if(i<0) i=scrSuccessor(following);
      // A reordered deck can snap to a different element while nodes move.
      // Settle on the old thread, even when its newest message changed its key.
      scrGo(i<0?Math.min(at,scrList.length-1):i,false);
    }
    scrActions(scrIndex()); scrAlign(); }
  // The active card's actions stay outside the horizontally scrolling feed.
  function scrActions(i){ const dock=$("scr-actions"), s=scrList[i]; if(!dock) return;
    const html=s?scrButtons(scrPending.has(s.key)?{...s,state:"pending"}:s):"";
    dock.dataset.key=s?s.key:"";
    if(dock._h!==html){ dock.innerHTML=html; dock._h=html; } }
  function scrSuccessor(ids){
    const positions=new Map(scrList.map((s,i)=>[s.tid,i]));
    for(const id of ids){ const i=positions.get(id); if(i!=null&&scrList[i].state==="open") return i; }
    return -1; }
  // Navigation belongs to the successful action. A later selection wins, and
  // neither a delayed response nor an SSE reorder can redirect it by index.
  async function scrPost(tid,path,body,wait){
    const at=scrIndex(), active=view==="screens"&&scrList[at]?.tid===tid;
    const following=active?scrNext(scrList,at):[];
    if(active) scrFollowing.set(tid,following);
    let result;
    try{ result=await post(path,body,wait); }
    finally{ if(scrFollowing.get(tid)===following) scrFollowing.delete(tid); }
    if(active&&view==="screens"&&scrList[scrIndex()]?.tid===tid){
      const i=scrSuccessor(following);
      if(i>=0) scrGo(i,false);
    }
    return result; }
  function scrMark(s,k,text){
    scrDone.set(s.key,{...s,chosen:k,said:k<0?text:""});
    if(scrPin===s.tid) scrPin=null;
    scrRender(true); }
  // words written in the panel's own text box answer the open request of that thread, as a card's own-words answer did
  function scrWritten(tid,text){ if(view!=="screens") return; const s=scrList.find(x=>x.tid===tid&&x.kind==="ask"&&x.state==="open")||scrList.find(x=>x.tid===tid&&x.kind==="ask"&&x.state==="gone"&&!x.head); if(s) scrMark(s,-1,text); }
  async function scrSend(key,k,text){
    const s=scrList.find(x=>x.key===key); if(!s) return false;
    const a=k>=0 ? s.acts[k] : {path:"/api/send",body:{thread:s.tid,text,by:"you",via:"typed"}}; if(!a||a.off) return false;
    if(a.local==="chat"){ selectThread(s.tid); setView("chat"); return true; }
    if(a.deep){ followDeepLink(a.deep); return true; }
    if(s.state!=="open") return false;
    if(scrPending.has(key)) return false;
    scrPending.add(key); scrActions(scrIndex());
    try{ const j=await scrPost(s.tid,a.path,a.body,a.path==="/api/stop"?SLOW_WAIT:undefined); applySent(s.tid,j); render(); return true; }
    catch(err){ const why=err instanceof TypeError?"no board connection":err.message; status(s.tid+": not sent: "+why,true); return false; }
    finally{ scrPending.delete(key); scrActions(scrIndex()); } }
  function setView(v){ view=v==="screens"?"screens":"chat"; try{ localStorage.setItem(VIEW_KEY,view); }catch(e){} scrFresh=true;
    if(view==="screens"){ scrPin=sel&&!isOrch(S.threads[sel])?sel:null; scrRender(true); const f=$("scr-feed"); if(f) f.focus({preventScroll:true}); }
    else { if(sel&&S.threads[sel]) openRchat(sel); scrRender(true); convSel=null; renderPanel(); } }   // back in the chat: the card's thread opens on the right, at its latest answer
  // left and right: one card, clamped to the deck; home and end: the first and the last card;
  // enter: the preselected button
  function scrStep(d,key){ const f=$("scr-feed"); if(!f) return; scrActions(scrIndex());
    if(key==="Home") return scrGo(0,false); if(key==="End") return scrGo(scrList.length-1,false);
    if(key==="Enter"){ const b=$("scr-actions").querySelector('.scr-b[aria-current="true"]:not(:disabled)'); if(b) b.click(); return; }
    scrGo(scrIndex()+d,false); }   // a step lands at once: no run-out to wait for (13 Dec: switching between cards felt slow)
  { const box=$("screens"), feed=$("scr-feed");
    if(box&&feed){
      // the card in view after a swipe is the open thread: the table marks its row
      let settle=null;
      // scrolling inside a card counts as reading: its place is kept, and updates wait until you stop for a moment
      feed.addEventListener("scroll",e=>{ const sc=e.target!==feed&&e.target.closest&&e.target.closest(".scr-scroll"); if(!sc) return;
        scrScrollAt=Date.now();
        const h=sc.querySelector("[data-history]");
        if(h&&h.closest("details[open]")&&sc.scrollTop+sc.clientHeight>=sc.scrollHeight-100) loadOlder(h.dataset.history);
        const c=sc.closest(".scr-c"); if(c) scrReadAt.set(c,sc.scrollTop); },{passive:true,capture:true});
      feed.addEventListener("scroll",()=>{ scrScrollAt=Date.now(); scrActions(scrIndex()); clearTimeout(settle);
        settle=setTimeout(()=>{ if(view!=="screens") return; const i=scrIndex(); scrFollow(i); scrActions(i); scrAlign(); },250); },{passive:true});
      scrWatch(feed);
      // the mouse wheel or a trackpad over the deck: one turn (one swipe, with its run-out) moves one card; a card
      // whose text is longer than the panel scrolls inside itself first
      let wheelAt=0;
      feed.addEventListener("wheel",e=>{ if(e.ctrlKey) return; const dx=Math.abs(e.deltaX)>Math.abs(e.deltaY), v=dx?e.deltaX:e.deltaY;
        const in_=!dx&&e.target.closest&&e.target.closest(".scr-scroll");
        if(in_&&(v>0 ? in_.scrollTop+in_.clientHeight<in_.scrollHeight-2 : in_.scrollTop>2)) return;
        e.preventDefault(); const now=Date.now(), quiet=now-wheelAt>450; wheelAt=now;
        if(quiet&&Math.abs(v)>=4) scrGo(scrIndex()+(v>0?1:-1),false); },{passive:false});
      document.addEventListener("click",e=>{
        const b=e.target.closest("[data-scr-act]"); if(b){ scrSend($("scr-actions").dataset.key,+b.dataset.scrAct); return; }
        const o=e.target.closest("[data-scr-open]"); if(o&&S.threads[o.dataset.scrOpen]) selectThread(o.dataset.scrOpen); });
    }
    document.addEventListener("click",e=>{ const v=e.target.closest("[data-view]"); if(v){ e.preventDefault(); setView(v.dataset.view); } });
    document.addEventListener("keydown",e=>{ if(view!=="screens"||e.defaultPrevented||e.altKey||e.ctrlKey||e.metaKey) return;
      if(e.target.closest&&e.target.closest("textarea,input,select,dialog,[contenteditable],tbody tr")) return;
      if(e.key==="Enter"&&e.target!==$("scr-feed")) return;   // enter on a button is that button
      const d={ArrowRight:1,PageDown:1,l:1,ArrowLeft:-1,PageUp:-1,h:-1}[e.key]||0; if(!d&&!["Home","End","Enter"].includes(e.key)) return;
      e.preventDefault(); scrStep(d,e.key); });
    function triageShortcutButton(idx){
      if(idx<0) return null;
      if(view==="screens"){ scrActions(scrIndex()); return $("scr-actions")?.querySelector(`.scr-b[data-kbd-idx="${idx}"]:not(:disabled)`)||null; }
      return $("conv")?.querySelector(`#quick .button[data-kbd-idx="${idx}"]:not(:disabled)`)||null;
    }
    document.addEventListener("keydown",e=>{
      if(e.defaultPrevented||e.altKey||e.ctrlKey||e.metaKey||e.isComposing||e.repeat) return;
      if(isTypingTarget(e.target)||isTypingTarget(document.activeElement)) return;
      if(ctx||snoozeOpen||(document.querySelector&&document.querySelector("dialog[open]"))) return;
      const idx=optKeyIndex(e.key); if(idx<0) return;
      const btn=triageShortcutButton(idx); if(!btn) return;
      e.preventDefault(); btn.click();
    });
    scrRender(true); }

  // text that is cut off (an ellipsis, a line clamp: thread rows, screen headers, queued messages, the skill list) shows in full on
  // hover, as the buttons do (13 Dec). only text that really is cut gets the tooltip; what the page wrote itself stays
  const CUT=".scr-name,.scr-id,.scr-full>summary,.scr-earlier>summary,.clamp,.q-line,.look-t,.sk span,.row-name,.row-id,.panel-heading,.panel-thread,.scr-h,.scr-sub,.fc-tile-n,.fc-col-t,.fc-tile-h b,.fc-chip span,.board-card-h b,button.row-where,.pill.tag-pill,.mr-title";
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
  function holdWhilePressed(ev,land){ if(!pressed) return land(ev); heldEvs.push(ev);
    if(!heldTimer) heldTimer=setTimeout(()=>{ pressed=false; letGo(land); },3000); }
  function letGo(land){ clearTimeout(heldTimer); heldTimer=null; const evs=heldEvs; heldEvs=[]; evs.forEach(ev=>land(ev));
    if(convPending&&!ctx&&!selInConv()) renderPanel(); }
  function pressGuard(land){
    document.addEventListener("pointerdown",()=>{ pressed=true; clearTimeout(heldTimer); heldTimer=setTimeout(()=>{ pressed=false; letGo(land); },3000); },true);
    const up=e=>{ if(!pressed) return; pressed=false; setTimeout(()=>{ if(!pressed) letGo(land); },e&&e.pointerType==="touch"?50:0); };   // after the click
    ["pointerup","pointercancel"].forEach(x=>document.addEventListener(x,up,true)); window.addEventListener("blur",up);
    document.addEventListener("click",()=>{ if(!pressed&&(heldEvs.length||convPending)) setTimeout(()=>{ if(!pressed) letGo(land); },0); },true); }

  // a live update (board/payload.py, Feed) applied to the page's state: the whole page state ({full:true}), or only
  // what changed: threads set or gone, messages and permissions set (by id) and, when entries went or moved, their order
  function applyPush(S,d){
    if(d.full) return {threads:d.threads||{},messages:d.messages||[],permissions:d.permissions||[],alwaysAllowed:d.alwaysAllowed||{},batches:d.batches||{},...(d.tabCounts?{tabCounts:d.tabCounts}:{})};
    // an older board sends the whole state every time
    if(Array.isArray(d.messages)) return {threads:d.threads||{},messages:d.messages,permissions:d.permissions||[],alwaysAllowed:d.alwaysAllowed||{},batches:d.batches||{},...(d.tabCounts?{tabCounts:d.tabCounts}:{})};
    let out={...S};
    if(d.threads){ const th={...S.threads}; Object.entries(d.threads.set||{}).forEach(([k,v])=>{ th[k]=v; });
      const keepSel=new Set(typeof view!=="undefined"&&view==="chat"&&typeof sel!=="undefined"&&sel?[sel]:[]);
      (d.threads.del||[]).forEach(k=>{ if(!keepSel.has(k)) delete th[k]; }); out.threads=th;
      if(typeof loadedTabs!=="undefined"&&(d.threads.del||[]).length&&(loadedTabs.has("done")||loadedTabs.has("all"))){ loadedTabs.delete("done"); loadedTabs.delete("all"); } }
    for(const k of ["messages","permissions"]){ const p=d[k]; if(!p) continue;
      const keepSel=new Set(typeof view!=="undefined"&&view==="chat"&&typeof sel!=="undefined"&&sel?[sel]:[]);
      const delKeep=d.threads&&Array.isArray(d.threads.del)?new Set(d.threads.del.filter(id=>keepSel.has(id))):null;
      const by=new Map((S[k]||[]).map(x=>[String(x.id),x])), added=[];
      (p.set||[]).forEach(x=>{ const i=String(x.id); if(!by.has(i)) added.push(i); by.set(i,x); });
      if(p.order){ const ord=p.order.map(i=>by.get(String(i))).filter(Boolean);
        if(delKeep&&delKeep.size){ const inOrd=new Set(p.order.map(String));
          (S[k]||[]).forEach(x=>{ if(delKeep.has(x.thread)&&!inOrd.has(String(x.id))) ord.push(x); }); }
        out[k]=ord; }
      else out[k]=(S[k]||[]).map(x=>by.get(String(x.id))).concat(added.map(i=>by.get(i))); }
    if("batches" in d) out.batches=d.batches||{};
    if("alwaysAllowed" in d) out.alwaysAllowed=d.alwaysAllowed||{};
    if("tabCounts" in d) out.tabCounts=d.tabCounts||null;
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
    heldEvs=[]; clearTimeout(heldTimer); heldTimer=null;
    es=new EventSource("/api/events"); const mine=es; heard=Date.now();
    es.onopen=()=>{ connected=true; heard=Date.now(); tick(); flushOutbox(); };
    const land=ev=>{ heard=Date.now(); let d; try{ d=JSON.parse(ev.data); }catch(e){ return; }
      const first=!dataAt;
      if(d.full){ loadingOlder.clear(); olderAutoTried.clear(); loadedTabs.clear(); hydrating.clear(); for(const id of Object.keys(fetched)) delete fetched[id]; }
      S=applyPush(S,d); dataAt=Date.now();
      if(d.full&&(filter==="done"||filter==="all")) ensureTabLoaded(filter);
      if(!d.full&&d.threads&&(d.threads.del||[]).length){
        if(filter==="done"||filter==="all") ensureTabLoaded(filter);
        if(view==="chat"&&sel&&d.threads.del.includes(sel)) hydrateThread(sel);
      }
      if(!sel){ const h=hashThread(); if(h&&S.threads[h]){ sel=h; if(view!=="screens") openRchat(h); if(S.threads[h].lazyStub) hydrateThread(h); if(view==="screens"&&!isOrch(S.threads[h])) scrPin=h; } else if(h&&/^(?:T\d+|[a-f0-9-]{36})$/i.test(h)&&S.tabCounts){ sel=h; if(view==="screens") scrPin=h; else openRchat(h); hydrateThread(h); } else if(S.threads.ORCH) sel="ORCH"; else { const first=Object.values(S.threads).sort((a,b)=>a.id.localeCompare(b.id)).find(t=>t.status==="need"); if(first) sel=first.id; } }
      if(first){
        render();
        // Reload can restore the phone's document scroll down at the table.
        if(sel&&hashThread()===sel) revealPhonePanel();
      } else renderSoon(); };
    if(!pressGuard.on){ pressGuard.on=true; pressGuard(ev=>landNow(ev)); }
    landNow=land;
    es.onmessage=ev=>{ if(es===mine) holdWhilePressed(ev,land); };
    es.addEventListener("ping",()=>{ heard=Date.now(); if(!connected){ connected=true; tick(); } });
    es.onerror=()=>{ if(es!==mine) return; connected=false; tick(); renderPanel();
      fetchWithin("/api/page-sig",{cache:"no-store"},POST_WAIT).then(r=>{ if(r.status===401||r.status===403) location.reload(); }).catch(()=>{});
      if(mine.readyState===2) setTimeout(()=>{ if(es===mine) connect(); },2000); };
  }
  let landNow=()=>{};
  setInterval(()=>{ if(es&&Date.now()-heard>40000){ connected=false; tick(); connect(); } },5000);
  // ---- stats: threads per day, their size, the decisions that reached the user, and agent runs (GET /api/stats). read-only. it takes the
  // table's place until a tab is clicked or "stats" is clicked again
  const DASH_DIMS=[["engine","agent"],["model","model"],["effort","effort"],["repo","repository"],["where","local / cloud"],["kind","kind"]];
  const DASH_COLORS=["var(--chart-1,#3b5948)","var(--chart-2,#ad5c3a)","var(--chart-3,#8aa07a)","var(--chart-4,#c9a54a)","var(--chart-5,#5a7d9a)","var(--chart-6,#8f6f9e)","var(--chart-7,#b98a6e)","var(--chart-8,#74776d)"];
  const DASH_MAX=7;   // more values than this stack as "other"
  function dashUrl(q){ const p=new URLSearchParams({period:q.period,by:q.by}); for(const [k,v] of Object.entries(q.f||{})) if(v) p.append(k,v); return "/api/stats?"+p.toString(); }
  function dashSeries(d){ const s=d.series||[]; if(s.length<=DASH_MAX) return s;
    const keep=s.slice(0,DASH_MAX-1), rest=s.slice(DASH_MAX-1), sum=rest[0].counts.map((_,i)=>rest.reduce((a,x)=>a+x.counts[i],0));
    return [...keep,{key:"other ("+rest.length+")",counts:sum}]; }
  function dashChart(d){ const W=720,H=230,L=34,R=8,T=10,B=34, bs=d.buckets||[], n=bs.length||1, ser=dashSeries(d);
    const tot=bs.map((_,i)=>ser.reduce((a,x)=>a+(x.counts[i]||0),0)), thr=bs.map(b=>b.threads||0);
    const max=Math.max(1,...tot,...thr), step=Math.max(1,Math.ceil(max/4/(max>20?5:1))*(max>20?5:1)), top=Math.ceil(max/step)*step;
    const y=v=>T+(H-T-B)*(1-v/top), bw=(W-L-R)/n, pad=Math.min(6,bw*0.18);
    let o=`<svg class="dash-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="agent runs per ${d.period==="day"?"hour":"day"}, by ${esc(d.by)}">`;
    for(let v=0;v<=top;v+=step) o+=`<line class="dash-grid" x1="${L}" x2="${W-R}" y1="${y(v).toFixed(1)}" y2="${y(v).toFixed(1)}"/><text class="dash-ax" x="${L-6}" y="${(y(v)+3).toFixed(1)}" text-anchor="end">${v}</text>`;
    const every=n>12?3:1;
    bs.forEach((b,i)=>{ let acc=0; const x=L+i*bw+pad, w=Math.max(1,bw-2*pad);
      ser.forEach((s,k)=>{ const c=s.counts[i]||0; if(!c) return; const y0=y(acc+c), h=y(acc)-y0; acc+=c;
        o+=`<rect x="${x.toFixed(1)}" y="${y0.toFixed(1)}" width="${w.toFixed(1)}" height="${Math.max(0.5,h).toFixed(1)}" fill="${DASH_COLORS[k%DASH_COLORS.length]}"><title>${esc(b.label)} · ${esc(s.key)}: ${c} run${c===1?"":"s"}</title></rect>`; });
      if(i%every===0) o+=`<text class="dash-ax" x="${(L+i*bw+bw/2).toFixed(1)}" y="${H-B+14}" text-anchor="middle">${esc(d.period==="day"?b.label:b.label.split(" ").slice(0,2).join(" "))}</text>`; });
    const pts=bs.map((b,i)=>`${(L+i*bw+bw/2).toFixed(1)},${y(thr[i]).toFixed(1)}`).join(" ");
    o+=`<polyline class="dash-thr" points="${pts}"/>`+bs.map((b,i)=>`<circle class="dash-thr-dot" cx="${(L+i*bw+bw/2).toFixed(1)}" cy="${y(thr[i]).toFixed(1)}" r="2.6"><title>${esc(b.label)}: ${thr[i]} thread${thr[i]===1?"":"s"}</title></circle>`).join("");
    return o+"</svg>"; }
  // the stats' metrics (board/stats.py): each a 7-day moving average, with its value 7 days before and its series
  const STAT_WHY=[["permission","Permission cards"],["thread","Thread questions"],["super","Super questions"],["owner","Other owner actions"]];
  function statFmt(v,k){ if(v==null) return "–"; if(k==="tokensPerThread") return v>=1e6?(v/1e6).toFixed(1)+"M":v>=1e3?Math.round(v/1e3)+"k":String(v);
    if(k==="complexity") return v.toFixed(1); return String(+(+v).toFixed(v<1?2:1)); }
  function statTrend(now,before,goodUp){ if(now==null||before==null) return `<span class="st-trend">no week before to compare</span>`;
    if(before===0&&now===0) return `<span class="st-trend">same as 7 days before</span>`;
    const ch=before?Math.round(100*(now-before)/before):100, up=now>before, same=Math.abs(now-before)<1e-9;
    const cls=same?"":(up===goodUp?" good":" bad");
    return `<span class="st-trend${cls}">${same?"=":up?"▲":"▼"} ${same?"same":(ch>0?"+":"")+ch+"%"} vs 7 days before</span>`; }
  function statSpark(vals,labels){ const W=160,H=34, v=(vals||[]).map(x=>x==null?null:+x), ok=v.filter(x=>x!=null);
    if(ok.length<2) return ""; const mx=Math.max(...ok), mn=Math.min(0,...ok), n=v.length, sx=i=>(n<2?0:i*(W-4)/(n-1))+2, sy=x=>H-3-(H-6)*(mx===mn?0.5:(x-mn)/(mx-mn));
    const pts=v.map((x,i)=>x==null?null:`${sx(i).toFixed(1)},${sy(x).toFixed(1)}`).filter(Boolean).join(" "), last=v.length-1;
    return `<svg class="st-spark" viewBox="0 0 ${W} ${H}" aria-hidden="true"><polyline points="${pts}"/>${v[last]!=null?`<circle cx="${sx(last).toFixed(1)}" cy="${sy(v[last]).toFixed(1)}" r="2.5"/>`:""}<title>${esc((labels||[])[0]||"")} … ${esc((labels||[])[last]||"")}</title></svg>`; }
  function statCard(m,k,label,goodUp,sub,big){ const s=m.series||{};
    return `<div class="st-card${big?" big":""}"><div class="st-label">${label}</div><div class="st-val">${statFmt((m.now||{})[k],k)}</div>${statTrend((m.now||{})[k],(m.before||{})[k],goodUp)}${statSpark(s[k],s.labels)}${sub?`<div class="st-sub">${sub}</div>`:""}</div>`; }
  function statsHtml(m){ if(!m||!m.now) return ""; const n=m.now, f=(v,k)=>statFmt(v,k);
    const size=n.complexity==null?"":n.complexity<1.5?"mostly small":n.complexity<2.5?"mostly medium":n.complexity<3.5?"mostly large":"mostly hierarchical";
    const kinds=Object.entries(n.reviewsBy||{}).map(([k,v])=>`${v} ${esc(k)}`).join(" · ");
    const why=STAT_WHY.map(([k,l])=>{ const row=n.decisionsBySource?.[k], c=row?.count||0, w=n.decisions?100*c/n.decisions:0;
      return `<div class="st-why"><span class="st-why-l">${l}<br>${f(row?.perHour)} / hour · ${f(row?.perDay)} / day · ${f(row?.perThread)} / thread</span><span class="st-why-b"><i style="width:${w.toFixed(1)}%"></i></span><span class="st-why-n">${c}</span></div>`; }).join("");
    return `<div class="st-top">
${statCard(m,"threadsPerDay","threads per day",true,`${f(n.threadsPerHour)} per hour · ${n.threads} threads worked on in the last 7 days`,true)}
${statCard(m,"decisionsPerThread","your decisions per thread",false,`${f(n.decisionsPerHour)} per hour · ${f(n.decisionsPerWorkHour)} per hour of agent work · ${n.decisions} in the last 7 days`,true)}
</div>
<div class="st-row">
${statCard(m,"turnsPerThread","turns per thread",false,"agent runs per thread")}
${statCard(m,"tokensPerThread","tokens per thread",false,"new input and output, cache reads left out")}
${statCard(m,"complexity","complexity",true,`${size}${n.threads?` · ${n.complexityEstimated?`estimated for ${n.complexityEstimated} of ${n.threads}, the orchestrator's size for ${n.threads-n.complexityEstimated}`:`the orchestrator's size for all ${n.threads}`}`:""}`)}
${statCard(m,"prsMerged","pull requests merged",true,`${n.prsOpened} opened · as the threads' answers name them`)}
${statCard(m,"reviews","reviews",true,`${kinds||"none"}${n.reviews?` · ${n.reviewsMustFix} found must-fix`:""}`)}
${statCard(m,"failovers","moved to another engine",false,Object.entries(n.failoversBy||{}).map(([k,v])=>`${v} ${esc(k.replace(">"," → "))}`).join(" · ")||"no account ran out")}
</div>
<div class="st-whys"><div class="st-label">why a decision reached you (last 7 days)</div>${why}</div>`; }
  function usageHtml(d){ const ft=n=>{ n=Number(n)||0; if(n>=1e9) return (n/1e9).toFixed(1)+"B"; if(n>=1e6) return Math.round(n/1e6)+"M"; if(n>=1e3) return Math.round(n/1e3)+"K"; return String(Math.round(n)); }, fu=v=>{ v=Number(v)||0; if(v>=1e6) return "$"+(v/1e6).toFixed(1)+"M"; if(v>=1e3) return "$"+(v/1e3).toFixed(1)+"K"; if(v>=10) return "$"+Math.round(v); return "$"+v.toFixed(2); }; const comp=d&&d.compaction&&typeof d.compaction==="object"?d.compaction:null; const compHtml=(()=>{ if(!comp) return `<div class="usage-compaction" data-compaction-telemetry><h4>Compaction telemetry</h4><p class="usage-compaction-muted">No compaction events reported yet.</p></div>`; const tot=comp.totals&&typeof comp.totals==="object"?comp.totals:comp; const n=Number(tot.compactions)||0, ok=Number(tot.ok)||0, fail=Number(tot.failed)||0, warm=Number(tot.warm)||0, cold=Number(tot.cold)||0; const ovTok=Number((tot.overhead_tokens&&typeof tot.overhead_tokens==="object"?tot.overhead_tokens.total:tot.overhead_tokens)||0); const ovUsd=Number(tot.overhead_usd)||0, share=Number(tot.compaction_token_share)||0, outShare=Number(tot.compaction_output_share)||0; const arms=Array.isArray(comp.by_arm)?comp.by_arm.filter(a=>a&&typeof a==="object"&&(Number(a.compactions)||0)>0):[]; const armHtml=arms.map(a=>{ const at=Number((a.overhead_tokens&&typeof a.overhead_tokens==="object"?a.overhead_tokens.total:a.overhead_tokens)||0); return `<div class="usage-compaction-muted">${esc(a.arm||"(default)")}: ${esc(a.compactions||0)} compaction${a.compactions===1?"":"s"} · ${esc((100*(Number(a.compaction_token_share)||0)).toFixed(1))}% token share · ${esc(ft(at))} overhead tokens</div>`; }).join(""); return `<div class="usage-compaction" data-compaction-telemetry><h4>Compaction telemetry</h4><div class="usage-compaction-row"><span>${esc(n)} compaction${n===1?"":"s"} (${esc(ok)} ok${fail?", "+esc(fail)+" failed":""})</span><span>warm ${esc(warm)} / cold ${esc(cold)}</span><span>overhead ${esc(ft(ovTok))} tokens (${esc(fu(ovUsd))})</span><span>token share ${esc((100*share).toFixed(1))}%${outShare?` · output ${esc((100*outShare).toFixed(1))}%`:""}</span></div>${armHtml}</div>`; })(); return `<article class="settings-card"><h3>Measured tokens, estimated spend & subscription engines</h3><p>${esc(d.note)}</p>${(d.engines||[]).map(r=>`<div class="usage-engine"><strong>${esc(r.engine)}</strong><span><span title="${r.measured_runs?Number(r.tokens).toLocaleString()+" tokens":""}">${r.measured_runs?ft(r.tokens)+" tokens":"Tokens unknown"}</span> · <span title="${(r.spend_runs||r.measured_calls)?"$"+Number(r.estimated_spend).toFixed(2):""}">${(r.spend_runs||r.measured_calls)?fu(r.estimated_spend)+" estimated":"Spend unknown"}</span></span><small>${esc(r.tracking)} · ${r.measured_runs}/${r.runs} runs measured${r.measured_calls?` · ${r.measured_calls} paid helper calls measured`:""}</small></div>`).join("")}${compHtml}</article>`; }
  const POINTS_HELP="Merged pull requests and finished work threads without a pull request, each weighted by its size (small 1, medium 2, large 3, hierarchical 4), divided by the days in the period. A thread with a merged pull request counts once.";
  // ---- decisions per thread over time (scorecard.decisions_trend): one point per bucket, a dashed line at the previous
  // period's value. Drawn at the box's own width, so text stays crisp and the date labels never overlap
  let scTrend=null;
  const scNum=x=>x==null?"—":Number(x).toLocaleString("en",{maximumFractionDigits:2});
  function scTrendWidth(){ const plot=document.querySelector("#dash-body .sc-trend-plot"), box=$("dash-body");
    return Math.max(260,Math.round(plot?.clientWidth||((box?.clientWidth||760)-42))); }
  function scTrendSvg(t,W){
    const pts=(t&&Array.isArray(t.points))?t.points:[], live=pts.filter(p=>p&&p.threads>0&&p.decisionsPerThread!=null);
    if(live.length<2) return `<p class="sc-trend-empty">Not enough active work yet to draw a trend: fewer than two ${t&&t.periodDays===1?"two-hour spans":"days"} had active work threads.</p>`;
    const narrow=W<520, H=narrow?170:210, L=narrow?34:42, R=12, T=12, B=26, pw=W-L-R, ph=H-T-B, n=pts.length;
    const vals=live.map(p=>+p.decisionsPerThread); if(t.previous!=null) vals.push(+t.previous);
    const raw=Math.max(...vals,0), mag=raw>0?Math.pow(10,Math.floor(Math.log10(raw))):1, top=raw>0?[1,1.5,2,2.5,3,4,5,6,8,10].map(x=>x*mag).find(x=>x>=raw*1.05)||10*mag:1;
    const x=i=>L+(n<2?pw/2:i*pw/(n-1)), y=v=>T+ph-ph*Math.min(1,Math.max(0,v/top)), f1=v=>v.toFixed(1);
    const ticks=[0,1,2,3,4].map(k=>top*k/4);
    const grid=ticks.map(v=>`<line class="sc-tg" x1="${L}" x2="${W-R}" y1="${f1(y(v))}" y2="${f1(y(v))}"/><text class="sc-ty" x="${L-6}" y="${f1(y(v)+3.5)}">${scNum(Math.round(v*100)/100)}</text>`).join("");
    const every=Math.max(1,Math.ceil(n/Math.max(2,Math.floor(pw/(narrow?52:64)))));
    const xl=pts.map((p,i)=>(n-1-i)%every===0?`<text class="sc-tx" x="${f1(i===n-1?W-R:x(i))}" y="${H-8}"${i===n-1?' text-anchor="end"':i===0?' text-anchor="start"':""}>${esc(p.label)}</text>`:"").join("");
    const runs=[]; let cur=[];
    pts.forEach((p,i)=>{ if(p&&p.threads>0&&p.decisionsPerThread!=null) cur.push([x(i),y(+p.decisionsPerThread)]); else if(cur.length){ runs.push(cur); cur=[]; } });
    if(cur.length) runs.push(cur);
    const base=f1(T+ph), path=r=>r.map(([a,b],k)=>(k?"L":"M")+f1(a)+" "+f1(b)).join(" ");
    const area=runs.filter(r=>r.length>1).map(r=>`<path class="sc-ta" d="${path(r)} L${f1(r[r.length-1][0])} ${base} L${f1(r[0][0])} ${base} Z"/>`).join("");
    const line=runs.map(r=>`<path class="sc-tl" d="${path(r)}"/>`).join("");
    const span=a=>new Date(a*1000).toISOString().slice(5,16).replace("T"," ");
    const dots=pts.map((p,i)=>p&&p.threads>0&&p.decisionsPerThread!=null?`<circle class="sc-td" cx="${f1(x(i))}" cy="${f1(y(+p.decisionsPerThread))}" r="${narrow?3:3.5}"><title>${esc(p.label)} (${span(p.from)} – ${span(p.to)} UTC): ${scNum(p.decisionsPerThread)} decisions per thread · ${scNum(p.decisions)} work decisions · ${scNum(p.threads)} active work threads</title></circle>`:"").join("");
    const prev=t.previous!=null?`<line class="sc-tp" x1="${L}" x2="${W-R}" y1="${f1(y(+t.previous))}" y2="${f1(y(+t.previous))}"><title>previous ${t.periodDays===1?"24 hours":t.periodDays+" days"}: ${scNum(t.previous)} per thread</title></line><text class="sc-tpl" x="${W-R-2}" y="${f1(y(+t.previous)-5)}">previous ${scNum(t.previous)}</text>`:"";
    return `<svg class="sc-trend-svg" width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" role="img" aria-label="Decisions per thread, ${n} buckets">${grid}${area}${prev}${line}${dots}${xl}</svg>`; }
  function scTrendSection(t){ scTrend=t||null; if(!t) return "";
    const days=t.periodDays===1?"24 hours":`${t.periodDays} days`;
    const dir=t.direction, cls=dir==="down"?"sc-down":dir==="up"?"sc-up":"sc-flat";
    const sum=dir==null?`${t.current==null?"—":scNum(t.current)} per thread · no comparable previous ${days}`
      :`${dir==="down"?"▼":dir==="up"?"▲":"="} ${dir==="flat"?"flat":(t.delta>0?"+":"")+scNum(t.delta)+(t.deltaPct!=null?` (${t.deltaPct>0?"+":""}${scNum(t.deltaPct)}%)`:"")} · ${scNum(t.current)} vs ${scNum(t.previous)} per thread, previous ${days}`;
    return `<section class="sc-engines sc-trend" data-evidence="decisionsTrend"><div class="sc-engines-h"><h3>Decisions per thread · trend</h3><span class="sc-trend-sum ${cls}">${sum}</span></div>`
      +`<div class="sc-trend-plot">${scTrendSvg(t,scTrendWidth())}</div>`
      +`<p class="sc-trend-note">${t.periodDays===1?"Two-hour":"Daily"} UTC spans ending now · owner-facing decisions on active work threads ÷ active work threads · fewer is better</p></section>`; }
  if(typeof addEventListener==="function"){ let rt=0; addEventListener("resize",()=>{ clearTimeout(rt); rt=setTimeout(()=>{ const plot=document.querySelector("#dash-body .sc-trend-plot"); if(plot&&scTrend) plot.innerHTML=scTrendSvg(scTrend,scTrendWidth()); },120); }); }
  function quietScorecard(d,q,per,filt){
    const c=d.scorecard, now=c.current, metrics=now.metrics, ref=c.reference?.metrics||{};
    const date=t=>new Date(t*1000).toISOString().slice(0,16).replace("T"," ");
    const num=x=>x==null?"—":Number(x).toLocaleString("en",{maximumFractionDigits:2});
    const fmt=(v,u)=>v==null?"—":u==="fraction"?num(100*v)+"%":u==="USD"?(v<0?"-$":"$")+Math.abs(v).toFixed(2):u==="ms"&&Math.abs(v)>=60000?num(v/60000)+" min":num(v)+" "+u;
    const duration=v=>v==null?"—":num(v/60)+" min";
    const labels={costPerCleanMergedPR:"Cost per clean merged PR",firstPassGreenRate:"First-pass green",decisionsPerThread:"Decisions per thread",reworkShare:"Rework share",
      mutationKillRate:"Mutation kill rate",realVsMockTestRatio:"Real-boundary tests",reviewMustFixCatchRate:"Reviews finding must-fix issues",uiScopeCreepRejectionRate:"UI scope rejections",visualRegressionFailRate:"Visual regressions",coldLoadMs:"Cold load · p50",ssePayloadKB:"SSE payload · mean",statsLatencyMs:"Warm Stats · p50",
      ciRedMinutes:"CI red time",revertOrHotfix24hRate:"Revert or hotfix · 24h",escapedDefectRate:"Escaped defects · 7 days",dispatchWaitMs:"Dispatch wait",creationToFirstPRMs:"Creation → first PR",prToMergeMs:"First PR → merge",creationToAcceptedDoneMs:"Creation → accepted done",acceptanceLagMs:"Ready → acceptance",mergeToAcceptanceMs:"Merge → acceptance",firstGreenMs:"First PR → green",reviewTurnaroundMs:"Board review turnaround",reviewExecutionMs:"Board review execution",githubReviewMs:"GitHub review turnaround",githubReviewExecutionMs:"GitHub review execution",reworkTimeShare:"Active rework time",activeShare:"Active time",mergedPerDay:"PRs merged",acceptedPerDay:"Threads accepted",mergeGap:"Time between merges",completionShare:"Creation cohort completed"};
    const definitions=["All allocated API-equivalent work, review and helper costs through merge, including impacted PRs, divided by clean merges after 24 hours.",
      "First reviewable heads passing every required check on the first completed attempt. Reruns do not replace failures.",
      "User-facing decisions on active work threads divided by distinct active work threads.",
      "Active work threads with a must-fix verdict or reopened findings divided by all active work threads."];
    const keys=Object.keys(labels);
    const delta=k=>{const a=metrics[k],b=ref[k]; if(!c.comparable) return "Not comparable";
      if(a?.value==null||b?.value==null||a.status!=="measured"||b.status!=="measured") return a?.value==null?"Not measured":"No comparable observation";
      const v=a.value-b.value;
      return (v>0?"+":"")+(a.unit==="fraction"?num(v*100)+" pp":fmt(v,a.unit))+" vs "+(q.baseline?"baseline":"previous");};
    const extras={p90:"p90",p95:"p95",pending:"pending",censored:"censored",closed:"closed",verifiedFixed:"verified fixes",knownUSD:"known USD",unassignedWeight:"unassigned weight"};
    const detail=m=>m?`<p>${esc(m.sourceVersion)} · ${esc(m.status)} · n = ${num(m.samples)}${m.denominator!=null?` · ${num(m.numerator)} / ${num(m.denominator)}`:""} · missing ${num(m.coverage.missing)}
      ${Object.keys(extras).filter(x=>m[x]!=null).map(x=>` · ${extras[x]} ${x.startsWith("p9")?fmt(m[x],m.unit):x==="knownUSD"?fmt(m[x],"USD"):num(m[x])}` ).join("")}
      ${Object.entries(m.excluded||{}).map(([k,v])=>` · excluded ${esc(k)} ${num(v)}`).join("")}
      ${m.observedAt?" · observed "+date(m.observedAt)+" UTC":""}
      ${m.daily?"<br>Daily UTC counts · "+Object.values(m.daily).map(num).join(" / "):""}
      <br>${date(m.from)} – ${date(m.to)} UTC · ${esc(m.generationScope.map(x=>x.slice(0,8)).join(", ")||"generation unknown")}</p>`:"";
    const section=(id,title,html,cls)=>`<details data-evidence="${id}"${cls?` class="${cls}"`:""}${q.open?.[id]?" open":""}><summary>${title}</summary>${html}</details>`;
    const table=(headers,rows)=>`<div class="sc-scroll"><table><thead><tr>${headers.map(x=>`<th>${x}</th>` ).join("")}</tr></thead><tbody>${rows.map(r=>`<tr>${r.map(x=>`<td>${x}</td>` ).join("")}</tr>` ).join("")}</tbody></table></div>`;
    const group=(list,source=metrics,base=ref)=>table(["Measure","Current","Reference","Change"],list.map(k=>{
      const a=source[k], b=base[k]; return [section((source===metrics?"row":"reopen")+k,labels[k],detail(a)+detail(b)),fmt(a.value,a.unit),fmt(b?.value,a.unit),source===metrics?delta(k):"—"]; }));
    // Option A (docs/design/stats-redesign): two north stars, then cost and first-pass green, then the engine ledger
    const deltaOf=(k,u)=>{const a=metrics[k],b=ref[k]; if(!c.comparable) return "Not comparable";
      if(a?.value==null||b?.value==null) return a?.value==null?"Not measured":"No comparable observation";
      const v=a.value-b.value; return (v>0?"+":"")+num(v)+" "+u+" vs "+(q.baseline?"baseline":"previous");};
    const pow=metrics.powerOfSwarm||{}, pc=pow.components||{}, px=pow.complexity||{};
    const dpt=metrics.decisionsPerThread||{}, dpd=metrics.decisionsPerDay||{}, scope=dpd.decisionsScope||dpt.decisionsScope||{};
    const pts=v=>v==null?"—":num(v);
    const powerCard=section("powerOfSwarm",`<span class="sc-kicker">North star · output</span><span>Power of the Swarm</span>`
      +`<strong>${pts(pow.value)}<em title="${esc(POINTS_HELP)}">delivered work (points a day)</em></strong><small>${deltaOf("powerOfSwarm","points a day")}</small>`
      +`<span class="sc-line">${num(pow.swarmPoints||0)} pts · ${num(pc.mergedPRs||0)} merged PRs (${num(pc.weightedMergedPRs||0)}p) + ${num(pc.completedThreadsWithoutPR||0)} done without a PR (${num(pc.weightedCompletedThreadsWithoutPR||0)}p)${px.mean!=null?` · avg size ${num(px.mean)}`:""}${px.triagedShare!=null?` · ${num(100*px.triagedShare)}% sized by the orchestrator`:""}</span><span class="sc-more">formula & size breakdown</span>`,
      `<p>Merged pull requests and finished work threads without a pull request, each weighted by its size (small 1, medium 2, large 3, hierarchical 4), per day. A thread with a merged pull request counts once. ${pow.prSource==="heuristic"?"No canonical merge was recorded, so pull requests named in answers stand in.":"Merges come from the board's merge records."}</p>${detail(pow)}${detail(ref.powerOfSwarm)}`,"sc-star");
    const sw=["work","orch","stale"], stot=sw.reduce((a,k)=>a+(scope[k]||0),0);
    const bar=stot?`<span class="sc-bar" aria-hidden="true">${sw.map(k=>scope[k]?`<i class="sc-${k}" style="flex:${scope[k]}"></i>`:"").join("")}</span>`:"";
    const reasons=Object.entries(dpd.decisionsBy||{}).filter(([,v])=>v).map(([k,v])=>`${num(v)} ${esc(k==="owner"?"you decided":k==="escalation"?"awaiting you":k)}`).join(" · ");
    const autoBy=Object.entries(dpd.automatedBy||{}).filter(([,v])=>v).map(([k,v])=>`${num(v)} ${esc(k)}`).join(" · ");
    const formulaLine=`= ${num(dpd.ownerActions||0)} owner clicks/answers + ${num(dpd.openEscalations||0)} open escalations awaiting you · ${num(dpd.automatedEvents||0)} automated completions/parks excluded`;
    const decisionsCard=section("decisions",`<span class="sc-kicker">North star · autonomy</span><span>Decisions reaching you</span>`
      +`<span class="sc-pair"><strong>${dpt.value==null?"—":num(dpt.value)}<em>/thread</em></strong><strong>${dpd.value==null?"—":num(dpd.value)}<em>/day</em></strong></span>`
      +`<small>${deltaOf("decisionsPerThread","/thread")} · ${deltaOf("decisionsPerDay","/day")}</small>${bar}`
      +`<span class="sc-line" data-decisions-formula>${formulaLine}</span><span class="sc-more">scope & reason evidence</span>`,
      `<p>Decisions reaching you = what you actually did (button clicks, answers you typed on work threads, permission cards you decided) + escalations still awaiting you (questions and permission cards nobody answered). Per thread: those on active work threads divided by those threads. Per day: all of them divided by the days in the window. Fewer is better.</p><p>Scope · ${num(scope.work||0)} on work (${num(dpt.denominator||0)} threads) · ${num(scope.orch||0)} orchestrator · ${num(scope.stale||0)} other · ${num(stot)} total${dpd.decisionsPerWorkHour!=null?` · ${num(dpd.decisionsPerWorkHour)} per agent hour`:""}</p><p data-decisions-formula-detail>${num(dpd.ownerActions||0)} owner actions + ${num(dpd.openEscalations||0)} open escalations = ${num(dpd.numerator||0)} (${num(dpd.escalationsToOwner||0)} escalations reached you in all).</p><p>${reasons?"Why · "+reasons:"No decisions in this window."}</p><p class="sc-automated" data-automated-events>Excluded, handled automatically: ${num(dpd.automatedEvents||0)} events${autoBy?" · "+autoBy:""}. These never count as decisions reaching you.</p>${detail(dpt)}${detail(dpd)}`,"sc-star sc-auto");
    const cost=metrics.costPerCleanMergedPR||{}, fpg=metrics.firstPassGreenRate||{};
    const kpiLines=[
      `${num(cost.cleanMerges||0)} clean merge${cost.cleanMerges===1?"":"s"} of ${num(cost.matureMerges||0)} mature · ${fmt(cost.knownUSD||0,"USD")} known${cost.pending?` · ${num(cost.pending)} maturing`:""}${cost.totalMerges!=null?` · ${num(cost.totalMerges)} merged`:""}`,
      fpg.denominator?`${num(fpg.numerator||0)} of ${num(fpg.denominator)} first attempts passed every required check${fpg.coverage?.missing?` · ${num(fpg.coverage.missing)} incomplete`:""}`:"No completed first attempt in this window"];
    const kickers=["Efficiency · cost","Quality · CI"];
    const cards=powerCard+decisionsCard+keys.slice(0,2).map((k,i)=>section(k,`<span class="sc-kicker">${kickers[i]}</span><span>${labels[k]}</span><strong>${fmt(metrics[k].value,metrics[k].unit)}</strong><small>${delta(k)}</small><span class="sc-line">${kpiLines[i]}</span><span class="sc-more">${i?"check evidence":"cohort & coverage"}</span>`,`<p>${definitions[i]}</p>${detail(metrics[k])}${detail(ref[k])}`,"sc-kpi")).join("");
    const tw=c.tokens.find(t=>t.key===(q.period==="day"?"1d":"7d"))||c.tokens[c.tokens.length-1];
    const usd=r=>r.spend!=null?fmt(r.spend,"USD"):r.knownUSD?fmt(r.knownUSD,"USD")+" known":"—";
    const big=n=>{n=Number(n)||0; return n>=1e9?(n/1e9).toFixed(2)+"B":n>=1e6?(n/1e6).toFixed(2)+"M":n>=1e3?Math.round(n/1e3)+"K":String(n);};
    const sortKeys=r=>[String((r.engine||r.kind||"")+" "+(r.model||"")).toLowerCase(),r.runs||0,r.new||0,r.cacheWrite||0,r.output||0,r.cacheRead||0,(r.spend!=null?r.spend:r.knownUSD)||0];
    const sortBy=q.sort&&Number.isInteger(q.sort.col)&&q.sort.col>=0&&q.sort.col<7?q.sort:{col:1,dir:-1};
    const sortRows=list=>list.map(r=>[sortKeys(r),r]).sort((a,b)=>{const x=a[0][sortBy.col],y=b[0][sortBy.col]; return (x<y?-1:x>y?1:a[0][0]<b[0][0]?-1:1)*sortBy.dir;}).map(x=>x[1]);
    const sortTable=(headers,rows,foot)=>`<div class="sc-scroll"><table class="sc-sortable"><thead><tr>${headers.map((h,i)=>`<th aria-sort="${sortBy.col===i?(sortBy.dir>0?"ascending":"descending"):"none"}"><button type="button" class="sc-sort" data-sc-sort="${i}">${h}<i aria-hidden="true">${sortBy.col===i?(sortBy.dir>0?" ▲":" ▼"):""}</i></button></th>`).join("")}</tr></thead><tbody>${[...rows,...foot].map(r=>`<tr>${r.map(x=>`<td>${x}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
    const tokRow=r=>[`<b>${esc(r.engine||r.kind||"")}</b>${[r.kind&&r.engine?r.kind:"",r.model].filter(Boolean).map(x=>" · "+esc(x)).join("")}`,num(r.runs),big(r.new),big(r.cacheWrite),big(r.output),big(r.cacheRead),usd(r)];
    const tokHead=["Engine / model","Runs","Input","Writes","Output","Cache reads","API USD"];
    const polls=tw?.pollHelpers||[], pollRuns=polls.reduce((a,r)=>a+r.runs,0);
    const engines=tw?`<section class="sc-engines" data-evidence="tokens"><div class="sc-engines-h"><h3>Engines & tokens · ${esc(tw.label)}</h3><span>${num(tw.runsWithoutFigures)} runs without figures · ${num(tw.helpersWithoutFigures)} helpers without figures${tw.failedHelpers?` · ${num(tw.failedHelpers)} failed helpers`:""}</span></div>`
      +sortTable(tokHead,sortRows([...tw.rows,...(tw.coreHelpers||[])]).map(tokRow),[[`<b>Total</b>`,num(tw.totals.runs),big(tw.totals.new),big(tw.totals.cacheWrite),big(tw.totals.output),big(tw.totals.cacheRead),usd(tw.totals)]])
      +`<p>All runs · filters do not apply. Input, writes and output are new tokens; cache reads are separate. USD is the API-list equivalent; subscription engines show what is known.</p>`
      +(polls.length?section("polls",`Cloud relay polls · ${num(pollRuns)} calls`,table(tokHead,polls.map(tokRow))):"")
      +((tw.byKind||[]).length?section("bykind","By run kind",table(["Kind","Runs","Input","Writes","Output","Cache reads","API USD"],tw.byKind.map(tokRow))):"")
      +section("gens",`Runtime generations · ${now.generations.length}`,now.generations.map(g=>`<p>${esc(g.gen.slice(0,8))} · ${g.runs} runs · ${esc(JSON.stringify(g.details)||"Unknown generation")}</p>`).join("")||"<p>None recorded.</p>")
      +`</section>`:"";
    // the six measures of who decides and what it costs, this period against the one before it
    const ms=k=>metrics[k]||{}, rs=k=>ref[k]||{};
    const pct=v=>v==null?"—":num(v)+"%";
    const mins=v=>v==null?"—":num(v)+" min";
    const shareCell=(src,k)=>{const sp=src.deciderSplit||{}; return sp.shares&&sp.shares[k]!=null?`${pct(sp.shares[k])} <small>(${num(sp.counts[k])} of ${num(sp.denominator)})</small>`:"—";};
    const costCell=a=>{ if(!a||!a.coverage) return "—";
      if(a.value!=null) return fmt(a.value,"USD")+(a.status==="partial"?" <small>lower bound</small>":"");
      if(a.matureCohortCostPerCleanMergedPR!=null) return fmt(a.matureCohortCostPerCleanMergedPR,"USD")+" <small>day before</small>";
      if(a.knownCostPerMergedPR!=null) return fmt(a.knownCostPerMergedPR,"USD")+" <small>per merge so far</small>";
      return a.totalMerges===0?"no merged PR":"not measured"; };
    const target=k=>{const t=(ms("deciderSplit").targets||{})[k]; return t?(t[0]===t[1]?num(t[0]):num(t[0])+"–"+num(t[1]))+"%":"—";};
    const deciderRows=[["engine","Decision engine"],["orchestrator","Orchestrator"],["supervisor","Supervisors"],["owner","Owner"]]
      .map(([k,l])=>[`<b>${l}</b> <small>share of decisions</small>`,shareCell(metrics,k),c.reference?shareCell(ref,k):"—",target(k)]);
    const refText=c.reference?(q.baseline?"Baseline":(q.period==="day"?"Yesterday":"Last week")):"Reference";
    const curText=q.period==="day"?"Today":"This week";
    const perStart=a=>a.value==null?"—":`${num(a.value)} <small>(${num(a.refusals)} in ${num(a.starts)} starts)</small>`;
    const wait=a=>a.value==null?(a.pending?`${num(a.pending)} waiting`:"—"):`${mins(a.value)} <small>p50 · p90 ${mins(a.p90)}${a.pending?` · ${num(a.pending)} still waiting`:""}${a.coverage.missing?` · ${num(a.coverage.missing)} not timed`:""}</small>`;
    const measures=`<section class="sc-engines sc-measures" data-evidence="measures"><div class="sc-engines-h"><h3>Measures · who decides, what it costs</h3></div>`
      +table(["Measure",curText,refText,"Target"],[...deciderRows,
        [`<b>Cost per clean merged PR</b> <small>merged PRs with no hotfix in 24 h</small>`,costCell(metrics.costPerCleanMergedPR),c.reference?costCell(ref.costPerCleanMergedPR):"—","—"],
        [`<b>Threads per day</b> <small>work threads active</small>`,fmt(ms("threadsPerDay").value,"/day"),fmt(rs("threadsPerDay").value,"/day"),"—"],
        [`<b>Owner decisions per thread</b> <small>fewer is better</small>`,fmt(ms("decisionsPerThread").value,"/thread"),fmt(rs("decisionsPerThread").value,"/thread"),"—"],
        [`<b>Refusals per start</b> <small>refused steps and starts per run start</small>`,perStart(ms("refusalsPerStart")),perStart(rs("refusalsPerStart")),"—"],
        [`<b>Card wait</b> <small>minutes a card waited for the owner</small>`,wait(ms("cardWaitMinutes")),wait(rs("cardWaitMinutes")),"—"]])
      +`<p>Decision engine: log entries from the engine, step checks included. Orchestrator: its runs. Supervisors: their messages, holds and stops. Owner: decisions that reached the owner. Shares are of all four together.</p></section>`;
    const displayName=s=>({ci:"CI",pr:"PR",api:"API",sse:"SSE",usd:"USD",github:"GitHub"}[s]||s);
    const eta=e=>`<span>${esc(e.status)} · ${duration(e.p50)} / ${duration(e.p90)}</span><br>${esc((e.dimensions||[]).join(" · "))} ${esc(e.tier||"")} · cohort ${num(e.samples)} · ${num(e.events)} endpoints · ${num(e.atRisk)} at risk · ${num(e.censored)} censored · ${num(e.competing)} competing`;
    const quotaCell=pools=>pools?.map(p=>{
      const label=esc([p.pool,p.family].filter(Boolean).join(" · "));
      const rate=p.burn==null?"Unavailable":num(p.burn)+" pp/day";
      return `<p>${label} · ${rate}<br>${fmt(p.used,"fraction")} used · ${num(p.pace)}% expected · observed ${date(p.observedAt)} UTC`
        +`<br>Projected exhaustion at observed rate ${p.exhaustion?date(p.exhaustion)+" UTC":"—"} · reset ${date(p.reset)} UTC</p>`;
    }).join("")||"Unavailable";
    const quota=table(["Provider","Current",q.baseline?"Baseline":"Previous","Current vs weekly target"],
      Object.entries(c.quota).map(([name,pools])=>[esc(name),quotaCell(pools),quotaCell(c.reference?.quota?.[name]),
        pools.map(p=>p.target==null||p.burn==null?"—":`${num(p.burn-p.target)} pp/day vs ${num(p.target)}`).join("<br>")||"—"]));
    const cycle=group(keys.slice(15))+section("states","Time in state",table(["Primary state","Current","Reference"],Object.keys({...c.reference?.seconds,...now.seconds}).map(k=>[esc(displayName(k)),duration(now.seconds[k]),duration(c.reference?.seconds[k])]))+"<p>Elapsed time summed across threads. Paused, human, upstream, review and CI waits take precedence over running and idle.</p>")
      +section("reopened","Reopened episodes",group(keys.slice(15,20),now.reopened.metrics,c.reference?.reopened.metrics||{}))
      +section("wip","Work in progress & estimates",`<p>All open work at ${date(c.asOf)} UTC · experimental remaining p50 / p90, based on the last 60 days. Human acceptance depends on the user.</p>`+table(["Thread","Age","Last progress","To first PR","To accepted done"],c.wip.map(w=>[esc(w.thread)+" · "+esc(displayName(w.phase)),duration(w.age)+" · "+esc(w.bucket),duration(w.stalledAge)+(w.stalledAge>=3600?" · stalled":""),eta(w.eta.pr),eta(w.eta.done)])))
      +section("calibration","ETA backtests",c.calibration.length?table(["Cohort","Endpoint","Quantile","Observed","Coverage","Mean absolute error"],c.calibration.map(r=>[esc(r.dimensions.join(" · ")),esc(displayName(r.endpoint)),esc(r.quantile),num(r.n),fmt(r.coverage,"fraction"),duration(r.maeSeconds)])):"<p>No eligible historical predictions at the five-minute landmark.</p>")
      +section("quota","Subscription quota pacing",quota);
    return `<div class="sc"><div class="dash-head"><strong class="dash-title">stats</strong><div class="dash-per">${per}</div>
      <label>Compare with <select data-sc-baseline><option value="">Previous period</option>${c.baselines.map(b=>`<option value="${esc(b.id)}"${q.baseline===b.id?" selected":""}>${esc(b.name)}</option>` ).join("")}</select></label></div>
      <p>${date(now.from)} – ${date(now.to)} UTC${d.progress?.error?" · stale snapshot · the last refresh failed ("+esc(d.progress.error)+")":d.refreshing||d.stale?'<span class="sc-refreshing"> · refreshing…</span>':""}${c.dropped?" · missing measurements "+num(c.dropped):""}${Object.values(q.f).some(Boolean)?" · filtered":""}</p>
      <div class="sc-grid">${cards}</div>
      ${scTrendSection(c.decisionsTrend)}
      ${measures}
      ${engines}
      ${section("leading","Leading quality · 9 measures",group([keys[1],...keys.slice(4,12)]))}
      ${section("delivery","Delivery · 6 measures",group([...keys.slice(12,15),keys[2],keys[3],keys[0]]))}
      ${section("cycle","Time-based cycle & velocity",cycle)}
      ${section("method","How the numbers are counted",`<p>UTC windows include the start and exclude the end. Rates use counts. Changes in rates are percentage points. Missing observations are shown as —. Duration rows report p50, with p90 in the evidence. Runtime generations can change with policy or prompts.</p><p>Replies · ${now.via.button||0} button · ${now.via.typed||0} typed. Older messages without provenance are excluded.</p>`)}
      ${section("filters","Filter work",`<div class="dash-filters">${filt}</div>`)}</div>`; }

  // ---- under the stats: cycle times & 1M-token burn rate (GET /api/stats/cycle-times) and subscription quota & reset
  // horizon (GET /api/quota). read-only. a cohort or stage without a measurement says "not measured", never a number
  const CY_TIERS=["ultrafast","priority","normal"], CY_SIZES=["tiny","small","medium","large","hierarchical"];
  const CY_STAGES={requestToReceived:"Request → received",receivedToStart:"Received → start",requestToStart:"Request → start",queueWait:"Queue wait",
    startToFirstPr:"Start → first PR",startToLastPr:"Start → last PR",firstToLastPr:"First → last PR",lastPrToOutcome:"Last PR → outcome",endToEnd:"End to end",
    requestToFirstMerge:"Request → first merge",requestToFinalMerge:"Request → final merge",requestToPrClose:"Request → PR closed",
    requestToAcceptance:"Request → acceptance",mergeToAcceptance:"Merge → acceptance"};
  let cyData=null, cyErr="", qtData=null, qtErr="", usData=null, cySeq=0;
  const cyNum=v=>Number(v).toLocaleString("en",{maximumFractionDigits:1});
  const cyUtc=s=>{ const t=Date.parse(s); return Number.isFinite(t)?new Date(t).toISOString().slice(0,16).replace("T"," ")+" UTC":esc(s); };
  const cyCounts=x=>`<small class="cy-n">n ${cyNum(x?.n||0)} · unreported ${cyNum(x?.unreported||0)}</small>`;
  const cyMeasured=x=>!!(x&&x.n>0&&x.median!=null);
  function cyDist(x,label,unit){
    return `<span class="cy-dist"><span class="cy-k">${label}</span> `+(cyMeasured(x)
      ?`<b>${cyNum(x.median)}</b> ${unit} <small>median · p90 ${x.p90==null?"not measured":cyNum(x.p90)+" "+unit}</small>`
      :`<span class="cy-none">not measured</span>`)+cyCounts(x)+`</span>`; }
  function cycleHtml(r,stage){
    const head=`<div class="sc-engines-h"><h3>Cycle times & 1M-token burn rate</h3><span>GET /api/stats/cycle-times</span></div>`;
    if(!r) return `<section class="sc-engines cy" data-cy="cycles">${head}<p>${cyErr?"couldn't load the cycle times: "+esc(cyErr):"counting the cycle times…"}</p></section>`;
    const groups=r.groups||[], key=(t,s,re)=>t+"|"+s+"|"+(re?1:0), by=new Map(groups.map(g=>[key(g.serviceTier,g.complexity,g.reopened),g]));
    const tiers=[...CY_TIERS,...["mixed","unreported"].filter(t=>groups.some(g=>g.serviceTier===t)),
      ...[...new Set(groups.map(g=>g.serviceTier))].filter(t=>!CY_TIERS.includes(t)&&t!=="mixed"&&t!=="unreported").sort()];
    const sizes=[...CY_SIZES,...[...new Set(groups.map(g=>g.complexity))].filter(s=>!CY_SIZES.includes(s)).sort()];
    const rows=tiers.flatMap(t=>[[t,false],...(groups.some(g=>g.serviceTier===t&&g.reopened)?[[t,true]]:[])]);
    const label=CY_STAGES[stage]||stage;
    const cell=(t,s,re)=>{ const g=by.get(key(t,s,re));
      if(!g) return `<td class="cy-cell cy-empty" data-cy-cell="${esc(t)}|${esc(s)}" title="no runs or threads in this cohort"><span class="cy-none">not measured</span></td>`;
      const b=g.burn||{};
      return `<td class="cy-cell" data-cy-cell="${esc(t)}|${esc(s)}">${cyDist(b.minutesPerMillionTokens,"per 1M tokens","min")}${cyDist((g.stages||{})[stage],esc(label),"min")}`
        +`<small class="cy-n">${cyNum(g.threads||0)} thread${g.threads===1?"":"s"} · ${cyNum(b.measuredRuns||0)} of ${cyNum(b.starts||0)} runs measured</small></td>`; };
    const grid=`<div class="sc-scroll"><table class="cy-grid"><thead><tr><th>Service tier</th>${sizes.map(s=>`<th>${esc(s)}</th>`).join("")}</tr></thead><tbody>`
      +rows.map(([t,re])=>`<tr data-cy-tier="${esc(t)}${re?"|reopened":""}"><td>${esc(t)}${re?" <small>reopened</small>":""}</td>${sizes.map(s=>cell(t,s,re)).join("")}</tr>`).join("")+`</tbody></table></div>`;
    const stages=Object.keys(CY_STAGES).filter(k=>(r.stages||{})[k]);
    const opts=Object.keys(CY_STAGES).map(k=>`<option value="${k}"${k===stage?" selected":""}>${esc(CY_STAGES[k])}</option>`).join("");
    const stageRows=stages.map(k=>{ const x=r.stages[k], m=cyMeasured(x);
      return `<tr data-cy-stage-row="${k}"><td>${esc(CY_STAGES[k])}</td><td>${m?cyNum(x.median)+" min":`<span class="cy-none">not measured</span>`}</td><td>${m&&x.p90!=null?cyNum(x.p90)+" min":`<span class="cy-none">not measured</span>`}</td><td>${cyNum(x.n||0)}</td><td>${cyNum(x.unreported||0)}</td></tr>`; }).join("");
    return `<section class="sc-engines cy" data-cy="cycles">${head}
<p class="cy-sum">${cyNum(r.threads||0)} threads · ${cyNum(r.episodes||0)} episodes · durations in ${esc(r.durationUnit||"minutes")} · tier as ${esc(r.tierSource||"requested")} · tokens: ${esc(r.tokenBasis||"")}</p>
<h4>All work · stage by stage</h4>
<div class="sc-scroll"><table class="cy-stages"><thead><tr><th>Stage</th><th>Median</th><th>p90</th><th>n</th><th>Unreported</th></tr></thead><tbody>${stageRows}</tbody></table></div>
<div class="cy-gh"><h4>By service tier × complexity</h4><label>Stage <select data-cy-stage>${opts}</select></label></div>
${grid}
<p>Minutes per 1M tokens: each measured run's minutes per million run-owned tokens, median and p90 across runs. n counts the measured runs or threads; unreported counts those without the facts to measure. "estimated-" sizes were not triaged by the orchestrator.</p></section>`; }
  function quotaHtml(q){
    const head=`<div class="sc-engines-h"><h3>Subscription quota & reset horizon</h3><span>GET /api/quota</span></div>`;
    if(!q) return `<section class="sc-engines cy" data-cy="quota">${head}<p>${qtErr?"couldn't load the quota: "+esc(qtErr):"reading the quota…"}</p></section>`;
    const accs=Object.entries(q.accounts||{});
    const used=a=>{ const ws=Object.entries(a.windows||{}).filter(([,w])=>w&&w.used!=null&&Number.isFinite(Number(w.used)));
      if(!ws.length) return `<span class="cy-none">not measured</span>`;
      const [name,w]=ws.reduce((m,x)=>Number(x[1].used)>Number(m[1].used)?x:m);
      return `<b>${cyNum(w.used)}%</b> <small>${esc(name)}${w.stale?" · stale":""}</small>`; };
    const reset=a=>a.nextExpectedReset?`${cyUtc(a.nextExpectedReset)} <small class="cy-src cy-src-${esc(a.resetSource)}">${esc(a.resetSource)}${a.hoursToReset!=null?" · in "+cyNum(a.hoursToReset)+" h":""}</small>`
      :`<span class="cy-none">no reset known</span>`;
    const rows=accs.map(([name,a])=>`<tr data-cy-account="${esc(name)}"><td>${esc(name)}${a.burnSoon?` <span class="cy-burn" title="spare allowance resets unused soon: the board prefers this account">burn soon</span>`:""}</td>`
      +`<td><span class="cy-lv cy-lv-${esc(a.level)}">${esc(a.level)}</span></td><td>${used(a)}</td><td>${reset(a)}</td></tr>`).join("");
    const n=Number(q.parkedWorkCount)||0, nxt=q.nextBuildReset;
    const parked=n>0?`<p class="cy-parked" data-cy-parked="${n}">${n} work thread${n===1?"":"s"} parked until a build subscription resets${nxt?` · next: ${esc(nxt.engine)} at ${cyUtc(nxt.at)} (${esc(nxt.source)})`:""}. The board wakes them by itself.</p>`:"";
    const vm=q.agyCloudVm, vmLine=vm&&!vm.error?(()=>{
      const tgt={cloud_agy:"Antigravity cloud",local_agy:"local Antigravity",cloud_fallback:"cloud "+(vm.overflowEngine||"fallback"),park_until_reset:"parked until reset",retry_after_cooldown:"waits for a free environment"}[vm.overflowTarget]||vm.overflowTarget;
      const cap=vm.vmDailyLimit?` / ${esc(vm.vmDailyLimit)}`:"";
      const hit=vm.limitHit?` · <b>limit hit</b> at ${esc(vm.limitHitCount)} launch${vm.limitHitCount===1?"":"es"}`:(vm.empiricalLimit!=null?` · last measured limit ${esc(vm.empiricalLimit)}`:"");
      const env=vm.concurrentLimitHit?`<br><span class="cy-vm-env" data-cy-vm-env="1"><b>Environment cap</b> reached at ${cyUtc(vm.concurrentHitAt)} · retry after ${cyUtc(vm.concurrentRetryAt)} · clean up finished or cancelled Antigravity environments to free one</span>`:"";
      return `<p class="cy-vm" data-cy-vm="${esc(vm.overflowTarget)}" title="${esc(vm.overflowReason)}"><b>Cloud VMs</b> (Antigravity, Pacific day ${esc(vm.pacificDay)}): ${esc(vm.launches)}${cap} launched${hit} · new work: ${esc(tgt)} · resets ${cyUtc(vm.resetAt)}${env}</p>`; })():"";
    return `<section class="sc-engines cy" data-cy="quota">${head}${parked}${vmLine}
${accs.length?`<div class="sc-scroll"><table class="cy-quota"><thead><tr><th>Account</th><th>Level</th><th>Used</th><th>Next expected reset</th></tr></thead><tbody>${rows}</tbody></table></div>`:`<p><span class="cy-none">no subscription accounts measured yet</span></p>`}
<p>Used is the fullest window that still counts. The reset source is live when a run or probe reported it, schedule when it comes from the reset calendar.${q.enforce===false?" Continuity routing is off.":""}</p></section>`; }
  function statsCompactionHtml(u){
    const comp=u&&u.compaction&&typeof u.compaction==="object"?u.compaction:null;
    const head=`<div class="sc-engines-h"><h3>Compaction telemetry</h3><span>GET /api/usage</span></div>`;
    if(!comp) return `<section class="sc-engines cy" data-cy="compaction">${head}<p>No compaction events reported yet.</p></section>`;
    const tot=comp.totals&&typeof comp.totals==="object"?comp.totals:comp;
    const ft=n=>{ n=Number(n)||0; if(n>=1e9) return (n/1e9).toFixed(1)+"B"; if(n>=1e6) return Math.round(n/1e6)+"M"; if(n>=1e3) return Math.round(n/1e3)+"K"; return String(Math.round(n)); };
    const ovTok=Number((tot.overhead_tokens&&typeof tot.overhead_tokens==="object"?tot.overhead_tokens.total:tot.overhead_tokens)||0);
    const ovUsd=Number(tot.overhead_usd)||0, share=Number(tot.compaction_token_share)||0, outShare=Number(tot.compaction_output_share)||0;
    const arms=Array.isArray(comp.by_arm)?comp.by_arm.filter(a=>a&&typeof a==="object"&&(Number(a.compactions)||0)>0):[];
    const armTable=arms.length?`<div class="sc-scroll"><table class="cy-stages"><thead><tr><th>Arm</th><th>Compactions</th><th>Warm / Cold</th><th>Overhead</th><th>Token share</th></tr></thead><tbody>${arms.map(a=>{ const at=Number((a.overhead_tokens&&typeof a.overhead_tokens==="object"?a.overhead_tokens.total:a.overhead_tokens)||0); return `<tr><td>${esc(a.arm||"(default)")}</td><td>${esc(a.compactions||0)} (${esc(a.ok||0)} ok)</td><td>${esc(a.warm||0)} / ${esc(a.cold||0)}</td><td>${esc(ft(at))} · $${esc((Number(a.overhead_usd)||0).toFixed(2))}</td><td>${esc((100*(Number(a.compaction_token_share)||0)).toFixed(1))}%</td></tr>`; }).join("")}</tbody></table></div>`:"";
    return `<section class="sc-engines cy" data-cy="compaction">${head}<div class="usage-compaction-row"><span>${esc(tot.compactions||0)} compaction${tot.compactions===1?"":"s"} (${esc(tot.ok||0)} ok${tot.failed?", "+esc(tot.failed)+" failed":""})</span><span>warm ${esc(tot.warm||0)} / cold ${esc(tot.cold||0)}</span><span>overhead ${esc(ft(ovTok))} tokens ($${esc(ovUsd.toFixed(2))})</span><span>token share ${esc((100*share).toFixed(1))}%${outShare?` · output ${esc((100*outShare).toFixed(1))}%`:""}</span></div>${armTable}</section>`;
  }
  function cyRender(){ const box=$("dash-cy"); if(box) box.dataset.stab="latency"; if(box) box.innerHTML=cycleHtml(cyData,dashQ.cycStage||"endToEnd")+quotaHtml(qtData)+statsCompactionHtml(usData)+`<div id="dash-handover">${handoverCardHtml(handoverState)}</div>`; }
  async function cyLoad(){ const seq=++cySeq;
    const get=async u=>{ const r=await fetch(u,{cache:"no-store"}); const j=await r.json().catch(()=>({})); if(!r.ok) throw new Error(j.error||("HTTP "+r.status)); return j; };
    const [c,q,u]=await Promise.allSettled([get("/api/stats/cycle-times"),get("/api/quota"),get("/api/usage")]);
    if(seq!==cySeq) return;
    if(c.status==="fulfilled"){ cyData=c.value; cyErr=""; } else { cyErr=c.reason?.message||String(c.reason); if(!cyData) cyData=null; }
    if(q.status==="fulfilled"){ qtData=q.value; qtErr=""; } else { qtErr=q.reason?.message||String(q.reason); }
    if(u.status==="fulfilled"){ usData=u.value; if(usData&&(usData.supervisor_handover||usData.handover)&&!handoverState.data) handoverState={...handoverState,loaded:true,data:usData.supervisor_handover||usData.handover}; }
    cyRender(); }
  function dashHtml(d,q){ const t=d.totals||{}, ser=dashSeries(d), label=k=>(DASH_DIMS.find(x=>x[0]===k)||[k,k])[1];
    const per=[["day","24 hours"],["week","7 days"]].map(([k,l])=>`<button class="dash-chip" data-dash-period="${k}" aria-pressed="${q.period===k}">${l}</button>`).join("");
    const by=`<label class="dash-by">by <select data-dash-by>${DASH_DIMS.map(([k,l])=>`<option value="${k}"${q.by===k?" selected":""}>${l}</option>`).join("")}</select></label>`;
    const filt=DASH_DIMS.map(([k,l])=>{ const opts=(d.options||{})[k]||[], cur=(q.f||{})[k]||"";
      if(cur&&!opts.includes(cur)) opts.push(cur);
      return `<label class="dash-f">${l}<select data-dash-f="${k}"><option value="">all</option>${opts.map(v=>`<option value="${esc(v)}"${v===cur?" selected":""}>${esc(v)}</option>`).join("")}</select></label>`; }).join("");
    const legend=ser.map((s,k)=>`<span class="dash-key"><i style="background:${DASH_COLORS[k%DASH_COLORS.length]}"></i>${esc(s.key)}</span>`).join("")+`<span class="dash-key"><i class="dash-key-thr"></i>threads</span>`;
    const rows=(d.breakdown||[]), maxr=Math.max(1,...rows.map(r=>r.runs));
    const table=rows.length?`<table class="dash-tab"><thead><tr><th>${esc(label(d.by))}</th><th>runs</th><th>threads</th><th>runs per thread</th></tr></thead><tbody>${rows.map(r=>`<tr data-dash-pick="${esc(r.value)}" title="show only ${esc(r.value)}"><td><span class="dash-bar" style="width:${(100*r.runs/maxr).toFixed(1)}%"></span><span class="dash-v">${esc(r.value)}</span></td><td>${r.runs}</td><td>${r.threads}</td><td>${r.threads?(r.runs/r.threads).toFixed(1):"0"}</td></tr>`).join("")}</tbody></table>`:"";
    const note=t.backfilled?`<p class="dash-note">${t.backfilled} of these runs are from before the board kept a run ledger: their times come from the log files, and their model, effort or folder may be the thread's current one.</p>`:"";
    const heading=d.scorecard?quietScorecard(d,q,per,filt)+`<details class="sc-runs" data-evidence="runs"${q.open?.runs?" open":""}><summary>Run breakdown & custom comparisons</summary>`:`<div class="dash-head"><strong class="dash-title">stats</strong><div class="dash-per">${per}</div></div>
<p class="dash-note st-how">each number is its average over the 7 days up to now; the period above sets how far back its curve and the runs chart go</p>
<div class="dash-filters">${filt}</div>`;
    return heading+usageHtml(d.usage||{engines:[]})+`
${statsHtml(d.metrics)}
<div id="cmp-body" class="cmp"></div>
<div class="dash-head st-runs"><div class="st-label">agent runs: ${t.runs||0} in ${t.threads||0} threads, ${t.perThread||0} per thread</div>${by}</div>
${t.runs?dashChart(d)+`<div class="dash-legend">${legend}</div>`+table:`<div class="empty"><strong>no agent runs</strong><p>nothing ran in this period${Object.values(q.f||{}).some(Boolean)?" with these filters":""}.</p></div>`}
${note}${d.scorecard?"</details>":""}
<div id="dash-cy" class="cy-wrap" aria-live="polite"></div>`; }
  // ---- compare periods (board/periods.py): any span of days, by model and effort, against a recorded baseline
  // (data/baselines). GET /api/stats/period, /api/stats/compare, /api/stats/baselines; POST /api/stats/baseline
  const CMP_ROWS=[["spendPerDay","spend per day","$"],["spendPerThread","spend per work thread","$"],["spendPerFinished","spend per finished thread","$"],
    ["threadsPerDay","threads worked on per day",""],["finishedPerDay","threads finished per day",""],["decisionsPerThread","your decisions per thread",""],
    ["runsPerThread","runs per thread",""],["turnsPerThread","agent turns per thread",""],["reworkShare","threads that needed rework","%"],
    ["reviewsPerThread","reviews per thread",""],["reviewCostPerDay","review cost per day","$"],["reviewsPassedShare","reviews passed","%"],
    ["reviewsNothingShare","reviews that found nothing","%"],["reviewsMustFixShare","share of reviews with must-fix","%"],
    ["reviewsSignificantShare","share with a significant catch","%"],["reviewsSignificant","significant catches (must-fix, then fixed)",""],["reviewsMustFix","reviews with must-fix",""]];
  const cmpQ={from:"",to:"",baseline:""};
  let cmpList=null, cmpSeq=0;
  const dayStr=d=>`${d.getFullYear()}-${String(d.getMonth()+1).padStart(2,"0")}-${String(d.getDate()).padStart(2,"0")}`;
  function cmpDefaults(){ if(cmpQ.to) return; const t=new Date(); cmpQ.to=dayStr(t); t.setDate(t.getDate()-6); cmpQ.from=dayStr(t); }
  function cmpArgs(){ const end=new Date(cmpQ.to+"T00:00:00"); end.setDate(end.getDate()+1);    // "to" is the last day, included
    return new URLSearchParams({from:cmpQ.from,to:dayStr(end)}); }
  function cmpFmt(v,unit){ if(v==null) return "–"; if(unit==="%") return Math.round(100*v)+"%"; if(unit==="$") return "$"+(+v).toFixed(v>=100?0:2); return String(+(+v).toFixed(2)); }
  function cmpTable(rows){ if(!rows.length) return "";
    return `<table class="cmp-tab"><thead><tr><th>metric</th><th>this period</th><th>baseline</th><th>change</th></tr></thead><tbody>${rows.map(r=>{ const def=CMP_ROWS.find(x=>x[0]===r.metric)||[r.metric,r.metric,""];
      const ch=r.change==null?"–":(r.change>0?"+":"")+Math.round(100*r.change)+"%";
      return `<tr><td>${esc(def[1])}</td><td>${cmpFmt(r.now,def[2])}${r.estimated?` <span class="dash-note" title="reviews from before the board recorded whether a fix followed: guessed from the thread's next run">(${r.estimated} estimated)</span>`:""}</td><td>${cmpFmt(r.baseline,def[2])}</td><td class="${r.verdict==="better"?"good":r.verdict==="worse"?"bad":""}">${ch}${r.verdict?" "+esc(r.verdict):""}</td></tr>`; }).join("")}</tbody></table>`; }
  function cmpBy(p,cmpRows){ const by=p.by||[]; if(!by.length) return "";
    const base=(g,k)=>{ const m=(cmpRows||[]).find(x=>x.model===g.model&&x.effort===g.effort), r=m&&(m.rows||[]).find(x=>x.metric===k);
      return r&&r.baseline!=null?r:null; };
    const cell=(g,c)=>{ const r=base(g,c[0]); return `<td>${cmpFmt(g[c[0]],c[2])}${r?` <span class="dash-note${r.verdict==="better"?" good":r.verdict==="worse"?" bad":""}">vs ${cmpFmt(r.baseline,c[2])}</span>`:""}</td>`; };
    // every per-period number the API gives per model and effort (board/periods.py), the spend first, the reviews last
    const cols=[["threads","threads",""],["finished","finished",""],["finishedPerDay","finished / day",""],["spend","spend","$"],["spendPerDay","spend / day","$"],
      ["spendPerThread","per thread","$"],["decisionsPerThread","decisions / thread",""],["runsPerThread","runs / thread",""],["turnsPerThread","turns / thread",""],
      ["reworkShare","rework","%"],["reviewsStarted","reviews started",""],["reviewsPassed","passed",""],["reviewsMustFix","with must-fix",""],
      ["reviewsSignificant","significant catches",""],["reviewsPerThread","reviews / thread",""],["reviewCost","review cost","$"],["reviewsNothingShare","found nothing","%"]];
    return `<div class="st-label">by model and effort of the work (a thread counts under what most of its runs ran on)</div><div class="cmp-wide"><table class="cmp-tab"><thead><tr><th>model · effort</th>${cols.map(c=>`<th>${c[1]}</th>`).join("")}</tr></thead><tbody>${by.map(g=>`<tr><td>${esc(g.model)} · ${esc(g.effort)}</td>${cols.map(c=>cell(g,c)).join("")}</tr>`).join("")}</tbody></table></div>`; }
  function cmpReviewers(p){ const rv=p.reviewers||[]; if(!rv.length) return "";
    return `<div class="st-label">reviewers</div><table class="cmp-tab"><thead><tr><th>model · effort</th><th>reviews</th><th>cost</th><th>passed</th><th>with must-fix</th><th>found nothing</th></tr></thead><tbody>${rv.map(g=>`<tr><td>${esc(g.model)} · ${esc(g.effort)}</td><td>${g.reviews}</td><td>${cmpFmt(g.cost,"$")}</td><td>${g.passed}</td><td>${g.mustFix}</td><td>${cmpFmt(g.nothingShare,"%")}</td></tr>`).join("")}</tbody></table>`; }
  const when=v=>{ const x=String(v||""); return x.replace("T"," ").replace(/Z$/,"").replace(/(\d\d:\d\d):\d\d$/,"$1")+(x.endsWith("Z")?" UTC":""); };
  function cmpHtml(j){ const p=j.period||j, t=p.total||{}, b=j.baseline;
    const opts=(cmpList||[]).map(x=>`<option value="${esc(x.id)}"${x.id===cmpQ.baseline?" selected":""}>${esc(x.name)}${x.recorded?` (${esc(String(x.recorded).slice(0,10))})`:""}</option>`).join("");
    const head=`<div class="dash-head"><strong class="dash-title">compare periods</strong>
<label class="dash-f">from<input type="date" data-cmp="from" value="${esc(cmpQ.from)}"></label><label class="dash-f">to<input type="date" data-cmp="to" value="${esc(cmpQ.to)}"></label>
<label class="dash-f">against<select data-cmp="baseline"><option value="">no baseline</option>${opts}</select></label>
<button class="dash-chip" data-cmp-record title="save this period's numbers as a baseline to compare later periods against">record as baseline</button></div>`;
    const sum=`<p class="dash-note">${p.days} days: $${(+t.spend||0).toFixed(2)} spent (work $${(+(t.spendByKind||{}).work||0).toFixed(2)}, reviews $${(+(t.spendByKind||{}).review||0).toFixed(2)}, orchestrator $${(+(t.spendByKind||{}).orchestrator||0).toFixed(2)}, decision engine $${(+(t.spendByKind||{}).engine||0).toFixed(2)}) · ${t.threads} threads, ${t.finished} finished · ${t.reviews} reviews (${t.reviewsStarted} started), ${t.reviewsPassed} passed, ${t.reviewsMustFix} with must-fix · API list prices from the run logs${p.noSpend?`; ${p.noSpend} runs logged no cost (Codex, Pi)`:""}</p>`;
    const base=b?`<p class="dash-note">baseline "${esc(b.name)}"${b.from?`: ${esc(when(b.from))} to ${esc(when(b.to))}`:""}${b.byHand?" (written by hand: only the numbers it has)":""}</p>`:"";
    const rows=j.rows||CMP_ROWS.map(([k])=>({metric:k,now:t[k],baseline:null,change:null,verdict:null,estimated:t[k+"Estimated"]})).filter(r=>r.now!=null);
    return head+sum+base+cmpTable(rows)+cmpBy(p,j.by)+cmpReviewers(p); }
  async function cmpLoad(){ const box=$("cmp-body"); if(!box) return; const seq=++cmpSeq; cmpDefaults();
    try{ if(!cmpList){ const r=await fetch("/api/stats/baselines",{cache:"no-store"}); cmpList=r.ok?((await r.json()).baselines||[]):[]; }
      const q=cmpArgs(); if(cmpQ.baseline) q.set("baseline",cmpQ.baseline);
      const r=await fetch((cmpQ.baseline?"/api/stats/compare?":"/api/stats/period?")+q.toString(),{cache:"no-store"}); const j=await r.json().catch(()=>({}));
      if(seq!==cmpSeq) return;
      if(!r.ok) throw new Error(r.status===404&&!j.error?"this board can't compare periods yet: restart it from the menu":(j.error||"no answer"));
      box.innerHTML=cmpHtml(j); }
    catch(e){ if(seq===cmpSeq) box.innerHTML=`<div class="empty"><strong>couldn't compare the periods</strong><p>${esc(e.message||String(e))}</p></div>`; } }
  async function cmpRecord(){ const name=prompt("name for this baseline (e.g. a week on Sonnet)", `${cmpQ.from} to ${cmpQ.to}`); if(!name) return;
    const a=cmpArgs();
    try{ const j=await post("/api/stats/baseline",{name,from:a.get("from"),to:a.get("to")}); cmpList=null; cmpQ.baseline=j.id||""; }
    catch(e){ alert("couldn't record the baseline: "+(e.message||e)); }
    cmpLoad(); }
  // ---- the performance and latency tabs of the stats (board/perfstats.py: GET /api/stats/performance; the tokens and
  // spend come from GET /api/stats/tokens). Inline SVG in the page's own colours (the theme's variables, so light and
  // dark follow the page), a tooltip on hover and on keyboard focus, no library and nothing fetched from elsewhere.
  let pfData=null, pfTok=null, pfErr="", pfSeq=0, pfTries=0;
  const pfSecs=v=>v==null?"–":v<1?Math.round(v*1000)+" ms":v<90?String(+v.toFixed(v<10?1:0))+" s":Math.round(v/60)+" min";
  const pfInt=n=>{ n=Number(n)||0; return n>=1e9?(n/1e9).toFixed(1)+"B":n>=1e6?(n/1e6).toFixed(1)+"M":n>=1e3?Math.round(n/1e3)+"K":String(Math.round(n)); };
  function pfAxis(max){ const raw=(max||1)/4, mag=Math.pow(10,Math.floor(Math.log10(raw))), step=[1,2,5,10].map(m=>m*mag).find(s=>s>=raw);
    return {step,top:Math.max(step,Math.ceil(max/step)*step)}; }
  function pfGrid(W,H,L,R,T,B,top,step,fmt,bs,xs){ let o="";
    for(let v=0;v<=top+step/1e6;v+=step){ const y=T+(H-T-B)*(1-v/top); o+=`<line class="dash-grid" x1="${L}" x2="${W-R}" y1="${y.toFixed(1)}" y2="${y.toFixed(1)}"/><text class="dash-ax" x="${L-6}" y="${(y+3).toFixed(1)}" text-anchor="end">${esc(fmt(v))}</text>`; }
    const every=bs.length>12?3:1;
    bs.forEach((b,i)=>{ if(i%every===0) o+=`<text class="dash-ax" x="${xs(i).toFixed(1)}" y="${H-B+14}" text-anchor="middle">${esc(b.label)}</text>`; });
    return o; }
  const pfW=()=>{ const w=($("pf-"+dashTab)||{}).clientWidth||720; return Math.max(300,Math.min(720,Math.round(w))); };
  function pfThroughput(bs){ const W=pfW(),H=W<500?200:230,L=34,R=8,T=10,B=34, n=bs.length||1, max=Math.max(1,...bs.map(b=>Math.max(b.started,b.finished)));
    const {top,step}=pfAxis(max), y=v=>T+(H-T-B)*(1-v/top), bw=(W-L-R)/n, cx=i=>L+i*bw+bw/2, pad=Math.min(6,bw*0.18);
    let o=`<svg class="dash-svg pf-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="runs started and finished per ${bs.length>12?"hour":"day"}">`+pfGrid(W,H,L,R,T,B,top,step,String,bs,cx);
    bs.forEach((b,i)=>{ const ok=Math.max(0,b.finished-b.failed), x=L+i*bw+pad, w=Math.max(1,bw-2*pad);
      if(ok) o+=`<rect class="pf-ok" x="${x.toFixed(1)}" y="${y(ok).toFixed(1)}" width="${w.toFixed(1)}" height="${Math.max(.5,y(0)-y(ok)).toFixed(1)}"/>`;
      if(b.failed) o+=`<rect class="pf-bad" x="${x.toFixed(1)}" y="${y(ok+b.failed).toFixed(1)}" width="${w.toFixed(1)}" height="${Math.max(.5,y(ok)-y(ok+b.failed)).toFixed(1)}"/>`; });
    o+=`<polyline class="dash-thr" points="${bs.map((b,i)=>`${cx(i).toFixed(1)},${y(b.started).toFixed(1)}`).join(" ")}"/>`;
    bs.forEach((b,i)=>{ o+=`<rect class="pf-hit" tabindex="0" x="${(L+i*bw).toFixed(1)}" y="${T}" width="${bw.toFixed(1)}" height="${H-T-B}" data-pf-tip="${esc(`${b.label}: ${b.started} started, ${b.finished} finished, ${b.failed} failed`)}" aria-label="${esc(`${b.label}: ${b.started} started, ${b.finished} finished, ${b.failed} failed`)}"/>`; });
    return o+"</svg>"; }
  function pfLatency(bs){ const W=pfW(),H=W<500?200:230,L=W<500?44:46,R=8,T=10,B=34, n=bs.length||1, vals=bs.flatMap(b=>[b.p50,b.p95]).filter(v=>v!=null), max=Math.max(1,...vals);
    const {top,step}=pfAxis(max), y=v=>T+(H-T-B)*(1-v/top), bw=(W-L-R)/n, cx=i=>L+i*bw+bw/2;
    let o=`<svg class="dash-svg pf-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="decision latency, median and 95th percentile, per ${bs.length>12?"hour":"day"}">`+pfGrid(W,H,L,R,T,B,top,step,pfSecs,bs,cx);
    const line=(k,cls)=>{ let seg=[], o2=""; const flush=()=>{ if(seg.length>1) o2+=`<polyline class="${cls}" points="${seg.join(" ")}"/>`; seg=[]; };
      bs.forEach((b,i)=>{ if(b[k]==null){ flush(); return; } seg.push(`${cx(i).toFixed(1)},${y(b[k]).toFixed(1)}`); }); flush();
      return o2+bs.map((b,i)=>b[k]==null?"":`<circle class="${cls}-dot" cx="${cx(i).toFixed(1)}" cy="${y(b[k]).toFixed(1)}" r="3"/>`).join(""); };
    o+=line("p95","pf-p95")+line("p50","pf-p50");
    bs.forEach((b,i)=>{ const t=b.decisions?`${b.label}: p50 ${pfSecs(b.p50)}, p95 ${pfSecs(b.p95)}, ${b.decisions} decision${b.decisions===1?"":"s"}`:`${b.label}: no decisions`;
      o+=`<rect class="pf-hit" tabindex="0" x="${(L+i*bw).toFixed(1)}" y="${T}" width="${bw.toFixed(1)}" height="${H-T-B}" data-pf-tip="${esc(t)}" aria-label="${esc(t)}"/>`; });
    return o+"</svg>"; }
  // rows of bars: each { label, parts:[[value,colour index,name]], note, tip }
  function pfRows(rows,aria){ const W=pfW(), wide=W>=560, L=wide?190:4, R=wide?230:4, RH=wide?28:46, H=Math.max(RH,rows.length*RH)+4, max=Math.max(1,...rows.map(r=>r.parts.reduce((a,p)=>a+p[0],0)));
    let o=`<svg class="dash-svg pf-svg pf-rows" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(aria)}">`;
    rows.forEach((r,i)=>{ const y=2+i*RH, by=wide?y+5:y+20, bh=wide?RH-12:RH-26; let x=L;
      const lab=r.label.length>(wide?30:42)?r.label.slice(0,wide?29:41)+"…":r.label;
      o+=wide?`<text class="dash-ax pf-lab" x="${L-8}" y="${y+RH/2+3}" text-anchor="end">${esc(lab)}</text>`:`<text class="dash-ax pf-lab" x="${L}" y="${y+13}">${esc(lab)}</text><text class="dash-ax" x="${W-R}" y="${y+13}" text-anchor="end">${esc(r.note)}</text>`;
      r.parts.forEach(([v,k])=>{ const w=(W-L-R)*v/max; if(w<=0) return; o+=`<rect x="${x.toFixed(1)}" y="${by}" width="${Math.max(1,w).toFixed(1)}" height="${bh}" fill="${DASH_COLORS[k%DASH_COLORS.length]}"/>`; x+=w; });
      if(wide) o+=`<text class="dash-ax" x="${(W-R+8).toFixed(1)}" y="${y+RH/2+3}">${esc(r.note)}</text>`;
      o+=`<rect class="pf-hit" tabindex="0" x="0" y="${y}" width="${W}" height="${RH}" data-pf-tip="${esc(r.tip)}" aria-label="${esc(r.tip)}"/>`; });
    return o+"</svg>"; }
  function pfTokenRows(tok,period){ const w=(tok&&tok.windows||[]).find(x=>x.key===(period==="day"?"1d":"7d"))||null; if(!w) return "";
    const rows=(w.rows||[]).map(r=>{ const t=(r.new||0)+(r.cacheWrite||0)+(r.output||0), sp=r.spend==null?"spend unknown":"$"+Number(r.spend).toFixed(2);
      return {label:`${r.engine} · ${r.model||"?"}`, parts:[[r.new||0,0,"new input"],[r.cacheWrite||0,2,"cache writes"],[r.output||0,1,"output"]], note:`${pfInt(t)} tokens · ${sp}`,
        tip:`${r.engine} ${r.model||""}: ${pfInt(r.new)} new input, ${pfInt(r.cacheWrite)} cache writes, ${pfInt(r.output)} output, ${pfInt(r.cacheRead)} cache reads (left out of the bar); ${sp}`}; });
    if(!rows.length) return `<p class="dash-note">no measured tokens in this period.</p>`;
    return pfRows(rows,"tokens and estimated spend per engine and model")+`<div class="dash-legend"><span class="dash-key"><i style="background:${DASH_COLORS[0]}"></i>new input</span><span class="dash-key"><i style="background:${DASH_COLORS[2]}"></i>cache writes</span><span class="dash-key"><i style="background:${DASH_COLORS[1]}"></i>output</span></div>`; }
  function pfHealthRows(engines){ const rows=(engines||[]).map(e=>{ const rate=e.failRate==null?"no finished runs":Math.round(100*e.failRate)+"% failed";
      return {label:e.engine, parts:[[Math.max(0,e.finished-e.failed),0,"ok"],[e.failed,1,"failed"]], note:`${e.runs} runs · ${rate}`,
        tip:`${e.engine}: ${e.runs} runs, ${e.finished} finished, ${e.failed} failed (${rate}); run time median ${pfSecs(e.medianSecs)}, p95 ${pfSecs(e.p95Secs)}`}; });
    return rows.length?pfRows(rows,"runs and failures per engine")+`<div class="dash-legend"><span class="dash-key"><i style="background:${DASH_COLORS[0]}"></i>finished</span><span class="dash-key"><i style="background:${DASH_COLORS[1]}"></i>failed</span></div>`:`<p class="dash-note">no runs in this period.</p>`; }
  function pfHtml(tab,d,tok,err,period){
    const per=[["day","24 hours"],["week","7 days"]].map(([k,l])=>`<button class="dash-chip" data-pf-period="${k}" aria-pressed="${period===k}">${l}</button>`).join("");
    const head=`<div class="dash-head"><strong class="dash-title">${esc(tab)}</strong><div class="dash-per">${per}</div></div>`;
    if(err&&!d) return head+`<div class="empty"><strong>couldn't load the numbers</strong><p>${esc(err)}</p></div>`;
    if(!d) return head+`<div class="empty"><strong>counting</strong><p>reading the runs and decisions.</p></div>`;
    const bs=d.buckets||[], unit=period==="day"?"hour":"day";
    if(tab==="latency"){ const l=d.latency||{};
      return head+`<div class="pf-tiles"><div class="st-card"><div class="st-label">decision latency · p50</div><div class="st-val" data-pf-val="p50">${esc(pfSecs(l.p50))}</div></div><div class="st-card"><div class="st-label">decision latency · p95</div><div class="st-val" data-pf-val="p95">${esc(pfSecs(l.p95))}</div></div><div class="st-card"><div class="st-label">decisions measured</div><div class="st-val">${esc(l.n||0)}</div></div></div>`
        +(l.n?pfLatency(bs)+`<div class="dash-legend"><span class="dash-key"><i style="background:var(--green)"></i>p50</span><span class="dash-key"><i style="background:var(--orange)"></i>p95</span></div>`:`<div class="empty"><strong>no decisions measured</strong><p>the decision engine has not answered in this period.</p></div>`)
        +`<p class="dash-note">how long the decision engine took to answer, per ${unit}; a run's own time is under performance.</p>`; }
    const tot=bs.reduce((a,b)=>({s:a.s+b.started,f:a.f+b.finished,x:a.x+b.failed}),{s:0,f:0,x:0});
    return head+`<div class="st-label">runs per ${unit}: ${tot.s} started, ${tot.f} finished, ${tot.x} failed</div>`+pfThroughput(bs)
      +`<div class="dash-legend"><span class="dash-key"><i class="pf-k-ok"></i>finished</span><span class="dash-key"><i class="pf-k-bad"></i>failed</span><span class="dash-key"><i class="dash-key-thr"></i>started</span></div>`
      +`<div class="st-label">tokens and estimated spend</div>`+(pfTokenRows(tok,period)||`<p class="dash-note">${tok?"no figures for this period.":"token figures unavailable."}</p>`)
      +`<div class="st-label">engine health</div>`+pfHealthRows(d.engines); }
  function pfRender(){ for(const tab of ["performance","latency"]){ const box=$("pf-"+tab); if(!box) continue;
      box.innerHTML=pfHtml(tab,pfData,pfTok,pfErr,dashQ.period)+`<div class="pf-tip" role="status" hidden></div>`; } pfLastW=pfW(); }
  async function pfLoad(){ if(dashTab!=="performance"&&dashTab!=="latency") return; const seq=++pfSeq;
    const get=async u=>{ const r=await fetch(u,{cache:"no-store"}); const j=await r.json().catch(()=>({})); if(!r.ok) throw new Error(j.error||("HTTP "+r.status)); return j; };
    const [p,t]=await Promise.allSettled([get("/api/stats/performance?period="+encodeURIComponent(dashQ.period)),get("/api/stats/tokens")]);
    if(seq!==pfSeq) return;
    if(p.status==="fulfilled"){ if(p.value.building){ pfErr=""; if(pfTries++<20) setTimeout(()=>{ if(seq===pfSeq&&dashOn) pfLoad(); },700); } else { pfData=p.value; pfErr=""; pfTries=0; } }
    else pfErr=p.reason?.message||String(p.reason);
    pfTok=t.status==="fulfilled"?t.value:null; pfRender(); }
  let pfRaf=0, pfLastW=0;
  window.addEventListener("resize",()=>{ if(!dashOn||(dashTab!=="performance"&&dashTab!=="latency")) return; cancelAnimationFrame(pfRaf); pfRaf=requestAnimationFrame(()=>{ const w=pfW(); if(w!==pfLastW){ pfLastW=w; pfRender(); } }); });
  function pfTip(e){ const box=e.currentTarget, tip=box.querySelector(".pf-tip"); if(!tip) return; const h=e.target.closest&&e.target.closest("[data-pf-tip]");
    if(!h){ tip.hidden=true; return; }
    tip.textContent=h.dataset.pfTip; tip.hidden=false;
    const b=box.getBoundingClientRect(), r=h.getBoundingClientRect(), px=e.clientX||r.left+r.width/2, py=e.clientY||r.top;
    tip.style.left=Math.max(4,Math.min(b.width-tip.offsetWidth-4,px-b.left-tip.offsetWidth/2))+"px"; tip.style.top=Math.max(4,py-b.top-tip.offsetHeight-12)+"px"; }
  // the tabs themselves are the stats' own (dashTabSet): its "dash-tab" event loads the numbers of these two
  { const s=$("dash"); if(s){ s.addEventListener("dash-tab",e=>{ if(e.detail==="performance"||e.detail==="latency"){ pfRender(); pfLoad(); } });
      s.addEventListener("click",e=>{ const p=e.target.closest("[data-pf-period]"); if(p){ dashQ.period=p.dataset.pfPeriod; pfData=null; dashKeep(); pfRender(); pfLoad(); dashLoad(); } });
      for(const tab of ["performance","latency"]){ const box=$("pf-"+tab); if(!box) continue;
        for(const ev of ["pointermove","pointerover","focusin"]) box.addEventListener(ev,pfTip);
        for(const ev of ["pointerleave","focusout"]) box.addEventListener(ev,()=>{ const t=box.querySelector(".pf-tip"); if(t) t.hidden=true; }); } } }
  let dashOn=false, dashSeq=0;
  const dashQ={period:"week",by:"engine",f:{},open:{},baseline:"",sort:null};
  // the page reloads itself when the board's files change (checkPage below): the stats stay open across it, with their
  // period, breakdown and filters (13 Dec: "until I clicked on it once again, it did nothing")
  const DASH_KEY="board-stats";
  function dashKeep(){ try{ sessionStorage.setItem(DASH_KEY,JSON.stringify({on:dashOn,q:dashQ,tab:dashTab})); }catch(_){} }
  function dashKept(){ try{ const k=JSON.parse(sessionStorage.getItem(DASH_KEY)||"null"); return k&&typeof k==="object"?k:null; }catch(_){ return null; } }
  // the stats' own tabs (the shared .tabs skeleton in the toolbar): each stats section carries data-stab; the morning report
  // is its own panel, drawn in place (no pop-up)
  const DASH_TABS=["overview","performance","quality","latency","morning","routes"];
  let dashTab="overview";
  const DASH_EVIDENCE_TAB={measures:"performance",tokens:"performance",delivery:"performance",leading:"quality",cycle:"latency"};
  function dashTag(){ const box=$("dash-body"); if(!box) return;
    for(const el of box.children){ if(el.id==="dash-cy") el.dataset.stab="latency"; else if(el.classList.contains("sc-runs")) el.dataset.stab="performance";
      else if(el.classList.contains("sc")) for(const c of el.children) c.dataset.stab=DASH_EVIDENCE_TAB[c.dataset.evidence]||"overview"; } }
  const statsPrefix="#plugin/stats/";
  function statsRoute(){
    const hash=location.hash;
    if(hash.startsWith("#app/stats")){ const tab=(deepLinkTarget(hash)||{}).tab||"overview"; return DASH_TABS.includes(tab)?tab:"overview"; }   // the app link names the same tabs
    if(hash==="#plugin/stats") return "overview";
    if(!hash.startsWith(statsPrefix)) return "";
    const slug=hash.slice(statsPrefix.length);
    if(slug==="morning-report") return "morning";
    return DASH_TABS.includes(slug)?slug:"";
  }
  function followStatsRoute(){
    const tab=statsRoute();
    if(tab){
      dashTab=tab;
      if(dashOn) dashTabSet(tab);
      else dashShow(true);
    }else if(dashOn&&!deepLinkTarget(location.hash)) dashShow(false);   // another app's link is opened by openDeepLink
  }
  function dashTabSet(t){ if(!DASH_TABS.includes(t)) t="overview"; dashTab=t;
    // the address follows the tab in the form it was opened by: an app link (#app/stats/...) or the plugin route
    if(dashOn&&!location.hash.startsWith("#app/stats")) history.replaceState(null,"",statsPrefix+(t==="morning"?"morning-report":t));
    const s=$("dash"); if(s) s.dataset.tab=t;
    document.querySelectorAll(".stats-tabs [data-stab-go]").forEach(b=>b.setAttribute("aria-selected",String(b.dataset.stabGo===t)));
    const m=$("dash-morning"); if(m) m.hidden=t!=="morning";
    const pp=$("dash-routes"); if(pp) pp.hidden=t!=="routes";
    const b=$("dash-body"); if(b) b.hidden=t==="morning"||t==="routes";
    dashKeep();
    if(s&&dashOn) s.dispatchEvent(new CustomEvent("dash-tab",{detail:t})); }
  const DASH_REFRESH_MS=700, DASH_REFRESH_MAX=10;
  let dashRefreshes=0;
  async function dashLoad(refresh){ const box=$("dash-body"); if(!box) return; const seq=++dashSeq; dashKeep();
    if(refresh!==true) dashRefreshes=0;
    if(!box.firstChild) box.innerHTML=`<div class="empty"><strong>counting the runs</strong><p>the first time, the board reads its older run logs once; that takes a few seconds.</p></div>`;
    box.setAttribute("aria-busy","true");
    try{ const r=await fetch(dashUrl(dashQ)+"&scorecard=1&baseline="+encodeURIComponent(dashQ.baseline),{cache:"no-store"}); const j=await r.json().catch(()=>({}));
      if(seq!==dashSeq) return;
      if(!r.ok) throw new Error(r.status===404?"this board doesn't count runs yet: restart it from the menu":(j.error||"no answer"));
      if(j.building){
        if(j.progress?.error) throw new Error(j.progress.error);
        setTimeout(()=>{if(seq===dashSeq&&dashOn) dashLoad();},700); return;
      }
      const focus=document.activeElement, key=["data-dash-period","data-dash-f","data-sc-baseline"].find(k=>focus.hasAttribute(k));
      box.innerHTML=dashHtml(j,dashQ); cyRender(); dashTag();
      if(key) Array.from(box.querySelectorAll("["+key+"]")).find(x=>x.getAttribute(key)===focus.getAttribute(key))?.focus({preventScroll:true});
      if(dashQ.open.runs||!j.scorecard) cmpLoad();
      if(refresh!==true) cyLoad();
      // a snapshot whose inputs changed is being rebuilt: ask again shortly, so the new numbers appear by themselves.
      // a new question (period, filter, closing the stats) starts a new sequence and ends these
      if((j.refreshing||(j.stale&&!j.progress?.error))&&dashRefreshes<DASH_REFRESH_MAX){ dashRefreshes++;
        setTimeout(()=>{ if(seq===dashSeq&&dashOn) dashLoad(true); },DASH_REFRESH_MS); } }
    catch(e){ if(seq===dashSeq) box.innerHTML=`<div class="empty"><strong>couldn't load the numbers</strong><p>${esc(e.message||String(e))}</p></div>`; }
    finally{ if(seq===dashSeq) box.removeAttribute("aria-busy"); } }
  function dashShow(on){ dashOn=!!on; const s=$("dash"), b=$("dash-open"); if(!s) return;
    if(!dashOn&&statsRoute()) history.replaceState(null,"",location.pathname+location.search);
    s.hidden=!dashOn; document.body.classList.toggle("in-dash",dashOn);
    mainView=dashOn?"stats":(mainView==="stats"?"threads":mainView); syncView();
    dashKeep();
    // opened from far down the table, the page would stay scrolled into the stats' lower half: it starts at its top
    if(dashOn){ dashTabSet(dashTab); const top=s.getBoundingClientRect().top; if(top<0||top>innerHeight*0.6) (document.querySelector(".toolbar")||s).scrollIntoView({block:"start"}); dashLoad(); } }
  { const b=$("dash-open"), s=$("dash");
    // the stats button is one of the hairline bridge's views: its click goes through setMainView ("hairline bridge wiring")
    const kept=dashKept();
    if(kept&&kept.on){ const q=kept.q||{}; if(DASH_TABS.includes(kept.tab)) dashTab=kept.tab;
      dashQ.open=q.open||{}; dashQ.baseline=q.baseline||""; if(typeof q.cycStage==="string"&&q.cycStage in CY_STAGES) dashQ.cycStage=q.cycStage; dashQ.sort=q.sort&&Number.isInteger(q.sort.col)&&[-1,1].includes(q.sort.dir)?{col:q.sort.col,dir:q.sort.dir}:null;
      if(["day","week"].includes(q.period)) dashQ.period=q.period;
      if(DASH_DIMS.some(d=>d[0]===q.by)) dashQ.by=q.by;
      for(const [k] of DASH_DIMS) if(q.f&&typeof q.f[k]==="string") dashQ.f[k]=q.f[k];
    }
    window.addEventListener("hashchange",followStatsRoute);
    if(statsRoute()||kept?.on){ dashTab=statsRoute()||dashTab; dashShow(true); }
    const tabs=document.querySelector(".toolbar .threads-tabs"); if(tabs) tabs.addEventListener("click",e=>{ if(dashOn&&e.target.closest(".tab")) dashShow(false); },true);
    const stabs=document.querySelector(".toolbar .stats-tabs"); if(stabs){
      stabs.addEventListener("click",e=>{ const t=e.target.closest("[data-stab-go]"); if(t) dashTabSet(t.dataset.stabGo); });
      stabs.addEventListener("keydown",e=>{ if(e.key!=="ArrowRight"&&e.key!=="ArrowLeft") return; const i=DASH_TABS.indexOf(dashTab), n=DASH_TABS[(i+(e.key==="ArrowRight"?1:DASH_TABS.length-1))%DASH_TABS.length];
        e.preventDefault(); dashTabSet(n); const b=stabs.querySelector(`[data-stab-go="${n}"]`); if(b) b.focus(); }); }
    if(s){ s.addEventListener("toggle",e=>{
        const id=e.target.dataset.evidence; if(!id||!e.target.isConnected) return;
        dashQ.open[id]=e.target.open; dashKeep(); if(id==="runs"&&e.target.open) cmpLoad();
      },true);
      s.addEventListener("click",e=>{ if(e.target.closest("[data-cmp-record]")){ cmpRecord(); return; }
        const so=e.target.closest("[data-sc-sort]"); if(so){ const col=Number(so.dataset.scSort), cur=dashQ.sort||{col:1,dir:-1}; dashQ.sort={col,dir:cur.col===col?-cur.dir:(col===0?1:-1)}; dashKeep(); dashLoad(); return; } const p=e.target.closest("[data-dash-period]"); if(p){ dashQ.period=p.dataset.dashPeriod; dashLoad(); return; }
        const r=e.target.closest("[data-dash-pick]"); if(r){ dashQ.f[dashQ.by]=r.dataset.dashPick; dashLoad(); } });
      s.addEventListener("change",e=>{ const c=e.target.closest("[data-cmp]"); if(c){ if(c.dataset.cmp==="baseline"||c.value) cmpQ[c.dataset.cmp]=c.value; cmpLoad(); return; }
        if(e.target.matches("[data-sc-baseline]")){ dashQ.baseline=e.target.value; dashLoad(); return; }
        if(e.target.matches("[data-cy-stage]")){ dashQ.cycStage=e.target.value in CY_STAGES?e.target.value:"endToEnd"; dashKeep(); cyRender(); return; }
        const by=e.target.closest("[data-dash-by]"); if(by){ dashQ.by=by.value; dashLoad(); return; }
        const f=e.target.closest("[data-dash-f]"); if(f){ dashQ.f[f.dataset.dashF]=f.value; dashLoad(); } }); } }
  // ---- hairline bridge wiring: clicks, the search box, the tags popover, keyboard (tab, up/down, 1/2/3 and ",")
  { const bridge=$("bridge");
    // a second click on the active boards or stats button goes back to the threads, as the old stats / table button did
    document.addEventListener("click",e=>{ const g=e.target.closest("[data-view-go]"); if(!g) return; e.preventDefault();
      const v=g.dataset.viewGo; setMainView(g.closest("#bridge")&&v===mainView&&v!=="threads"?"threads":v); });
    // a status tab clicked from the boards view opens the threads view on that tab
    const tt=document.querySelector(".toolbar .threads-tabs"); if(tt) tt.addEventListener("click",e=>{ if(mainView==="boards"&&e.target.closest(".tab")) setMainView("threads"); },true);
    const q=$("thread-search");
    if(q){ q.addEventListener("input",()=>{ searchQ=q.value; render(); });
      q.addEventListener("keydown",e=>{ if(e.key==="Escape"&&q.value){ e.preventDefault(); e.stopPropagation(); q.value=""; searchQ=""; render(); } }); }
    const fo=$("filter-open");
    if(fo) fo.addEventListener("click",e=>{ e.stopPropagation(); filterOpen=!filterOpen; renderFilterBar(); });
    document.addEventListener("click",e=>{ if(filterOpen&&!e.target.closest("#finder")){ filterOpen=false; renderFilterBar(); } });
    document.addEventListener("keydown",e=>{ if(e.key==="Escape"&&filterOpen){ filterOpen=false; renderFilterBar(); if(fo) fo.focus(); } });
    // a shortcut shows the bar for a moment, with the chosen view's tooltip
    let peekT=0;
    const peek=()=>{ if(!bridge) return; bridge.classList.add("bridge-peek"); clearTimeout(peekT); peekT=setTimeout(()=>bridge.classList.remove("bridge-peek"),1400); };
    document.addEventListener("keydown",e=>{
      if(e.defaultPrevented||e.altKey||e.ctrlKey||e.metaKey||e.isComposing) return;
      if(bridge&&bridge.contains(e.target)&&(e.key==="ArrowDown"||e.key==="ArrowUp")&&e.target.matches(".bridge-btn")){
        const btns=[...bridge.querySelectorAll(".bridge-btn")], i=btns.indexOf(e.target);
        e.preventDefault(); btns[(i+(e.key==="ArrowDown"?1:btns.length-1))%btns.length].focus(); return; }
      if(e.repeat||isTypingTarget(e.target)||isTypingTarget(document.activeElement)) return;
      if(ctx||document.querySelector("dialog[open]")) return;
      const go={"1":"boards","2":"threads","3":"stats"}[e.key];
      if(go){ e.preventDefault(); setMainView(go); peek(); return; }
      if(e.key===","){ const mb=$("menu-btn"); if(!mb) return; e.preventDefault(); setMainView(mainView==="settings"?"threads":"settings"); peek(); mb.focus(); }
    });
    let saved=""; try{ saved=localStorage.getItem(MAIN_VIEW_KEY)||""; }catch(_){}
    if(saved==="boards"&&!dashOn) setMainView("boards"); else syncView();
  }
  // the new-board form: a setup thread creates the board (standalone, or a peer of this board's fleet) and asks for anything
  // it needs, such as keys, in its own chat
  { const dlg=$("nb"), form=$("nb-form"), foot=$("nb-foot"), go=$("nb-go"), open=$("new-board"), cwd=$("nb-cwd"), list=$("nb-folders");
    const NOTE="a setup thread creates it and asks you for anything it needs.";
    const say=(t,err)=>{ foot.textContent=t; foot.className=err?"err":""; };
    if(dlg&&form&&open){
      open.onclick=async()=>{ say(NOTE,false); if(!dlg.open) dlg.showModal(); $("nb-name").focus();
        try{ const r=await fetch("/api/folders",{cache:"no-store"}); if(r.ok){ const info=await r.json(); list.innerHTML=folderOptions(info); if(!cwd.value) cwd.value=info.default||""; } }catch(_){} };
      $("nb-x").onclick=()=>dlg.close();
      const backend=$("nb-backend"), syncBackend=()=>{ const box=backend.value==="sandbox"; $("nb-sandbox").hidden=!box; $("nb-size-l").hidden=box; };
      backend.onchange=syncBackend; form.addEventListener("reset",()=>setTimeout(syncBackend));
      let making=false;
      form.onsubmit=async e=>{ e.preventDefault(); if(making) return;
        const f=Object.fromEntries(new FormData(form)), name=String(f.name||"").trim(); if(!name){ say("give the board a name",true); return; }
        const where=String(f.cwd||"").trim();
        // the server checks the spec (board/provisioner.py) and writes the setup thread's first message from it
        const provision={name,backend:f.backend,role:f.role,cwd:where,notes:String(f.notes||"").trim()};
        if(f.backend==="sandbox") Object.assign(provision,{vcpu:f.vcpu,memory_gib:f.memory_gib,idle_stop_minutes:f.idle_stop_minutes}); else provision.size=f.size;
        making=true; go.disabled=true; say("creating…",false);
        try{ const body={via:"typed",provision,tags:"boards"}; if(where) body.cwd=where;
          const j=await post("/api/threads/new",body,SLOW_WAIT); form.reset(); dlg.close();
          status(`board "${name}": setup thread ${j.thread||j.id||""} started`.trim(),false); }
        catch(err){ say(err.message,true); } finally{ making=false; go.disabled=false; } };
    } }
  // ---- deep links: a button may carry deep_link "#plugin/<plugin>/<tab>" (board/routes.py; an older "#app/<app>/<tab>" too).
  // its click opens that plugin
  // (boards, threads, stats, settings) and tab in place, with no pop-up and no reply sent, and acks the route's run, which settles
  // its thread until the next run. the same link in the address opens it too (goHash). stats' "morning-report" is its
  // "morning" tab; a threads tab is one of its filters
  // settings is a canvas app too (#app/settings/appearance); the short form #<app>/<tab> names one of the four apps;
  // "needs" and "needs-you" are the threads' "needs you" tab
  const APP_TAB_ALIAS={stats:{"morning-report":"morning"},threads:{needs:"need","needs-you":"need"}};
  const DEEP_APPS=["boards","threads","stats","settings"];
  function deepLinkTarget(href){ const h=String(href||""), m=/^#(app\/)?([a-z0-9][a-z0-9-]*)(?:\/([a-z0-9][a-z0-9-]*))?\/?$/i.exec(h); if(!m) return null;
    const app=m[2].toLowerCase(), raw=(m[3]||"").toLowerCase();
    if(!m[1]&&!DEEP_APPS.includes(app)) return null;   // #T42 is a thread, not an app
    return {app,tab:(APP_TAB_ALIAS[app]||{})[raw]||raw,href:"#app/"+app+(raw?"/"+raw:"")}; }
  function openDeepLink(href){ const d=deepLinkTarget(href); if(!d) return false;
    const {app,tab}=d;
    if(!DEEP_APPS.includes(app)){ status("this board has no app "+app,true); return false; }
    if(app==="settings"&&tab&&typeof settingsPanels==="object"&&settingsPanels[tab]) selectSettingsTab(tab);   // opens on the linked tab
    setMainView(app);
    if(app==="stats") dashTabSet(tab||"overview");
    else if(app==="threads"&&tab){ const t=document.querySelector(`.toolbar .threads-tabs .tab[data-f="${CSS.escape(tab)}"]`); if(t) t.click(); }
    if(mainView!==app) return false;                       // the view did not open: nothing was delivered
    history.replaceState(null,"",d.href); return true; }
  // ---- routes (board/routes.py): every scheduled route as a first-class card, its permanent route id, its ordered
  // stations with the last run's status and timings, its KPI feedback, its runs and its live adaptations.
  // GET /api/routes, POST /api/routes/<key>/run. the stats plugin's "routes" tab (#plugin/stats/routes)
  const prMs=v=>v==null?"—":v<1000?v+" ms":(v/1000).toFixed(1)+" s";
  const prPct=v=>v==null?"—":Math.round(v*100)+"%";
  const prDur=v=>v==null?"—":v<90?v+" s":v<5400?Math.round(v/60)+" min":(v/3600).toFixed(1)+" h";
  function prRoute(p){
    const last=p.lastRun||{}, byId={}; for(const st of (last.stations||[])) byId[st.id]=st;
    const stations=(p.stations||[]).map((st,i)=>{ const r=byId[st.id]||{}; const s=r.status||"idle";
      return `<li class="pr-st s-${esc(s)}" data-station="${esc(st.id)}" title="${esc(st.label)}${r.note?" · "+esc(r.note):""}">${i+1}. ${esc(st.id)} <i>${esc(s)}${r.ms!=null&&s==="ok"?" · "+prMs(r.ms):""}</i></li>`; }).join("");
    const k=p.kpis||{};
    const kpi=(label,v,key)=>`<div class="pr-kpi" data-kpi="${key}"><span>${esc(label)}</span><b>${esc(String(v))}</b></div>`;
    const runs=(p.runs||[]).slice().reverse().map(r=>`<tr data-run="${r.n}"><td>#${r.n}</td><td>${esc(String(r.at||"").replace("T"," ").slice(0,16))}</td><td>${esc(r.trigger||"")}</td><td class="s-${esc(r.status||"ok")}">${esc(r.status||"ok")}</td><td>${prMs(r.ms)}</td><td>${r.acked?"opened":"—"}</td><td>${esc(clip(r.summary||"",90))}</td></tr>`).join("");
    const adapt=(p.adaptations||[]).slice().reverse().map(a=>`<li data-adapt="${esc(a.kind)}">${esc(String(a.at||"").replace("T"," ").slice(0,16))} · ${esc(a.kind)}: ${esc(a.why||"")}</li>`).join("");
    return `<article class="pr-route" data-route="${esc(p.routeId)}"><div class="pr-head"><h3>${esc(p.title)}</h3><span class="pr-id">${esc(p.routeId)}</span>`
      +`<span class="pr-meta">${esc(p.schedulePlain||"")} · ${p.enabled?"next "+esc(String(p.nextRunAt||"").replace("T"," ").slice(0,16))+" utc":"paused"}${p.thread?` · thread <a href="#" data-goto="${esc(p.thread)}">${esc(p.thread)}</a>`:""}${p.deepLink?` · <a href="${esc(p.deepLink)}">${esc(p.deepLink)}</a>`:""}</span>`
      +`<button type="button" class="button" data-pr-run="${esc(p.id)}">run now</button></div>`
      +`<ol class="pr-stations" aria-label="stations in order">${stations}</ol>`
      +`<div class="pr-kpis">${kpi("runs",k.runs||0,"runs")}${kpi("success",prPct(k.successRate),"success")}${kpi("mean run",prMs(k.meanMs),"meanMs")}${kpi("opened",prPct(k.ackRate),"ack")}${kpi("time to open",prDur(k.meanAckS),"ackS")}</div>`
      +(runs?`<table class="pr-runs"><thead><tr><th>run</th><th>at (utc)</th><th>trigger</th><th>status</th><th>took</th><th>delivery</th><th>summary</th></tr></thead><tbody>${runs}</tbody></table>`:`<p class="who-note">no runs yet.</p>`)
      +(adapt?`<ul class="pr-adapt" aria-label="adaptations">${adapt}</ul>`:"")+`</article>`; }
  async function prLoad(){ const box=$("dash-routes"); if(!box) return;
    try{ const r=await fetch("/api/routes",{cache:"no-store"}); const j=await r.json().catch(()=>({}));
      if(!r.ok) throw new Error(r.status===404?"this board has no routes yet: restart it from the menu":(j.error||"no answer"));
      box.innerHTML=(j.routes||[]).map(prRoute).join("")||`<p class="who-note">no scheduled routes.</p>`; }
    catch(e){ box.innerHTML=`<div class="empty"><strong>couldn't load the routes</strong><p>${esc(e.message||String(e))}</p></div>`; } }
  { const d=$("dash"), box=$("dash-routes");
    if(d) d.addEventListener("dash-tab",e=>{ if(e.detail==="routes") prLoad(); });
    if(dashOn&&dashTab==="routes") prLoad();      // opened before this listener existed (a fresh page on the tab)
    if(box) box.addEventListener("click",async e=>{ const b=e.target.closest("[data-pr-run]"); if(!b) return; b.disabled=true;
      try{ await post("/api/routes/"+encodeURIComponent(b.dataset.prRun)+"/run",{},SLOW_WAIT); }catch(err){ status(err.message,true); }
      await prLoad(); }); }
  // a #plugin/<plugin>/<tab> link goes to the address (the plugins' own routers take it: the stats' tabs, a plugin's canvas)
  // only a plugin this page has: the stats (a tab it knows) or a plugin canvas. true once it is open
  function openPluginLink(href){ const m=/^#plugin\/([a-z0-9][a-z0-9-]*)(?:\/([a-z0-9][a-z0-9-]*))?$/.exec(href||""); if(!m) return false;
    if(m[1]==="stats"){ const tab=m[2]==="morning-report"?"morning":(m[2]||"overview"); if(!DASH_TABS.includes(tab)) return false;
      if(!dashOn) dashShow(true);
      dashTabSet(tab); return dashOn&&dashTab===tab; }
    if(!canvases.has(m[1])) return false;
    if(location.hash!==href) location.hash=href; else openCanvas();
    return true; }
  // the run is acked (its deliver station done, its thread settled) only when the link really opened something
  function followDeepLink(o){
    const opened=String(o.deep_link||"").startsWith("#plugin/")?openPluginLink(o.deep_link):openDeepLink(o.deep_link);
    if(!opened){ status("this board can't open "+o.deep_link+": the run stays open",true); return; }
    if(o.route) post("/api/routes/"+encodeURIComponent(o.route)+"/ack",{}).catch(err=>status(err.message,true)); }
  // the board page reloads itself when static/index.html, board.js or board.css changes, so an open tab never runs old code.
  // it waits while you're typing, editing a waiting message, selecting text, using the right-click menu or the "who decides" panel.
  let pageSig=null, noPageSig=false;
  const sigOf=s=>{ let x=0; for(let i=0;i<s.length;i++) x=(x*31+s.charCodeAt(i))|0; return s.length+":"+x; };
  const PAGE_FILES=["/","/static/board.js","/static/board.css"];
  async function checkPage(){
    if(checkPageBusy) return;
    checkPageBusy=true;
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
      const busy=$("msg").value.trim()||$("q-edit")||ctx||selInConv()||($("who")||{}).hidden===false||($("nt")||{}).open;
      if(busy||(typeof pendingAtt!=="undefined"&&Object.values(pendingAtt).some(list=>list.length))
          ||(typeof sending!=="undefined"&&sending)||(typeof optOnWay!=="undefined"&&optOnWay.size)) return;
      if(sel) history.replaceState(null,"","#"+sel);   // come back to the same thread
      location.reload();
    }catch(e){} finally{ checkPageBusy=false; }
  }
  // morning report (board/morning_report.py), two layers: the executive summary (KPI strip with the change against the
  // previous period, 5 to 7 feature bullets, incidents) and the drill-down (click a bullet for its PRs, a board for its threads,
  // models, tokens, cost and open decision points with quick actions: POST /api/morning-report/action)
  { const dlg=$("dash-morning"), dash=$("dash");
    let mrTag="", mrRep=null, mrBusy=false;
    const MR_LABEL={merge:"merge",retry:"retry",close:"close",snooze:"snooze"};
    const mrSay=(text,ok)=>{ const f=$("mr-foot"); f.textContent=text||""; f.className="who-foot"+(text?(ok?" ok":" err"):""); };
    function mrRow(i,decide){
      const tagsHtml=(i.tags||[]).map(x=>`<button type="button" class="pill tag-pill" data-mr-tag="${esc(x)}" aria-pressed="${mrTag===x}">${esc(x)}</button>`).join("");
      const st=i.actionStatus, snoozed=i.snoozedUntil;
      const acts=decide&&!snoozed&&!(st&&st.done)?(i.actions||[]).map(a=>`<button type="button" class="button mr-act${a==="merge"?" primary":""}" data-mr-act="${esc(a)}" data-mr-item="${esc(i.id)}">${MR_LABEL[a]||esc(a)}</button>`).join(""):"";
      const settled=snoozed?`<span class="mr-state">snoozed until ${esc(String(snoozed).slice(0,16).replace("T"," "))}</span>`
        :st?`<span class="mr-state${st.ok?"":" err"}">${esc(st.action)}${st.dryRun?" (dry run)":""} · ${st.ok?"done":"failed"}</span>`:"";
      const link=i.url?`<a class="mr-ref" href="${esc(i.url)}" target="_blank" rel="noopener noreferrer">${esc(i.ref)}</a>`:`<span class="mr-ref">${esc(i.ref)}</span>`;
      return `<li class="mr-item" data-mr-id="${esc(i.id)}" data-mr-cat="${esc(i.category)}"><div class="mr-line">${link}<span class="mr-title">${esc(i.title||i.threadTitle||"")}</span></div>`
        +`<div class="mr-meta"><span class="mr-status s-${esc(i.status)}">${esc(String(i.status).replace("_"," "))}</span><span class="mr-reason">${esc(i.reason||"")}</span>${tagsHtml}</div>`
        +(acts||settled?`<div class="mr-acts">${acts}${settled}</div>`:"")+`</li>`;
    }
    const mrOpen=new Set();
    const mrTok=v=>{ v=+v||0; for(const [d,u] of [[1e9,"B"],[1e6,"M"],[1e3,"k"]]) if(Math.abs(v)>=d) return (v/d).toFixed(1)+u; return String(Math.round(v)); };
    const mrUsd=v=>"$"+(+v||0).toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:2});
    function mrKpi(k,win){
      const arrow=k.dir==="up"?"▲":k.dir==="down"?"▼":"•";
      const move=k.verdict==="new"?"new":k.dir==="flat"?"flat":`${arrow} ${k.pct==null?"":Math.abs(k.pct)+"%"}`.trim();
      return `<div class="mr-kpi" data-kpi="${esc(k.key)}"><span class="mr-kpi-l">${esc(k.label)}</span><b>${esc(k.display)}</b>`
        +`<span class="mr-delta v-${esc(k.verdict)}" title="previous ${win} h: ${esc(k.priorDisplay)}">${esc(move)} <i>vs ${esc(k.priorDisplay)}</i></span>`
        +(k.sub?`<span class="mr-kpi-s">${esc(k.sub)}</span>`:"")+`</div>`;
    }
    function mrFeat(h){
      const id="feat:"+h.id, open=mrOpen.has(id);
      const refs=(h.refs||[]).map(r=>{
        const link=r.url?`<a class="mr-ref" href="${esc(r.url)}" target="_blank" rel="noopener noreferrer">${esc(r.ref)}</a>`:`<span class="mr-ref">${esc(r.ref)}</span>`;
        return `<li>${link}<span class="mr-title">${esc(r.title)}</span>${r.thread&&r.kind==="pr"?`<span class="mr-thread">thread ${esc(r.thread)}</span>`:""}</li>`;
      }).join("");
      return `<li class="mr-feat" data-mr-feat="${esc(h.id)}"><button type="button" class="mr-feat-btn" data-mr-toggle="${esc(id)}" aria-expanded="${open}"><span class="mr-caret" aria-hidden="true"></span><span class="mr-feat-t">${esc(h.text).replace(/\b(DAG|UI|API|PR|VPS|P2P)s?\b/g,m=>`<span class="acr">${m}</span>`)}</span><span class="n">${h.count}</span></button>`
        +`<ul class="mr-refs" ${open?"":"hidden"}>${refs}</ul></li>`;
    }
    function mrBoard(b,byId){
      const id="board:"+b.id, open=mrOpen.has(id);
      const rows=(b.itemIds||[]).map(x=>byId[x]).filter(Boolean);
      const models=(b.models||[]).length?b.models.map(m=>`<span class="pill mr-model" title="${m.runs} runs · ${m.threads} threads">${esc(m.model)} · ${mrTok(m.tokens)} · ${mrUsd(m.spend_usd)}</span>`).join(""):`<span class="who-note">${b.unreachable?"no answer":"no model data"}</span>`;
      const body=`<dl class="mr-facts"><div><dt>threads run</dt><dd data-f="threads">${b.threads}</dd></div><div><dt>completed</dt><dd>${b.completed}</dd></div>`
        +`<div><dt>owner decisions</dt><dd>${b.decisions}</dd></div><div><dt>tokens</dt><dd data-f="tokens">${mrTok(b.tokens)}</dd></div><div><dt>cost</dt><dd data-f="cost">${mrUsd(b.costUsd)}</dd></div></dl>`
        +`<div class="mr-models"><span class="mr-sub">models used</span>${models}</div>`
        +(b.note?`<p class="who-note">${esc(b.note)}</p>`:"")
        +(b.local||rows.length?`<div class="mr-sub">open pull requests and decision points <span class="n">${rows.length}</span></div>`
          +(rows.length?`<ul class="mr-list">${rows.map(i=>mrRow(i,true)).join("")}</ul>`:`<p class="who-note">nothing open needs a decision.</p>`):"");
      return `<li class="mr-board" data-mr-board="${esc(b.id)}"><button type="button" class="mr-board-btn" data-mr-toggle="${esc(id)}" aria-expanded="${open}"><span class="mr-caret" aria-hidden="true"></span>`
        +`<span class="mr-board-n">${esc(b.id)}${b.local?" <i>(this board)</i>":""}</span><span class="mr-board-s">${b.threads} threads · ${mrTok(b.tokens)} tokens · ${mrUsd(b.costUsd)}</span></button>`
        +`<div class="mr-board-d" ${open?"":"hidden"}>${body}</div></li>`;
    }
    function mrDraw(){
      const r=mrRep; if(!r) return;
      const c=r.counts||{}, ex=r.executive||{}, win=Math.round(r.windowHours||24);
      $("mr-sum").textContent=`${r.date||""} · last ${win} h vs the ${win} h before · ${c.decision_points||0} decision point${c.decision_points===1?"":"s"}`+(mrTag?` · tag ${mrTag}`:"")+(r.generatedAt?` · made ${String(r.generatedAt).slice(11,16)} utc`:"");
      $("mr-kpis").innerHTML=(ex.kpis||[]).length?ex.kpis.map(k=>mrKpi(k,win)).join(""):`<p class="who-note">${esc(ex.metricsError?"the fleet numbers could not be read.":"no fleet numbers yet.")}</p>`;
      const feats=ex.highlights||[];
      $("mr-feats").innerHTML=feats.length?feats.map(mrFeat).join(""):`<li class="who-note">nothing shipped in this window.</li>`;
      $("mr-feats-n").textContent=String(feats.length);
      const inc=ex.incidents||[];
      $("mr-inc").innerHTML=inc.length?inc.map(x=>`<li class="mr-inc s-${esc(x.severity)}" data-mr-inc="${esc(x.kind)}"><span class="mr-status s-${x.severity==="high"?"ci_red":"stale"}">${esc(x.kind)}</span>${x.url?`<a class="mr-title" href="${esc(x.url)}" target="_blank" rel="noopener noreferrer">${esc(x.text)}</a>`:`<span class="mr-title">${esc(x.text)}</span>`}</li>`).join("")
        :`<li class="mr-inc none" data-mr-inc="none"><span class="mr-status s-merged">clean</span><span class="mr-title">none: no failing checks, conflicts, escalations or missing boards.</span></li>`;
      const bar=$("mr-tags"), tl=r.tags||[];
      bar.hidden=!tl.length;
      bar.innerHTML=tl.map(x=>`<button type="button" class="pill tag-pill" data-mr-tag="${esc(x.tag)}" aria-pressed="${mrTag===x.tag}">${esc(x.tag)}<span class="n">${x.count}</span></button>`).join("")
        +(mrTag?`<button type="button" class="pill tag-pill" data-mr-tag="" title="show every tag">all ×</button>`:"");
      const byId={}; for(const i of (r.items||[])) byId[i.id]=i;
      const boards=ex.boards||[];
      $("mr-boards").innerHTML=boards.length?boards.map(b=>mrBoard(b,byId)).join(""):`<li class="who-note">no board answered.</li>`;
      $("mr-pr-line").textContent=`pull requests: ${c.merged||0} merged · ${c.retried_merged||0} merged after retries · ${c.not_merged||0} open · ${c.stale||0} stale`;
    }
    async function mrLoad(refresh){
      if(mrBusy) return; mrBusy=true; $("mr-refresh").disabled=true;
      try{
        const q=new URLSearchParams(); if(mrTag) q.set("tag",mrTag);
        let j;
        if(refresh) j=await post("/api/morning-report/generate",{tag:mrTag},SLOW_WAIT);
        else { const r=await fetchWithin("/api/morning-report?"+q.toString(),{cache:"no-store"},SLOW_WAIT); j=await r.json().catch(()=>({})); if(!r.ok) throw new Error(j.error||("HTTP "+r.status)); }
        mrRep=j; mrDraw(); mrSay(refresh?"fresh report made.":"",true);
      }catch(e){ mrSay(String(e.message||e),false); }
      finally{ mrBusy=false; $("mr-refresh").disabled=false; }
    }
    if(dlg&&dash){
      dash.addEventListener("dash-tab",e=>{ if(e.detail==="morning") mrLoad(false); });
      if(!dash.hidden&&dash.dataset.tab==="morning") mrLoad(false);
      $("mr-refresh").addEventListener("click",()=>mrLoad(true));
      dlg.addEventListener("click",async e=>{
        const tv=e.target.closest("[data-mr-toggle]");
        if(tv){ const id=tv.dataset.mrToggle, on=!mrOpen.has(id); if(on) mrOpen.add(id); else mrOpen.delete(id);
          tv.setAttribute("aria-expanded",String(on)); const box=tv.nextElementSibling; if(box) box.hidden=!on; return; }
        const tg=e.target.closest("[data-mr-tag]");
        if(tg){ const x=tg.dataset.mrTag; mrTag=(x&&mrTag!==x)?x:""; mrLoad(false); return; }
        const b=e.target.closest("[data-mr-act]"); if(!b) return;
        const li=b.closest(".mr-item"), act=b.dataset.mrAct, id=b.dataset.mrItem;
        const known=((mrRep.items||[]).find(i=>i.id===id)||{}).actions||[];
        if(!MR_LABEL[act]||!known.includes(act)){ mrSay("that action is not offered for this item.",false); return; }   // fail closed
        li.querySelectorAll("[data-mr-act]").forEach(x=>{ x.disabled=true; });
        b.classList.add("pending"); b.textContent=act+"…";
        try{
          const j=await post("/api/morning-report/action",{item_id:id,action:act,hours:24});
          const it=(mrRep.items||[]).find(i=>i.id===id);
          if(it){ it.actionStatus=j.actionStatus; if(act==="snooze"&&j.result&&j.result.until) it.snoozedUntil=j.result.until; }
          if(mrRep.counts&&j.ok) mrRep.counts.decision_points=Math.max(0,(mrRep.counts.decision_points||0)-1);
          mrDraw(); mrSay(`${act}: ${id.replace(/^(pr|thread):/,"")} ${j.ok?"done":"failed"}`+(j.result&&j.result.why?` · ${j.result.why}`:""),!!j.ok);
        }catch(err){
          li.querySelectorAll("[data-mr-act]").forEach(x=>{ x.disabled=false; });
          b.classList.remove("pending"); b.textContent=MR_LABEL[act]||act;
          mrSay(String(err.message||err),false);
        }
      });
    }
  }
  let checkPageBusy=false;
  checkPage(); setInterval(checkPage,4000);
  const newsTimer=setInterval(()=>{ if(connected) showNews(); },3000);
  if(deepLinkTarget(bootHash)) openDeepLink(bootHash);
  connect(); tick();
})();
