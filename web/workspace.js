"use strict";
const by=id=>document.getElementById(id);
let active=location.hash.slice(1), model;
let previewId=new URLSearchParams(location.search).get("preview");
function node(tag,text="",cls=""){
  const el=document.createElement(tag);el.textContent=text;if(cls)el.className=cls;return el;
}
function button(label,handler){
  const el=node("button",label);el.type="button";
  let pending=false;
  el.onclick=async()=>{
    if(pending)return;
    pending=true;el.setAttribute("aria-busy","true");
    try{await handler();}catch(error){
      if(el.closest("#assistant-panel"))setAssistantReply(active,error.message);
      else notice(error.message);
    }finally{pending=false;el.removeAttribute("aria-busy");}
  };
  return el;
}
const notice=text=>{by("notice").textContent=text;};
async function api(path,payload){
  const headers={"X-Ergon-Tab":uiTab};
  const r=await fetch("/api/"+path,payload===undefined?{headers}:{method:"POST",headers:{...headers,"Content-Type":"application/json"},body:JSON.stringify(payload)});
  const value=await r.json();if(!r.ok)throw Error(value.error);return value;
}
const route=(id,path="")=>"workspaces/"+(id||"home")+(path?"/"+path:"");
function dialog(title){
  const body=by("body");body.replaceChildren(node("h2",title));
  if(!by("dialog").open)by("dialog").showModal();
  scheduleUi();return body;
}
function field(form,label,type,key,options=[]){
  const wrap=node("label",label),input=node(type==="select"?"select":type==="textarea"?"textarea":"input");
  if(type==="select") for(const item of options){
    const {label,value}=typeof item==="object" && item!==null ? item : {label:item,value:item};
    input.append(new Option(String(label),String(value)));
  }
  else if(type!=="textarea")input.type=type;
  if(type==="number")input.step="any";
  input.name=key;wrap.append(input);form.append(wrap);return input;
}
function submit(form,label,fn){
  const go=node("button",label,"primary");form.append(go);
  form.onsubmit=async event=>{event.preventDefault();go.disabled=true;try{await fn();}catch(error){form.querySelector(".form-error")?.remove();form.append(node("p",error.message,"form-error"));}finally{go.disabled=false;}};
  return go;
}
async function choose(id){
  if (id === active) return;
  unmountProject();
  const address = new URL(location.href);
  if(previewId || address.searchParams.has("project")){
    previewId=null;
    address.searchParams.delete("preview");
    address.searchParams.delete("project");
    history.replaceState(null,"",address);
  }
  switchComposerContext(id);
  if(!id){
    await api("home/reset",{});
    assistantCards.delete("");
    assistantReplies.delete("");
    chosenFiles.delete("");
    composerDrafts.delete("");
    by("assistant-prompt").value="";
  }
  active = id; model = null;
  location.hash = id;
  notice("");
  await refresh();
  await restoreRecentWork();
}
async function refresh(){
  const list = await api("workspaces");
  let current = list.find(item=>item.id===active);
  if(active && !list.some(item => item.id === active)) {
    unmountProject();
    active = ""; model = null; location.hash = "";
  }
  by("picker").textContent=current?.title||"Workspaces";
  by("picker").hidden=!active;
  renderWorkspaceList(list);
  by("home").hidden = Boolean(active);
  by("workspace").hidden = !active;
  by("export").hidden = !active;
  by("versions").hidden = !active;
  by("restore").hidden = true;
  if (!active) {
    model = null;
    scheduleUi();
    return;
  }
  await refreshView();
}
async function refreshView(){
  const id=active, preview=previewId;
  const query=preview?"?"+new URLSearchParams({preview}):"";
  const current=await api(route(id,"view")+query);
  if(active!==id||previewId!==preview)return;
  model=current;
  by("restore").hidden=!model.rollback_available;
  if(model.site)mountProject(model.site,model.revision);
  else{
    unmountProject();
    const message=model.workspace.active
      ?"Ask the assistant to update this workspace so it can open here."
      :"Describe your work to the assistant or import a workspace.";
    by("content").replaceChildren(node("p",message,"workspace-empty"));
  }
  renderAnnotationMarkers();
  scheduleUi();
}
by("picker").onclick = ()=>choose("").catch(error=>notice(error.message));
function workspaceDate(value){
  return value?new Intl.DateTimeFormat(undefined,{dateStyle:"medium",timeStyle:"short"}).format(new Date(value*1000)):"";
}
function renderWorkspaceList(list){
  const pane=by("workspace-list");
  pane.hidden=!list.length;
  by("start-guide").hidden=Boolean(list.length);
  pane.replaceChildren(...list.map(item=>{
    const row=node("article","","workspace-row");
    const open=button(item.title,()=>choose(item.id));
    open.className="workspace-link";
    const time=node("time",workspaceDate(item.updated_at));
    if(item.updated_at)time.dateTime=new Date(item.updated_at*1000).toISOString();
    const menu=node("details","","workspace-menu");
    const toggle=node("summary","⋯");
    toggle.setAttribute("aria-label","Manage "+item.title);
    menu.append(toggle,button("Rename",()=>manageWorkspace(item,"rename")),
                button("Export",async()=>{await choose(item.id);by("export").click();}),
                button("Delete",()=>manageWorkspace(item,"delete")));
    row.append(open,time,menu);
    return row;
  }));
}
async function manageWorkspace(item,operation){
  await choose(item.id);
  const rename=operation==="rename";
  const pane=dialog(rename?"Rename workspace":"Delete workspace");
  const form=node("form");
  if(!rename)pane.append(node("p","Delete “"+item.title+"” from this list?"));
  const name=rename?field(form,"Name","text","name"):null;
  if(name){name.value=item.title;name.required=true;}
  submit(form,rename?"Save name":"Delete workspace",async()=>{
    await api(route(item.id,operation),rename?{name:name.value}:{confirmed_name:item.title});
    by("dialog").close();
    if(rename)await refresh();else await choose("");
  });
  pane.append(form);
}
by("versions").onclick=async()=>{
  if(!active)return;
  const response=await api(route(active,"versions"));
  const pane=dialog("Version history");
  if(!response.versions.length)pane.append(node("p","No published versions yet."));
  for(const item of response.versions){
    const entry=node("details");
    let state=item.archived?"Archived":"Published";
    if(item.version===model?.workspace.active)state="Current";
    else if(item.version===model?.workspace.previous)state="Previous";
    entry.append(node("summary",state+" · "+workspaceDate(item.published_at)));
    for(const request of item.requests)entry.append(node("p",request.text,"text"));
    if(!item.requests.length)entry.append(node("p","Saved from the workspace."));
    pane.append(entry);
  }
};
function formValues(form, fields){
  const values=[];
  for(const {key,type} of fields){
    const input=form.elements[key];
    if(type==="select" ? !input.selectedOptions.length || input.selectedOptions[0].dataset.empty : !input.value.trim())continue;
    values.push([key,type==="number" ? input.valueAsNumber : input.value]);
  }
  return Object.fromEntries(values);
}
const safeRichText = {USE_PROFILES:{html:true},FORBID_TAGS:["style","form","iframe","input","button"],
  FORBID_ATTR:["style","id","name"],ALLOW_DATA_ATTR:false};
