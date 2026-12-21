"use strict";
// Shares the user namespace with chats, while keeping each user's drafts separate.
const localStorage = (() => {
  const scope = document.documentElement.dataset.crmUserScope;
  if (!/^user-\d+$/.test(scope) && scope !== "pre-setup") {
    throw new Error("Не удалось определить учётную запись CRM для черновиков");
  }
  const prefix = `wbcrm.scope.${scope}.`;
  return WbCabinetPicker.storage(prefix);
})();

const $ = (selector) => document.querySelector(selector);
const params = new URLSearchParams(location.search);
const savedActiveCabinet = localStorage.getItem("wbcrm.account") || "";
const sectionTitles = {
  questions: "Вопросы",
  reviews: "Ответы и отзывы",
  returns: "Возвраты",
  orders: "Заказы",
  reports: "Отчёты",
  analytics: "Аналитика",
};
const requestedSection = params.get("section") || params.get("tab");
// The server renders only the sections this account may open.
const permittedSections = [...document.querySelectorAll("[data-section]")].map((button) => button.dataset.section)
  .filter((key) => sectionTitles[key]);
const state = {
  section: permittedSections.includes(requestedSection) ? requestedSection
    : permittedSections.includes("reviews") ? "reviews" : (permittedSections[0] || "reviews"),
  account: params.get("account_id") || savedActiveCabinet,
  activeCabinet: savedActiveCabinet,
  analyticsAccount: localStorage.getItem("wbcrm.analyticsAccount") || "all",
  openCabinets: [],
  search: "",
  rating: "all",
  reviewPage: 1,
  reviewMode: "all",
  reviewStatus: "",
  reviewAnswer: "",
  reviewProduct: "",
  reviewProductPage: 1,
  linkedFeedbackId: "",
  orderPage: 1,
  orderSrid: "",
  returnPage: 1,
  returnHistoryPage: 1,
  returnHistoryOpen: false,
  returnId: "",
  returnOrderOpen: false,
  returnListScroll: 0,
  questionStatus: "all",
  questionMode: "all",
  questionProduct: "",
  questionPage: 1,
  questionProductPage: 1,
  questionId: "",
  questionListScroll: 0,
  article: "",
  dateFrom: "",
  dateTo: "",
  reportStatus: "all",
  reportEmployee: "",
  reportView: document.documentElement.dataset.reportHistory === "yes" ? "history" : "summary",
  reportPage: 1,
  reportPageSize: 25,
  reportAccount: "",
  reportDateFrom: "",
  reportDateTo: "",
  reportArticle: "",
  reportCategory: "",
  reportReason: "",
  reportResult: "all",
  reportExpenses: "all",
  reportAdvanced: false,
  reportPeriod: "day",
  reportAnchor: "",
  reportSummaryAccount: "all",
  reportSummaryEmployee: "",
  reportSummaryArticle: "",
  reportSummaryDateFrom: "",
  reportSummaryDateTo: "",
  analyticsTab: "overview",
  request: 0,
  meta: null,
};

// Text typed but not saved survives a redraw. It stays in this page's memory.
const editorMemory = new Map();
const editorKey = (kind, accountId, sourceId) => `${kind}\u0000${accountId}\u0000${sourceId}`;

function stashEditors() {
  document.querySelectorAll("[data-draft-editor]").forEach((editor) => {
    const entry = draftEntry(editor);
    if (entry) entry.open = editor.open;
  });
}

function draftEntry(editor) {
  return editorMemory.get(editorKey(editor.dataset.kind, editor.dataset.accountId, editor.dataset.sourceId));
}

function receiveDraft(entry, saved) {
  entry.revision = saved.revision;
  entry.saved = saved.text;
  entry.stamp = saved.updated_at || "";
}

function draftConflict(entry) {
  if (!entry.conflict) return "";
  const saved = entry.conflict.text;
  return `<p>Черновик изменён в другой вкладке. Ваш текст остался в редакторе.</p>
    <p><strong>Сейчас сохранено в CRM</strong></p><pre>${escapeHtml(saved || "Черновик пуст.")}</pre>
    <button type="button" data-keep-draft>Продолжить со своим текстом</button>
    <button type="button" data-take-draft>Взять сохранённый текст</button>`;
}

// Compare what Ctrl+S would save. Keep the edit counter for in-flight requests.
function draftChanged(entry) {
  return entry.text.trim() !== entry.saved.trim();
}

function draftNotice(entry) {
  if (entry.pending) return "Сохраняем изменения в CRM…";
  if (entry.error) return entry.error;
  if (document.documentElement.dataset.readOnly === "yes") return "Только просмотр.";
  if (entry.dirty && entry.saved && !entry.text.trim()) return "В CRM остался сохранённый черновик.";
  if (entry.dirty) return "Есть несохранённые изменения. Ctrl+S — сохранить в CRM.";
  if (entry.saved) return `Сохранён ${dateLabel(entry.stamp)}. В WB не отправлен.`;
  return "Ctrl+S — сохранить черновик в CRM.";
}

function draftHeading(entry) {
  if (entry.dirty && entry.text.trim()) return "Есть несохранённый текст";
  if (entry.dirty && entry.saved) return "Поле ответа очищено";
  return entry.saved ? "Черновик ответа сохранён" : "Подготовить ответ";
}

function refreshDraftEditors(entry) {
  for (const editor of document.querySelectorAll("[data-draft-editor]")) {
    if (draftEntry(editor) !== entry) continue;
    const textarea = editor.querySelector("[data-draft-text]");
    if (textarea.value !== entry.text) textarea.value = entry.text;
    editor.querySelector("summary").firstChild.textContent = draftHeading(entry);
    editor.querySelector("[data-draft-status]").textContent = draftNotice(entry);
    editor.querySelector("[data-draft-conflict]").innerHTML = draftConflict(entry);
    editor.querySelector("[data-delete-draft]").disabled = Boolean(entry.pending || entry.conflict || !entry.saved);
  }
}

function hasOpenEditor() {
  return Boolean(document.querySelector("details[data-draft-editor][open]"));
}

const storedFields = ["search", "rating", "reviewPage", "reviewMode", "reviewStatus", "reviewAnswer", "reviewProduct", "reviewProductPage", "orderPage", "returnPage", "returnHistoryPage", "returnHistoryOpen", "returnId", "returnOrderOpen", "returnListScroll", "questionStatus", "questionMode", "questionProduct", "questionPage", "questionProductPage", "questionId", "questionListScroll", "article", "dateFrom", "dateTo", "reportStatus", "reportEmployee", "reportView", "reportPage", "reportPageSize", "reportAccount", "reportDateFrom", "reportDateTo", "reportArticle", "reportCategory", "reportReason", "reportResult", "reportExpenses", "reportAdvanced", "reportPeriod", "reportAnchor", "reportSummaryAccount", "reportSummaryEmployee", "reportSummaryArticle", "reportSummaryDateFrom", "reportSummaryDateTo", "analyticsTab"];
const defaultFields = Object.fromEntries(storedFields.map((field) => [field, state[field]]));

function readJson(key, fallback) {
  try { return JSON.parse(localStorage.getItem(key)) ?? fallback; }
  catch (_) { return fallback; }
}

function workspaceStateKey(cabinet = state.activeCabinet, section = state.section) {
  return section === "analytics" ? "wbcrm.workspace.analytics" : `wbcrm.workspace.${cabinet}.${section}`;
}

function saveWorkspaceSection() {
  if (!state.meta || !state.activeCabinet) return;
  if (state.section === "reviews" && state.linkedFeedbackId) return;
  const values = Object.fromEntries(storedFields.map((field) => [field, state[field]]));
  localStorage.setItem(workspaceStateKey(), JSON.stringify({...values, scrollY: window.scrollY}));
  localStorage.setItem(`wbcrm.workspace.section.${state.activeCabinet}`, state.section);
  if (state.analyticsAccount) localStorage.setItem("wbcrm.analyticsAccount", state.analyticsAccount);
}

function restoreWorkspaceSection(cabinet, section) {
  const stored = readJson(workspaceStateKey(cabinet, section), {});
  for (const field of storedFields) state[field] = stored[field] ?? defaultFields[field];
  return Number(stored.scrollY) || 0;
}

let cabinetPicker;

