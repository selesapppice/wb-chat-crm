(() => {
  const dialog = document.querySelector("#questionTemplates");
  const list = dialog.querySelector("[data-question-template-list]");
  const status = dialog.querySelector("[data-template-status]");
  const create = dialog.querySelector("[data-template-create]");
  const form = create.querySelector("form");
  let session;

  function showTemplates(current, rows) {
    list.replaceChildren();
    status.textContent = rows.length ? "" : `В этом кабинете пока нет шаблонов для ${current.kind === "return" ? "возвратов" : "вопросов"}.`;
    for (const row of rows) {
      const item = document.createElement("article");
      const insert = document.createElement("button");
      insert.type = "button";
      insert.className = "qt-insert";
      const title = document.createElement("strong");
      title.textContent = row.title;
      const preview = document.createElement("span");
      preview.textContent = row.text;
      insert.append(title, preview);
      insert.addEventListener("click", () => {
        const input = current.input;
        if (!input.isConnected) { dialog.close(); return; }
        const length = input.value.length - (input.selectionEnd - input.selectionStart) + row.text.length;
        if (length > input.maxLength) { status.textContent = "Шаблон превышает доступную длину ответа."; return; }
        input.setRangeText(row.text, input.selectionStart, input.selectionEnd, "end");
        input.dispatchEvent(new Event("input", {bubbles: true}));
        dialog.close();
        input.focus();
      });
      item.append(insert);
      if (row.can_manage) {
        const remove = document.createElement("button");
        remove.className = "qt-remove";
        remove.type = "button";
        remove.textContent = "Удалить";
        remove.setAttribute("aria-label", `Удалить шаблон «${row.title}»`);
        remove.addEventListener("click", async () => {
          remove.disabled = true;
          try {
            const response = await fetch(`${current.path}/${row.id}?kind=${current.kind}`, {method: "DELETE"});
            if (!response.ok) throw new Error("Не удалось удалить шаблон.");
            await refresh(current);
          } catch (error) {
            if (session === current) status.textContent = error.message;
          } finally { remove.disabled = false; }
        });
        item.append(remove);
      }
      list.append(item);
    }
  }

  async function refresh(current) {
    const revision = ++current.revision;
    const response = await fetch(current.path + "?kind=" + current.kind);
    if (!response.ok) throw new Error("Не удалось загрузить шаблоны кабинета.");
    const payload = await response.json();
    if (session !== current || current.revision !== revision || !dialog.open) return;
    create.hidden = !payload.can_manage_shared;
    showTemplates(current, payload.templates);
    if (!payload.templates.length && !payload.authenticated) status.textContent += " Добавить шаблон может руководитель после входа в CRM.";
  }

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-question-templates], [data-return-templates]");
    if (!button) return;
    const kind = button.hasAttribute("data-return-templates") ? "return" : "question";
    const editor = button.closest(kind === "return" ? "[data-return-editor]" : '[data-draft-editor][data-kind="question"]');
    if (!editor) return;
    const account = editor.dataset.accountId;
    const input = editor.querySelector(kind === "return" ? "[data-return-comment]" : "[data-draft-text]");
    if (!input || input.disabled) return;
    const current = {kind, input, path: "/api/reply-templates/" + encodeURIComponent(account), revision: 0};
    session = current;
    form.reset();
    form.querySelector("button").disabled = false;
    create.hidden = true;
    create.open = false;
    list.replaceChildren();
    status.textContent = "Загружаем шаблоны…";
    dialog.querySelector("#questionTemplateHeading").textContent = kind === "return" ? "Шаблоны для возвратов" : "Шаблоны для вопросов";
    dialog.querySelector("[data-template-account]").textContent = typeof accountName === "function"
      ? accountName(account) : (state.accounts.find((row) => row.id === account)?.name || account);
    dialog.showModal();
    try { await refresh(current); }
    catch (error) { if (session === current) status.textContent = error.message; }
  });
  dialog.querySelector("[data-qt-close]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => { if (!dialog.open) session = null; });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const current = session;
    if (!current || create.hidden) return;
    const title = form.elements.title.value.trim(), text = form.elements.text.value.trim();
    if (!title || !text) { status.textContent = "Введите название и текст шаблона."; return; }
    if (current.attempt?.title !== title || current.attempt.text !== text) {
      current.attempt = {title, text, client_key: crypto.randomUUID()};
    }
    const submit = form.querySelector("button");
    submit.disabled = true;
    try {
      const response = await fetch(current.path, {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({...current.attempt, scope: "cabinet", kind: current.kind})});
      if (!response.ok) throw new Error("Не удалось сохранить шаблон кабинета.");
      if (session !== current) return;
      form.reset();
      create.open = false;
      current.attempt = null;
      await refresh(current);
    } catch (error) {
      if (session === current) status.textContent = error.message;
    } finally { if (session === current) submit.disabled = false; }
  });
})();