function renderMarkdown(element,text){
  element.innerHTML=DOMPurify.sanitize(marked.parse(text||""),safeRichText);
  if(active) for(const link of element.querySelectorAll('a[href^="#record="]')){
    const hash=link.getAttribute("href");
    if(validProjectHash(hash)&&new URLSearchParams(hash.slice(1)).get("record"))link.href=projectLink(hash);
  }
  return element;
}
function presentationBlock(data){
  const section=node("section","","presentation-block");
  if(data.kind==="markdown"){
    section.append(renderMarkdown(node("div","","markdown"),data.text));
  }else if(data.kind==="html"){
    const html=node("div","","markdown");
    html.innerHTML=DOMPurify.sanitize(data.html,safeRichText);
    section.append(html);
  }else if(data.kind==="image"){
    const image=node("img");
    image.src=data.src;image.alt=data.alt||"";
    section.append(image);
  }else if(data.kind==="attachment"){
    const link=node("a",data.title||"Download");
    link.href=data.src;link.download="";
    section.append(link);
  }else if(data.kind==="artifact"){
    const frame=node("iframe","","presentation-frame");
    frame.setAttribute("sandbox","allow-scripts allow-downloads");
    frame.src=data.src;frame.title=data.title||"Interactive result";
    section.append(frame);
  }else if(data.kind==="text"){
    section.append(node("div",data.text,"text"));
  }
  return section;
}
const composer=by("assistant-panel"), assistant=by("assistant");
const composerDrafts=new Map(),assistantReplies=new Map(),assistantCards=new Map(),workspaceNotes=new Map();
const chosenFiles=new Map();
let orbGesture, suppressOrbClick=0, orbTarget;
let pointing=false, editingNote=null, pointerTarget=null, pointerPoint;
const sentNotes=new Map();
function restorePointer(){
  pointing=false;
  pointerTarget=null;
  document.body.classList.remove("pointing");
  by("assistant-pointer").setAttribute("aria-pressed","false");
  pointerPoint=undefined;
  by("precision-hint").hidden=true;
  positionAnnotations();
}
function recordInteraction(event,target,point){
  api(route(active,"interaction"),{event,target,point}).catch(()=>{});
}
function noteList(){
  const list=by("assistant-annotations"),notes=workspaceNotes.get(active)||[];
  sessionStorage.setItem("ergon.notes."+(active||"home"),JSON.stringify(notes));
  list.hidden=!notes.length;
  list.replaceChildren(...notes.map(item=>{
    const chip=node("span",item.label,"annotation-chip");
    chip.append(button("×",()=>removeAnnotation(item.key)));
    return chip;
  }));
  renderAnnotationMarkers();
}
function removeAnnotation(key){
  if(editingNote?.key===key)closeAnnotation();
  workspaceNotes.set(active,(workspaceNotes.get(active)||[]).filter(item=>item.key!==key));
  noteList();
}
by("assistant-pointer").onclick=()=>{
  if(!active)return;
  if(pointing){restorePointer();return;}
  closeAnnotation();
  pointing=true;
  document.body.classList.add("pointing");
  by("assistant-pointer").setAttribute("aria-pressed","true");
  by("precision-hint").hidden=false;
  setComposer(false);
};
function annotationTarget(target){
  return semanticTarget(target);
}
function findAnchor(id){
  return projectElements.get(id)||semanticElements().find(anchor=>anchor.dataset.semantic===id);
}
function pointAt(anchor,event){
  if(!event.shiftKey)return undefined;
  const rect=anchor.getBoundingClientRect();
  const fraction=(value,size)=>Math.round(1000*Math.max(0,Math.min(1,value/size)))/10;
  return {x:fraction(event.clientX-rect.x,rect.width),y:fraction(event.clientY-rect.y,rect.height)};
}
function positionWithin(rect,point){
  if(!rect||!point)return rect;
  return {left:rect.left+rect.width*point.x/100-5,top:rect.top+rect.height*point.y/100-5,
    width:10,height:10,right:rect.left+rect.width*point.x/100+5,bottom:rect.top+rect.height*point.y/100+5};
}
function anchorRect(anchor){
  if(!anchor?.getClientRects().length)return null;
  const rect=anchor.getBoundingClientRect();
  return rect.bottom>0 && rect.top<innerHeight && rect.right>0 && rect.left<innerWidth ? rect : null;
}
function drawFrame(frame,rect){
  frame.hidden=!rect;
  if(!rect)return;
  Object.assign(frame.style,{left:rect.left-2+"px",top:rect.top-2+"px",
    width:rect.width+4+"px",height:rect.height+4+"px"});
}
function positionAnnotations(){
  for(const marker of by("workspace-annotation-layer").children){
    const item=(workspaceNotes.get(active)||[]).find(note=>note.key===marker.dataset.key);
    const rect=item&&positionWithin(anchorRect(findAnchor(item.element)),item.point);
    drawFrame(marker.firstElementChild,rect);
    const bubble=marker.lastElementChild;
    bubble.hidden=!rect;
    if(!rect)continue;
    bubble.style.left=Math.max(6,Math.min(innerWidth-bubble.offsetWidth-6,rect.right-7))+"px";
    bubble.style.top=Math.max(6,Math.min(innerHeight-bubble.offsetHeight-6,rect.top-10))+"px";
  }
  const editingRect=editingNote&&positionWithin(anchorRect(findAnchor(editingNote.element)),editingNote.point);
  drawFrame(by("workspace-annotation-hover"),positionWithin(anchorRect(orbTarget||pointerTarget),pointerPoint)||editingRect);
  const editor=by("assistant-annotation-editor");
  if(editingNote){
    editor.hidden=!editingRect;
    if(editingRect){
      editor.style.left=Math.max(8,Math.min(innerWidth-editor.offsetWidth-8,editingRect.left))+"px";
      editor.style.top=(editingRect.bottom+editor.offsetHeight+12<innerHeight
        ? editingRect.bottom+6 : Math.max(8,editingRect.top-editor.offsetHeight-6))+"px";
    }
  }
}
function renderAnnotationMarkers(){
  const layer=by("workspace-annotation-layer");
  layer.replaceChildren(...(workspaceNotes.get(active)||[]).map(item=>{
    const marker=node("div");
    marker.dataset.key=item.key;
    const bubble=button(item.comment,()=>{
      const anchor=findAnchor(item.element);
      if(anchor)annotateSelected(anchor,item.point);
    });
    bubble.className="annotation-bubble";
    marker.append(node("span","","annotation-frame"),bubble);
    return marker;
  }));
  positionAnnotations();
}
function closeAnnotation(){
  editingNote=null;
  by("assistant-annotation-editor").hidden=true;
  positionAnnotations();
}
function annotateSelected(selected,point){
  restorePointer();
  const {id:element,label,reference}=semantics.get(selected);
  const key=JSON.stringify([element,point]);
  const notes=workspaceNotes.get(active)||[];
  const existing=notes.find(item=>item.key===key);
  if(!existing&&notes.length>=32){notice("You can send up to 32 annotations at a time.");return;}
  editingNote={key,element,label,reference,point};
  by("workspace-annotation-label").textContent=label;
  const field=by("workspace-annotation-note");
  field.value=existing?.comment||"";
  by("workspace-annotation-remove").hidden=!existing;
  positionAnnotations();
  field.focus({preventScroll:true});
}
by("workspace-annotation-done").onclick=()=>{
  if(!editingNote)return;
  const comment=by("workspace-annotation-note").value;
  if(!comment.trim()){closeAnnotation();return;}
  const notes=workspaceNotes.get(active)||[],item={...editingNote,comment};
  const index=notes.findIndex(note=>note.key===item.key);
  if(index>=0)notes[index]=item;else notes.push(item);
  workspaceNotes.set(active,notes);
  recordInteraction("annotate",item.element,item.point);
  closeAnnotation();noteList();
};
by("workspace-annotation-remove").onclick=()=>{if(editingNote)removeAnnotation(editingNote.key);};
by("workspace-annotation-note").onkeydown=event=>{
  if(event.key==="Escape"){event.preventDefault();closeAnnotation();assistant.focus();}
  if(event.key==="Enter"&&!event.shiftKey&&!event.isComposing){
    event.preventDefault();by("workspace-annotation-done").click();
  }
};
document.addEventListener("pointermove",event=>{
  if(!pointing)return;
  const next=hoveredTarget(event.clientX,event.clientY);
  pointerTarget=next;pointerPoint=next?pointAt(next,event):undefined;positionAnnotations();
});
document.addEventListener("click",event=>{
  if(!pointing)return;
  const selected=hoveredTarget(event.clientX,event.clientY);
  if(!selected)return;
  event.preventDefault();event.stopImmediatePropagation();annotateSelected(selected,pointAt(selected,event));
},true);
window.addEventListener("resize",positionAnnotations);
window.addEventListener("scroll",positionAnnotations,true);
function hoveredTarget(x,y){
  return document.elementsFromPoint(x,y).map(annotationTarget).find(Boolean) || projectTargetAt(x,y);
}
function setVoiceState(text){
  const status=by("assistant-voice");
  status.textContent=text;
  status.hidden=!text;
}
async function startVoice(gesture){
  gesture.mode="voice";
  assistant.classList.add("recording");
  setComposer(true);
  setVoiceState("Opening microphone");
  const finish=()=>{
    assistant.classList.remove("recording");
    setVoiceState("");
  };
  try{
    const stop=await recordVoice({
      onText(text){
        if(active!==gesture.workspace)return;
        const input=by("assistant-prompt");
        input.value+=(input.value?" ":"")+text;
      },
      onError(error){setAssistantReply(gesture.workspace,error.message);},
      onStop:finish
    },()=>orbGesture===gesture);
    if(stop&&orbGesture===gesture){gesture.stop=stop;setVoiceState("Listening");}
    else if(stop)stop();
    else finish();
  }catch(error){finish();setAssistantReply(gesture.workspace,error.message);}
}
assistant.addEventListener("pointerdown",event=>{
  if(event.button!==0||orbGesture)return;
  const gesture={id:event.pointerId,x:event.clientX,y:event.clientY,mode:"tap",workspace:active};
  orbGesture=gesture;
  assistant.setPointerCapture(event.pointerId);
  gesture.timer=setTimeout(()=>startVoice(gesture),420);
});
assistant.addEventListener("pointermove",event=>{
  const gesture=orbGesture;
  if(!gesture||gesture.id!==event.pointerId||gesture.mode==="voice"||!gesture.workspace)return;
  const dx=event.clientX-gesture.x,dy=event.clientY-gesture.y;
  if(gesture.mode==="tap"&&Math.hypot(dx,dy)<9)return;
  clearTimeout(gesture.timer);gesture.mode="drag";
  setComposer(false);
  assistant.classList.add("dragging");
  assistant.style.transform="translate("+dx+"px,"+dy+"px)";
  const next=hoveredTarget(event.clientX,event.clientY);
  orbTarget=next;
  pointerPoint=next?pointAt(next,event):undefined;
  by("precision-hint").hidden=false;
  positionAnnotations();
});
function finishOrbGesture(event){
  const gesture=orbGesture;
  if(!gesture||gesture.id!==event.pointerId)return;
  orbGesture=null;clearTimeout(gesture.timer);
  if(gesture.mode!=="tap")suppressOrbClick=Date.now()+350;
  const target=gesture.mode==="drag"&&event.type==="pointerup"?hoveredTarget(event.clientX,event.clientY):null;
  orbTarget=null;pointerPoint=undefined;
  by("precision-hint").hidden=true;
  positionAnnotations();
  assistant.style.transform="";
  assistant.classList.remove("dragging");
  if(target)annotateSelected(target,pointAt(target,event));
  if(gesture.stop){setVoiceState("Transcribing");gesture.stop();}
}
for(const type of ["pointerup","pointercancel","lostpointercapture"])assistant.addEventListener(type,finishOrbGesture);
function timestamp(seconds){
  const time=node("time");
  time.dateTime=new Date(seconds*1000).toISOString();
  time.textContent=new Date(seconds*1000).toLocaleString(undefined,{
    month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit",second:"2-digit",
  });
  return time;
}
function pretty(value){
  if(typeof value==="string"){
    try{return JSON.stringify(JSON.parse(value),null,2);}
    catch{return value;}
  }
  return JSON.stringify(value,null,2);
}
function assistantTurn(item,index,job,defaultOpen=false,open=defaultOpen,toolRunning=false){
  const entry=node("details","","assistant-turn");
  entry.dataset.index=String(index);
  entry.dataset.defaultOpen=String(defaultOpen);
  entry.open=open;
  const label=item.text || item.calls.map(call=>call.name).join(", ") || "Assistant";
  const summary=node("summary");
  summary.append(node("span",label,"turn-label"),timestamp(item.time));
  if(toolRunning)summary.append(spinner("Running tool"));
  entry.append(summary);
  function details(){
    if(!entry.open || entry.childElementCount>1)return;
    if(item.reason)entry.append(
      node("small","Notes","trace-label"),renderMarkdown(node("div","","markdown trace-detail"),item.reason));
    if(item.text)entry.append(renderMarkdown(node("div","","markdown trace-detail"),item.text));
    for(const call of item.calls){
      const tool=node("section","","assistant-tool");
      const heading=node("div","","trace-heading");
      heading.append(node("strong",call.name));
      if(call.time||call.started)heading.append(timestamp(call.time||call.started));
      tool.append(heading);
      const exchange=node("div","","assistant-exchange");
      const input=node("div"),output=node("div");
      input.append(node("small","Call"));
      output.append(node("small","Result"));
      let full;
      function expand(container,key){
        const row=node("details");
        row.append(node("summary","Show full details"));
        row.addEventListener("toggle",async()=>{
          if(!row.open||row.childElementCount>1)return;
          try{
            full??=api(route(job.scope,"job/"+job.run+"/calls/"+encodeURIComponent(call.id)));
            row.append(node("pre",pretty((await full)[key])));
          }catch(error){
            full=null;row.append(node("p",error.message,"form-error"));
          }
        });
        container.append(row);
      }
      if(call.large_input)expand(input,"input");
      else input.append(node("pre",pretty(call.input)));
      if(call.result===null){
        if(job.status==="error")output.append(node("p",call.started?"Result not recorded":"Did not run"));
        else output.append(call.started?spinner("Running tool"):node("p","Waiting to run"));
      }
      else if(call.result.presentation)output.append(node("div",call.result.presentation.title));
      else if(call.large_output)expand(output,"result");
      else output.append(node("pre",pretty(call.result)));
      exchange.append(input,output);
      tool.append(exchange);entry.append(tool);
    }
  }
  if(entry.open)details();
  entry.addEventListener("toggle",details);
  return entry;
}
function spinner(label){
  const element=node("span","","assistant-turn-spinner");
  element.setAttribute("role","status");
  element.setAttribute("aria-label",label);
  return element;
}
function renderRound(container,job,preserve=false){
  const overrides=new Map();
  if(preserve && container.dataset.run===job?.run){
    for(const entry of container.querySelectorAll(":scope > .assistant-turn")){
      if(String(entry.open)!==entry.dataset.defaultOpen)overrides.set(entry.dataset.index,entry.open);
    }
  }
  container.dataset.run=job?.run||"";
  container.replaceChildren();
  if(!job)return;
  const running=["start","running"].includes(job.status);
  for(const [index,item] of job.turns.entries()){
    const last=index===job.turns.length-1;
    const defaultOpen=last&&!running;
    container.append(assistantTurn(item,index,job,defaultOpen,overrides.get(String(index)),
      last&&running&&job.activity==="tool"));
    for(const call of item.calls){
      if(call.result?.presentation)container.append(presentationCard(call.result.presentation,job));
    }
  }
  if(running&&job.activity!=="tool")container.append(spinner("Working"));
  if(job.result)container.append(node("p",job.result,"text form-error"));
}
function renderAssistantReply(){
  const job=assistantCards.get(active);
  const state=job?.pending?"waiting":job?.status==="start"?"running":job?.status;
  const badge=by("assistant-badge");
  badge.hidden=!["running","waiting","complete","error"].includes(state);
  badge.dataset.state=state||"";
  badge.textContent={waiting:"!",complete:"✓",error:"×"}[state]||"";
  assistant.setAttribute("aria-label","Ergon assistant"+({
    waiting:", waiting for a reply",complete:", complete",running:", working",error:", error",
  }[state]||""));
  const reply=assistantReplies.get(active)||"";
  by("assistant-error").textContent=reply;
  by("assistant-error").hidden=!reply;
  const current=job?.run===hiddenRuns.get(active)?null:job;
  const request=by("assistant-request");
  request.textContent=current?.request||"";
  if(current?.time)request.append(timestamp(current.time));
  request.hidden=!current;
  renderRound(by("assistant-turns"),current,true);
}