let updateAnalyticsPicker;
function updateAnalyticsAccounts() {
  state.analyticsAccount = WbAnalyticsCabinets.normalize(state.analyticsAccount);
  updateAnalyticsPicker ||= WbAnalyticsCabinets.bind(next => {
    if (next === state.analyticsAccount) return;
    state.analyticsAccount = next;
    localStorage.setItem("wbcrm.analyticsAccount", next);
    WbAnalyticsDimensions.resetPages();
    render(0);
  });
  updateAnalyticsPicker();
}

async function refreshWorkspaceMeta() {
  const prior = new Set(state.meta.accounts.map(account => account.id));
  try {
    state.meta = await getJson("/api/workspace/meta");
  } catch (error) {
    if (state.section === "reports" && [401, 403].includes(error.status)) {
      ++state.request;
      showError(error.message);
    } else if (state.section === "reports" && WbReportWorkspace.showPrevious(state, error)) {
      return true;
    }
    throw error;
  }
  const saved = readJson("wbcrm.visibleAccounts", []);
  if (Array.isArray(saved)) {
    for (const {id} of state.meta.accounts) {
      if (!prior.has(id) && saved.includes(id) && !state.openCabinets.includes(id)) state.openCabinets.push(id);
    }
  }
  const previousScope = state.analyticsAccount;
  updateAnalyticsAccounts();
  if (state.section === "analytics" && state.analyticsTab !== "pult" && previousScope !== state.analyticsAccount) {
    renderCabinetTabs(false);
    await render();
    return true;
  }
  // Permissions can change while a field is focused or a report is in flight.
  if (state.section === "reports" && WbReportWorkspace.scopeChanged(state)) {
    renderCabinetTabs(false);
    await render();
    return true;
  }
}

function renderCabinetTabs(persist = true) {
  if (!state.meta) return;
  const byId = new Map(state.meta.accounts.map((account) => [account.id, account]));
  state.openCabinets = state.openCabinets.filter((id) => byId.has(id));
  if (!state.openCabinets.length && state.meta.accounts.length) state.openCabinets = [state.meta.accounts[0].id];
  if (!state.openCabinets.includes(state.activeCabinet)) state.activeCabinet = state.openCabinets[0] || "";
  window.WbNavigationCounts?.render(byId.get(state.activeCabinet));
  if (persist) {
    WbCabinetPicker.saveOpen(localStorage, state.openCabinets, state.meta.accounts);
    localStorage.setItem("wbcrm.account", state.activeCabinet);
  }
  cabinetPicker.renderTabs(state.openCabinets.map(id => byId.get(id)), state.activeCabinet);
  renderAccountStatus();
}

async function switchCabinet(accountId, persist = true) {
  if (!state.openCabinets.includes(accountId) || accountId === state.activeCabinet) return;
  saveWorkspaceSection();
  state.linkedFeedbackId = "";
  state.activeCabinet = accountId;
  state.orderSrid = "";
  state.section = localStorage.getItem(`wbcrm.workspace.section.${accountId}`) || state.section;
  if (!sectionTitles[state.section]) state.section = "reviews";
  const scrollY = restoreWorkspaceSection(accountId, state.section);
  state.account = state.section === "analytics" ? state.analyticsAccount : accountId;
  renderCabinetTabs(persist);
  await render(scrollY);
}

async function setCabinetOpen(accountId, open) {
  if (!state.meta?.accounts.some((account) => account.id === accountId)) return;
  const next = new Set(state.openCabinets);
  if (open) next.add(accountId);
  else next.delete(accountId);
  if (!next.size) return;
  await applyWorkspaceCabinets([...next], false, open ? accountId : state.activeCabinet);
}

async function applyWorkspaceCabinets(ids, external = false, preferred = state.activeCabinet) {
  const previousScope = state.analyticsAccount;
  state.analyticsAccount = WbAnalyticsCabinets.followTabs(ids);
  state.openCabinets = ids;
  updateAnalyticsAccounts();
  const active = ids.includes(preferred) ? preferred : ids[0];
  if (state.section === "analytics") {
    state.activeCabinet = active;
    renderCabinetTabs(!external);
    if (state.analyticsTab !== "pult" && state.analyticsAccount !== previousScope) await render();
  } else if (active !== state.activeCabinet) await switchCabinet(active, !external);
  else renderCabinetTabs(!external);
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[char]));
}

function dateLabel(value) {
  if (!value) return "Не передана";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? String(value) : new Intl.DateTimeFormat("ru-RU", {
    day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  }).format(parsed);
}

function accountName(id) {
  return state.meta?.accounts?.find((item) => item.id === id)?.name || id;
}

function syncUrl() {
  const url = new URL(location.href);
  url.searchParams.set("section", state.section);
  url.searchParams.delete("tab");
  if (state.section !== "analytics" || state.analyticsTab !== "finance" || url.searchParams.get("account_id") !== state.account) {
    url.searchParams.delete("sale_id");
  }
  url.searchParams.set("account_id", state.account);
  if (state.section === "orders" && state.orderSrid) url.searchParams.set("srid", state.orderSrid);
  else url.searchParams.delete("srid");
  if (state.section === "analytics") url.searchParams.set("panel",state.analyticsTab);
  else if (Object.hasOwn(WbAnalyticsWorkspace.tabs,url.searchParams.get("panel"))) url.searchParams.delete("panel");
  if (state.section === "reports") url.searchParams.set("view", state.reportView);
  else url.searchParams.delete("view");
  if (state.section === "reviews" && state.linkedFeedbackId) url.searchParams.set("feedback_id", state.linkedFeedbackId);
  else url.searchParams.delete("feedback_id");
  if (state.section === "questions" && state.questionId) url.searchParams.set("question_id", state.questionId);
  else url.searchParams.delete("question_id");
  if (state.section === "returns" && state.returnId) url.searchParams.set("request_number", state.returnId);
  else url.searchParams.delete("request_number");
  if (state.section === "returns" && state.returnId && state.returnOrderOpen) url.searchParams.set("panel", "order");
  else if (url.searchParams.get("panel") === "order") url.searchParams.delete("panel");
  const detailed = (state.section === "reviews" && state.linkedFeedbackId) || (state.section === "questions" && state.questionId)
    || (state.section === "returns" && state.returnId);
  history.replaceState(detailed ? history.state : null, "", url);
}

function sourceText(names) {
  const sourceNames = {feedbacks: "Отзывы API", feedback_internal: "Отзывы F12", questions_internal: "Вопросы F12", returns: "Возвраты API", return_internal: "Возвраты F12", return_archive_internal: "Архив F12", order_feed_internal: "Заказы F12", item_rating_api: "Рейтинг товаров API", order_feed_api: "Лента заказов API", questions: "Вопросы API", products: "Товары API", catalog: "Каталог товаров API", orders: "Заказы API", return_history: "История возвратов API"};
  const accounts = state.account === "all" ? state.meta.accounts.map((item) => item.id) : state.account.split(",");
  const rows = state.meta.sources.filter((item) => accounts.includes(item.account_id) && names.includes(item.source));
  if (!rows.length) return "Состояние синхронизации этого источника пока не сохранено.";
  return rows.map((row) => {
    const status = ({success: "обновлён", running: "загружается", partial: "обновлён частично", error: "ошибка", pending: "ожидает", idle: "ожидает"})[row.status] || row.status;
    return `${accountName(row.account_id)} · ${sourceNames[row.source] || row.source}: ${status}${row.last_error ? ` · ${row.last_error}` : ""}`;
  }).join(" | ");
}

function showCatalogFreshness(note) {
  const reviews = state.section === "reviews";
  const sources = state.meta.sources.filter((row) => row.account_id === state.account);
  const api = sources.find((row) => row.source === (reviews ? "feedbacks" : "questions"));
  const progress = api?.list_progress;
  const failed = ["error", "unavailable"].includes(api?.status) || (api?.status === "partial" && Boolean(api.last_error));
  const status = [];
  if (failed && !progress?.history_blocked) status.push("Не удалось обновить список.");
  if (progress?.history_pending) {
    const operation = progress.mode === "incremental" ? "Обновление последних записей" : "Догрузка истории";
    if (failed || progress.history_blocked) status.push(operation + (progress.mode === "incremental" ? " приостановлено." : " приостановлена."));
    else if (progress.mode !== "incremental") status.push(operation + " продолжается.");
  }
  if (api?.status === "partial" && !status.length) status.push("Список обновлён частично.");

  const message = status.join(" ");
  if (!message) {
    note.replaceChildren();
    return;
  }
  let notice = note.querySelector("[data-catalog-freshness]");
  if (!notice || notice.dataset.account !== state.account || notice.dataset.catalogFreshness !== state.section) {
    notice = document.createElement("p");
    notice.dataset.catalogFreshness = state.section;
    notice.dataset.account = state.account;
    note.replaceChildren(notice);
  }
  notice.classList.toggle("catalog-update-warning", Boolean(failed || progress?.history_blocked));
  if (notice.textContent !== message) notice.textContent = message;
}

