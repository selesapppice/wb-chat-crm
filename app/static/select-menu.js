// The original select owns the value, validation and change listeners.
// Only the open menu is drawn here, including selects created after navigation.
(() => {
  "use strict";
  let active;
  const eligible = el => el instanceof HTMLSelectElement && !el.multiple && el.size < 2
    && !el.matches(":disabled, #analyticsScopeWrap #accountSelect")
    && !matchMedia("(forced-colors: active)").matches;

  function open(field) {
    if (active) {
      const same = active.field === field;
      active.close(same);
      if (same) return;
    }
    const box = document.createElement("div");
    box.className = "crm-select-menu";
    box.id = "crm-select-menu";
    box.tabIndex = -1;
    box.setAttribute("role", "listbox");
    const label = field.labels?.[0];
    const caption = label && Array.from(label.childNodes)
      .filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent).join(" ").trim();
    if (field.hasAttribute("aria-labelledby")) box.setAttribute("aria-labelledby",field.getAttribute("aria-labelledby"));
    else box.setAttribute("aria-label", field.getAttribute("aria-label") || caption || field.title || "Выберите значение");

    const items = [];
    let lastGroup;
    for (const option of field.options) {
      const group = option.parentElement instanceof HTMLOptGroupElement ? option.parentElement : null;
      if (option.hidden || group?.hidden || option.style.display === "none") continue;
      if (group && group !== lastGroup) {
        const heading = document.createElement("div");
        heading.className = "crm-option-group";
        heading.textContent = group.label;
        box.append(heading);
      }
      lastGroup = group;
      const row = document.createElement("div");
      row.id = "crm-option-" + option.index;
      row.setAttribute("role", "option");
      row.setAttribute("aria-selected", String(option.selected));
      row.textContent = option.label;
      if (group) row.setAttribute("aria-label", group.label + ", " + option.label);
      if (option.matches(":disabled")) row.setAttribute("aria-disabled", "true");
      else items.push({row, option});
      box.append(row);
    }
    if (!box.childElementCount) return;

    const controller = new AbortController();
    const listen = (node, type, fn, capture = false) =>
      node.addEventListener(type, fn, {capture, signal:controller.signal});
    const attrs = ["aria-expanded", "aria-controls"].map(name => [name, field.getAttribute(name)]);
    const watcher = new MutationObserver(() => {
      if (!field.isConnected || !box.isConnected || !eligible(field) || !field.getClientRects().length ||
          items.some(({option}) => !field.contains(option))) close(false);
    });
    function close(restore = true) {
      if (active?.box !== box) return;
      active = null;
      controller.abort();
      watcher.disconnect();
      if (box.isConnected && field.isConnected && box.animate &&
          matchMedia("(prefers-reduced-motion: no-preference)").matches) {
        box.inert = true;
        box.removeAttribute("id");
        box.removeAttribute("role");
        box.querySelectorAll("[id]").forEach(row => row.removeAttribute("id"));
        const fade = box.animate([{opacity: getComputedStyle(box).opacity}, {opacity:0, translate:"0 -3px"}],
          {duration:100, easing:"ease-out", fill:"forwards"});
        fade.finished.then(() => box.remove(), () => box.remove());
      } else box.remove();
      for (const [name,value] of attrs) {
        if (value === null) field.removeAttribute(name);
        else field.setAttribute(name,value);
      }
      if (restore && field.isConnected) field.focus({preventScroll:true});
    }
    function commit(item) {
      const option = item?.option;
      if (!option || !field.contains(option) || option.matches(":disabled") || !eligible(field)) return;
      close();
      if (option.selected) return;
      field.selectedIndex = option.index;
      field.dispatchEvent(new Event("input", {bubbles:true}));
      field.dispatchEvent(new Event("change", {bubbles:true}));
    }
    let index = -1;
    function highlight(next) {
      if (!items.length) return;
      items[index]?.row.classList.remove("current");
      index = Math.max(0, Math.min(next, items.length - 1));
      const {row} = items[index];
      row.classList.add("current");
      box.setAttribute("aria-activedescendant", row.id);
      if (row.offsetTop < box.scrollTop) box.scrollTop = row.offsetTop;
      else if (row.offsetTop + row.offsetHeight > box.scrollTop + box.clientHeight)
        box.scrollTop = row.offsetTop + row.offsetHeight - box.clientHeight;
    }
    let prefix = "", stamp = 0;
    function handleKey(e) {
      if (e.isComposing || e.ctrlKey || e.metaKey) return;
      if (e.key === "Tab") { close(); return; }
      const key = e.key;
      if (key !== "Escape" && key !== "Enter" && key !== " " && key !== "F4" &&
          !["ArrowDown","ArrowUp","Home","End","PageUp","PageDown"].includes(key) && key.length !== 1) return;
      e.stopPropagation();
      e.preventDefault();
      if (key === "Escape" || key === "F4" || (e.altKey && key === "ArrowUp")) close();
      else if (key === "Enter" || key === " ") commit(items[index]);
      else if (key === "Home" || key === "End") highlight(key === "Home" ? 0 : items.length-1);
      else if (key.startsWith("Arrow")) highlight(index + (key === "ArrowDown" ? 1 : -1));
      else if (key.startsWith("Page")) highlight(index + (key === "PageDown" ? 6 : -6));
      else {
        const now = performance.now();
        prefix = (now - stamp < 700 ? prefix : "") + key.toLowerCase();
        stamp = now;
        const match = items.findIndex(({option}) => option.label.toLowerCase().startsWith(prefix));
        if (match >= 0) highlight(match);
      }
    }

    active = {field, box, close};
    field.setAttribute("aria-controls", box.id);
    field.setAttribute("aria-expanded", "true");
    if (box.showPopover) box.popover = "manual";
    const host = field.closest("dialog[open],.backdrop,.drawer-backdrop") || document.body;
    host.append(box);
    box.showPopover?.();
    const r = field.getBoundingClientRect();
    const edge = 8, gap = 5;
    const width = document.documentElement.clientWidth;
    const height = document.documentElement.clientHeight;
    const above = r.top - edge - gap, below = height - r.bottom - edge - gap;
    box.style.width = Math.min(width - 2*edge, Math.max(r.width, 220)) + "px";
    box.style.left = Math.max(edge,Math.min(width-edge-box.offsetWidth,r.left)) + "px";
    const up = box.offsetHeight > below && above > below;
    box.style.maxHeight = Math.min(336, Math.max(0,up ? above : below)) + "px";
    box.style.top = (up ? r.top - gap - box.offsetHeight : r.bottom + gap) + "px";
    highlight(items.findIndex(({option}) => option.selected));
    box.focus({preventScroll:true});

    listen(window, "keydown", handleKey, true);
    listen(box, "click", e => {
      e.stopPropagation();
      commit(items.find(({row}) => row === e.target));
    });
    listen(window, "pointerdown", e => {
      if (field !== e.target && !box.contains(e.target)) close(false);
    }, true);
    listen(window, "focusin", e => {
      if (e.target !== field && !box.contains(e.target)) close(false);
    }, true);
    listen(window, "resize", () => close());
    listen(window, "scroll", e => { if (!box.contains(e.target)) close(); }, true);
    listen(field, "change", () => close(false));
    listen(host, "close", () => close(false));
    watcher.observe(document.body, {subtree:true, childList:true});
    watcher.observe(field, {subtree:true, attributes:true, attributeFilter:["disabled","hidden","multiple","size"]});
  }

  window.addEventListener("mousedown", e => {
    if (e.button === 0 && eligible(e.target)) e.preventDefault();
  }, true);
  window.addEventListener("click", e => {
    if (!eligible(e.target) || e.defaultPrevented) return;
    e.preventDefault();
    open(e.target);
  }, true);
  window.addEventListener("keydown", e => {
    if (!eligible(e.target) || e.defaultPrevented || e.ctrlKey || e.metaKey || e.isComposing) return;
    if ([" ", "Enter", "F4"].includes(e.key) || (e.altKey && e.key === "ArrowDown")) {
      e.preventDefault();
      e.stopPropagation();
      open(e.target);
    }
  }, true);
})();
