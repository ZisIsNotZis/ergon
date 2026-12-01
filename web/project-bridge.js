"use strict";
(() => {
  const pending = new Map();
  const token = new URLSearchParams(location.search).get("bridge");
  const send = (type, fields={}) => parent.postMessage({ergon:true, type, token, ...fields}, "*");
  const reportRoute = () => send("route", {hash: location.hash});
  let preferences={};
  try { preferences=JSON.parse(window.name||"{}"); } catch {}
  window.name="";
  function scopedStorage(initial, save){
    const values=new Map(Object.entries(initial||{}).map(([key,value])=>[key,String(value)]));
    const apply=()=>save?.(Object.fromEntries(values));
    return Object.freeze({
      get length(){return values.size;},
      key:index=>Array.from(values.keys())[index] ?? null,
      getItem:key=>values.get(String(key)) ?? null,
      setItem(key,value){values.set(String(key),String(value));apply();},
      removeItem(key){values.delete(String(key));apply();},
      clear(){values.clear();apply();},
    });
  }
  for(const [key,data,save] of [["localStorage",preferences,value=>send("preferences",{preferences:value})],
                                ["sessionStorage",{},null]]){
    try { window[key].getItem("ergon"); }
    catch { Object.defineProperty(window,key,{value:scopedStorage(data,save)}); }
  }
  const request = (type, fields) => new Promise((resolve, reject) => {
    const id = crypto.randomUUID();
    const timer = setTimeout(() => {
      pending.delete(id);
      reject(Error("The workspace did not respond."));
    }, 90000);
    pending.set(id, {resolve, reject, timer});
    send(type, {id, ...fields});
  });
  let teaching = false;
  window.ergon = Object.freeze({
    call: (name, args={}, {artifacts=false}={}) => request("call", {name, args, artifacts, teaching}),
    ask: (text, reference) => send("ask", {text, reference}),
    link: hash => request("link", {hash}),
    download: (file, content, mime="application/octet-stream") => {
      if (typeof file !== "string") return request("download", {artifact:file});
      if (content === undefined) return request("download", {artifact:{path:file}});
      return request("download", {name:file, content, mime});
    },
    inputs: ({offset=0, limit=20, query=""}={}) => request("inputs", {offset, limit, query}),
    input: (id, rows) => request("input", {input: String(id), rows}),
  });

  const nameOf = el => el.getAttribute("aria-label") || el.labels?.[0]?.textContent ||
    el.getAttribute("title") || el.textContent?.trim() || el.getAttribute("placeholder") || "";
  const selector = "[data-ergon-id],a[href],button,input,select,textarea,summary,h1,h2";
  const editableInputs = new Set(["text","search","number","date","time","month","week","datetime-local","email","url","tel"]);
  const canFill = el => !el.readOnly && (el.tagName === "TEXTAREA" || editableInputs.has(el.type));
  const position = el => {
    const {left,top,width,height} = el.getBoundingClientRect();
    return {left,top,width,height};
  };
  let elements = new Map(), view = "", fingerprint = "", timer;
  function snapshot(){
    elements = new Map();
    const items = [];
    for (const [index, el] of Array.from(document.querySelectorAll(selector)).entries()) {
      const label = nameOf(el);
      if (!label || !el.getClientRects().length) continue;
      const id = el.dataset.ergonId || el.id || `element-${index}`;
      if (elements.has(id)) continue;
      const bounds = position(el);
      const tag = el.tagName.toLowerCase();
      const teach = el.dataset.ergonTeach || (tag === "a" ? "navigation" :
        canFill(el) ? "input" : tag === "summary" ? "open" : "");
      elements.set(id, {el, teach});
      items.push({id, label, role:el.getAttribute("role") || tag, teach, reference:el.dataset.ergonRef,
        visible:bounds.left + bounds.width > 0 && bounds.left < innerWidth
          && bounds.top + bounds.height > 0 && bounds.top < innerHeight,
        enabled:!el.disabled, bounds});
      if (items.length >= 1000) break;
    }
    const current = JSON.stringify([location.pathname, location.hash, items.map(({id, label, enabled}) => [id,label,enabled])]);
    if (fingerprint !== current) {
      fingerprint = current;
      view = crypto.randomUUID();
    }
    send("snapshot", {view, elements:items});
  }
  const schedule = () => {
    clearTimeout(timer);
    timer = setTimeout(snapshot, 70);
  };
  addEventListener("message", async ({source, data}) => {
    if (source !== parent || data?.ergon !== true) return;
    if (data.type === "result") {
      const promise = pending.get(data.id);
      if (!promise) return;
      pending.delete(data.id);
      clearTimeout(promise.timer);
      if (data.error) promise.reject(Error(data.error)); else promise.resolve(data.result);
    }
    if (data.type === "refresh") {
      dispatchEvent(new Event("ergon:refresh"));
      schedule();
    }
    if (data.type !== "teach") return;
    const command = data.command;
    const item = elements.get(command.element);
    if (command.view !== view || !item?.el.isConnected) {
      send("taught", {id:command.id, result:{error:"The view changed. Observe it again."}});
      return;
    }
    const {el, teach} = item;
    if (command.operation === "reveal") {
      el.scrollIntoView({block:"nearest",inline:"nearest",behavior:"instant"});
      const bounds = position(el);
      const hit = document.elementFromPoint(bounds.left + bounds.width / 2, bounds.top + bounds.height / 2);
      const result = el.contains(hit) ? {bounds} : {error:"The control is outside the visible page or covered."};
      send("taught", {id:command.id, result});
      return;
    }
    if (command.operation === "click" || command.operation === "fill") {
      if (!teach || el.disabled) {
        send("taught", {id:command.id, result:{error:"This element is available for pointing only."}});
        return;
      }
      if (command.operation === "fill" && (teach !== "input" || !canFill(el))) {
        send("taught", {id:command.id, result:{error:"This field is unavailable for filling."}});
        return;
      }
      const rect = el.getBoundingClientRect();
      const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
      if (!el.contains(hit)) {
        const error = hit ? "Another element covers the pointer's target." : "The pointer's target is outside the visible page.";
        send("taught", {id:command.id, result:{error}});
        return;
      }
      teaching = true;
      try {
        if (teach === "input") {
          el.focus({preventScroll:true});
          if (command.operation === "fill") {
            el.value = command.text;
            el.dispatchEvent(new Event("input", {bubbles:true}));
          }
        } else el.click();
      } finally { teaching = false; }
    }
    snapshot();
    send("taught", {id:command.id, result:{shown:true, view_changed:view !== command.view}});
  });
  addEventListener("DOMContentLoaded", () => {
    new MutationObserver(schedule).observe(document.body, {subtree:true,childList:true,attributes:true,characterData:true});
    addEventListener("resize", schedule);
    addEventListener("hashchange", schedule);
    addEventListener("hashchange", reportRoute);
    addEventListener("scroll", schedule, true);
    document.addEventListener("click",event=>{
      const link=event.target instanceof Element?event.target.closest("a[href]"):null;
      if (!link || !token) return;
      const destination=new URL(link.href,location.href);
      const appPath=location.pathname.split("/").slice(0,6).join("/")+"/";
      if(destination.origin===location.origin && destination.pathname.startsWith(appPath)){
        destination.searchParams.set("bridge",token);
        link.href=destination.href;
      }
    },true);
    reportRoute();
    schedule();
  }, {once:true});
})();
