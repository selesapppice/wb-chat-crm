(() => {
  const modes = {pause: "Приостановить", handoff: "Передать сотруднику"};
  const nameOf = (mode, scope) => modes[mode] || (scope === "global" ? "Не задано" : "Как для всей CRM");
  const time = value => formatTime(value && !/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value + "Z" : value, true);

  function policySelect(policy, agent, scope, cabinet, editable) {
    if (!policy) return '<span class="settings-muted">Состояние недоступно</span>';
    const area = scope === "global" ? "Все кабинеты" : cabinet.name;
    const effective = modes[policy.effective_mode] || "Генерация остановлена";
    return `<label class="ai-policy-choice"><span>${escapeHtml(area)}</span>
      <select aria-label="${escapeHtml(agent.name + ' · ' + area)}" data-ai-policy data-scope="${scope}"
        data-agent="${escapeHtml(agent.id)}" data-account="${scope === "account" ? escapeHtml(cabinet.id) : ""}"
        data-revision="${Number(policy.revision) || 0}" ${editable ? "" : "disabled"}>
        ${["", "pause", "handoff"].map(value =>
          `<option value="${value}" ${value === (policy.mode || "") ? "selected" : ""}>${nameOf(value, scope)}</option>`).join("")}
      </select>${scope === "account" && !policy.mode ? `<small>По общему правилу · ${effective}</small>` : ""}</label>`;
  }

  function policies(payload, cabinet) {
    const policy = payload.unavailable_policy;
    if (!policy) return '<p class="settings-muted">Правила при недоступности AI не загружены.</p>';
    return payload.agents.map(agent => `<div class="ai-policy-agent"><b>${escapeHtml(agent.name)}</b>
      <div>${policySelect(policy.global?.[agent.id], agent, "global", cabinet, payload.editable)}
      ${cabinet ? policySelect(policy.accounts?.[cabinet.id]?.[agent.id], agent, "account", cabinet, payload.editable) : ""}</div></div>`).join("");
  }

  const safeHref = (href) => {
    if (typeof href !== "string" || !href.startsWith("/")) return null;
    const url = new URL(href, location.origin);
    return url.origin === location.origin && ["/", "/workspace"].includes(url.pathname) ? url.pathname + url.search : null;
  };

  function mountWork(host, account, agents, editable) {
    // In workspace settings the destination belongs in the parent window.
    const target = document.documentElement.dataset.workspaceSettings === "yes" ? "_top" : "_self";
    if (account?.manual_only) {
      const root = host.closest("#aiSettingsContent");
      const toggle = root?.querySelector('[data-ai-toggle][data-scope="global"][data-agent="all"]');
      const heading = toggle?.closest("label")?.querySelector("b");
      if (heading) heading.textContent = "Разрешить ручные черновики";
      const note = root?.querySelector(".ai-connection small");
      if (note) note.textContent = toggle?.checked
        ? "Каждый платный запуск подтверждается отдельно. Отправки в WB нет."
        : "Подготовка черновиков приостановлена для всех кабинетов.";
    }
    if (!editable) { host.textContent = "Войдите в CRM, чтобы увидеть обращения."; return; }
    if (!account) { host.textContent = "Выберите кабинет."; return; }
    let page = 1, generation = 0, pending = false;
    host.innerHTML = `<div class="ai-work-filter"><label>Показать <select aria-label="Состояние локальных обращений">
      <option value="open">Открытые</option><option value="resolved">Обработанные</option></select></label>
      <button type="button" data-refresh-work>Обновить список</button></div>
      <div class="ai-work-list" aria-live="polite"></div>`;
    const list = host.querySelector(".ai-work-list"), filter = host.querySelector("select");
    const names = new Map(agents.map(agent => [agent.id, agent.name]));
    const canResolve = row => editable && ["needs_employee", "paused_unavailable"].includes(row.status);

    async function load(message = "") {
      const request = ++generation;
      const params = new URLSearchParams({account_id: account.id, state: filter.value, page, page_size: 10});
      list.textContent = "Загружаем обращения…";
      try {
        const data = await api("/api/ai-work?" + params, {cache: "no-store"});
        if (request !== generation || !host.isConnected) return;
        if (page > Math.max(1, data.pages)) { page = Math.max(1, data.pages); return load(message); }
        const rows = data.items.map(row => {
          const href = safeHref(row.href);
          const source = `${names.get(row.agent) || "Агент AI"} · ${row.source_id}`;
          const verb = row.status === "needs_employee" ? "Обработано вручную" : "Снять с ожидания";
          return `<article><div><b>${escapeHtml(source)}</b><small>${escapeHtml(row.label)} · ${escapeHtml(time(row.created_at))} МСК</small></div>
            <div class="ai-work-actions">${href ? `<a href="${escapeHtml(href)}" target="${target}">Открыть обращение</a>` : ""}
              ${canResolve(row) ? `<button type="button" data-ask-resolve>${verb}</button>
                <span data-resolve-confirm hidden>Закрыть локальную задачу?
                  <button type="button" data-resolve="${escapeHtml(row.id)}">Закрыть задачу</button>
                  <button type="button" data-cancel>Отмена</button></span>` : ""}</div></article>`;
        }).join("");
        const empty = filter.value === "resolved" ? "Обработанных обращений пока нет." : "Открытых обращений пока нет.";
        list.innerHTML = `${message ? `<p>${escapeHtml(message)}</p>` : ""}${rows || `<p>${empty}</p>`}
          ${data.pages > 1 ? `<div class="ai-work-pages"><button data-page="-1" ${page <= 1 ? "disabled" : ""}>Назад</button>
            <span>${page} из ${data.pages}</span><button data-page="1" ${page >= data.pages ? "disabled" : ""}>Далее</button></div>` : ""}`;
      } catch {
        if (request === generation) list.innerHTML = 'Не удалось получить обращения. <button data-retry>Повторить</button>';
      }
    }

    filter.onchange = () => { page = 1; load(); };
    host.querySelector("[data-refresh-work]").onclick = () => { if (!pending) load(); };
    list.addEventListener("click", async event => {
      const button = event.target.closest("button");
      if (!button || pending) return;
      if (button.hasAttribute("data-retry")) return load();
      if (button.dataset.page) { page += Number(button.dataset.page); return load(); }
      const actions = button.closest(".ai-work-actions");
      const confirm = actions?.querySelector("[data-resolve-confirm]");
      if (!confirm) return;
      if (!button.dataset.resolve) {
        confirm.hidden = button.hasAttribute("data-cancel");
        actions.querySelector("[data-ask-resolve]").hidden = !confirm.hidden;
        (confirm.hidden ? actions.querySelector("[data-ask-resolve]") : confirm.querySelector("button")).focus();
        return;
      }
      pending = true;
      button.disabled = filter.disabled = true;
      let note = "Задача закрыта в CRM.";
      try {
        await api(`/api/ai-work/${encodeURIComponent(button.dataset.resolve)}/resolve`, {
          method: "POST", body: JSON.stringify({account_id: account.id}),
        });
      } catch { note = "Закрытие задачи не подтверждено."; }
      pending = filter.disabled = false;
      await load(note);
    });
    load();
  }

  window.WbAISettingsPanel = {policies, nameOf, time, mountWork};
})();