let refreshingReport = 0;
async function getJson(path) {
  const options = {cache: "no-store"};
  if (refreshingReport && refreshingReport === state.request &&
      /^\/api\/(?:(?:workspace\/)?analytics|reports?)(?:[-/?]|$)/.test(path)) {
    options.headers = {"X-CRM-Refresh-Report": "1"};
  }
  const response = await fetch(path, options);
  if (!response.ok) {
    const message = response.status === 401 ? "Сессия истекла. Войдите снова."
      : response.status === 403 ? "Нет доступа к этому разделу." : "Попробуйте обновить раздел ещё раз.";
    throw Object.assign(new Error(message), {status: response.status});
  }
  return response.json();
}

function showError(message) {
  $("#sourceNote").classList.add("error");
  $("#sourceNote").textContent = "";
  $("#content").innerHTML = `<section class="card empty"><h2>Данные не открылись</h2><p>${escapeHtml(message)}</p></section>`;
}

function renderAccountStatus() {
  const pill = $("#modeBadge");
  if (!pill) return;
  const account = state.meta?.accounts.find(item => item.id === state.activeCabinet);
  const demo = state.meta?.mode === "demo";
  const status = account?.status;
  const readOnly = !demo && account?.message_mode === "read_only";
  const labels = {connected: "ПОДКЛЮЧЁН", ready: "ГОТОВ", not_configured: "НЕТ ТОКЕНА"};
  const label = demo ? "ДЕМОРЕЖИМ"
    : !account ? "НЕТ КАБИНЕТА"
    : account.configured === undefined ? "РАБОЧИЙ РЕЖИМ"
    : status === "syncing" ? "ЗАГРУЖАЕМ ЧАТЫ"
    : status === "error" ? "ОШИБКА ПОДКЛЮЧЕНИЯ"
    : status === "partial" ? "ЧАТЫ ПОДКЛЮЧЕНЫ"
    : !account.configured ? "API НЕ НАСТРОЕН"
    : readOnly ? "ТОЛЬКО ЧТЕНИЕ" : labels[status] || "API НЕ ПРОВЕРЕН";
  if (pill.textContent !== label) pill.textContent = label;
  pill.title = account ? account.name + " · " + label : label;
  pill.classList.toggle("read-only", readOnly && !["syncing", "error"].includes(status));
  pill.classList.toggle("syncing", !demo && status === "syncing");
  pill.classList.toggle("account-error", !demo && status === "error");
}

function setHeading() {
  const title = sectionTitles[state.section];
  const analytics = state.section === "analytics";
  const nav = $("#analyticsNavigation");
  nav.hidden = !analytics;
  if (!analytics) nav.replaceChildren();
  const top = $("#topTitle");
  const heading = $("#pageTitle");
  // Move the one page heading to the header when analytics replaces the cabinet strip.
  if (analytics && !heading.contains(top)) {
    top.before(heading);
    heading.replaceChildren(top);
  } else if (!analytics && heading.contains(top)) {
    heading.before(top);
    $(".page-head > div").append(heading);
  }
  top.textContent = state.section === "reviews" ? "Отзывы" : title;
  if (!analytics) heading.textContent = title;
  $(".page-head").hidden = analytics;
  const refresh = $("#refreshReport");
  refresh.hidden = state.section !== "reports" && (!analytics || state.analyticsTab === "pult");
  const host = state.section === "reports" ? $(".page-head") : $("#workspaceTools");
  if (refresh.parentElement !== host) host.append(refresh);
  const panel = analytics && window.WbAnalyticsWorkspace?.tabs[state.analyticsTab];
  document.title = (panel ? panel + " · " : "") + title + " · CRM поддержки";
  renderAccountStatus();
  $("#analyticsScopeWrap").hidden = !analytics || state.analyticsTab === "pult";
  updateAnalyticsPicker?.();
  cabinetPicker?.setVisible(Boolean(state.meta?.accounts.length));
  $(".cabinet-tabs-bar").hidden = state.section === "analytics";
  $("#workspaceConsultant").hidden = !["reviews", "questions"].includes(state.section);
  window.WbAIControls?.setContext(state.section, state.activeCabinet, accountName(state.activeCabinet));
  document.querySelectorAll("[data-section]").forEach((button) => {
    const active = button.dataset.section === state.section;
    button.classList.toggle("active", active);
    button.setAttribute("aria-current", active ? "page" : "false");
  });
}

function orderSearchToolbar() {
  const value = state.orderSrid || state.search;
  const existing = $("#workspaceSearch");
  if (existing?.dataset.orderAccount === state.account) {
    if (existing.value !== value) existing.value = value;
    return;
  }
  $("#toolbar").innerHTML = '<input id="workspaceSearch" class="search" type="search" placeholder="Поиск по заказам" aria-label="Поиск по разделу заказов" title="Поиск по тексту, артикулу или номеру заказа">';
  const search = $("#workspaceSearch");
  search.dataset.orderAccount = state.account;
  search.value = value;
  search.addEventListener("input", (event) => {
    state.search = event.target.value;
    state.orderSrid = "";
    state.orderPage = 1;
    state.reviewPage = 1;
    clearTimeout(orderSearchToolbar.timer);
    orderSearchToolbar.timer = setTimeout(() => {
      if (search.isConnected && state.section === "orders" && state.account === search.dataset.orderAccount) render();
    }, 220);
  });
}

function stars(rating) {
  if (!Number.isInteger(rating) || rating < 1 || rating > 5) return "Оценка не передана";
  return `${"★".repeat(rating)}${"☆".repeat(5 - rating)}`;
}

function amountLabel(amount, currency) {
  if (amount == null) return "Не передана";
  const numeric = Number(amount);
  if (!Number.isFinite(numeric)) return String(amount);
  const code = String(currency || "RUB");
  try {
    return new Intl.NumberFormat("ru-RU", {style: "currency", currency: code}).format(numeric);
  } catch {
    return `${new Intl.NumberFormat("ru-RU").format(numeric)} ${code}`;
  }
}

const fgNumber = (value) => new Intl.NumberFormat("ru-RU").format(value);

function fgDayLabel(value) {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ""));
  return match ? `${match[3]}.${match[2]}.${match[1]}` : String(value || "Дата не передана");
}

function fgChange(current, previous) {
  const change = current - previous;
  return `${change > 0 ? "+" : change < 0 ? "−" : ""}${fgNumber(Math.abs(change))}`;
}

function fgTrendMarkup(payload, accountId, nmId) {
  const points = (Array.isArray(payload.items) ? payload.items : [])
    .filter((item) => item.account_id === accountId && String(item.nm_id) === nmId)
    .sort((a, b) => String(a.date).localeCompare(String(b.date)));
  const heading = `<div class="fg-trend-head"><div><small>ИСТОРИЯ ОТЗЫВОВ SELLER</small><h3>Артикул ${escapeHtml(nmId)}</h3></div><span>${escapeHtml(accountName(accountId))}</span></div>`;
  if (!points.length) return `${heading}<p class="fg-trend-note">За этот период нет итогов Seller по артикулу.</p>`;
  const latest = points[points.length - 1];
  const previous = points.length > 1 ? points[points.length - 2] : null;
  const current = `<div class="fg-trend-current"><div><span>Всего уникальных отзывов</span><strong>${fgNumber(latest.total_count)}</strong>${previous ? `<small>${fgChange(latest.total_count, previous.total_count)} к предыдущей дате</small>` : ""}</div><div><span>Учтено в рейтинге</span><strong>${fgNumber(latest.counted_count)}</strong>${previous ? `<small>${fgChange(latest.counted_count, previous.counted_count)} к предыдущей дате</small>` : ""}</div></div>`;
  if (!previous) return `${heading}${current}<p class="fg-trend-note">Данные за ${escapeHtml(fgDayLabel(latest.date))}.</p>`;
  const rows = [...points].reverse().map((item) => `<div class="fg-trend-day"><time datetime="${escapeHtml(item.date)}">${escapeHtml(fgDayLabel(item.date))}</time><strong>${fgNumber(item.total_count)}</strong><strong>${fgNumber(item.counted_count)}</strong></div>`).join("");
  return `${heading}${current}<div class="fg-trend-history"><div class="fg-trend-day fg-trend-column-head"><span>Дата обновления</span><span>Всего</span><span>В рейтинге</span></div>${rows}</div>${payload.has_more ? '<p class="fg-trend-note">Показаны последние 14 дат.</p>' : ""}`;
}


