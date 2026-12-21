"use strict";

(() => {
  const drawer = document.getElementById("orderDrawer");
  const report = document.getElementById("reportModal");
  const settings = document.getElementById("settingsModal");
  const consultant = document.getElementById("askProductModal");
  const overlays = [drawer, report, settings, consultant].filter(Boolean);
  const triggers = {orderDrawer: "orderButton", reportModal: "reportButton",
    settingsModal: "settingsButton", askProductModal: "askProductAI"};
  const shell = document.querySelector(".app-shell");
  const tabs = Array.from(drawer.querySelectorAll("[data-order-tab]"));
  const syncDetails = drawer.querySelector("#orderSyncDetails");
  const syncStatus = drawer.querySelector("#productApiState");
  let opener = null;
  let activeOverlay = null;
  let wasInert = false;

  new MutationObserver(() => {
    if (syncStatus.classList.contains("warning")) syncDetails.open = true;
  }).observe(syncStatus, {attributes:true, attributeFilter:["class"]});

  for (const tab of tabs) {
    const name = tab.dataset.orderTab;
    const panel = drawer.querySelector('[data-order-panel="' + name + '"]');
    tab.id = "order-tab-" + name;
    panel.id = "order-panel-" + name;
    tab.setAttribute("role", "tab");
    tab.setAttribute("aria-controls", panel.id);
    panel.setAttribute("role", "tabpanel");
    panel.setAttribute("aria-labelledby", tab.id);
    panel.tabIndex = 0;
  }

  function syncTabs() {
    for (const tab of tabs) tab.tabIndex = tab.getAttribute("aria-selected") === "true" ? 0 : -1;
  }
  syncTabs();
  new MutationObserver(syncTabs).observe(drawer.querySelector(".drawer-tabs"), {
    subtree: true, attributes: true, attributeFilter: ["aria-selected"],
  });

  // A transient notice from the previous screen must not sit over the
  // controls of a newly opened panel. Keep errors and any subsequent notice.
  function dismissPreviousNotice() {
    document.querySelector("#toast:not(.hidden):not(.error)")?.classList.add("hidden");
  }

  const picker = document.getElementById("cabinetChoice");
  if (picker) new MutationObserver(() => {
    if (!picker.hidden) dismissPreviousNotice();
  }).observe(picker, {attributes: true, attributeFilter: ["hidden"]});

  const visibility = new MutationObserver(() => {
    const visible = overlays.find(node => !node.classList.contains("hidden")) || null;
    if (visible === activeOverlay) return;
    if (visible) {
      if (!activeOverlay) {
        opener = document.activeElement;
        wasInert = shell.inert;
      }
      dismissPreviousNotice();
      activeOverlay = visible;
      shell.inert = true;
      visible.querySelector("[data-close]").focus({preventScroll:true});
    } else {
      shell.inert = wasInert;
      if (!document.querySelector('.backdrop:not(.hidden),dialog[open]')) {
        const fallback = triggers[activeOverlay.id];
        const target = opener && opener !== document.body && opener.getClientRects().length
          ? opener : document.getElementById(fallback);
        target?.focus({preventScroll:true});
      }
      activeOverlay = null;
      opener = null;
    }
  });

  for (const overlay of overlays) {
    visibility.observe(overlay, {attributes:true, attributeFilter:["class"]});
    overlay.addEventListener("keydown", event => {
      if (event.key !== "Tab") return;
      const candidates = overlay.querySelectorAll('button,a[href],input,select,textarea,summary,[tabindex]');
      const visible = [...candidates].filter(el => el.tabIndex >= 0 && !el.matches(":disabled") &&
        el.getClientRects().length && getComputedStyle(el).visibility === "visible");
      if (!visible.length) return;
      const first = visible[0], last = visible[visible.length - 1];
      if (event.shiftKey ? event.target !== first : event.target !== last) return;
      event.preventDefault();
      (event.shiftKey ? last : first).focus();
    });
  }

  drawer.addEventListener("keydown", event => {
    const position = tabs.indexOf(event.target);
    if (position === -1) return;
    const index = {ArrowLeft:(position + tabs.length - 1) % tabs.length, ArrowRight:(position + 1) % tabs.length,
      Home:0, End:tabs.length - 1}[event.key];
    if (index === undefined) return;
    event.preventDefault();
    tabs[index].click();
    tabs[index].focus();
  });
})();
