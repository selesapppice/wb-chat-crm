(() => {
  const sectionAgents = {
    reviews: ["review_answers", "complaints", "consultant"],
    questions: ["question_answers", "consultant"],
  };
  const changes = "wbcrm.ai-settings.changed";
  const menu = document.getElementById("quickAI");
  let context = null, version = 0, saving = false;

  function agentState(payload, account, agent) {
    if (!payload.global.all) return "Общая пауза для всех кабинетов";
    if (!payload.global[agent]) return "Агент выключен для всех кабинетов";
    if (!account.enabled.all) return "Автоматизация кабинета выключена";
    if (!account.enabled[agent]) return "Выключено в кабинете";
    if (!account.effective_by_settings?.[agent]) return "Остановлено настройками";
    if (payload.manual_only && agent === "complaints") return "Не подключено";
    if (payload.manual_only && payload.connected) {
      if (account.id === "zhelezoglo") return "Тестовый кабинет · оплата отключена";
      if (agent === "review_answers" && typeof account.review_lookup === "boolean") {
        return account.review_lookup ? "Сол · проверка в карточке отзыва" : "Сол недоступен";
      }
      return account.eligible ? "Черновик по подтверждению" : "Нет подтверждения пульта";
    }
    if (!payload.connected) return "Разрешено в настройках · нет подключения";
    return account.operational?.[agent] ? "Разрешено · исполнитель подключён" : "Разрешено · исполнитель недоступен";
  }

  function announceChange() {
    window.localStorage.setItem(changes, String(Date.now()));
  }

  function revision(payload, scope, account, agent) {
    const key = scope === "global" ? `global.${agent}` : `account.${account}.${agent}`;
    return payload.revisions?.[key] ?? 0;
  }

  async function update(path, body) {
    const response = await fetch(path, {method: "PATCH", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body)});
    if (!response.ok) {
      const error = new Error(response.status === 409
        ? "Настройка изменилась в другой сессии. Показаны текущие значения."
        : "Сохранение настройки не подтверждено.");
      error.status = response.status;
      throw error;
    }
    const result = await response.json();
    announceChange();
    return result;
  }

  function setContext(section, account, name) {
    if (!menu) return;
    menu.hidden = !sectionAgents[section] || !account;
    if (context?.section === section && context.account === account && context.name === name) return;
    version++;
    menu.open = false;
    context = {section, account, name};
    document.getElementById("quickAITitle").textContent = name || "Кабинет";
    document.getElementById("quickAIFull").href = "/?" + new URLSearchParams({settings: "ai", account_id: account});
    document.getElementById("quickAIFields").replaceChildren();
    document.getElementById("quickAIStatus").textContent = "";
  }

  window.WbAIControls = {agentState, update, revision, setContext};
  if (!menu) return;
  const fields = document.getElementById("quickAIFields");
  const status = document.getElementById("quickAIStatus");
  const trigger = menu.querySelector("summary");
  let loaded = null;

  function show(payload, message = "") {
    loaded = payload;
    const account = payload.accounts.find(row => row.id === context.account);
    const active = document.activeElement?.dataset.quickAgent;
    fields.replaceChildren();
    if (!account) {
      status.textContent = "Для этого кабинета настройки недоступны.";
      return;
    }
    const pause = payload.global.all ? "" : "Общая пауза для всех кабинетов. Разрешения кабинета сохранены. ";
    const connection = payload.manual_only ? payload.connection_status : payload.connected ? "Исполнитель AI подключён." : "Исполнитель AI не подключён.";
    status.textContent = [message, pause + connection, payload.editable ? "" : "Только просмотр."].filter(Boolean).join(" ");
    const rows = [{id: "all", name: "Разрешить AI для кабинета"}, ...sectionAgents[context.section]
      .map(id => payload.agents.find(row => row.id === id)).filter(Boolean)];
    for (const agent of rows) {
      const label = document.createElement("label");
      const text = document.createElement("span");
      text.textContent = agent.name;
      if (agent.id !== "all") {
        const detail = document.createElement("small");
        detail.textContent = agentState(payload, account, agent.id);
        text.append(detail);
      }
      const input = document.createElement("input");
      input.type = "checkbox";
      input.dataset.quickAgent = agent.id;
      input.checked = !!account.enabled[agent.id];
      input.disabled = !payload.editable || saving;
      label.append(text, input);
      fields.append(label);
      if (agent.id === active) input.focus({preventScroll: true});
    }
  }

  async function load() {
    if (!menu.open || menu.hidden || saving) return;
    const request = ++version;
    if (!fields.childElementCount) status.textContent = "Загружаем настройки…";
    try {
      const response = await fetch("/api/ai-settings", {cache: "no-store"});
      if (!response.ok) throw new Error();
      const payload = await response.json();
      if (request === version) show(payload);
    } catch {
      if (request !== version) return;
      fields.replaceChildren();
      loaded = null;
      status.textContent = "Не удалось получить настройки.";
      const retry = document.createElement("button");
      retry.type = "button";
      retry.textContent = "Повторить";
      retry.onclick = load;
      fields.append(retry);
    }
  }

  fields.addEventListener("change", async event => {
    const input = event.target.closest("input[data-quick-agent]");
    if (!input || !loaded?.editable || saving) return;
    const request = ++version;
    const agent = input.dataset.quickAgent;
    const body = {scope: "account", account_id: context.account, agent, enabled: input.checked,
      expected_revision: revision(loaded, "account", context.account, agent)};
    saving = true;
    fields.querySelectorAll("input").forEach(control => { control.disabled = true; });
    status.textContent = "Сохраняем настройку кабинета…";
    let updated = null, errorText = "";
    try {
      updated = await update("/api/ai-settings", body);
    } catch (error) {
      errorText = error.status === 409 ? "Настройку изменили в другой сессии. " : "Сохранение не подтверждено. ";
    } finally {
      saving = false;
      if (menu.open && request === version && updated) {
        show(updated, "Настройка кабинета сохранена.");
        fields.querySelector(`[data-quick-agent="${body.agent}"]`)?.focus({preventScroll: true});
      } else if (menu.open) {
        const sameContext = request === version;
        await load();
        if (sameContext && errorText && request + 1 === version) status.prepend(errorText);
      }
    }
  });
  menu.addEventListener("toggle", () => { if (menu.open) load(); else version++; });
  document.addEventListener("pointerdown", event => { if (menu.open && !menu.contains(event.target)) menu.open = false; });
  menu.addEventListener("keydown", event => {
    if (event.key === "Escape") { menu.open = false; trigger.focus(); }
  });
  window.addEventListener("storage", event => { if (event.key === changes) load(); });
  window.addEventListener("focus", load);
  setInterval(load, 30000);
})();
