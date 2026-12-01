"use strict";
let projectFrame = null, projectView = "", projectRevision = 0, projectToken = "";
let operationQueue=Promise.resolve();
const projectElements = new Map(), projectTeaching = new Map();
const assistantReferences = new Map();
const preferenceKey = id=>"ergon.project.preferences."+id;
const routeKey = () => "ergon.project.route." + active + (previewId ? ".preview" : "");
const validProjectHash = hash => typeof hash === "string" && hash.startsWith("#") && hash.length <= 2048;

function projectLink(hash){
  const address = new URL(location.pathname, location.origin);
  address.hash = active;
  address.searchParams.set("project",hash);
  return address.href;
}

function forgetProjectLink(){
  const address = new URL(location.href);
  if (!address.searchParams.has("project")) return;
  address.searchParams.delete("project");
  history.replaceState(null,"",address);
}

function mountProject(url, revision){
  const content = by("content");
  const address = new URL(url,location.href);
  if (address.href === projectFrame?.dataset.source) {
    const changed = projectRevision !== revision;
    projectRevision = revision;
    if (changed) projectFrame.contentWindow.postMessage({ergon:true,type:"refresh"}, "*");
    return;
  }
  if (projectFrame) forgetProjectLink();
  unmountProject();
  projectRevision = revision;
  projectFrame = node("iframe", "", "project-frame");
  projectFrame.title = "Workspace application";
  projectFrame.setAttribute("sandbox","allow-scripts allow-downloads allow-forms");
  projectFrame.dataset.source = address.href;
  let route;
  try { route = JSON.parse(sessionStorage.getItem(routeKey())); } catch {}
  const linkedHash = new URLSearchParams(location.search).get("project");
  if (validProjectHash(linkedHash)) address.hash = linkedHash;
  else if (route?.source === address.href) address.hash = route.hash;
  projectToken = crypto.randomUUID();
  address.searchParams.set("bridge",projectToken);
  projectFrame.name = localStorage.getItem(preferenceKey(active)) || "{}";
  projectFrame.src = address.href;
  content.replaceChildren(projectFrame);
}

function unmountProject(){
  projectFrame?.remove();
  projectFrame = null;
  projectView = "";
  projectToken = "";
  projectElements.clear();
}

function projectRect(bounds){
  const frame = projectFrame?.getBoundingClientRect();
  return frame ? new DOMRect(frame.left + bounds.left, frame.top + bounds.top, bounds.width, bounds.height) : new DOMRect();
}

function projectTargetAt(x,y){
  if (!projectFrame) return null;
  const frame = projectFrame.getBoundingClientRect();
  if (x<frame.left || x>frame.right || y<frame.top || y>frame.bottom) return null;
  let best = null, area = Infinity;
  for (const element of projectElements.values()){
    const rect = element.getBoundingClientRect();
    if (rect.width*rect.height<area && x>=rect.left && x<=rect.right && y>=rect.top && y<=rect.bottom){
      best=element;area=rect.width*rect.height;
    }
  }
  return best;
}