function presentationCard(card,job){
  const panel=node("section","","assistant-card");
  const pending=job.pending===card.id;
  panel.append(node("h2",card.title),...(card.blocks||[]).map(presentationBlock));
  if(pending)panel.append(node("small","Waiting for a reply","card-waiting"));
  const controls=node("div","","detail-actions");
  async function send(payload,prompt){
    if(!pending){
      await sendPrompt(prompt);
      return;
    }
    const response=await api(route(job.scope,"answer"),{run:job.run,card:card.id,...payload});
    if(response.deleted){
      await choose("");
      return;
    }
    job.pending=null;job.status="running";
    assistantCards.set(job.scope,job);
    hiddenRuns.delete(job.scope);
    if(active===job.scope)renderAssistantReply();
    ensureWatch(job.scope,job.run);
  }
  for(const [choice,item] of (card.actions||[]).entries()){
    const fields=item.fields||[];
    if(fields.length){
      const form=node("form");
      for(const {key,label,type,options,required} of fields){
        const input=field(form,label,type,key,options);
        const hasEmpty=type==="select" && Array.from(input.options).some(option=>option.value==="");
        input.required=Boolean(required && !hasEmpty);
        if(type==="select" && !required && !hasEmpty){
          const empty=new Option("Select…","");
          empty.dataset.empty="true";
          input.prepend(empty);
          input.value="";
        }
      }
      submit(form,item.label,()=>{
        const values=formValues(form,fields);
        const prompt=Object.keys(values).length ? item.prompt+"\n"+JSON.stringify(values) : item.prompt;
        return send({choice,action_id:item.id,values},prompt);
      });
      for(const control of form.elements)control.disabled=Boolean(card.wait&&!pending);
      controls.append(form);
    }else{
      const control=button(item.label,()=>send({choice,action_id:item.id},item.prompt));
      control.disabled=Boolean(card.wait&&!pending);controls.append(control);
    }
  }
  if(pending&&card.allow_text){
    const form=node("form"),input=field(form,"Your reply","text","answer");
    input.required=true;submit(form,"Send",()=>send({text:input.value}));
    controls.append(form);
  }
  if(controls.childNodes.length)panel.append(controls);
  return panel;
}