function chatLink(accountId, chatId) {
  if (!chatId) return "";
  return `<a class="button-link" href="/?account_id=${encodeURIComponent(accountId)}&chat_id=${encodeURIComponent(chatId)}">Открыть связанный чат</a>`;
}

function copyBlock(label, value) {
  return value ? `<div class="review-copy"><strong>${escapeHtml(label)}</strong><p>${escapeHtml(value)}</p></div>` : "";
}

function safeMediaUrl(value) {
  if (document.documentElement.dataset.readOnly === "yes") return "";
  if (value && typeof value === "object") value = value.fullSizeUrl || value.link || value.url || value.fullSize || value.photoUrl || value.videoUrl || value.src || value.path || value.thumbUrl || value.previewImage;
  try {
    const raw = String(value || "").trim();
    const url = new URL(raw.startsWith("//") ? `https:${raw}` : raw);
    return url.protocol === "https:" && !url.username && !url.password ? url.href : "";
  } catch { return ""; }
}

function mediaBlock(item) {
  const files = WbCustomerMedia.entries(item, "review");
  const groups = {photo: "Фото покупателя", video: "Видео покупателя", file: "Файлы покупателя"};
  return Object.entries(groups).map(([kind, label]) => {
    const rows = files.filter(file => file.kind === kind);
    if (!rows.length) return "";
    const links = rows.map((file, index) =>
      '<span class="review-attachment">' + WbCustomerMedia.links(file, "Вложение " + (index + 1), "button-link") + '</span>');
    return '<div class="review-copy"><strong>' + label + '</strong><div class="tag-row">' + links.join("") + '</div></div>';
  }).join("");
}

function replyEditor(kind, item) {
  const sourceId = kind === "review" ? item.feedback_id : item.question_id;
  const key = editorKey(kind, item.account_id, sourceId);
  const incoming = {text: item.draft_text || "", revision: item.draft_revision || "empty", updated_at: item.draft_updated_at};
  let memory = editorMemory.get(key);
  if (!memory) {
    memory = {text: incoming.text, dirty: false, edits: 0};
    receiveDraft(memory, incoming);
    editorMemory.set(key, memory);
  } else if (!memory.pending && incoming.revision !== memory.revision && (incoming.updated_at || "") >= memory.stamp) {
    if (memory.dirty) {
      if (!memory.conflict || (incoming.updated_at || "") >= (memory.conflict.updated_at || "")) memory.conflict = incoming;
    } else {
      receiveDraft(memory, incoming);
      memory.text = incoming.text;
    }
  }
  const locked = memory.pending || memory.conflict ? "disabled" : "";
  const isQuestion = kind === "question";
  const reviewState = kind === "review" ? WbReviewWorkspace.answerState(item) : null;
  const alreadyAnswered = kind === "review" ? reviewState === "answered" : Boolean(item.is_answered || item.answer_text);
  const unconfirmedQuestion = isQuestion && !alreadyAnswered && item.is_answered !== false;
  const uncertainHistory = reviewState === "unknown" && Boolean(item.previous_seller_answer);
  const canSend = Boolean(state.meta?.reply_actions?.[item.account_id]?.[kind]) && !alreadyAnswered && !unconfirmedQuestion
    && reviewState !== "rating_only" && !uncertainHistory && !item.reply_action_status;
  const actionLabels = {pending: "Идёт отправка", indeterminate: "Результат отправки уточняется",
    accepted_unverified: "WB принял запрос", verified: "WB подтвердил ответ"};
  const destination = item.reply_action_audience === "author" ? " · только автору" : "";
  const sendStatus = item.reply_action_status
    ? `${actionLabels[item.reply_action_status] || "Попытка отправки сохранена"}${destination}. Повторная отправка закрыта.`
    : alreadyAnswered ? "Ответ уже сохранён в WB."
    : unconfirmedQuestion ? "WB не подтвердил, что вопрос без ответа. Пока можно только подготовить черновик."
    : reviewState === "rating_only" ? "Для оценки без текста ИИ и отправка в WB недоступны."
    : uncertainHistory ? "В CRM есть прежний ответ. До уточнения статуса в WB отправка закрыта."
    : "Для отправки нужны вход в CRM и доступ кабинета к ответам WB.";
  const sendButton = (audience, label) => `<button type="button" class="${canSend ? "draft-send" : "draft-send-disabled"}" data-open-send="${audience}" ${canSend ? "" : "disabled"}>${label}</button>`;
  return `<details class="reply-editor" data-draft-editor data-kind="${kind}" data-account-id="${escapeHtml(item.account_id)}" data-source-id="${escapeHtml(sourceId)}" ${memory?.open ? "open" : ""}>
    <summary>${draftHeading(memory)}<span>Только в CRM</span></summary>
    <label class="draft-label">Текст ответа<textarea data-draft-text ${document.documentElement.dataset.readOnly !== "yes" ? 'aria-keyshortcuts="Control+S"' : ""} maxlength="5000" rows="4" placeholder="Напишите ответ покупателю">${escapeHtml(memory.text)}</textarea></label>
    <div class="draft-actions">
      ${isQuestion ? '<button type="button" data-question-templates>Шаблоны кабинета</button>' : ""}
      <button type="button" data-pult-operation="${kind}" data-pult-account="${escapeHtml(item.account_id)}" data-pult-record="${escapeHtml(sourceId)}" ${reviewState === "rating_only" ? 'disabled title="Для ИИ нужен текст отзыва"' : 'title="ИИ подготовит текст после подтверждения оплаты"'}>Подготовить ответ с ИИ</button>
      <button type="button" class="draft-delete" data-delete-draft ${locked || (memory.saved ? "" : "disabled")}>Удалить</button>
      ${sendButton("public", isQuestion ? "Отправить ответ" : "Отправить в WB")}
      ${isQuestion ? sendButton("author", "Отправить автору") : ""}
    </div>
    <p class="draft-status" role="status" data-draft-status>${escapeHtml(draftNotice(memory))}</p>
    <div data-draft-conflict>${draftConflict(memory)}</div>
    <p class="reply-send-note" data-send-status>${canSend ? "Для отправки WB потребуется ввести точный ID записи." : sendStatus}</p>
    <div class="draft-confirm" data-send-confirm hidden><p data-send-description></p>
      ${isQuestion ? '<label class="decline-check" data-decline-label hidden><input type="checkbox" data-decline-check>Подтверждаю отклонение вопроса на WB и отправку ответа только автору</label>' : ""}
      <label>Введите ID ${isQuestion ? "вопроса" : "отзыва"}: <strong>${escapeHtml(sourceId)}</strong><input type="text" data-send-confirmation autocomplete="off" placeholder="Точный ID записи"></label>
      <button type="button" data-confirm-send>Подтвердить отправку</button></div>
  </details>`;
}

function draftPath(editor) {
  const {accountId, sourceId, kind} = editor.dataset;
  return `/api/workspace/drafts/${kind}/${encodeURIComponent(accountId)}/${encodeURIComponent(sourceId)}`;
}

