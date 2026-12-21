const replyLibrary = {account: "", request: 0, rows: [], shared: false, ready: false, checkedAt: 0, loading: false};
const replyScopes = {personal: "Личный", cabinet: "Этот кабинет", department: "Весь отдел"};
let replyAttempt;

function saveLocalTemplates() {
  localStorage.setItem("wbcrm.templates", JSON.stringify(state.templates));
}

function renderTemplates() {
  const rows = [...state.templates, ...replyLibrary.rows];
  $("#templateButtons").innerHTML = rows.map(row =>
    `<button data-template-id="${escapeHtml(row.id)}">${escapeHtml(row.title)}</button>`
  ).join("") + '<button class="add-template"><svg><use href="#icon-plus"></use></svg>Шаблон</button>';
  $("#templateSettingsList").innerHTML = rows.map(row => {
    const label = replyScopes[row.scope] || (String(row.id).startsWith("custom-") ? "На этом ноутбуке" : "Готовый");
    const remove = row.can_manage === false ? "" : `<button data-delete-template="${escapeHtml(row.id)}" aria-label="Удалить шаблон"><svg><use href="#icon-trash"></use></svg></button>`;
    return `<article class="template-setting"><div><b>${escapeHtml(row.title)}</b><small>${escapeHtml(label)} · ${escapeHtml(row.text)}</small></div>${remove}</article>`;
  }).join("") || '<div class="list-empty">Шаблонов пока нет.</div>';
  const scope = $("#templateScope");
  const selected = scope.value;
  const choices = replyLibrary.shared ? ["personal", "cabinet", "department"] : ["personal"];
  scope.innerHTML = choices.map(key => `<option value="${key}">${replyScopes[key]}</option>`).join("");
  if (choices.includes(selected)) scope.value = selected;
  $$("[data-template-id]").forEach(button => button.addEventListener("click", () => {
    const item = rows.find(row => String(row.id) === button.dataset.templateId);
    if (!item) return;
    const input = $("#messageInput");
    input.value = item.text;
    input.dispatchEvent(new Event("input"));
    input.focus();
  }));
  $(".add-template").addEventListener("click", () => openSettings("templates"));
  $$("[data-delete-template]").forEach(button => button.addEventListener("click", () => deleteTemplate(button.dataset.deleteTemplate)));
}

function mergeReply(row) {
  const id = "crm-" + row.id;
  if (!replyLibrary.rows.some(item => item.id === id)) replyLibrary.rows.push({...row, id});
}

async function loadReplyTemplates(account, refresh = false) {
  if (!account) return;
  if (account === replyLibrary.account) {
    if (replyLibrary.loading || (!refresh && Date.now() - replyLibrary.checkedAt < 60000)) return;
  }
  const request = ++replyLibrary.request;
  if (replyLibrary.account !== account) {
    Object.assign(replyLibrary, {account, rows: [], shared: false, ready: false});
    renderTemplates();
  }
  const path = "/api/reply-templates/" + encodeURIComponent(account);
  replyLibrary.loading = true;
  replyLibrary.checkedAt = Date.now();
  try {
    const result = await api(path);
    if (replyLibrary.request !== request) return;
    Object.assign(replyLibrary, {rows: [], shared: result.can_manage_shared, ready: true});
    result.templates.forEach(mergeReply);
    $("#templateStatus").textContent = "";
    renderTemplates();
    if (!result.authenticated || READ_ONLY) return;
    for (const old of state.templates.filter(item => /^custom-\d+$/.test(item.id))) {
      const saved = await api(path, {method: "POST", body: JSON.stringify({
        client_key: "legacy:" + old.id, scope: "personal", title: old.title, text: old.text,
      })});
      if (replyLibrary.request !== request) return;
      state.templates = state.templates.filter(item => item.id !== old.id);
      saveLocalTemplates();
      mergeReply(saved);
      renderTemplates();
    }
  } catch (error) {
    if (request === replyLibrary.request) $("#templateStatus").textContent = "Шаблоны CRM: " + error.message;
  } finally {
    if (request === replyLibrary.request) replyLibrary.loading = false;
  }
}

async function addTemplate() {
  const title = $("#templateTitle").value.trim();
  const text = $("#templateText").value.trim();
  if (!title || !text) return toast("Заполните название и текст шаблона", true);
  const account = state.accountId;
  const scope = $("#templateScope").value;
  const button = $("#addTemplate");
  button.disabled = true;
  try {
    if (document.documentElement.dataset.crmUserScope === "pre-setup") {
      state.templates.push({id: `custom-${Date.now()}`, title, text});
      saveLocalTemplates();
    } else {
      if (!replyLibrary.ready || account !== replyLibrary.account) throw new Error("Список шаблонов кабинета ещё не загружен");
      const key = JSON.stringify([account, scope, title, text]);
      if (replyAttempt?.key !== key) replyAttempt = {key, id: crypto.randomUUID()};
      const saved = await api("/api/reply-templates/" + encodeURIComponent(account), {method: "POST", body: JSON.stringify({
        scope, title, text, client_key: replyAttempt.id,
      })});
      replyAttempt = null;
      if (account !== state.accountId) return;
      mergeReply(saved);
    }
    $("#templateTitle").value = "";
    $("#templateText").value = "";
    renderTemplates();
    toast("Шаблон добавлен");
  } catch (error) { toast(error.message, true); }
  finally { button.disabled = false; }
}

async function deleteTemplate(id) {
  try {
    if (id.startsWith("crm-")) {
      const account = state.accountId;
      await api("/api/reply-templates/" + encodeURIComponent(account) + "/" + encodeURIComponent(id.slice(4)), {method: "DELETE"});
      if (account !== state.accountId) return;
      replyLibrary.rows = replyLibrary.rows.filter(row => row.id !== id);
    } else {
      state.templates = state.templates.filter(item => item.id !== id);
      saveLocalTemplates();
    }
    renderTemplates();
    toast("Шаблон удалён");
  } catch (error) { toast(error.message, true); }
}