function setAssistantReply(id,text){
  assistantReplies.set(id,text);
  if(active===id)renderAssistantReply();
}
function loadNotes(id){
  if(!workspaceNotes.has(id)) {
    const saved=sessionStorage.getItem("ergon.notes."+(id||"home"));
    if(saved)workspaceNotes.set(id,JSON.parse(saved));
  }
}
function switchComposerContext(next){
  if(next===active)return;
  restorePointer();setComposer(false);closeAnnotation();
  by("workspace-annotation-layer").replaceChildren();
  by("assistant-recent").open=false;
  by("assistant-history").replaceChildren();
  const input=by("assistant-prompt");
  composerDrafts.set(active,input.value);
  input.value=composerDrafts.get(next)||"";
  loadNotes(next);
}
function setComposer(open){
  composer.hidden=!open;
  assistant.setAttribute("aria-expanded",String(open));
  document.body.classList.toggle("assistant-open",open);
  if(open){
    renderAssistantReply();updateFiles();noteList();
    by("assistant-pointer").hidden=!active;
    by("assistant-prompt").focus();
    if(by("assistant-recent").open)renderHistory();
  }else{
    const job=assistantCards.get(active);
    if(job?.status==="complete"||job?.status==="error")hiddenRuns.set(active,job.run);
    by("assistant-recent").open=false;
  }
}
assistant.onclick=()=>{if(Date.now()>=suppressOrbClick)setComposer(composer.hidden);};
by("assistant-expand").onclick=()=>{
  const full=composer.classList.toggle("assistant-full");
  by("assistant-expand").setAttribute("aria-pressed",String(full));
};
by("assistant-compact").onclick=async()=>{
  const id=active,control=by("assistant-compact");
  control.disabled=true;
  try{
    const row=await api(route(id,"compact"),{});
    if(active!==id)return;
    if(row.summary){
      by("assistant-recent").open=true;
      const history=await renderHistory();
      if(history?.firstElementChild)history.firstElementChild.open=true;
    }else setAssistantReply(id,"There is no earlier conversation to compact yet.");
  }catch(error){setAssistantReply(id,error.message);}
  finally{control.disabled=false;}
};
composer.addEventListener("keydown",event=>{
  if(event.key==="Escape"){restorePointer();setComposer(false);assistant.focus();}
});
by("assistant-prompt").addEventListener("keydown",event=>{
  if(event.key==="Enter"&&!event.shiftKey&&!event.isComposing){
    event.preventDefault();
    by("assistant-form").requestSubmit();
  }
});
composer.addEventListener("pointerdown",event=>{
  if(composer.classList.contains("assistant-full")||event.button!==0)return;
  const rect=composer.getBoundingClientRect();
  if(Math.abs(event.clientX-rect.left)>13||Math.abs(event.clientY-rect.top)>13)return;
  event.preventDefault();
  composer.setPointerCapture(event.pointerId);
  function resize(move){
    composer.style.setProperty("--panel-width",Math.max(290,rect.right-move.clientX)+"px");
    composer.style.setProperty("--panel-height",Math.max(220,rect.bottom-move.clientY)+"px");
  }
  composer.addEventListener("pointermove",resize);
  composer.addEventListener("lostpointercapture",()=>composer.removeEventListener("pointermove",resize),{once:true});
});
function updateFiles(){
  const files=chosenFiles.get(active)||[],output=by("assistant-file-list");
  output.replaceChildren(...files.map((file,index)=>{
    const chip=node("span",file.name,"annotation-chip");
    const remove=button("×",()=>{
      chosenFiles.set(active,files.filter((_,position)=>position!==index));updateFiles();
    });
    remove.setAttribute("aria-label","Remove "+file.name);chip.append(remove);return chip;
  }));
  output.hidden=!files.length;
  by("assistant-files-text").textContent=files.length?"Attached "+files.length+" files":"Attach files";
}
function addFiles(files){
  const current=chosenFiles.get(active)||[];
  if(current.length+files.length>12){setAssistantReply(active,"Attach up to 12 files at a time.");return;}
  chosenFiles.set(active,[...current,...files]);
  updateFiles();
}
by("assistant-files").onchange=event=>{
  addFiles([...event.target.files]);event.target.value="";
};
composer.addEventListener("dragover",event=>{if(event.dataTransfer.types.includes("Files"))event.preventDefault();});
composer.addEventListener("drop",event=>{
  if(!event.dataTransfer.files.length)return;
  event.preventDefault();addFiles([...event.dataTransfer.files]);
});
composer.addEventListener("paste",event=>{
  if(!event.clipboardData.files.length)return;
  event.preventDefault();addFiles([...event.clipboardData.files]);
});
function encodeFile(file){
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();
    reader.onload=()=>resolve({name:file.name,base64:reader.result.split(",")[1]});
    reader.onerror=reject;
    reader.readAsDataURL(file);
  });
}
const watching=new Map(),hiddenRuns=new Map();
async function restoreRecentWork(){
  const id=active;
  loadNotes(id);
  const current=await api(route(id,"current"));
  if(active!==id)return;
  if(current.id)ensureWatch(id,current.id);
  renderAssistantReply();
}
function ensureWatch(id,run){
  if(watching.has(id))return;
  watching.set(id,run);
  watchRun(id,run).catch(error=>setAssistantReply(id,error.message)).finally(async()=>{
    watching.delete(id);
    try{
      const next=await api(route(id,"current"));
      if(next.id && next.id!==run)ensureWatch(id,next.id);
      else if(next.id && assistantCards.get(id)?.status==="running")ensureWatch(id,next.id);
    }catch(error){setAssistantReply(id,error.message);}
  });
}
async function watchRun(id,run){
  while(true){
    const previous=assistantCards.get(id);
    const after=previous?.run===run&&previous.sequence!=null ? "?after="+previous.sequence : "";
    const update=await api(route(id,"job/"+run+after));
    const job=update.same?previous:{...update,scope:id,run};
    if(!update.same){
      assistantCards.set(id,job);
      const editing=active===id&&document.activeElement?.closest(".assistant-card");
      if(active===id&&!editing)renderAssistantReply();
    }
    if(job.status==="running"||job.status==="start"){
      if(active===id)await pollUi().catch(()=>{});
      await new Promise(resolve=>setTimeout(resolve,430));continue;
    }
    if(job.status==="complete"&&sentNotes.has(run)){
      const submitted=sentNotes.get(run);
      const remaining=(workspaceNotes.get(id)||[]).filter(item=>!submitted.includes(item));
      workspaceNotes.set(id,remaining);sentNotes.delete(run);
      sessionStorage.setItem("ergon.notes."+(id||"home"),JSON.stringify(remaining));
      if(active===id)noteList();
    }
    if(sentNotes.has(run)&&job.status==="error")sentNotes.delete(run);
    if(id==="" && active===id && job.workspace && job.status==="complete"){
      const open=!composer.hidden;
      await choose(job.workspace);
      if(job.workspace_round)ensureWatch(job.workspace,job.workspace_round);
      if(open){
        setComposer(true);
      }
      return;
    }
    if(id && active===id && job.workspace==="" && job.status==="complete"){
      await choose("");
      return;
    }
    if(active===id){
      if(job.status==="complete")await refresh();
      if(by("assistant-recent").open)await renderHistory();
    }
    return;
  }
}
async function sendPrompt(prompt,reference,fromComposer=false){
  const id=active, notes=fromComposer?workspaceNotes.get(id)||[]:[], job=assistantCards.get(id);
  if(fromComposer&&reference===undefined)reference=assistantReferences.get(id);
  const files=fromComposer?await Promise.all((chosenFiles.get(id)||[]).map(encodeFile)):[];
  if(active===id)await publishUi();
  const waiting=job?.cards?.find(card=>card.id===job.pending);
  if(fromComposer&&waiting&&!waiting.confirmation){
    await api(route(id,"answer"),{run:job.run,card:waiting.id,text:prompt,files});
    job.pending=null;job.status="running";hiddenRuns.delete(id);
    ensureWatch(id,job.run);
  }else{
    const annotations=notes.map(({element,label,comment,point,reference})=>({element,label,comment,point,reference}));
    if(reference!==undefined)annotations.push({element:"action",label:"Workspace action",comment:prompt,reference});
    const run=await api("messages",{workspace:id||null,prompt,files,annotations,tab:uiTab});
    if(notes.length)sentNotes.set(run.id,[...notes]);
    if(!watching.has(id)){
      if(!job?.pending)assistantCards.set(id,{scope:id,run:run.id,status:"start",request:prompt,turns:[],cards:[]});
      const current=await api(route(id,"current"));
      if(current.id)ensureWatch(id,current.id);
      else ensureWatch(id,run.id);
    }
  }
  if(fromComposer&&active===id){
    chosenFiles.delete(id);assistantReferences.delete(id);by("assistant-prompt").value="";updateFiles();
  }
  assistantReplies.delete(id);
  if(active===id)setComposer(true);
}
by("assistant-form").onsubmit=async event=>{
  event.preventDefault();
  const send=by("assistant-submit");
  if(send.disabled)return;
  const input=by("assistant-prompt").value;
  const prompt=input.trim()?input:(workspaceNotes.get(active)||[]).length?"Please review these notes on the interface.":
    (chosenFiles.get(active)||[]).length?"Please look at these files.":"";
  if(!prompt)return;
  send.disabled=true;
  try{await sendPrompt(prompt,undefined,true);}
  catch(error){setAssistantReply(active,error.message);}
  finally{send.disabled=false;}
};
async function renderHistory(){
  const id=active;
  const container=by("assistant-history");
  try{
    const entries=await api(route(id,"history"));
    if(active!==id)return;
    const existing=new Map([...container.children].map(row=>[row.dataset.key,row]));
    if(!entries.length){container.replaceChildren(node("p","No recent work"));return container;}
    const rendered=entries.reverse().map(item=>{
      const key=item.id||"compact/"+item.time;
      const old=existing.get(key);
      if(old?.dataset.status===(item.status||""))return old;
      const row=node("details","","assistant-round");
      row.dataset.key=key;row.dataset.status=item.status||"";
      const summary=node("summary");
      summary.append(node("span",item.kind==="compact"?"Compact":item.request,"turn-label"),timestamp(item.time));
      row.append(summary);
      if(item.kind==="compact"){
        row.append(renderMarkdown(node("div","","markdown trace-detail"),item.summary));return row;
      }
      row.addEventListener("toggle",async()=>{
        if(!row.open||row.dataset.loaded||row.dataset.loading)return;
        row.dataset.loading="true";
        try{
          const job=await api(route(id,"job/"+item.id));
          if(active!==id)return;
          const turns=node("div");renderRound(turns,{...job,scope:id,run:item.id});row.append(turns);
          row.dataset.loaded="true";
        }catch(error){row.append(node("p",error.message,"form-error"));}
        finally{delete row.dataset.loading;}
      });
      if(old?.open)row.open=true;
      return row;
    });
    container.replaceChildren(...rendered);
    return container;
  }catch(error){
    if(active===id)container.replaceChildren(node("p",error.message,"form-error"));
  }
}
by("assistant-recent").addEventListener("toggle",()=>{if(by("assistant-recent").open)renderHistory();});
by("restore").onclick=async()=>{
  try{await api(route(active,"rollback"),{active:model.workspace.active});await refresh();notice("Restored the previous version.");}
  catch(error){notice(error.message);}
};
function packageItems(form,entries,initial){
  return entries.map(item=>{
    const option=field(form,item.label,"checkbox","item");
    option.value=item.id;option.checked=initial(item);
    option.closest("label").className="package-item";
    return option;
  });
}
function showManifest(container,manifest){
  const groups={workspace:"Workspace",skill:"Skill",tool:"Tool"};
  const list=node("ul","","package-list");
  for(const item of manifest.items){
    const line=node("li",groups[item.type]+" · "+item.label);
    const files=node("details");
    files.append(node("summary",item.files.length+" project files"),node("pre",item.files.join("\n")));
    if(item.external.length)files.append(node("p","Dependencies"),node("pre",item.external.join("\n")));
    line.append(files);list.append(line);
  }
  const info=node("div");
  for(const [path,label] of [["data.json","Business data"],["inputs.json","Source attachments"],
    ["trajectories/session.jsonl","Conversation history"],["trajectories/workspace.jsonl","Activity log"]]){
    if(manifest.included.includes(path))info.append(node("span",label+"　"));
  }
  container.append(list,info);
}
function downloadBlob(name,blob){
  const url=URL.createObjectURL(blob);
  const link=node("a");link.href=url;link.download=name;
  document.body.append(link);link.click();link.remove();
  setTimeout(()=>URL.revokeObjectURL(url),1000);
}
function downloadPackage(name,payload){
  const bytes=Uint8Array.from(atob(payload),char=>char.charCodeAt(0));
  downloadBlob(name,new Blob([bytes],{type:"application/zip"}));
}
by("export").onclick=async()=>{
  const id=active,out=dialog("Export workspace package");
  try{
    const entries=await api(route(id,"exports"));
    if(active!==id)return;
    const form=node("form");out.append(form);
    const choices=packageItems(form,entries,item=>item.type==="workspace");
    const snapshots=node("div");
    const includes=[["data","Business data and deliverables"],["inputs","Source attachments"],["history","Conversation and activity history"]].map(([key,label])=>{
      const option=field(snapshots,label,"checkbox","include");
      option.value=key; option.closest("label").className="package-item";return option;
    });
    form.append(snapshots);
    form.onchange=()=>{snapshots.hidden=!choices[0].checked;};
    submit(form,"Review contents",async()=>{
      const payload=await api(route(id,"export"),{selected:choices.filter(item=>item.checked).map(item=>item.value),
        include:snapshots.hidden?[]:includes.filter(item=>item.checked).map(item=>item.value)});
      const details=dialog("Package contents");
      showManifest(details,payload.manifest);
      details.append(button("Download",()=>downloadPackage(payload.manifest.title.replace(/[\\/:*?"<>|]/g,"-")+".ergon",payload.package)));
    });
  }catch(error){out.append(node("p",error.message,"form-error"));}
};
by("import").onclick=()=>{
  const form=node("form");dialog("Import workspace package").append(form);
  const file=field(form,"Workspace package","file","package");file.accept=".ergon";
  const body=node("div");form.append(body);
  file.onchange=async()=>{
    body.replaceChildren();
    const selectedFile=file.files[0];
    if(!selectedFile)return;
    try{
      const response=await fetch("/api/import/inspect",{method:"POST",
        headers:{"Content-Type":"application/octet-stream"},body:selectedFile});
      const manifest=await response.json();
      if(!response.ok)throw Error(manifest.error);
      if(selectedFile!==file.files[0])return;
      showManifest(body,manifest);
      const choices=packageItems(body,manifest.items,item=>item.type==="workspace"||!manifest.items.some(entry=>entry.type==="workspace"));
      const merge=field(body,"Merge into the current draft","checkbox","merge");
      merge.closest("label").className="package-item";merge.disabled=!active;
      const title=field(body,"Name","text","title");title.value=manifest.title;
      merge.onchange=()=>{title.closest("label").hidden=merge.checked;};
      const conflicts=node("div");body.append(conflicts);
      let resolutions={};
      submit(form,"Import draft",async()=>{
        const files=choices.filter(option=>option.checked).map(option=>option.value);
        const pkg=(await encodeFile(selectedFile)).base64;
        const result=await api("import",{package:pkg,selected:files,title:title.value,target:merge.checked?active:"",
          resolution:Object.fromEntries(Object.entries(resolutions).map(([path,input])=>[path,input.value]))});
        if(result.conflicts){
          resolutions={};conflicts.replaceChildren(node("h3","Review conflicts"));
          for(const path of result.conflicts){
            const tool=path.startsWith("operation:");
            const input=field(conflicts,tool?"Tool · "+path.slice("operation:".length):path,"select","conflict");
            input.append(new Option(tool?"Keep current tool":"Keep draft file","existing"),
                         new Option(tool?"Use incoming tool":"Use incoming file","incoming"));
            resolutions[path]=input;
          }
          return;
        }
        by("dialog").close();
        if(result.id!==active)await choose(result.id);else await refresh();
        const importedOperation=files.some(id=>id.startsWith("operation:"));
        if(files.includes("workspace")||(result.active&&importedOperation)){
          const out=dialog("Draft imported");
          out.append(button("Publish",async()=>{
            await api(route(result.id,"publish"),{draft:result.draft});by("dialog").close();await refresh();
          }));
        }else notice("Draft imported");
      });
    }catch(error){body.append(node("p",error.message,"form-error"));}
  };
};
window.addEventListener("hashchange",()=>choose(location.hash.slice(1)).catch(error=>notice(error.message)));
by("dialog").addEventListener("close",scheduleUi);
describe(by("dialog").querySelector(".close"),"ergon/dialog/close","Close dialog","action",{
  teach:"navigation",activate:()=>by("dialog").close(),
});
describe(document.querySelector("header"),"ergon/topbar","Top bar","region");
describe(by("content"),"ergon/workspace","Workspace application","region");
for(const [id,label] of [["picker","Back to workspaces"],["import","Import"],["export","Export"],["restore","Restore previous version"]])
  describe(by(id),"ergon/"+id,label,"action");
refresh().then(restoreRecentWork).catch(error=>notice(error.message));