async function updateReplyDraft(editor, remove) {
  const entry = draftEntry(editor);
  if (!entry || entry.pending || entry.conflict) return;
  const value = entry.text.trim();
  if (!remove && !value) {
    editor.querySelector("[data-draft-status]").textContent = "Сначала введите текст ответа.";
    return;
  }
  const edits = entry.edits;
  const path = draftPath(editor);
  entry.pending = true;
  entry.error = "";
  refreshDraftEditors(entry);
  try {
    const url = remove ? path + "?base_revision=" + encodeURIComponent(entry.revision) : path;
    const response = await fetch(url, {method: remove ? "DELETE" : "PUT", headers: {"Content-Type": "application/json"},
      body: remove ? undefined : JSON.stringify({text: value, base_revision: entry.revision}), cache: "no-store"});
    const result = await response.json();
    if (response.status === 409 && result.detail?.code === "draft_changed") {
      entry.conflict = result.detail;
      entry.dirty = draftChanged(entry);
      return;
    }
    if (!response.ok) throw new Error(response.status === 401 ? "Войдите в CRM повторно." : `CRM вернула HTTP ${response.status}.`);
    receiveDraft(entry, result);
    if (edits === entry.edits) entry.text = result.text;
    entry.dirty = draftChanged(entry);
  } catch (error) {
    entry.error = `Не удалось изменить черновик: ${error.message}`;
  } finally {
    entry.pending = false;
    refreshDraftEditors(entry);
  }
}

// Each preview belongs to this rendering of this editor. Navigation discards its selection.
const reviewSuggestions = new WeakMap();

async function reviewSuggestion(editor, apply) {
  const {accountId, sourceId} = editor.dataset;
  if (editor.dataset.kind !== "review" || state.activeCabinet !== accountId) return;
  const entry = draftEntry(editor);
  const panel = editor.querySelector("[data-suggestion-preview]");
  const status = panel.querySelector("[data-suggestion-status]");
  const preview = panel.querySelector("[data-suggestion-text]");
  const applyButton = panel.querySelector("[data-apply-suggestion]");
  const loadButton = editor.querySelector("[data-load-suggestion]");
  const baseline = apply ? reviewSuggestions.get(editor) : {edits: entry.edits, revision: entry.revision};
  if (!baseline || loadButton.disabled) return;
  panel.hidden = false;
  applyButton.hidden = true;
  loadButton.disabled = true;
  reviewSuggestions.delete(editor);
  if (!apply) { preview.hidden = true; preview.textContent = ""; }
  status.textContent = "Проверяем предложение и версию черновика…";
  try {
    const url = `/api/workspace/reviews/${encodeURIComponent(accountId)}/${encodeURIComponent(sourceId)}/ai-suggestion`;
    const [payload, saved] = await Promise.all([getJson(url), getJson(draftPath(editor))]);
    if (!editor.isConnected || !editor.open || state.activeCabinet !== accountId) return;
    const suggestion = payload.suggestion;
    if (!suggestion || suggestion.source !== "external_crm_snapshot" || !suggestion.suggestion_id || !suggestion.text) {
      preview.hidden = true;
      status.textContent = "Для этого отзыва в CRM нет подтверждённого предложения.";
      return;
    }
    if (apply && (suggestion.suggestion_id !== baseline.id || suggestion.text !== preview.textContent)) {
      preview.hidden = true;
      status.textContent = "Предложение изменилось. Откройте его заново.";
      return;
    }
    preview.textContent = suggestion.text;
    preview.hidden = false;
    if (entry.revision !== baseline.revision || saved.revision !== baseline.revision || entry.edits !== baseline.edits
        || entry.conflict || entry.pending) {
      if (saved.revision !== entry.revision && !entry.pending && (saved.updated_at || "") >= entry.stamp) {
        entry.conflict = saved;
        refreshDraftEditors(entry);
      }
      status.textContent = "Черновик изменился. Проверьте текст и откройте предложение заново.";
      return;
    }
    const input = editor.querySelector("[data-draft-text]");
    const combined = entry.text ? entry.text + "\n\n" + suggestion.text : suggestion.text;
    if (combined.length > input.maxLength) {
      status.textContent = "Предложение не помещается в черновик. Можно скопировать нужную часть.";
      return;
    }
    if (!apply) {
      reviewSuggestions.set(editor, {...baseline, id: suggestion.suggestion_id});
      applyButton.textContent = entry.text ? "Добавить после своего текста" : "Вставить в черновик";
      applyButton.hidden = false;
      status.textContent = `Предложение из прежней CRM · импортировано ${dateLabel(suggestion.imported_at)}`;
      return;
    }
    input.value = combined;
    input.dispatchEvent(new Event("input", {bubbles: true}));
    status.textContent = "Текст добавлен в редактор. Ctrl+S — сохранить в CRM.";
  } catch {
    if (editor.isConnected) status.textContent = "Не удалось проверить предложение и версию черновика.";
  } finally {
    loadButton.disabled = false;
  }
}

async function sendOfficialReply(editor) {
  const text = editor.querySelector("[data-draft-text]").value.trim();
  const confirmation = editor.querySelector("[data-send-confirmation]").value.trim();
  const status = editor.querySelector("[data-send-status]");
  const audience = editor.dataset.audience;
  const privateReply = audience === "author";
  if (!["public", "author"].includes(audience)) return;
  if (privateReply && !editor.querySelector("[data-decline-check]")?.checked) {
    status.textContent = "Для личного ответа подтвердите отклонение вопроса.";
    return;
  }
  if (text.length < 2 || text.length > 5000) { status.textContent = "Для WB нужен ответ длиной от 2 до 5000 символов."; return; }
  if (confirmation !== editor.dataset.sourceId) { status.textContent = "ID не совпадает. Отправка не выполнена."; return; }
  const button = editor.querySelector("[data-confirm-send]");
  button.disabled = true;
  const choices = editor.querySelectorAll("[data-open-send]");
  choices.forEach(choice => { choice.disabled = true; });
  status.textContent = "Одна попытка отправки в WB…";
  try {
    const path = `/api/workspace/answers/${editor.dataset.kind}/${encodeURIComponent(editor.dataset.accountId)}/${encodeURIComponent(editor.dataset.sourceId)}`;
    const epoch = document.documentElement.dataset.restoreEpoch;
    const response = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({text, confirmation, audience, acknowledge_decline: privateReply,
        ...(epoch ? {restore_epoch: epoch} : {})}), cache: "no-store"});
    const result = await response.json();
    if (!response.ok) {
      status.textContent = typeof result.detail === "string" ? result.detail : `CRM вернула HTTP ${response.status}`;
      if (response.status < 500 && response.status !== 409) choices.forEach(choice => { choice.disabled = false; });
      return;
    }
    status.textContent = result.verified
      ? (privateReply ? "WB подтвердил текст ответа автору и отклонение вопроса." : "WB подтвердил текст ответа. Публикация зависит от модерации.")
      : "WB принял запрос. Подтверждение результата пока не получено.";
    editor.querySelector("[data-send-confirm]").hidden = true;
  } catch (_) {
    status.textContent = "Связь с CRM оборвалась. Результат неопределён; не повторяйте отправку до проверки в WB.";
  } finally {
    button.disabled = [...choices].every(choice => choice.disabled);
  }
}