addEventListener("message", async ({source,data}) => {
  const frame = projectFrame;
  if (!frame || source !== frame.contentWindow || data?.ergon !== true || data.token!==projectToken || !active) return;
  if (data.type === "snapshot"){
    if (typeof data.view !== "string" || !Array.isArray(data.elements)) return;
    projectView = data.view;
    projectElements.clear();
    for (const item of data.elements.slice(0,1000)){
      if (typeof item.id!=="string" || typeof item.label!=="string" || typeof item.role!=="string"
          || !["left","top","width","height"].every(key => Number.isFinite(item.bounds?.[key]))) continue;
      const element = {bounds:item.bounds, dataset:{semantic:item.id}, getClientRects:()=>[projectRect(item.bounds)],
        getBoundingClientRect:()=>projectRect(item.bounds)};
      semantics.set(element,item);
      projectElements.set(item.id,element);
    }
    positionAnnotations();
    scheduleUi();
    return;
  }
  if (data.type === "preferences"){
    const saved=JSON.stringify(data.preferences);
    if(saved&&saved.length<=65536)localStorage.setItem(preferenceKey(active),saved);
    return;
  }
  if (data.type === "route" && typeof data.hash === "string"
      && (!data.hash || validProjectHash(data.hash))) {
    sessionStorage.setItem(routeKey(), JSON.stringify({source: frame.dataset.source, hash: data.hash}));
    const linkedHash = new URLSearchParams(location.search).get("project");
    if (linkedHash !== null && linkedHash !== data.hash) forgetProjectLink();
    return;
  }
  if (data.type === "taught"){
    projectTeaching.get(data.id)?.(data.result);
    return;
  }
  if (data.type === "ask" && typeof data.text === "string"){
    const prompt = by("assistant-prompt");
    setComposer(true);
    prompt.value = prompt.value ? prompt.value + "\n" + data.text : data.text;
    if (data.reference !== undefined) assistantReferences.set(active,data.reference);
    prompt.focus();
    return;
  }
  const reply = fields => source.postMessage({ergon:true,type:"result",id:data.id,...fields},"*");
  try {
    if (data.type === "link"){
      if (!validProjectHash(data.hash)) throw Error("Provide a project location starting with #.");
      reply({result:projectLink(data.hash)});
      return;
    }
    const version = new URL(frame.src).pathname.split("/")[5];
    const preview = version?.length === 32 ? version : undefined;
    if (data.type === "call"){
      const teaching=projectTeaching.size>0||data.teaching===true;
      const workspace=active;
      const operation=operationQueue.then(async()=>{
        if(frame!==projectFrame)throw Error("The workspace view changed.");
        const result=await api(route(workspace,"call"),{version,preview,revision:projectRevision,
                                                      name:data.name,args:data.args,teaching});
        if(frame===projectFrame){
          projectRevision=result.revision;
          if(!preview&&model)model.revision=result.revision;
        }
        return result;
      });
      operationQueue=operation.catch(()=>{});
      const result=await operation;
      reply({result: data.artifacts === true ? {result: result.result, artifacts: result.artifacts || []} : result.result});
    }
    if (data.type === "inputs"){
      const query = new URLSearchParams({offset:data.offset, limit:data.limit, query:data.query});
      if (preview) query.set("preview", preview);
      const result = await api(route(active,"inputs") + "?" + query);
      if (frame === projectFrame) reply({result});
      return;
    }
    if (data.type === "input"){
      const input = /^(?:inputs\/)?([0-9]+)$/.exec(data.input);
      if (!input) throw Error("Use an attachment ID or a path from the attachment list.");
      const url = "/api/"+route(active,"inputs/"+input[1]);
      if (data.rows !== undefined) {
        const {start_line = 1, line_count = 1, sheet} = data.rows;
        const query = new URLSearchParams({view:"rows", start_line, line_count});
        if (preview) query.set("preview", preview);
        if (sheet !== undefined) query.set("sheet", sheet);
        const response = await fetch(url + "?" + query);
        const result = await response.json();
        if (!response.ok) throw Error(result.error || "Could not open the source rows.");
        if (frame === projectFrame) reply({result});
        return;
      }
      const result = await fetch(preview ? url + "?preview=" + encodeURIComponent(preview) : url);
      if (!result.ok) throw Error("Image not found.");
      const blob = await result.blob();
      const reader = new FileReader();
      reader.onload = () => reply({result:reader.result});
      reader.onerror = () => reply({error:"Could not read the image."});
      reader.readAsDataURL(blob);
    }
    if (data.type === "download"){
      let name, blob;
      if (data.artifact){
        const {path, preview:scope} = data.artifact;
        const input = typeof path === "string" && /^inputs\/([0-9]+)$/.exec(path);
        if (input && scope === undefined) {
          const query = new URLSearchParams({download:"1"});
          if (preview) query.set("preview", preview);
          const response = await fetch("/api/" + route(active, "inputs/" + input[1]) + "?" + query);
          if (!response.ok) throw Error("Attachment not found.");
          const disposition = response.headers.get("Content-Disposition") || "";
          const prefix = "attachment; filename*=UTF-8''";
          if (!disposition.startsWith(prefix)) throw Error("Missing attachment file name.");
          name = decodeURIComponent(disposition.slice(prefix.length));
          blob = await response.blob();
        } else {
          const match = typeof path === "string" && /^artifacts\/([a-f0-9]{32}-([^/\\]+))$/.exec(path);
          if (!match || (scope !== undefined && (!preview || scope !== preview))) throw Error("Invalid file reference.");
          name = match[2];
          const url = "/api/" + route(active, "artifacts/" + encodeURIComponent(match[1]));
          let response = await fetch(preview ? url + "?preview=" + encodeURIComponent(preview) : url);
          if (preview && scope === undefined && response.status === 404) response = await fetch(url);
          if (!response.ok) throw Error("Artifact not found.");
          blob = await response.blob();
        }
      } else {
        const {content, mime} = data;
        name = data.name;
        if (typeof name !== "string" || !name || !(typeof content === "string" || content instanceof Blob
          || content instanceof ArrayBuffer || ArrayBuffer.isView(content))) throw Error("Provide a file name and content.");
        blob = content instanceof Blob ? content : new Blob([content], {type:mime});
      }
      if (frame !== projectFrame) throw Error("The workspace view changed.");
      downloadBlob(name, blob);
      reply({result:true});
    }
  } catch(error) {
    if (frame===projectFrame) reply({error:error.message});
  }
});

