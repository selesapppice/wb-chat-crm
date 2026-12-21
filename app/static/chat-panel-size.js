(() => {
  "use strict";
  const grid = document.querySelector(".chat-grid");
  const panel = document.getElementById("dialogPanel");
  if (!grid || !panel || document.getElementById("dialogPanelResizer")) return;

  const DEFAULT = 360, MIN = 320, MAX = 560, CONVERSATION_MIN = 320;
  const uid = document.querySelector("script[data-uid]")?.dataset.uid || "anonymous";
  const key = "wbcrm.dialog-panel-width.v1:" + uid;
  const desktop = window.matchMedia("(min-width: 761px)");
  const clamp = (value, min, max) => Math.round(Math.max(min, Math.min(max, value)));
  function storedWidth(value) {
    const number = Number(value);
    return value !== null && value !== "" && Number.isFinite(number) && number > 0
      ? clamp(number, MIN, MAX) : DEFAULT;
  }
  let preferred = DEFAULT, drag = null, pendingStorage = null;
  try { preferred = storedWidth(window.localStorage.getItem(key)); } catch { /* Storage may be disabled. */ }

  const handle = document.createElement("div");
  handle.id = "dialogPanelResizer";
  handle.className = "dialog-panel-resizer";
  handle.tabIndex = 0;
  handle.setAttribute("role", "separator");
  handle.setAttribute("aria-orientation", "vertical");
  handle.setAttribute("aria-label", "Ширина списка диалогов");
  handle.setAttribute("aria-controls", panel.id);
  handle.setAttribute("aria-describedby", "dialogPanelResizeHelp");
  handle.title = "Перетащите границу. Двойной щелчок — исходная ширина.";
  const help = document.createElement("span");
  help.id = "dialogPanelResizeHelp";
  help.className = "dialog-panel-resize-help";
  help.textContent = "Изменяйте ширину перетаскиванием или стрелками влево и вправо. Shift увеличивает шаг. Home — минимальная ширина, End — максимальная, Enter — исходная. Escape отменяет перетаскивание.";
  panel.after(handle, help);

  function limits() {
    const max = Math.min(MAX, Math.max(0, grid.clientWidth - CONVERSATION_MIN));
    return {min: Math.min(MIN, max), max};
  }
  function render() {
    handle.hidden = !desktop.matches || grid.clientWidth === 0;
    if (!desktop.matches || grid.clientWidth === 0) return;
    const {min, max} = limits();
    const width = clamp(preferred, min, max);
    grid.style.setProperty("--dialog-panel-width", width + "px");
    handle.setAttribute("aria-valuemin", String(min));
    handle.setAttribute("aria-valuemax", String(max));
    handle.setAttribute("aria-valuenow", String(width));
    handle.setAttribute("aria-valuetext", width + " пикселей");
  }
  function persist(reset = false) {
    try {
      if (reset) window.localStorage.removeItem(key);
      else window.localStorage.setItem(key, String(preferred));
    } catch { /* Keep the adjustment for this page when storage is unavailable. */ }
  }
  function finish(commit) {
    if (!drag) return;
    const previous = drag;
    drag = null;
    if (!commit) preferred = pendingStorage === null ? previous.preferred : pendingStorage;
    pendingStorage = null;
    document.documentElement.classList.remove("is-resizing-dialog-panel");
    if (handle.hasPointerCapture(previous.id)) handle.releasePointerCapture(previous.id);
    render();
    if (commit) persist();
  }
  function reset() {
    finish(false);
    preferred = DEFAULT;
    persist(true);
    render();
  }

  handle.addEventListener("pointerdown", event => {
    if (!desktop.matches || !event.isPrimary || event.button !== 0 || drag) return;
    event.preventDefault();
    handle.focus({preventScroll: true});
    drag = {id: event.pointerId, x: event.clientX, width: panel.getBoundingClientRect().width, preferred};
    handle.setPointerCapture(event.pointerId);
    document.documentElement.classList.add("is-resizing-dialog-panel");
  });
  handle.addEventListener("pointermove", event => {
    if (!drag || drag.id !== event.pointerId) return;
    const {min, max} = limits();
    preferred = clamp(drag.width + event.clientX - drag.x, min, max);
    render();
  });
  handle.addEventListener("pointerup", event => {
    if (drag?.id === event.pointerId) finish(true);
  });
  handle.addEventListener("pointercancel", () => finish(false));
  handle.addEventListener("lostpointercapture", () => finish(false));
  handle.addEventListener("dblclick", () => { if (desktop.matches) reset(); });
  handle.addEventListener("keydown", event => {
    if (!desktop.matches || event.ctrlKey || event.altKey || event.metaKey) return;
    if (event.key === "Escape" && drag) {
      event.preventDefault(); event.stopPropagation(); finish(false); return;
    }
    if (!["ArrowLeft", "ArrowRight", "Home", "End", "Enter"].includes(event.key)) return;
    event.preventDefault(); event.stopPropagation();
    if (event.key === "Enter") { reset(); return; }
    finish(false);
    const {min, max} = limits();
    const current = clamp(preferred, min, max), step = event.shiftKey ? 48 : 16;
    preferred = event.key === "Home" ? min : event.key === "End" ? max
      : clamp(current + (event.key === "ArrowLeft" ? -step : step), min, max);
    render(); persist();
  });
  desktop.addEventListener("change", () => { if (!desktop.matches) finish(false); render(); });
  window.addEventListener("resize", render);
  window.addEventListener("blur", () => finish(false));
  window.addEventListener("pagehide", () => finish(false));
  window.addEventListener("storage", event => {
    if (event.key !== key && event.key !== null) return;
    const updated = storedWidth(event.newValue);
    if (drag) { pendingStorage = updated; return; }
    preferred = updated; render();
  });
  if (window.ResizeObserver) new ResizeObserver(render).observe(grid);
  render();
})();