function orderCard(item) {
  const officialUrl = item.official_srid && new URLSearchParams({
    section: "orders", account_id: item.account_id, srid: item.official_srid,
  });
  return `<article class="card">
    <div class="card-head"><div class="order-product">${item.product_photo_url && safeMediaUrl(item.product_photo_url) ? `<img class="order-photo" src="${escapeHtml(item.product_photo_url)}" alt="Фото товара" loading="lazy">` : ""}<div><div class="tag-row"><span class="tag purple">${escapeHtml(accountName(item.account_id))}</span></div><h2>${escapeHtml(item.product_name || "Товар не передан")}</h2></div></div><small>Сохранено в CRM: ${escapeHtml(dateLabel(item.observed_at))}</small></div>
    <div class="card-content"><div class="text-row"><span>ID в ленте</span><strong>${escapeHtml(item.feed_order_id)}</strong></div>
      ${item.status_raw ? `<div class="text-row"><span>Статус WB</span><strong>${escapeHtml(item.status_raw)}</strong></div>` : ""}
      ${item.created_raw ? `<div class="text-row"><span>Заказ создан</span><strong>${escapeHtml(dateLabel(item.created_raw))}</strong></div>` : ""}
      ${item.updated_raw ? `<div class="text-row"><span>Заказ обновлён в WB</span><strong>${escapeHtml(dateLabel(item.updated_raw))}</strong></div>` : ""}
      ${item.product_id_raw ? `<div class="text-row"><span>ID товара в ленте WB</span><strong>${escapeHtml(item.product_id_raw)}</strong></div>` : ""}
      ${item.vendor_code ? `<div class="text-row"><span>Артикул продавца</span><strong>${escapeHtml(item.vendor_code)}</strong></div>` : ""}
      ${item.brand_name ? `<div class="text-row"><span>Бренд</span><strong>${escapeHtml(item.brand_name)}</strong></div>` : ""}
      ${item.subject_name ? `<div class="text-row"><span>Предмет WB</span><strong>${escapeHtml(item.subject_name)}</strong></div>` : ""}
      ${typeof item.is_b2b === "boolean" ? `<div class="text-row"><span>Заказ B2B</span><strong>${item.is_b2b ? "Да" : "Нет"}</strong></div>` : ""}
      ${item.feedback_rating_raw != null ? `<div class="text-row"><span>Оценка отзывов WB</span><strong>${escapeHtml(item.feedback_rating_raw)}</strong></div>` : ""}
      ${item.product_rating_raw != null ? `<div class="text-row"><span>Рейтинг товара WB</span><strong>${escapeHtml(item.product_rating_raw)}</strong></div>` : ""}
      ${item.warehouse_title ? `<div class="text-row"><span>Склад</span><strong>${escapeHtml(item.warehouse_title)}</strong></div>` : ""}
      ${officialUrl ? `<a href="/workspace?${escapeHtml(officialUrl.toString())}">Открыть официальную запись заказа</a>` : ""}
    </div>
  </article>`;
}

function officialOrderCard(item) {
  const seller = item.seller_evidence;
  const updated = item.updated_at || item.observed_at;
  return `<article class="card official-order"><div class="card-head"><div><div class="tag-row"><span class="tag purple">${escapeHtml(accountName(item.account_id))}</span></div><h2>Заказ ${escapeHtml(item.srid)}</h2></div>${updated ? `<small>${escapeHtml(dateLabel(updated))}</small>` : ""}</div><div class="card-content">
    <div class="text-row"><span>Артикул WB</span><strong>${escapeHtml(item.nm_id || "Не передан")}</strong></div>
    <div class="text-row"><span>Статус WB</span><strong>${escapeHtml(item.status || "Не передан")}</strong></div>
    <div class="text-row"><span>Заказ создан</span><strong>${escapeHtml(dateLabel(item.created_at))}</strong></div>
    ${item.seller_price == null ? "" : `<div class="text-row"><span>Цена продавца WB</span><strong>${escapeHtml(item.currency ? amountLabel(item.seller_price, item.currency) : `${new Intl.NumberFormat("ru-RU").format(item.seller_price)} · валюта не передана`)}</strong></div>`}
    ${seller?.product_name ? `<div class="text-row"><span>Товар по ленте кабинета</span><strong>${escapeHtml(seller.product_name)}</strong></div>` : ""}
    ${seller?.vendor_code ? `<div class="text-row"><span>Артикул продавца по ленте кабинета</span><strong>${escapeHtml(seller.vendor_code)}</strong></div>` : ""}
    ${seller?.subject_name ? `<div class="text-row"><span>Предмет по ленте кабинета</span><strong>${escapeHtml(seller.subject_name)}</strong></div>` : ""}
  </div></article>`;
}

let viewAnimation;
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
reducedMotion.addEventListener("change", () => {
  if (reducedMotion.matches) viewAnimation?.cancel();
});