function askProjectToTeach(frame, command){
  return new Promise(resolve=>{
    const timer=setTimeout(()=>{projectTeaching.delete(command.id);resolve({error:"The page did not respond."});},4000);
    projectTeaching.set(command.id,value=>{clearTimeout(timer);projectTeaching.delete(command.id);resolve(value);});
    frame.contentWindow.postMessage({ergon:true,type:"teach",command},"*");
  });
}

async function teachProject(command){
  const frame = projectFrame;
  if (!frame || command.view !== projectView || !projectElements.has(command.element)) {
    return {error:"The view changed. Observe it again."};
  }
  const reveal=await askProjectToTeach(frame,{...command,operation:"reveal",text:null});
  if(reveal.error)return reveal;
  if(frame!==projectFrame || command.view!==projectView)return {error:"The view changed. Observe it again."};
  const rect=projectRect(reveal.bounds);
  const x=rect.left+rect.width/2,y=rect.top+rect.height/2;
  if(document.elementFromPoint(x,y)!==frame)return {error:"The field or control is outside the visible work area or covered by another panel."};
  if(command.operation==="highlight"){
    const outline=node("span","","annotation-frame teaching-frame");
    document.body.append(outline);
    drawFrame(outline,rect);
    setTimeout(()=>outline.remove(),2200);
    return {shown:true};
  }
  const cursor=by("teaching-pointer");
  if(cursor.hidden){cursor.style.translate="";cursor.hidden=false;cursor.getBoundingClientRect();}
  cursor.style.translate=x+"px "+y+"px";
  const token=cursor.dataset.command=command.id;
  await waitForPaint(510);
  try{
    if(frame!==projectFrame || command.view!==projectView)return {error:"The view changed. Observe it again."};
    if(command.operation==="move")return {shown:true};
    if(command.operation==="click" || command.operation==="fill"){
      const result=await askProjectToTeach(frame,command);
      if(result.shown){
        const wave=rippleAt(rect,"teaching-ripple");
        setTimeout(()=>wave.remove(),630);
        await publishUi();
      }
      return result;
    }
  }finally{
    setTimeout(()=>{if(cursor.dataset.command===token)cursor.hidden=true;},1800);
  }
}
