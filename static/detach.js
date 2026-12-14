// The orchestrator's chat in a floating window, so the user can talk to it while reading a thread.
// The main page opens /panel always on top (Document Picture-in-Picture, Chrome/Edge/Brave) or, where the
// browser has no such window, as a popup. /panel itself only reports that it is alive.
(function(){
  const CHANNEL="board-floating-panel", WIDTH=420;
  const DETACH="detach the orchestrator into a floating window", DOCK="dock the orchestrator back into the panel";
  const floating=(location.search.match(/[?&]floating=(\w+)/)||[])[1]||"";
  let channel=null;
  try{ channel=new BroadcastChannel(CHANNEL); }catch(e){}   // some browsers have none: then no reload survival
  const post=msg=>{ try{ channel&&channel.postMessage(msg); }catch(e){} };
  const ready=fn=>document.body ? fn() : document.addEventListener("DOMContentLoaded",fn,{once:true});

  // ---- the /panel page: heartbeat for the main page, and obey its "close" ----
  if(location.pathname==="/panel"){
    if(!floating) return;
    ready(()=>document.body.classList.add("floating"));   // lets the stylesheet tighten the layout
    const alive=()=>post({type:"alive",kind:floating});
    alive(); setInterval(alive,2000);
    window.addEventListener("pagehide",()=>post({type:"bye",kind:floating}));
    if(channel) channel.addEventListener("message",e=>{
      const type=e.data&&e.data.type;
      // a PiP window belongs to the page that opened it; only a popup outlives a reload and needs these
      if(floating!=="popup") return;
      if(type==="close") window.close();
      if(type==="focus"){ window.focus(); document.getElementById("msg")?.focus(); }
    });
    return;
  }

  // ---- the main page ----
  let kind=null;     // "pip" | "popup" while detached
  let win=null;      // our handle; null for a popup that survived a reload of this page
  let frame=null;    // the iframe inside the PiP window
  let poll=0, lastAlive=0;

  // can this browser show a floating window at all? Document Picture-in-Picture, or a popup: a popup is a real window on
  // a desktop browser, but a tab at a phone's width or on a touch-only device, which is no floating window. then the key
  // is not shown (14 Dec: a key that does nothing is worse than none)
  const hasPip=()=>{ const p=window.documentPictureInPicture; return !!(p&&typeof p.requestWindow==="function"); };
  const mq=q=>{ try{ return !!(window.matchMedia&&window.matchMedia(q).matches); }catch(e){ return false; } };
  const popupFits=()=>!mq("(max-width:640px)")&&!(mq("(pointer:coarse)")&&!mq("(hover:hover)"));
  const available=()=>hasPip()||popupFits();
  function syncKey(){
    document.body?.classList.toggle("no-detach",!kind&&!available());
    const key=document.getElementById("detach-key");
    if(!key) return;
    key.setAttribute("aria-pressed",kind ? "true" : "false");
    key.title=kind ? DOCK : DETACH;
  }
  let verify=0;
  function announce(detail){ window.dispatchEvent(new CustomEvent("board:detach",{detail})); }
  function setOpen(k){
    kind=k;
    document.body?.classList.add("detached");
    syncKey();
    announce({open:true,kind:k});
  }
  function dock(){
    clearInterval(poll); poll=0; clearTimeout(verify); verify=0;
    const was=kind;
    kind=null; win=null; frame=null;
    document.body?.classList.remove("detached");
    syncKey();
    if(was) announce({open:false});
  }

  function mountPip(w){
    const d=w.document;
    d.title="board · orchestrator";
    // the page's own background, so the window does not flash white while /panel loads
    d.body.style.cssText="margin:0;overflow:hidden;background:"+getComputedStyle(document.body).backgroundColor;
    const f=d.createElement("iframe");
    f.style.cssText="display:block;border:0;width:100vw;height:100vh";
    f.addEventListener("load",()=>{
      try{ f.contentWindow.focus(); f.contentWindow.document.getElementById("msg")?.focus(); }catch(e){}
    });
    f.src=new URL("/panel?floating=pip",location.href).href;   // the PiP document is about:blank: no relative base
    d.body.appendChild(f);
    win=w; frame=f;
    w.addEventListener("pagehide",()=>{ if(win===w) dock(); },{once:true});
    setOpen("pip");
  }

  async function open(){
    if(kind){ focus(); return true; }
    const height=Math.min(screen.availHeight-40,980);
    const pip=window.documentPictureInPicture;
    if(pip&&typeof pip.requestWindow==="function"){
      // no preferInitialWindowPlacement: the browser then keeps the size and place the user last gave it
      try{ mountPip(await pip.requestWindow({width:WIDTH,height})); return true; }
      catch(e){ /* refused (no user gesture, policy): try a popup */ }
    }
    const left=Math.max(0,(screen.availLeft||0)+screen.availWidth-WIDTH);
    if(!popupFits()){ announce({open:false,error:"this window is too small, or this browser has no floating window: open the orchestrator from its row in the table"}); return false; }
    const w=window.open("/panel?floating=popup","board-orchestrator",`popup,width=${WIDTH},height=${height},left=${left},top=0`);
    if(!w){ announce({open:false,error:"the browser blocked the floating window: allow popups for this page"}); return false; }
    win=w;
    setOpen("popup");
    // a popup has no close event the opener can hear
    poll=setInterval(()=>{ if(win&&win.closed) dock(); },1000);
    // a browser (an app's built-in pane, say) can hand back a window that never shows the page: no heartbeat from it within
    // a few seconds means nothing floats, so the panel comes back and the page says so
    lastAlive=0;
    if(channel) verify=setTimeout(()=>{ verify=0;
      if(kind!=="popup"||!win||lastAlive) return;
      try{ win.close(); }catch(e){}
      dock(); announce({open:false,error:"the floating window did not open in this browser: use the orchestrator's row in the table"}); },4000);
    return true;
  }

  function close(){
    if(!kind) return;
    if(win){ try{ win.close(); }catch(e){} }
    else post({type:"close"});   // a popup from before a reload: ask it to close itself
    dock();
  }

  function focus(){
    if(kind==="pip"&&frame){
      try{ frame.contentWindow.focus(); frame.contentWindow.document.getElementById("msg")?.focus(); }catch(e){}
    }else if(win){ try{ win.focus(); }catch(e){} }
    else if(kind) post({type:"focus"});
  }

  // the key may be rendered at any time, so listen on the document
  document.addEventListener("click",e=>{
    const key=e.target&&e.target.closest&&e.target.closest("#detach-key,[data-detach]");
    if(!key) return;
    e.preventDefault();
    if(kind) close(); else open();
  });

  // a popup survives a reload of this page: its heartbeat marks us detached again (without focusing it)
  if(channel) channel.addEventListener("message",e=>{
    const m=e.data||{};
    if(m.kind==="pip") return;   // another tab's PiP window: not ours to show or dock
    if(m.type==="alive"){ lastAlive=Date.now(); if(!kind) setOpen("popup"); }
    else if(m.type==="bye"&&kind&&!win) dock();
  });
  setInterval(()=>{ if(kind&&!win&&Date.now()-lastAlive>6000) dock(); },1000);

  // a PiP window closes with its opener anyway; close it first so nothing is left half-open
  window.addEventListener("pagehide",()=>{ if(kind==="pip"&&win){ try{ win.close(); }catch(e){} } });

  ready(syncKey);
  window.addEventListener("resize",syncKey);
  window.boardDetach={open,close,focus,isOpen:()=>!!kind,kind:()=>kind};
})();
