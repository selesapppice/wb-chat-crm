// The inbox and the workspace keep their own state. The embedded view mounts
// only the existing settings UI. It never navigates the outer page to chats.
(() => {
  const panel = document.getElementById("workspaceSettings");
  if (!panel) return;
  const box = panel.querySelector("[data-settings-host]");
  const status = panel.querySelector("[role=status]");
  const cancel = panel.querySelector("button");
  const scope = document.documentElement.dataset.crmUserScope;
  let previous, frame, timeout, ready;
  function failed() {
    if (!panel.open || ready) return;
    box.replaceChildren();
    status.textContent = "Не удалось открыть настройки. Закройте окно и повторите попытку.";
    cancel.focus();
  }
  function open(event) {
    if (event.defaultPrevented || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || panel.open) return;
    const link = event.currentTarget;
    const target = new URL(link.href, location.href);
    if (target.origin !== location.origin || target.pathname !== "/") return;
    event.preventDefault();
    previous = link;
    ready = false;
    status.textContent = "Открываем настройки…";
    panel.classList.remove("ready");
    frame = document.createElement("iframe");
    frame.title = "Настройки CRM";
    target.searchParams.set("from_workspace", "1");
    frame.src = target.href;
    panel.showModal();
    box.replaceChildren(frame);
    timeout = window.setTimeout(failed, 15000);
  }
  panel.addEventListener("close", () => {
    clearTimeout(timeout);
    frame = null;
    box.replaceChildren();
    previous?.focus({preventScroll:true});
  });
  cancel.addEventListener("click", () => panel.close());
  window.addEventListener("message", event => {
    if (!frame || !panel.open || event.origin !== location.origin ||
        event.source !== frame.contentWindow || !event.data) return;
    if (event.data.scope !== scope || event.data.type === "settings-error") return failed();
    if (event.data.type === "settings-ready") {
      clearTimeout(timeout);
      ready = true;
      panel.classList.add("ready");
      const first = frame.contentDocument?.querySelector('#settingsModal [data-close]');
      first?.focus({preventScroll:true});
    }
    if (event.data.type === "settings-closed") {
      const currentTheme = frame.contentDocument?.documentElement.dataset.theme;
      if (currentTheme) document.documentElement.dataset.theme = currentTheme;
      panel.close();
    }
  });
  for (const link of document.querySelectorAll("a.personal-cabinet-link, #quickAIFull")) {
    link.addEventListener("click", open);
  }
})();
