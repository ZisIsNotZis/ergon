/* Stable browser element identities shared by teaching and annotation. */
const uiTab = browserTab();
const semantics = new WeakMap();
const seenCommands = new Set();
let publishedView = "", snapshotTimer, uiPolling = false;

function browserTab() {
  const fresh = crypto.randomUUID().replaceAll("-", "");
  try {
    const reloading = performance.getEntriesByType("navigation")[0]?.type === "reload";
    const previous = reloading ? sessionStorage.getItem("ergon.tab") : null;
    const key = /^[a-f0-9]{32}$/.test(previous || "") ? previous : fresh;
    sessionStorage.setItem("ergon.tab", key);
    return key;
  } catch {
    return fresh;
  }
}

function describe(element, id, label, role, options = {}) {
  element.dataset.semantic = id;
  semantics.set(element, {id, label, role, ...options});
  return element;
}

function semanticTarget(target) {
  return target instanceof Element ? target.closest("[data-semantic]") : null;
}

function semanticElements() {
  const scope = by("dialog").open ? by("dialog") : document;
  return [...scope.querySelectorAll("[data-semantic]")].filter(element =>
    element.getClientRects().length && !element.closest("[hidden]"));
}

function semanticView() {
  if (projectFrame && projectView && !by("dialog").open) return projectView;
  return JSON.stringify([active, model?.workspace?.active, model?.revision,
    by("dialog").open ? by("dialog").dataset.view : null]);
}

async function publishUi() {
  const elements = semanticElements().map(element => {
    const {activate, ...description} = semantics.get(element);
    const rect = element.getBoundingClientRect();
    return {...description, visible: rect.bottom >= 0 && rect.top <= innerHeight};
  });
  if (projectFrame && !by("dialog").open) {
    elements.push(...Array.from(projectElements.values(), element => {
      const {bounds, ...description} = semantics.get(element);
      return description;
    }));
  }
  elements.sort((left, right) => Number(right.visible) - Number(left.visible));
  publishedView = semanticView();
  await api("ui/" + uiTab + "/snapshot", {workspace: active || "home", view: publishedView,
    elements: elements.slice(0, 3000),surface:previewId?"preview":"live"});
}

function scheduleUi() {
  clearTimeout(snapshotTimer);
  snapshotTimer = setTimeout(() => publishUi().catch(() => {}), 80);
}

function rippleAt(rect, className) {
  const marker = node("span", "", className);
  marker.style.left = rect.left + rect.width / 2 + "px";
  marker.style.top = rect.top + rect.height / 2 + "px";
  (by("dialog").open ? by("dialog") : document.body).append(marker);
  return marker;
}

function waitForPaint(ms) {
  return new Promise(resolve => setTimeout(resolve, matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : ms));
}

async function teachUi(command) {
  if (projectFrame && command.view === projectView && projectElements.has(command.element)) return teachProject(command);
  const target = semanticElements().find(element => element.dataset.semantic === command.element);
  if (command.view !== semanticView() || !target) return {error: "The view or element changed. Observe it again."};
  const info = semantics.get(target);
  target.scrollIntoView({block: "nearest", inline: "nearest", behavior: "instant"});
  const rect = target.getBoundingClientRect();
  if (command.operation === "highlight") {
    const frame = node("span", "", "annotation-frame teaching-frame");
    (by("dialog").open ? by("dialog") : document.body).append(frame);
    drawFrame(frame, rect);
    setTimeout(() => frame.remove(), 2200);
    return {shown: true};
  }
  const cursor = by("teaching-pointer");
  (by("dialog").open ? by("dialog") : document.body).append(cursor);
  if(cursor.hidden){cursor.style.translate="";cursor.hidden=false;cursor.getBoundingClientRect();}
  cursor.style.translate = (rect.left + rect.width / 2) + "px " + (rect.top + rect.height / 2) + "px";
  await waitForPaint(510);
  const token = cursor.dataset.command = command.id;
  setTimeout(() => { if (cursor.dataset.command === token) cursor.hidden = true; }, 1800);
  if (command.view !== semanticView() || !target.isConnected) {
    cursor.hidden = true;
    return {error: "The view changed. Observe it again."};
  }
  const activates=command.operation === "click" || command.operation === "fill";
  if (activates) {
    if (!info.teach || target.disabled) return {error: "This element is unavailable for demonstration."};
    const wave = rippleAt(rect, "teaching-ripple");
    setTimeout(() => wave.remove(), 630);
    if (info.teach === "input") {
      target.focus({preventScroll: true});
      if (command.operation === "fill") {
        target.value = command.text;
        target.dispatchEvent(new Event("input", {bubbles: true}));
      }
    } else {
      await info.activate();
    }
  }
  await publishUi();
  return activates ? {shown:true, view_changed:publishedView !== command.view} : {shown:true};
}

async function pollUi() {
  if (uiPolling) return;
  uiPolling = true;
  try {
    const commands = await api("ui/" + uiTab + "/commands");
    for (const command of commands) {
      if (seenCommands.has(command.id)) continue;
      if (seenCommands.size >= 100) seenCommands.delete(seenCommands.values().next().value);
      seenCommands.add(command.id);
      let result;
      try { result = await teachUi(command); }
      catch (error) { result = {error: error.message}; }
      await api("ui/" + uiTab + "/reply", {id: command.id, result});
    }
  } finally { uiPolling = false; }
}
