// The account page belongs to chats. Employees with workspace-only access
// use the same personal preference form in place and never visit that route.
(() => {
  const button = document.getElementById("workspacePersonalButton");
  const dialog = document.getElementById("workspacePersonalSettings");
  if (!button || !dialog) return;
  document.body.append(dialog);
  const viewer = document.documentElement.dataset.readOnly === "yes";
  if (viewer) {
    dialog.querySelector(".workspace-personal-body > p").textContent = "Ваши вкладки ИП доступны только для просмотра.";
    // Keep search and retry available. The API independently enforces the read-only role.
    const options = dialog.querySelector("#accountOptions");
    const lockChoices = () => {
      for (const input of dialog.querySelectorAll('input[type="radio"],input[type="checkbox"]')) input.disabled = true;
    };
    new MutationObserver(lockChoices).observe(options, {childList:true});
    lockChoices();
  }
  for (const control of dialog.querySelectorAll("[data-personal-close]")) {
    control.addEventListener("click", () => dialog.close());
  }
  button.addEventListener("click", () => {
    if (dialog.open) return;
    dialog.showModal();
    dialog.querySelector(".workspace-personal-body").scrollTop = 0;
    window.WbCabinetPreferences.open();
  });
  dialog.addEventListener("close", () => button.focus({preventScroll:true}));
  window.addEventListener("wbcrm-cabinet-preferences", async ({detail}) => {
    if (viewer || !state.meta) return;
    const selected = detail.visible_account_ids ?? detail.accounts.map(item => item.id);
    const available = new Set(state.meta.accounts.map(item => item.id));
    const visible = selected.filter(id => available.has(id));
    localStorage.setItem("appliedDefaults", JSON.stringify(detail.visible_account_ids));
    localStorage.setItem("wbcrm.visibleAccounts", JSON.stringify(selected));
    if (!visible.length) return;
    if (visible.includes(state.activeCabinet) || state.section === "analytics") {
      await applyWorkspaceCabinets(visible);
      return;
    }
    // A deliberate change that removes this cabinet must not resurrect the
    // other cabinet's last section, which may be inaccessible to this employee.
    saveWorkspaceSection();
    state.openCabinets = visible;
    state.activeCabinet = visible[0];
    state.orderSrid = state.linkedFeedbackId = "";
    const scrollY = restoreWorkspaceSection(state.activeCabinet, state.section);
    renderCabinetTabs();
    await render(scrollY);
  });
})();