async function render(restoreScroll = null, background = false, manualReport = false) {
  if (!state.meta) return;
  stashEditors();
  const scrollY = restoreScroll === null ? window.scrollY : restoreScroll;
  if (state.section === "analytics") {
    if (!Object.hasOwn(WbAnalyticsWorkspace.tabs,state.analyticsTab)) state.analyticsTab = "overview";
    updateAnalyticsAccounts();
  }
  if (state.section === "reports" && document.documentElement.dataset.reportHistory !== "yes") {
    state.reportView = "summary";
  }
  state.account = state.section === "analytics" ? state.analyticsAccount : state.activeCabinet;
  syncUrl();
  setHeading();
  const reports = state.section === "reports";
  if (!reports) $("#sourceNote").classList.remove("error");
  const catalogViews = {
    reviews: [state.linkedFeedbackId, state.reviewMode, "review"],
    questions: [state.questionId, state.questionMode, "question"],
    returns: [state.returnId, "", "return"],
  };
  const catalogSection = catalogViews[state.section];
  const context = catalogSection ? JSON.stringify([state.section, state.account, ...catalogSection]) : "";
  const content = $("#content");
  const listScope = catalogSection && !catalogSection[0] && catalogSection[1]
    ? JSON.stringify([state.section, state.account]) : "";
  const sameList = listScope && content.dataset.listScope === listScope;
  const modeSwitch = sameList && context !== content.dataset.catalogContext;
  const view = JSON.stringify([state.section, state.account, catalogSection?.[1],
    state.section === "analytics" ? state.analyticsTab : state.section === "reports" ? state.reportView : ""]);
  const changedView = view !== content.dataset.view;
  if (changedView) viewAnimation?.cancel();
  content.dataset.view = view;
  content.dataset.listScope = listScope;
  // Retain results during a mode change only for the same seller and list.
  // Never leave actions on the old results clickable, even during a slow request.
  const pending = sameList && (modeSwitch || content.hasAttribute("data-view-pending"));
  content.toggleAttribute("data-view-pending", Boolean(pending));
  content.inert = Boolean(pending);
  if (!sameList || !window.scrollY) content.style.removeProperty("min-height");
  if (modeSwitch && window.scrollY) {
    const top = content.getBoundingClientRect().top;
    content.style.minHeight = Math.max(0, innerHeight - Math.max(0, top)) + "px";
  }
  if (reports) {
    if ($("#toolbar").hasChildNodes()) $("#toolbar").replaceChildren();
  } else if (!sameList && (!context || content.dataset.catalogContext !== context)) {
    const listPage = Boolean(catalogSection) || state.section === "orders";
    $("#sourceNote").textContent = listPage ? "" : "Загрузка…";
    if (listPage) content.innerHTML = '<div role="status" class="workspace-loading">Загрузка…</div>';
    else content.replaceChildren();
    const prefix = catalogSection?.[2];
    const toolbarAccount = prefix && $("#toolbar [data-" + prefix + "-toolbar]")?.getAttribute("data-" + prefix + "-toolbar");
    const keepOrderSearch = state.section === "orders" && $("#workspaceSearch")?.dataset.orderAccount === state.account;
    if (!keepOrderSearch && (!catalogSection || toolbarAccount !== state.account)) $("#toolbar").replaceChildren();
  }
  content.dataset.catalogContext = context;
  const request = ++state.request;
  refreshingReport = manualReport ? request : 0;
  const reportRefresh = $("#refreshReport");
  if (!reportRefresh.hidden) reportRefresh.setAttribute("aria-busy","true");
  const account = encodeURIComponent(state.account);
  try {
    if (state.section === "questions") {
      await WbQuestionWorkspace.display(request, background);
      return;
    }
    if (state.section === "reviews") {
      await WbReviewWorkspace.display(request, background);
      return;
    }
    if (state.section === "returns") {
      await WbReturnWorkspace.display(request, background);
      return;
    }
    if (state.section === "orders") {
      orderSearchToolbar();
      const filter = state.orderSrid ? "srid=" + encodeURIComponent(state.orderSrid) : "q=" + encodeURIComponent(state.search);
      const payload = await getJson(`/api/workspace/orders?account_id=${account}&${filter}&page=${state.orderPage}&page_size=50`);
      if (request !== state.request) return;
      if (state.orderSrid && !payload.official_items.length && !payload.items.length) {
        $("#sourceNote").textContent = accountName(state.account);
        content.innerHTML = '<section class="card empty"><h2>Заказ с этим SRID не найден в кабинете</h2><p>Измените номер в поле поиска, чтобы посмотреть другие сохранённые заказы.</p></section>';
        return;
      }
      const periods = (payload.captured_periods || []).map((item) => `${accountName(item.account_id)}: ${item.start} — ${item.end}${item.has_more_in_response ? " · загружена часть периода" : ""}`).join("; ");
      $("#sourceNote").textContent = periods ? `Доступный период ленты: ${periods}. История может быть неполной.` : "Показаны загруженные заказы. История может быть неполной.";
      const pages = payload.pages > 1 ? `<nav class="list-pages" aria-label="Страницы заказов"><button type="button" data-order-page="${payload.page - 1}" ${payload.page <= 1 ? "disabled" : ""}><i class="ws-glyph ws-back" aria-hidden="true"></i>Назад</button><span>Страница ${payload.page} из ${payload.pages}</span><button type="button" data-order-page="${payload.page + 1}" ${!payload.has_more ? "disabled" : ""}>Далее<i class="ws-glyph ws-next" aria-hidden="true"></i></button></nav>` : "";
      $("#content").innerHTML = (payload.official_items.length || payload.items.length) ? `${payload.official_items.length ? `<h2 class="section-label">По данным API WB</h2>${payload.official_items.map(officialOrderCard).join("")}` : ""}${payload.items.length ? `<h2 class="section-label">Лента заказов WB</h2>${payload.items.map(orderCard).join("")}` : ""}${pages}` : (payload.feed_total || payload.official_total) ? `<section class="card empty"><h2>На этой странице записей нет</h2><p>Вернитесь к предыдущей странице.</p></section>${pages}` : '<section class="card empty"><h2>Заказов пока нет</h2><p>Проверьте выбранный кабинет и фильтры.</p></section>';
      document.querySelectorAll("[data-order-page]").forEach((button) => button.addEventListener("click", () => {state.orderPage = Number(button.dataset.orderPage); render(); window.scrollTo({top: 0, behavior: "smooth"});}));
      return;
    }
    if (state.section === "reports") {
      await WbReportWorkspace.render({state, request, getJson, accountName, rerender: render, background});
      return;
    }
    const {ctx, main, legacy} = WbAnalyticsWorkspace.mount(request);
    const tab = state.analyticsTab;
    if (tab !== "pult" && !ctx.accountId) {
      main.innerHTML = '<section class="card an-empty" role="alert">Выбранные кабинеты недоступны. Проверьте список кабинетов для аналитики.</section>';
      return;
    }
    const loadInto = async (container, load) => {
      container.setAttribute("aria-busy","true");
      container.innerHTML = '<p class="an-empty" role="status">Загрузка данных…</p>';
      try { await load(); }
      catch (error) { if (ctx.isCurrent()) WbAnalyticsWorkspace.error(container,error); }
      finally { if (ctx.isCurrent()) container.removeAttribute("aria-busy"); }
    };
    if (tab === "overview") {
      await loadInto(main, () => WbAnalyticsOverview.display(main,ctx));
      return;
    }
    if (tab === "finance") {
      await loadInto(main, () => WbFinance.display(main,ctx));
      return;
    }
    if (tab === "pult") {
      await loadInto(main, () => WbPultAnalytics.display(main,ctx));
      return;
    }
    if (tab === "staff" || tab === "products") {
      legacy.remove();
      await loadInto(main, () => WbAnalyticsDimensions.display(main,ctx,tab));
      return;
    }
    if (tab === "returns") {
      legacy.remove();
      await loadInto(main, () => WbAnalyticsOverview.display(main,ctx,"claims"));
      return;
    }
    if (tab === "reviews") {
      await Promise.all([
        loadInto(main, () => WbAnalyticsOverview.display(main,ctx,"reviews")),
        loadInto(legacy, () => WbAnalyticsLegacy.display(legacy,ctx,tab)),
      ]);
      return;
    }
    await loadInto(legacy, () => WbAnalyticsLegacy.display(legacy,ctx,tab));
  } catch (error) {
    if (request === state.request && !(catalogSection && background)) showError(error.message || "Неизвестная ошибка");
  } finally {
    if (request === state.request) {
      refreshingReport = 0;
      reportRefresh.removeAttribute("aria-busy");
      content.removeAttribute("data-view-pending");
      content.inert = false;
      if (!background && changedView && !reducedMotion.matches) {
        // Fade only fresh results. Keep the active controls, focus and scroll position stable.
        const panel = reports ? $("#reportResults") : content;
        const start = pending ? Math.min(.9, Number(getComputedStyle(content).opacity)) : .82;
        viewAnimation = panel?.animate([{opacity: start}, {opacity: 1}],
          {duration: 190, easing: "cubic-bezier(.2,.7,.2,1)"});
      }
      // Restore once, before the next paint. A late callback must not undo new user scrolling.
      if ((!reports || restoreScroll !== null) && !modeSwitch && (!background || !catalogSection) && window.scrollY !== scrollY &&
          !document.activeElement?.matches("[data-fg-source]")) window.scrollTo(0, scrollY);
      requestAnimationFrame(() => {
        if (request === state.request) saveWorkspaceSection();
      });
    }
  }
}

async function start() {
  try {
    state.meta = await getJson("/api/workspace/meta");
    cabinetPicker = WbCabinetPicker.bind({
      accounts: () => state.meta.accounts, selected: () => state.openCabinets,
      apply: (ids, external) => applyWorkspaceCabinets(ids, external).catch(error => showError(error.message)),
    });
    const available = new Set(state.meta.accounts.map((item) => item.id));
    const savedOpen = readJson("wbcrm.visibleAccounts", null);
    state.openCabinets = Array.isArray(savedOpen) ? savedOpen.filter((id) => available.has(id)) : state.meta.accounts.map((item) => item.id);
    if (!state.openCabinets.length && state.meta.accounts.length) state.openCabinets = [state.meta.accounts[0].id];
    const requestedAccount = params.get("account_id");
    if (state.section === "analytics") {
      if (requestedAccount !== null) state.analyticsAccount = WbAnalyticsCabinets.restoreLink(requestedAccount);
      const previousCabinet = history.state?.fgCabinet || (params.get("panel") === "products"
        && location.hash === "#seller-fg" && params.get("active_cabinet"));
      if (available.has(previousCabinet)) {
        state.activeCabinet = previousCabinet;
        if (!state.openCabinets.includes(previousCabinet)) state.openCabinets.push(previousCabinet);
      }
    } else if (available.has(requestedAccount)) {
      state.activeCabinet = requestedAccount;
      if (!state.openCabinets.includes(requestedAccount)) state.openCabinets.push(requestedAccount);
    }
    if (!state.openCabinets.includes(state.activeCabinet)) state.activeCabinet = state.openCabinets[0] || "";
    if (!params.has("section") && !params.has("tab")) state.section = localStorage.getItem(`wbcrm.workspace.section.${state.activeCabinet}`) || state.section;
    if (!sectionTitles[state.section]) state.section = "reviews";
    if (state.section === "reviews" && available.has(requestedAccount)) {
      state.linkedFeedbackId = params.get("feedback_id")?.trim() || "";
    }
    const savedScroll = restoreWorkspaceSection(state.activeCabinet, state.section);
    if (state.section === "orders" && available.has(requestedAccount) && params.get("srid")?.trim()) {
      state.orderSrid = params.get("srid").trim();
      state.orderPage = 1;
    }
    if (state.section === "questions" && available.has(requestedAccount) && params.has("question_id")) {
      if (!state.questionId) state.questionListScroll = savedScroll;
      state.questionId = params.get("question_id")?.trim() || "";
    }
    if (state.section === "returns" && available.has(requestedAccount) && params.has("request_number")) {
      if (!state.returnId) state.returnListScroll = savedScroll;
      state.returnId = params.get("request_number")?.trim() || "";
      state.returnOrderOpen = params.get("panel") === "order";
    }
    if (state.section === "reports" && ["history", "summary"].includes(params.get("view"))) {
      state.reportView = document.documentElement.dataset.reportHistory === "yes" ? params.get("view") : "summary";
      if (params.get("from") === "analytics" && (requestedAccount === "all" || available.has(requestedAccount))) {
        if (state.reportView === "summary") state.reportSummaryAccount = requestedAccount;
        else {
          state.reportAccount = requestedAccount;
          state.reportPage = 1;
        }
      }
    }
    const linkedPanel = params.get("panel");
    if (state.section === "analytics" && Object.hasOwn(WbAnalyticsWorkspace.tabs,linkedPanel)) {
      state.analyticsTab = linkedPanel;
    }
    renderCabinetTabs();
    updateAnalyticsAccounts();
    window.addEventListener("storage", event => {
      if (event.key === "wbcrm.cabinet-registry.changed") refreshWorkspaceMeta().then(() => renderCabinetTabs(false)).catch(() => {});
    });
    $("#cabinetTabs").addEventListener("click", (event) => {
      const close = event.target.closest("[data-close-cabinet]");
      if (close) { setCabinetOpen(close.dataset.closeCabinet, false); return; }
      const tab = event.target.closest("[data-account-tab]");
      if (tab) switchCabinet(tab.dataset.accountTab);
    });
    window.addEventListener("beforeunload", saveWorkspaceSection);
    document.querySelectorAll("[data-section]").forEach((button) => button.addEventListener("click", () => {
      if (button.dataset.section === "returns" && state.section === "returns" && state.returnId) {
        state.returnId = "";
        state.returnOrderOpen = false;
        render(state.returnListScroll);
        return;
      }
      if (button.dataset.section === "questions" && state.section === "questions" && state.questionId) {
        state.questionId = "";
        render(state.questionListScroll);
        return;
      }
      if (button.dataset.section === state.section && !state.linkedFeedbackId) return;
      saveWorkspaceSection();
      state.linkedFeedbackId = "";
      state.orderSrid = "";
      state.section = button.dataset.section;
      const scrollY = restoreWorkspaceSection(state.activeCabinet, state.section);
      render(scrollY);
    }));
    $("#refreshReport").addEventListener("click", async event => {
      const button = event.currentTarget;
      if (button.hidden || button.hasAttribute("aria-busy")) return;
      if (state.section === "analytics") {
        if (state.analyticsTab === "pult" || WbAnalyticsWorkspace.pendingEdits(true)) return;
      } else if (state.section !== "reports") return;
      await render(null, false, true);
    });
    $("#refreshWorkspace")?.addEventListener("click", async () => {
      const button = $("#refreshWorkspace");
      button.disabled = true;
      button.querySelector("span").textContent = "Обновляем…";
      try {
        if (await refreshWorkspaceMeta()) return;
        renderCabinetTabs(false);
        await render();
      } catch (error) {
        showError(error.message || "Не удалось обновить данные");
      } finally {
        button.disabled = false;
        button.querySelector("span").textContent = "Обновить";
      }
    });
    const linked = state.linkedFeedbackId || (state.section === "questions" && params.has("question_id"))
      || (state.section === "returns" && params.has("request_number"));
    await render(linked ? 0 : savedScroll);
    setInterval(async () => {
      if (document.visibilityState !== "visible" || document.querySelector("#workspaceSettings[open], #workspacePersonalSettings[open]")) return;
      try {
        if (await refreshWorkspaceMeta()) return;
        const note = $("#sourceNote");
        const freshness = note.querySelector("[data-catalog-freshness]");
        const matching = freshness?.dataset.catalogFreshness === state.section && freshness.dataset.account === state.account;
        if (["reviews","questions"].includes(state.section) && !note.classList.contains("error") &&
            (matching || !note.hasChildNodes())) {
          showCatalogFreshness(note);
        }
        if (document.activeElement?.closest("#cabinetTabs, #cabinetPicker")) {
          window.WbNavigationCounts?.render(state.meta.accounts.find((item) => item.id === state.activeCabinet));
          if (state.section === "returns") await WbReturnWorkspace.refreshProtectedDeadlines();
          return;
        }
        renderCabinetTabs(false);
        if (window.WbReturnWorkspace?.protectInteraction()) {
          await WbReturnWorkspace.refreshProtectedDeadlines();
          return;
        }
        if (refreshingReport || hasOpenEditor() || document.activeElement?.matches("input, select, textarea")
            || document.querySelector(".fg-detail-row") || window.WbReviewWorkspace?.protectInteraction()
            || window.WbQuestionWorkspace?.protectInteraction()
            || window.WbReportWorkspace?.protectInteraction?.()
            || window.WbAnalyticsWorkspace?.protectInteraction()) return;
        await render(null, true);
      } catch (_) {
        // Последние сохранённые данные остаются на экране при временной ошибке.
      }
    }, 30000);
  } catch (error) {
    if (!state.meta) {
      $("#pageTitle").textContent = sectionTitles[state.section] || "Рабочие разделы";
      $("#topTitle").textContent = state.section === "reviews" ? "Отзывы" : $("#pageTitle").textContent;
      if ($("#modeBadge")) $("#modeBadge").textContent = "НЕТ ДАННЫХ";
      if ($("#refreshWorkspace")) $("#refreshWorkspace").onclick = () => window.location.reload();
    }
    showError(error.message || "Не удалось открыть локальные данные CRM");
  }
}

$("#content").addEventListener("click", (event) => {
  const action = event.target.closest("[data-delete-draft], [data-keep-draft], [data-take-draft], [data-load-suggestion], [data-apply-suggestion], [data-open-send], [data-confirm-send]");
  if (!action) return;
  const editor = action.closest("[data-draft-editor]");
  if (!editor) return;
  if (action.matches("[data-load-suggestion], [data-apply-suggestion]")) {
    reviewSuggestion(editor, action.hasAttribute("data-apply-suggestion")); return;
  }
  if (action.matches("[data-keep-draft], [data-take-draft]")) {
    const entry = draftEntry(editor);
    if (!entry?.conflict) return;
    receiveDraft(entry, entry.conflict);
    if (action.hasAttribute("data-take-draft")) entry.text = entry.saved;
    entry.dirty = draftChanged(entry);
    entry.edits++;
    entry.conflict = null;
    entry.error = "";
    refreshDraftEditors(entry);
    return;
  }
  if (action.hasAttribute("data-open-send")) {
    const privateReply = action.dataset.openSend === "author";
    editor.dataset.audience = action.dataset.openSend;
    editor.querySelector("[data-send-confirm]").hidden = false;
    const decline = editor.querySelector("[data-decline-label]");
    if (decline) {
      decline.hidden = !privateReply;
      editor.querySelector("[data-decline-check]").checked = false;
    }
    editor.querySelector("[data-send-description]").textContent = privateReply
      ? "WB отклонит вопрос. Ответ получит только автор, вопрос и ответ не появятся в карточке товара."
      : "WB получит ответ для публикации в карточке товара после модерации.";
    editor.querySelector("[data-confirm-send]").textContent = privateReply ? "Отклонить и отправить автору" : "Подтвердить отправку";
    const confirmation = editor.querySelector("[data-send-confirmation]");
    confirmation.value = "";
    confirmation.focus();
    return;
  }
  if (action.hasAttribute("data-confirm-send")) { sendOfficialReply(editor); return; }
  if (action.hasAttribute("data-delete-draft")) updateReplyDraft(editor, true);
});

// Save only the reply containing focus. Never select an editor by index
// or infer the destination from the most recently opened cabinet.
$("#content").addEventListener("keydown", event => {
  if (!["questions", "reviews"].includes(state.section) || event.defaultPrevented || !event.ctrlKey ||
      event.shiftKey || event.altKey || event.metaKey ||
      !(event.code === "KeyS" || ["s", "ы"].includes(event.key.toLowerCase()))) return;
  const editor = event.target.closest("details[data-draft-editor][open]");
  if (!editor || editor.dataset.kind !== (state.section === "reviews" ? "review" : "question")) return;
  event.preventDefault();
  if (event.repeat || event.isComposing || document.documentElement.dataset.readOnly === "yes" ||
      editor.dataset.accountId !== state.activeCabinet) return;
  const entry = draftEntry(editor);
  if (!entry || entry.pending || entry.conflict || (!entry.dirty && entry.saved)) return;
  updateReplyDraft(editor, false);
});

$("#content").addEventListener("input", (event) => {
  if (!event.target.matches("[data-draft-text]")) return;
  const editor = event.target.closest("[data-draft-editor]");
  if (!editor) return;
  const entry = draftEntry(editor);
  entry.text = event.target.value;
  entry.open = editor.open;
  entry.dirty = draftChanged(entry);
  entry.error = "";
  entry.edits++;
  editor.querySelector("summary").firstChild.textContent = draftHeading(entry);
  editor.querySelector("[data-draft-status]").textContent = draftNotice(entry);
});

start();
