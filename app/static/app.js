const localStorage = WbCabinetPicker.storage();

const settingsView = document.documentElement.dataset.workspaceSettings === "yes";
function notifyWorkspace(type) {
  if (settingsView && window.parent !== window) {
    window.parent.postMessage({type, scope: document.documentElement.dataset.crmUserScope}, location.origin);
  }
}

const DEFAULT_TEMPLATES = [
  { id: "check", title: "Сейчас проверим", text: "Здравствуйте! Сейчас всё проверим." },
  { id: "photo", title: "Запросить фото", text: "Пожалуйста, пришлите фото товара и упаковки." },
  { id: "specialist", title: "Передано специалисту", text: "Спасибо! Передали информацию специалисту." },
];
const DEVELOPER_THEMES = new Set(["dota", "elden"]);
const READ_ONLY = document.documentElement.dataset.readOnly === "yes";

function readJson(key, fallback) {
  try {
    const value = JSON.parse(localStorage.getItem(key));
    return value ?? fallback;
  } catch (_) {
    return fallback;
  }
}

const CHAT_FILTER_DEFAULTS = Object.freeze({
  report_filter: "all", note_filter: "all", article: "", category: "",
  date_from: "", date_to: "", review_filter: "all", review_rating: "",
  review_status: "", return_filter: "all", return_status: "",
});

function normalizeChatFilters(input = {}) {
  const result = {...CHAT_FILTER_DEFAULTS};
  for (const key of ["report_filter", "note_filter", "review_filter", "return_filter"]) {
    const allowed = key === "report_filter" ? ["all", "missing", "draft", "complete"] : ["all", "present", "absent"];
    if (allowed.includes(input[key])) result[key] = input[key];
  }
  for (const key of ["article", "category", "return_status"]) result[key] = String(input[key] || "").trim().slice(0, key === "category" ? 180 : key === "return_status" ? 80 : 120);
  for (const key of ["date_from", "date_to"]) if (/^\d{4}-\d{2}-\d{2}$/.test(input[key] || "")) result[key] = input[key];
  if (["1", "2", "3", "4", "5"].includes(String(input.review_rating || ""))) result.review_rating = String(input.review_rating);
  const statuses = ["visible", "temporarily_hidden", "deleted_by_user", "excluded", "complaint_approved", "other", "unknown"];
  if (statuses.includes(input.review_status)) result.review_status = input.review_status;
  if (result.review_filter === "absent") { result.review_rating = ""; result.review_status = ""; }
  if (result.return_filter === "absent") result.return_status = "";
  return result;
}

function readChatFilters(accountId) {
  return normalizeChatFilters(readJson(`wbcrm.chatFilters.${accountId}`, {}));
}

const preferences = {
  theme: localStorage.getItem("wbcrm.theme") || "light",
  visibleAccounts: readJson("wbcrm.visibleAccounts", null),
  defaultAccount: localStorage.getItem("wbcrm.defaultAccount") || "",
  saveDrafts: localStorage.getItem("wbcrm.saveDrafts") !== "false",
  showPreviews: localStorage.getItem("wbcrm.showPreviews") !== "false",
  sendMode: localStorage.getItem("wbcrm.sendMode") || "ctrl",
};

const state = {
  accounts: [],
  accountsLoaded: false,
  accountId: localStorage.getItem("wbcrm.account") || preferences.defaultAccount,
  chats: [],
  chatCounts: { all: 0, unread: 0 },
  shownTotal: 0,
  chatsTruncated: false,
  chatNextCursor: null,
  chatLoadMoreBusy: false,
  messageLoadBusy: false,
  activeChat: null,
  filter: localStorage.getItem(`wbcrm.filter.${localStorage.getItem("wbcrm.account") || preferences.defaultAccount}`) || "all",
  chatFilters: readChatFilters(localStorage.getItem("wbcrm.account") || preferences.defaultAccount),
  pendingChatFilterRefresh: false,
  searchTimer: null,
  chatsRequestId: 0,
  chatRequestId: 0,
  chatDetails: new Map(),
  chatLists: new Map(),
  renderedChatListKey: null,
  chatListRevision: null,
  chatListSnapshot: null,
  chatSnapshotLimited: false,
  lastFullChatRefresh: 0,
  chatListLoadingId: 0,
  chatSnapshotWarningShown: false,
  noteDrafts: new Map(),
  restoringMessageScroll: false,
  accountPollTimer: null,
  accountPollBusy: false,
  readMarksUpdatedAt: 0,
  developerMode: false,
  templates: readJson("wbcrm.templates", DEFAULT_TEMPLATES),
};
const chatWindow = {heights: new Map(), signature: "", version: 0, range: "", frame: 0, observer: null};
const CHAT_WINDOW_LIMIT = 80;
const CHAT_WINDOW_ESTIMATE = 140;
if (!Array.isArray(state.templates)) state.templates = [...DEFAULT_TEMPLATES];

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];

async function api(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: typeof FormData !== "undefined" && options.body instanceof FormData ? options.headers : { "Content-Type": "application/json", ...(options.headers || {}) },
  });
  let payload = {};
  try { payload = await response.json(); } catch (_) { /* пустой ответ */ }
  if (!response.ok) {
    if (payload.detail?.code === "report_edit_conflict") {
      throw Object.assign(new Error("Эти поля уже изменены в другом окне."), {conflicts: payload.detail.fields});
    }
    if (payload.detail === "report_author_or_manager_required") throw new Error("Право редактирования изменилось. Откройте отчёт заново.");
    const message = Array.isArray(payload.detail) ? "Проверьте заполнение полей" : payload.detail || `Ошибка ${response.status}`;
    throw Object.assign(new Error(message), {status: response.status});
  }
  return payload;
}

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>'"]/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;",
  }[char]));
}

function formatTime(value, withDate = false) {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "—";
  return new Intl.DateTimeFormat("ru-RU", withDate
    ? { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow" }
    : { hour: "2-digit", minute: "2-digit", timeZone: "Europe/Moscow" }).format(date);
}

const chatDateTime = new Intl.DateTimeFormat("ru-RU", {
  timeZone:"Europe/Moscow", day:"2-digit", month:"2-digit", year:"2-digit", hour:"2-digit", minute:"2-digit"
});

function formatChatDate(value) {
  const stamp = Date.parse(value);
  return value && Number.isFinite(stamp) && stamp > 0 ? chatDateTime.format(stamp).replace(",", "") : "—";
}

function formatCaseDate(value) {
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)) {
    return `${value.slice(8, 10)}.${value.slice(5, 7)}.${value.slice(0, 4)}`;
  }
  if (!value) return "—";
  const stamp = typeof value === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?$/.test(value) ? value + "Z" : value;
  const date = new Date(stamp);
  return Number.isNaN(date.getTime()) ? "—" : new Intl.DateTimeFormat("ru-RU", {
    day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit",
    timeZone: "Europe/Moscow"
  }).format(date);
}

function formatMoney(value, currency = "RUB") {
  if (value === null || value === undefined || value === "") return "—";
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  try {
    return new Intl.NumberFormat("ru-RU", { style: "currency", currency, maximumFractionDigits: 2 }).format(number);
  } catch (_) {
    return `${number.toLocaleString("ru-RU")} · валюта не указана`;
  }
}

let activeReport = null;
let reportExclusionPending = null;
let reportEditor = null;
let reportWindowRevision = 0;
let reportSummaryRevision = 0;
let viewedFollowUp = null;
let resolvingFollowUp = null;
let operationFormRevision = 0;
let reportHistoryRequest = 0;
const reportSaveTimers = new Map();
const reportSaves = new Map();
let reportSaveQueue = Promise.resolve();
let activeOperationId = null;
let pendingOperationCreate = null;

const operationTypeNames = Object.fromEntries(
  $$('#reportOperationForm [name="operation_type"] option').map((option) => [option.value, option.textContent])
);

function reportFields() {
  return Object.fromEntries(new FormData($("#reportForm")));
}

function reportReviewUrl(account, id) {
  return "/workspace?" + new URLSearchParams({section: "reviews", account_id: account, feedback_id: id});
}

function renderReplacementReview() {
  const form = $("#reportForm"), report = activeReport;
  const section = $("#reportReplacement"), input = form.elements.replacement_feedback_id;
  const note = $("#reportReplacementStatus"), link = $("#reportReplacementLink");
  const visible = report && form.elements.negative_result.value === "generated";
  section.classList.toggle("hidden", !visible);
  link.classList.add("hidden");
  link.removeAttribute("href");
  note.dataset.verified = "false";
  if (!visible) {
    // Keep this control in FormData so switching outcomes also clears the saved ID.
    input.value = "";
    note.textContent = "";
    return;
  }
  const id = reportText(input.value);
  const current = ["negative_result", "review_feedback_id", "replacement_feedback_id", "nm_id"]
    .every(key => reportText(form.elements.namedItem(key).value) === reportText(report[key]));
  if (!current) {
    note.textContent = "Проверка обновится после сохранения.";
    return;
  }
  const verified = report.replacement_verified === true && Boolean(id);
  note.dataset.verified = String(verified);
  const title = verified ? "Новый отзыв подтверждён" : "Новый отзыв не подтверждён";
  note.textContent = report.replacement_note ? title + ". " + report.replacement_note : title;
  if (id) {
    link.href = reportReviewUrl(report.account_id, id);
    link.classList.remove("hidden");
  }
}

function renderReportExclusion(report) {
  const button = $("#toggleReportExclusion"), note = $("#reportExclusionNote");
  const excluded = report?.excluded_from_statistics === true;
  button.classList.toggle("hidden", !report || report.can_edit !== true);
  button.textContent = excluded ? "Вернуть в статистику" : "Завершить без негатива";
  button.disabled = reportExclusionPending === report?.id;
  note.classList.toggle("hidden", !excluded);
}

function isOpenReport(report, revision) {
  return revision === reportWindowRevision && activeReport?.id === report.id
    && activeReport.account_id === report.account_id;
}

function renderChatReport(chat) {
  const summary = chat.report_summary;
  const status = $("#chatReportStatus"), button = $("#reportButton");
  const key = summary?.follow_up?.pending ? "follow-up" : summary?.status;
  status.dataset.state = key || "";
  status.textContent = ({restricted: "Отчёт другого сотрудника", missing: "Отчёт отсутствует", draft: "Отчёт требует заполнения", complete: "Отчёт заполнен",
    excluded_from_statistics: "Завершён без негатива · вне статистики",
    "follow-up": "Повторное обращение"})[key] || "Статус отчёта уточняется";
  button.textContent = key === "missing" ? "Создать отчёт" : "Открыть отчёт";
  button.disabled = summary?.can_view === false || (key === "missing" && summary.can_create !== true);
  button.title = button.disabled ? (key === "restricted" ? "Доступ появится после подтверждённого ответа покупателю" : "Нет прав на создание отчёта") : "";
  if (!activeReport || activeReport.account_id !== chat.account_id || activeReport.chat_id !== chat.id) return;
  if (summary?.id === activeReport.id && activeReport.can_edit !== summary.can_edit) {
    activeReport.can_edit = summary.can_edit === true;
    $("#reportForm").querySelectorAll("input,select,textarea,button").forEach(field => {field.disabled = !activeReport.can_edit;});
    $("#addReportOperation").disabled = !activeReport.can_edit;
    if (!activeReport.can_edit) {
      clearTimeout(reportSaveTimers.get(activeReport.id));
      reportSaveTimers.delete(activeReport.id);
      reportEditor = null;
      $("#reportConflict").classList.add("hidden");
      $("#retryReportEdit").classList.add("hidden");
      hideOperationForm();
      $("#reportSaveState").textContent = reportReadOnlyNote;
    } else if (!$("#reportForm").classList.contains("hidden")) {
      $("#reportSaveState").textContent = "Редактирование доступно. Изменения сохраняются автоматически.";
      startReportEditor(activeReport);
    }
    renderReportOperations(activeReport.operations || []);
    renderReportExclusion(activeReport);
  }
  const follow = summary?.follow_up;
  const pending = summary?.id === activeReport.id && follow?.pending === true;
  $("#reportFollowUp").classList.toggle("hidden", !pending);
  if (!pending) return;
  const changed = viewedFollowUp !== follow.message_id;
  const at = follow.received_at ? " · " + formatTime(follow.received_at, true) + " МСК" : "";
  $("#reportFollowState").textContent = (changed ? "Есть новое сообщение покупателя" : "Сообщение покупателя") + at;
  const finish = $("#finishFollowUp");
  const editable = summary.can_edit === true && activeReport.can_edit === true;
  finish.classList.toggle("hidden", !editable);
  finish.textContent = changed ? "Посмотреть в чате" : "Завершить повторную обработку";
  finish.disabled = !editable || !Number.isSafeInteger(follow.message_id) || resolvingFollowUp === activeReport.id;
}

function acceptReportFacts(report, requestRevision) {
  const chat = state.activeChat;
  if (!chat || report.account_id !== chat.account_id || report.chat_id !== chat.id) return;
  if (requestRevision !== reportSummaryRevision) {
    refreshChatCase(chat).catch(() => {});
    return;
  }
  reportSummaryRevision++;
  chat.report_summary = {id: report.id,
    status: report.excluded_from_statistics ? "excluded_from_statistics" : report.status,
    excluded_from_statistics: report.excluded_from_statistics === true, can_create: false,
    can_edit: report.can_edit === true, follow_up: report.follow_up};
  renderChatReport(chat);
}

function fillReport(report, requestRevision) {
  const chat = state.activeChat;
  const modal = $("#reportModal");
  if (!chat || modal.classList.contains("hidden") || modal.dataset.storageKey !== workWindowKey(chat)
      || report.chat_id !== chat.id || report.account_id !== chat.account_id) return;
  localStorage.setItem(modal.dataset.storageKey, JSON.stringify({kind: "report", reportId: report.id}));
  activeReport = report;
  viewedFollowUp = report.follow_up?.pending ? report.follow_up.message_id : null;
  acceptReportFacts(report, requestRevision);
  renderChatReport(chat);
  const form = $("#reportForm");
  form.classList.remove("hidden");
  form.elements.replacement_feedback_id.value = "";
  for (const [key, value] of Object.entries(report)) {
    if (form.elements.namedItem(key)) form.elements.namedItem(key).value = value ?? "";
  }
  renderReportRelated(report);
  renderReplacementReview();
  const editable = report.can_edit === true;
  form.querySelectorAll("input,select,textarea,button").forEach((field) => { field.disabled = !editable; });
  $("#addReportOperation").disabled = !editable;
  renderReportExclusion(report);
  $("#completeReport").classList.toggle("hidden", report.status === "complete" || report.excluded_from_statistics === true);
  $("#reportSaveState").textContent = editable
    ? (report.excluded_from_statistics ? "Завершён без негатива · вне статистики"
      : report.status === "complete" ? "Завершён · изменения сохраняются автоматически" : "Черновик сохранён в локальной CRM")
    : reportReadOnlyNote;
  $("#reportOperations").classList.remove("hidden");
  $("#reportHistory").classList.remove("hidden");
  $("#reportHistory").dataset.loaded = "";
  renderReportOperations(report.operations || []);
  hideOperationForm();
  startReportEditor(report);
  if ($("#reportHistory").open) loadReportHistory().catch(() => {});
}

async function loadChatReports() {
  const chat = state.activeChat;
  if (!chat) return;
  const revision = reportWindowRevision;
  const payload = await api(`/api/chats/${chat.id}/reports?account_id=${encodeURIComponent(chat.account_id)}`);
  if (!sameChat(state.activeChat, chat) || revision !== reportWindowRevision
      || $("#reportModal").dataset.storageKey !== workWindowKey(chat)) return;
  $("#chatReportList").innerHTML = payload.reports.length ? payload.reports.map((report) =>
    `<button type="button" data-report-id="${report.id}">${escapeHtml(report.report_date)} · ${escapeHtml(report.employee_name || "Черновик")} · ${report.excluded_from_statistics ? "Без негатива · вне статистики" : report.status === "complete" ? "Завершён" : "В работе"}</button>`
  ).join("") : "<p>По этому чату отчётов пока нет.</p>";
  $("#newReport").classList.toggle("hidden", payload.reports.length > 0 || state.activeChat.report_summary?.can_create !== true);
  $$("#chatReportList [data-report-id]").forEach((button) => button.addEventListener("click", async () => {
    if (sameChat(state.activeChat, chat)) await openReportModal(Number(button.dataset.reportId));
  }));
  return payload.reports;
}

async function openReportModal(reportId = null, operationId = null, restoring = false, createIfMissing = false) {
  const chat = state.activeChat;
  const key = workWindowKey(chat);
  if (!key) return;
  const modal = $("#reportModal");
  flushScheduledReportEdit();
  hideChatWindows(modal);
  const revision = ++reportWindowRevision;
  if (!restoring) localStorage.removeItem(key);
  const current = () => revision === reportWindowRevision && sameChat(chat, state.activeChat)
    && modal.dataset.storageKey === key;
  modal.dataset.storageKey = key;
  activeReport = null;
  renderReplacementReview();
  viewedFollowUp = null;
  $("#newReport").classList.add("hidden");
  $("#chatReportList").textContent = "";
  $("#reportFollowUp").classList.add("hidden");
  $("#reportForm").classList.add("hidden");
  renderReportRelated(null);
  $("#reportOperations").classList.add("hidden");
  $("#reportHistory").classList.add("hidden");
  hideOperationForm();
  $("#reportContext").textContent = `${chat.buyer_name || "Покупатель"} · ${chat.product || "Товар не указан"} · ${chat.account_id}`;
  if (!restoring) modal.classList.remove("hidden");
  try {
    const reports = await loadChatReports();
    if (!reports || !current()) return;
    if (reportId && !reports.some((report) => report.id === reportId)) {
      if (restoring) localStorage.removeItem(key);
      else toast("Отчёт по ссылке не найден в этом чате", true);
      return;
    }
    const selected = reportId || reports[0]?.id;
    if (!selected) {
      if (createIfMissing && state.activeChat.report_summary?.can_create === true) await newReport();
      return;
    }
    if (reportSaves.has(selected)) {
      await reportSaves.get(selected).catch(() => {});
      if (!current()) return;
    }
    const requestRevision = reportSummaryRevision;
    const report = await api(`/api/reports/${selected}?account_id=${encodeURIComponent(chat.account_id)}`);
    if (!current() || report.id !== selected || report.chat_id !== chat.id || report.account_id !== chat.account_id) return;
    modal.classList.remove("hidden");
    fillReport(report, requestRevision);
    if (operationId && /^\d+$/.test(operationId)) {
      const item = $("#reportOperations").querySelector(`[data-operation-id="${operationId}"]`);
      if (item) {
        item.tabIndex = -1;
        item.focus({preventScroll: true});
        item.scrollIntoView({block: "center"});
      } else toast("Операция по ссылке не найдена в этом отчёте", true);
    }
  } catch (error) { if (current()) toast(error.message, true); }
}

async function newReport() {
  const chat = state.activeChat;
  const modal = $("#reportModal");
  const revision = reportWindowRevision;
  const current = () => sameChat(state.activeChat, chat) && revision === reportWindowRevision
    && !modal.classList.contains("hidden") && modal.dataset.storageKey === workWindowKey(chat);
  if (!chat || !current() || chat.report_summary?.can_create !== true) return;
  try {
    const report = await api(`/api/chats/${chat.id}/reports`, {method: "POST", body: JSON.stringify({account_id: chat.account_id})});
    if (!current() || report.chat_id !== chat.id || report.account_id !== chat.account_id) return;
    const requestRevision = reportSummaryRevision;
    const saved = await api(`/api/reports/${report.id}?account_id=${encodeURIComponent(chat.account_id)}`);
    if (!current() || saved.id !== report.id || saved.chat_id !== chat.id || saved.account_id !== chat.account_id) return;
    fillReport(saved, requestRevision);
    if (!saved.employee_name) $("#reportForm").elements.namedItem("employee_name").value = localStorage.getItem("wbcrm.report.employee") || "";
    await loadChatReports();
    chatFactsChanged();
  } catch (error) { if (current()) toast(error.message, true); }
}

const reportReadOnlyNote = "Только просмотр. Правки доступны автору, руководителю и сотруднику, который последним ответил покупателю через CRM.";

const reportText = value => String(value ?? "").trim();

function rememberReport(editor) {
  try {
    const changes = {};
    for (const key of editor.touched) {
      changes[key] = [editor.base[key], editor.values[key]];
    }
    if (Object.keys(changes).length) sessionStorage.setItem(editor.key, JSON.stringify(changes));
    else sessionStorage.removeItem(editor.key);
  } catch { /* Auto-save still works when tab storage is disabled. */ }
}

function startReportEditor(report) {
  $("#reportConflict").classList.add("hidden");
  $("#retryReportEdit").classList.add("hidden");
  reportEditor = null;
  if (!report.can_edit) return;
  $("#completeReport").disabled = false;
  const key = JSON.stringify(["wbcrm.report.pending", document.documentElement.dataset.crmUserScope,
    report.account_id, report.chat_id, report.id, report.created_at]);
  const values = reportFields();
  const editor = reportEditor = {key, values, base: {...values, status: report.status}, touched: new Set(),
    revision: reportWindowRevision, account: report.account_id, id: report.id, generation: 0, conflict: null};
  let restored;
  try { restored = JSON.parse(sessionStorage.getItem(key) || "{}"); } catch { return; }
  for (const field of Object.keys(values)) {
    const pair = restored?.[field];
    if (!Array.isArray(pair) || pair.length !== 2 || !pair.every(x => typeof x === "string")) continue;
    if (reportText(values[field]) === reportText(pair[1])) continue;
    editor.base[field] = pair[0];
    editor.touched.add(field);
    $("#reportForm").elements.namedItem(field).value = editor.values[field] = pair[1];
  }
  renderReplacementReview();
  rememberReport(editor);
  if (editor.touched.size) saveReport().catch(() => {});
}

function reportEdit() {
  const editor = reportEditor;
  if (!activeReport?.can_edit || !editor || editor.revision !== reportWindowRevision
      || editor.id !== activeReport.id || editor.account !== activeReport.account_id || editor.conflict) return null;
  renderReplacementReview();
  const data = reportFields();
  for (const key of Object.keys(data)) {
    if (data[key] !== editor.values[key]) editor.touched.add(key);
  }
  editor.values = data;
  editor.generation++;
  rememberReport(editor);
  return {reportId: editor.id, revision: editor.revision, data: {...data, account_id: editor.account},
    keys: [...editor.touched], generation: editor.generation, editor};
}

async function showReportConflict(editor, fields) {
  const fresh = await api(`/api/reports/${editor.id}?account_id=${encodeURIComponent(editor.account)}`);
  if (reportEditor !== editor || !isOpenReport(fresh, editor.revision)) return;
  const keys = fields.filter(k => Object.hasOwn(editor.values, k));
  if (!keys.length || !fresh.can_edit) return;
  editor.conflict = {fresh, keys};
  const box = $("#reportConflictValues");
  box.replaceChildren();
  for (const key of keys) {
    const line = document.createElement("p");
    line.textContent = (reportHistoryFieldNames[key] || key) + " в CRM · " + (fresh[key] || "пусто");
    box.append(line);
  }
  $("#reportConflict").classList.remove("hidden");
  $("#retryReportEdit").classList.add("hidden");
  $("#completeReport").disabled = true;
  $("#reportSaveState").textContent = "В форме остался ваш текст. Выберите, какую версию сохранить.";
}

function resolveReportEdit(useSaved) {
  const editor = reportEditor;
  if (!editor?.conflict || !activeReport?.can_edit || !isOpenReport(activeReport, editor.revision)) return;
  const {fresh, keys} = editor.conflict;
  for (const key of keys) {
    editor.base[key] = String(fresh[key] ?? "");
    if (useSaved) $("#reportForm").elements.namedItem(key).value = editor.base[key];
  }
  editor.conflict = null;
  $("#reportConflict").classList.add("hidden");
  $("#completeReport").disabled = false;
  saveReport().catch(() => {});
}

function flushScheduledReportEdit() {
  if (!activeReport || !reportSaveTimers.has(activeReport.id)) return;
  const chat = state.activeChat;
  saveReport().catch(error => { if (sameChat(chat, state.activeChat)) toast(error.message, true); });
}

function saveReport(status = null, edit = reportEdit()) {
  if (!edit) return reportSaveQueue;
  const {reportId, data, editor} = edit;
  clearTimeout(reportSaveTimers.get(reportId));
  reportSaveTimers.delete(reportId);
  const stillOpen = () => isOpenReport({id: reportId, account_id: data.account_id}, edit.revision);
  if (status) { data.status = status; edit.keys.push("status"); }
  localStorage.setItem("wbcrm.report.employee", data.employee_name || "");
  if (stillOpen()) {
    $("#reportSaveState").textContent = "Сохраняем…";
    $("#retryReportEdit").classList.add("hidden");
  }
  reportSaveQueue = reportSaveQueue.catch(() => {}).then(async () => {
    if (editor.conflict) throw new Error("Выберите версию изменённых полей.");
    const requestRevision = reportSummaryRevision;
    const expected = {}, changes = {};
    for (const key of edit.keys) {
      if (reportText(editor.base[key]) !== reportText(data[key])) {
        changes[key] = data[key];
        expected[key] = editor.base[key];
      }
    }
    const path = `/api/reports/${reportId}`;
    const saved = Object.keys(changes).length
      ? await api(path, {method: "PATCH", keepalive: true, body: JSON.stringify({account_id: editor.account, ...changes, expected})})
      : await api(path + "?account_id=" + encodeURIComponent(editor.account));
    for (const key of edit.keys) {
      editor.base[key] = String(saved[key] ?? "");
      if (reportText(editor.values[key]) === reportText(data[key])) editor.touched.delete(key);
    }
    if (stillOpen()) {
      for (const key of Object.keys(editor.values)) {
        if (editor.touched.has(key) || editor.generation !== edit.generation) continue;
        const field = $("#reportForm").elements.namedItem(key);
        editor.base[key] = String(saved[key] ?? "");
        if (field && reportText(field.value) !== reportText(saved[key])) field.value = editor.base[key];
        editor.values[key] = field.value;
      }
      editor.base.status = saved.status;
    }
    rememberReport(editor);
    chatFactsChanged();
    if (stillOpen()) {
      activeReport = {...saved, operations: activeReport.operations};
      renderReplacementReview();
      $("#completeReport").classList.toggle("hidden", saved.status === "complete");
      if (editor.generation === edit.generation) $("#reportSaveState").textContent = saved.status === "complete" ? "Отчёт завершён и сохранён" : "Черновик сохранён в локальной CRM";
      applyReportOperations(saved.operations || []);
    }
    acceptReportFacts(saved, requestRevision);
    return saved;
  }).catch(async (error) => {
    if (stillOpen() && !editor.conflict) {
      $("#reportSaveState").textContent = `Не сохранено: ${error.message}`;
      $("#retryReportEdit").classList.remove("hidden");
      if (error.conflicts) await showReportConflict(editor, error.conflicts).catch(() => {});
    }
    throw error;
  });
  const pending = reportSaveQueue;
  reportSaves.set(reportId, pending);
  pending.then(() => { if (reportSaves.get(reportId) === pending) reportSaves.delete(reportId); }, () => {});
  return reportSaveQueue;
}

async function finishReportFollowUp() {
  const report = activeReport, chat = state.activeChat;
  const summary = chat?.report_summary, follow = summary?.follow_up;
  if (!report || summary?.id !== report.id || !follow?.pending || !report.can_edit || !summary.can_edit
      || resolvingFollowUp === report.id || !Number.isSafeInteger(follow.message_id)) return;
  if (viewedFollowUp !== follow.message_id) {
    // Closing the report may already reload this conversation after an edit.
    // Don't let that refresh supersede the request for the new buyer message.
    const refresh = closeOverlay($("#reportModal"));
    const revision = reportWindowRevision;
    const current = () => revision === reportWindowRevision && sameChat(chat, state.activeChat);
    const selector = `[data-message-id="${follow.message_id}"]`;
    await refresh;
    if (!current()) return;
    try {
      if (!$("#messages").querySelector(selector)) await openChat(chat.id, false, {force: true, restoreWindow: false});
    }
    catch (error) { if (sameChat(chat, state.activeChat)) toast(error.message, true); return; }
    await new Promise(resolve => requestAnimationFrame(resolve));
    if (!current()) return;
    const message = $("#messages").querySelector(selector);
    if (message) {
      message.tabIndex = -1;
      message.focus({preventScroll: true});
      message.scrollIntoView({block: "center"});
    } else { $("#reportButton").focus(); toast("Сообщение отсутствует в загруженной части истории."); }
    return;
  }
  const revision = reportWindowRevision;
  const current = () => isOpenReport(report, revision) && sameChat(chat, state.activeChat);
  resolvingFollowUp = report.id;
  renderChatReport(chat);
  try {
    if (reportSaveTimers.has(report.id)) await saveReport();
    else await reportSaves.get(report.id);
    if (!current()) return;
    const requestRevision = reportSummaryRevision;
    const saved = await api(`/api/reports/${report.id}/follow-up/complete`, {method: "POST",
      body: JSON.stringify({account_id: report.account_id, expected_message_id: follow.message_id})});
    if (!current() || saved.id !== report.id || saved.account_id !== chat.account_id || saved.chat_id !== chat.id) return;
    activeReport.follow_up = saved.follow_up;
    acceptReportFacts(saved, requestRevision);
    $("#reportHistory").dataset.loaded = "";
    if ($("#reportHistory").open) loadReportHistory().catch(() => {});
    chatFactsChanged();
    toast("Повторная обработка завершена");
  } catch (error) {
    if (!current()) return;
    try {
      const requestRevision = reportSummaryRevision;
      const fresh = await api(`/api/reports/${report.id}?account_id=${encodeURIComponent(chat.account_id)}`);
      if (!current() || fresh.id !== report.id || fresh.account_id !== chat.account_id || fresh.chat_id !== chat.id) return;
      acceptReportFacts(fresh, requestRevision);
      if (fresh.follow_up?.pending && fresh.follow_up.message_id !== follow.message_id) {
        toast("Поступило новое сообщение. Откройте его в чате.");
        return;
      }
    } catch (_) { /* Keep the last confirmed state and the unsaved form. */ }
    if (current()) toast(error.message, true);
  } finally {
    if (resolvingFollowUp === report.id) resolvingFollowUp = null;
    if (current()) renderChatReport(state.activeChat);
  }
}

async function toggleReportExclusion() {
  const initial = activeReport, chat = state.activeChat;
  if (!initial || !chat || !initial.can_edit || reportExclusionPending === initial.id) return;
  const revision = reportWindowRevision;
  try {
    if (reportSaveTimers.has(initial.id)) await saveReport();
    else if (reportSaves.has(initial.id)) await reportSaves.get(initial.id);
    const report = activeReport;
    if (!report || !isOpenReport(report, revision) || !report.can_edit) return;
    const excluded = !report.excluded_from_statistics;
    if (!window.confirm(excluded
      ? "Завершить этот чат без негатива? Чат, отчёт и история останутся, но связанные показатели исключатся из статистики и экспорта."
      : "Вернуть этот отчёт и связанные показатели в статистику?")) return;
    reportExclusionPending = report.id;
    renderReportExclusion(report);
    const requestRevision = reportSummaryRevision;
    const saved = await api(`/api/reports/${report.id}/statistics-exclusion`, {
      method: "PUT", body: JSON.stringify({account_id: report.account_id, excluded}),
    });
    if (!isOpenReport(saved, revision) || !sameChat(chat, state.activeChat)) return;
    activeReport = {...saved, operations: report.operations || saved.operations || []};
    acceptReportFacts(saved, requestRevision);
    renderReportExclusion(activeReport);
    $("#reportHistory").dataset.loaded = "";
    if ($("#reportHistory").open) loadReportHistory().catch(() => {});
    await loadChatReports();
    toast(excluded ? "Чат завершён без негатива и исключён из статистики" : "Отчёт возвращён в статистику");
  } catch (error) {
    if (isOpenReport(initial, revision)) toast(error.message, true);
  } finally {
    if (reportExclusionPending === initial.id) reportExclusionPending = null;
    if (activeReport?.id === initial.id) renderReportExclusion(activeReport);
  }
}

function applyReportOperations(updates) {
  // Operations are edited or voided in place. A delayed report snapshot can predate a receipt.
  const byId = new Map((activeReport.operations || []).map((row) => [row.id, row]));
  for (const row of updates) {
    if (row.report_id !== activeReport.id || row.account_id !== activeReport.account_id) continue;
    const previous = byId.get(row.id);
    if (!previous || row.updated_at >= previous.updated_at) byId.set(row.id, row);
  }
  activeReport.operations = [...byId.values()].sort((a, b) =>
    (b.operation_date || "").localeCompare(a.operation_date || "") || b.created_at.localeCompare(a.created_at) || b.id - a.id);
  renderReportOperations(activeReport.operations);
  $("#reportHistory").dataset.loaded = "";
  if ($("#reportHistory").open) loadReportHistory().catch(() => {});
}

function renderReportRelated(report) {
  const block = $("#reportRelated"), body = $("#reportRelatedContent");
  if (!block || !body) return;
  block.classList.add("hidden");
  body.replaceChildren();
  const data = report?.related;
  if (!data || data.account_id !== report.account_id || data.chat_id !== report.chat_id) return;
  const add = (title, rows) => {
    const section = document.createElement("section"), h = document.createElement("h4"), dl = document.createElement("dl");
    h.textContent = title;
    for (const [label, value] of rows) {
      if (value == null || value === "" || value === "—") continue;
      const line=document.createElement("div"), dt=document.createElement("dt"), dd=document.createElement("dd");
      dt.textContent=label; dd.textContent=String(value);
      line.append(dt,dd); dl.append(line);
    }
    if (!dl.childElementCount) return;
    section.append(h,dl); body.append(section);
  };
  const p=data.product || {}, order=data.order || {}, r=data.review || {}, ret=data.returns || {};
  add("Товар", [["Название",p.title],["Артикул WB",p.nm_id],["Артикул продавца",p.vendor_code],["Категория",p.subject],["Бренд",p.brand]]);
  add("Заказ", [["Номер заказа WB",order.rid],["Дата заказа",formatCaseDate(order.order_date)],
    ["Цена покупки",order.order_price != null && order.currency ? formatMoney(order.order_price,order.currency) : null],
    ["Доставка",order.delivery_status]]);
  if (r.feedback_id) {
    add("Связанный отзыв", [["ID отзыва",r.feedback_id],["Опубликован",formatCaseDate(r.published_at)],["Статус",r.status_label],["Оценка",r.rating]]);
    for (const [label,key,text] of [["Первая сохранённая версия","first",r.first_text],["Текущая версия","current",r.current_text]]) {
      const v=r[key] || {};
      add(key === "first" && v.kind === "wb_original" ? "Исходная версия WB" : label,[["Текст",Object.prototype.hasOwnProperty.call(v,"text") ? v.text : text],["Достоинства",v.pros],["Недостатки",v.cons],["Оценка",v.rating],["Дата",formatCaseDate(v.created_at)],["Сохранено",formatCaseDate(v.observed_at)]]);
    }
  } else {
    const note=document.createElement("p");
    note.textContent="Связанный отзыв в сохранённых данных не определён.";
    body.append(note);
  }
  add("Заявка на возврат",[["Номер",ret.return_request_number],["Статус",ret.return_status],["Описание",ret.return_description]]);
  const note=document.createElement("p");
  note.className="settings-muted";
  note.textContent="Связанные сведения из CRM на момент открытия отчёта. Изменения полей отчёта сохраняются отдельно.";
  body.prepend(note);
  if (report.review_feedback_id && report.review_feedback_id !== r.feedback_id) {
    const warn=document.createElement("p");
    warn.textContent="В отчёте указан другой ID отзыва. Ниже показан отзыв, связанный с заказом в CRM.";
    body.prepend(warn);
  }
  const links=document.createElement("nav");
  links.className="report-related-links";
  links.setAttribute("aria-label","Связанные записи отчёта");
  const link=(label,params,path="/workspace")=>{
    const a=document.createElement("a");
    a.className="button-link"; a.textContent=label;
    a.href=path+"?"+new URLSearchParams({account_id:report.account_id,...params});
    a.target="_blank"; a.rel="noopener";
    links.append(a);
  };
  link("Открыть чат",{chat_id:report.chat_id},"/");
  if (r.feedback_id) link("Открыть отзыв",{section:"reviews",feedback_id:r.feedback_id});
  for (const number of [...new Set(ret.linked_numbers || [])]) {
    link("Заявка "+number,{section:"returns",request_number:number});
  }
  body.append(links);
  block.classList.remove("hidden");
}

function renderReportOperations(operations) {
  const list = $("#reportOperationsList");
  if (!operations.length) {
    list.innerHTML = '<p class="report-operation-empty">Фактических операций пока нет. Планируемые выплаты здесь не записываются.</p>';
    return;
  }
  list.innerHTML = operations.map((item) => {
    const identifiers = [
      ["Заявка WB", item.return_request_number], ["RID", item.order_rid],
      ["Отзыв", item.review_feedback_id], ["Назначение", item.purpose],
    ].filter((entry) => entry[1]).map(([label, value]) => `<span>${escapeHtml(label)}: ${escapeHtml(value)}</span>`).join("");
    const date = item.operation_date ? formatCaseDate(item.operation_date) : "Дата не подтверждена";
    const legacy = item.source === "legacy_report" ? " · Перенесено из старого отчёта" : "";
    const status = item.voided_at ? " · Аннулирована" : "";
    return `<article class="report-operation-item${item.voided_at ? " voided" : ""}" data-operation-id="${item.id}"><div class="report-operation-top"><div><strong>${escapeHtml(operationTypeNames[item.operation_type] || item.operation_type)}</strong><span class="report-operation-meta">${escapeHtml(date + legacy + status)}</span></div><span class="report-operation-amount">${escapeHtml(formatMoney(item.amount_kopecks / 100))}</span></div>${identifiers ? `<div class="report-operation-ids">${identifiers}</div>` : ""}${item.voided_at || activeReport?.can_edit === false ? "" : `<div class="report-operation-controls"><button type="button" data-edit-operation="${item.id}">Изменить</button><button type="button" class="danger" data-void-operation="${item.id}">Аннулировать</button></div>`}</article>`;
  }).join("");
}

function updateOperationFields() {
  const form = $("#reportOperationForm");
  const type = form.elements.namedItem("operation_type").value;
  const fieldFor = {
    return_request_number: type === "in_lk",
    return_phone: type === "outside_lk",
    purpose: type !== "in_lk" && type !== "outside_lk",
  };
  for (const [name, visible] of Object.entries(fieldFor)) {
    const wrapper = form.querySelector(`[data-operation-field="${name}"]`);
    wrapper.classList.toggle("hidden", !visible);
    form.elements.namedItem(name).required = visible;
    form.elements.namedItem(name).disabled = !visible;
  }
}

function hideOperationForm() {
  ++operationFormRevision;
  activeOperationId = null;
  pendingOperationCreate = null;
  const form = $("#reportOperationForm");
  form.classList.add("hidden");
  form.reset();
  updateOperationFields();
  $("#reportOperationState").textContent = "Сохраняются только фактически проведённые операции.";
}

function openOperationForm(operation = null) {
  if (!activeReport || activeReport.can_edit === false) return;
  ++operationFormRevision;
  const form = $("#reportOperationForm");
  form.reset();
  activeOperationId = operation?.id || null;
  pendingOperationCreate = null;
  for (const [key, value] of Object.entries(operation || {})) {
    if (form.elements.namedItem(key)) form.elements.namedItem(key).value = value ?? "";
  }
  const chat = state.activeChat;
  if (!operation && chat && activeReport.account_id === chat.account_id && activeReport.chat_id === chat.id) {
    const related = activeReport.related;
    if (related?.account_id === chat.account_id && related.chat_id === chat.id) {
      form.elements.namedItem("order_rid").value = related.order?.rid || "";
      const review = related.review?.feedback_id;
      if (review && (!activeReport.review_feedback_id || activeReport.review_feedback_id === review)) {
        form.elements.namedItem("review_feedback_id").value = review;
      }
      const linked = [...new Set(related.returns?.linked_numbers || [])];
      if (linked.length === 1) form.elements.namedItem("return_request_number").value = linked[0];
    }
  }
  form.elements.namedItem("amount_rub").value = operation ? (operation.amount_kopecks / 100).toFixed(2) : "";
  $("#reportOperationFormTitle").textContent = operation ? "Исправить операцию" : "Новая операция";
  $("#saveReportOperation").textContent = operation ? "Сохранить исправление" : "Добавить операцию";
  $("#reportOperationState").textContent = operation?.date_source === "unknown_legacy"
    ? "У старой записи дата неизвестна. Укажите фактическую дату перед исправлением."
    : "Сохраняются только фактически проведённые операции.";
  form.classList.remove("hidden");
  setOperationSaving(false);
  form.scrollIntoView({block: "nearest", behavior: "smooth"});
}

function setOperationSaving(saving) {
  const form = $("#reportOperationForm");
  form.querySelectorAll("input,select,textarea,[type=submit]").forEach((field) => { field.disabled = saving; });
  if (!saving) updateOperationFields();
}

function operationFormFields() {
  const form = $("#reportOperationForm");
  if (!form.reportValidity()) return null;
  const fields = Object.fromEntries(new FormData(form));
  const rubles = Number(fields.amount_rub);
  const kopecks = Math.round(rubles * 100);
  if (!Number.isFinite(rubles) || kopecks <= 0 || Math.abs(rubles * 100 - kopecks) > 0.0001) {
    $("#reportOperationState").textContent = "Укажите положительную сумму с точностью до копейки.";
    return null;
  }
  delete fields.amount_rub;
  fields.amount_kopecks = kopecks;
  for (const name of ["return_request_number", "return_phone", "purpose", "order_rid", "review_feedback_id"]) {
    fields[name] = String(fields[name] || "").trim() || null;
  }
  return fields;
}

async function submitReportOperation(event) {
  event.preventDefault();
  const report = activeReport;
  if (!report || report.can_edit === false || $("#saveReportOperation").disabled) return;
  const revision = reportWindowRevision;
  const formRevision = operationFormRevision;
  const currentForm = () => isOpenReport(report, revision) && operationFormRevision === formRevision;
  const fields = operationFormFields();
  if (!fields) return;
  const editingId = activeOperationId;
  const fingerprint = JSON.stringify(fields);
  if (!editingId && (!pendingOperationCreate || pendingOperationCreate.fingerprint !== fingerprint)) {
    pendingOperationCreate = {fingerprint, key: `op-${crypto.randomUUID()}`};
  }
  const body = {account_id: report.account_id, ...fields};
  if (!editingId) body.client_key = pendingOperationCreate.key;
  setOperationSaving(true);
  $("#reportOperationState").textContent = "Сохраняем операцию…";
  try {
    await reportSaveQueue.catch(() => {});
    const path = `/api/reports/${report.id}/operations${editingId ? `/${editingId}` : ""}`;
    const saved = await api(path, {method: editingId ? "PATCH" : "POST", body: JSON.stringify(body)});
    if (!isOpenReport(report, revision)) return;
    applyReportOperations([saved]);
    if (currentForm()) hideOperationForm();
    toast(editingId ? "Исправление сохранено" : "Операция добавлена");
  } catch (error) {
    if (currentForm()) $("#reportOperationState").textContent = `Не сохранено: ${error.message}`;
  } finally {
    if (currentForm()) setOperationSaving(false);
  }
}

async function voidReportOperation(operationId) {
  const report = activeReport;
  if (!report || report.can_edit === false || !window.confirm("Аннулировать эту операцию? Она останется в истории, но не войдёт в суммы.")) return;
  const revision = reportWindowRevision;
  try {
    const saved = await api(`/api/reports/${report.id}/operations/${operationId}/void`, {method: "POST", body: JSON.stringify({account_id: report.account_id})});
    if (!isOpenReport(report, revision)) return;
    applyReportOperations([saved]);
    if (activeOperationId === saved.id) hideOperationForm();
    toast("Операция аннулирована");
  } catch (error) { if (isOpenReport(report, revision)) toast(error.message, true); }
}

const reportHistoryEventNames = {
  report_follow_up_opened: "Начата повторная обработка", report_follow_up_updated: "Поступило следующее сообщение",
  report_follow_up_completed: "Повторная обработка завершена",
  report_statistics_exclusion_changed: "Изменено включение в статистику",
  report_created: "Отчёт создан", report_edited: "Отчёт изменён", legacy_baseline: "Старый отчёт перенесён",
  legacy_import: "Старая операция перенесена", legacy_operation_updated: "Старая операция исправлена",
  operation_created: "Операция добавлена", operation_edited: "Операция исправлена", operation_voided: "Операция аннулирована",
};
const reportHistoryFieldNames = {
  amount_kopecks: "Сумма", operation_date: "Дата операции", operation_type: "Вид операции",
  return_request_number: "ID заявки", return_phone: "Телефон", order_rid: "RID заказа",
  review_feedback_id: "ID отзыва", replacement_feedback_id: "ID нового отзыва WB", purpose: "Назначение", status: "Статус отчёта",
  excluded_from_statistics: "Исключён из статистики",
  employee_name: "Сотрудник", report_date: "Дата отчёта", comment: "Комментарий",
  negative_result: "Результат по отзыву", nm_id: "Артикул WB", product_name: "Товар",
  return_phone_present: "Телефон указан", return_channel: "Способ возврата", source: "Источник",
  pending: "Ожидает повторной обработки", message_id: "Сообщение", received_at: "Дата сообщения",
};

function reportHistoryValue(key, value) {
  if (value === null || value === undefined || value === "") return "—";
  if (key === "amount_kopecks") return formatMoney(Number(value) / 100);
  if (key === "operation_type") return operationTypeNames[value] || String(value);
  if (key === "negative_result") return Array.from($("#reportForm").elements.negative_result.options)
    .find(option => option.value === value)?.textContent || String(value);
  if (key === "operation_date" || key === "report_date") return formatCaseDate(value);
  if (key === "voided_at") return value ? "Да" : "Нет";
  if (typeof value === "boolean") return value ? "Да" : "Нет";
  if (key === "status") return ({draft: "Черновик", complete: "Завершён"})[value] || String(value);
  return String(value);
}

function historyItemHtml(item, account) {
  const entries = Object.entries(item.changes || {});
  const fields = entries.map(([key, change]) => {
    const label = escapeHtml(reportHistoryFieldNames[key] || key);
    if (key === "return_phone" || change?.value_hidden) return label + ": изменён, значение скрыто";
    const before = reportHistoryValue(key, change?.before);
    const after = reportHistoryValue(key, change?.after);
    const display = text => key === "replacement_feedback_id" && text !== "—"
      ? `<a href="${escapeHtml(reportReviewUrl(account, text))}" target="_blank" rel="noopener">${escapeHtml(text)}</a>`
      : escapeHtml(text);
    const full = display(before) + " → " + display(after);
    if (before.length + after.length <= 160) return label + ": " + full;
    return `<details><summary>${label} · показать полностью</summary><div style="white-space:pre-wrap">${full}</div></details>`;
  });
  const more = fields.length > 7
    ? `<details><summary>Остальные изменения · ${fields.length - 7}</summary>${fields.slice(7).join("<br>")}</details>` : "";
  const changes = fields.length ? `<div class="report-history-change">${fields.slice(0, 7).join("<br>")}${more}</div>` : "";
  return `<article class="report-history-item" data-revision-id="${escapeHtml(item.id)}"><strong>${escapeHtml(reportHistoryEventNames[item.event] || item.event)}</strong><small>${escapeHtml(formatTime(item.created_at, true))}${item.actor_name ? " · " + escapeHtml(item.actor_name) : ""}</small>${changes}</article>`;
}

async function loadReportHistory(cursor = null) {
  const report = activeReport;
  const panel = $("#reportHistory");
  if (!report || !panel.open || (cursor === null && panel.dataset.loaded === String(report.id))) return;
  const revision = reportWindowRevision;
  const request = ++reportHistoryRequest;
  const current = () => isOpenReport(report, revision) && request === reportHistoryRequest;
  const list = $("#reportHistoryList");
  if (cursor === null) list.replaceChildren();
  list.querySelector("[data-history-page]")?.remove();
  const footer = document.createElement("div");
  footer.dataset.historyPage = "";
  footer.className = "report-operation-actions";
  footer.textContent = "Загружаем историю…";
  list.append(footer);
  const addButton = (label, next) => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "secondary";
    button.textContent = label;
    button.addEventListener("click", () => {
      if (current()) loadReportHistory(next);
    });
    footer.append(button);
  };
  try {
    const params = new URLSearchParams({account_id: report.account_id, limit: "50"});
    if (cursor !== null) params.set("cursor", String(cursor));
    const data = await api(`/api/reports/${report.id}/history?${params}`);
    if (!current()) return;
    footer.insertAdjacentHTML("beforebegin", data.history.map(item => historyItemHtml(item, report.account_id)).join(""));
    footer.replaceChildren();
    if (data.has_more && data.next_cursor && data.next_cursor !== cursor) addButton("Показать более ранние изменения", data.next_cursor);
    else if (!data.history.length && cursor === null) footer.textContent = "Изменений пока нет.";
    else footer.remove();
    panel.dataset.loaded = String(report.id);
  } catch (error) {
    if (!current()) return;
    footer.textContent = "История не открылась. " + error.message;
    addButton("Повторить", cursor);
  }
}

function safeImageUrl(value, article) {
  try {
    if (typeof value !== "string" || value.length > 500 || /[\s\\?#%]/.test(value) || value.includes("..")) return "";
    const url = new URL(value, window.location.origin);
    if (url.username || url.password) return "";
    if (url.origin === window.location.origin && /^\/static\/[\w./-]+\.(?:webp|png|jpe?g|gif|avif)$/i.test(url.pathname)) {
      return url.href;
    }
    if (READ_ONLY) return "";
    // A relative CDN URL must still use TLS when the CRM is running over localhost HTTP.
    const remote = value.startsWith("//") ? new URL("https:" + value) : url;
    if (remote.protocol !== "https:" || !/^basket-\d+\.wbbasket\.ru$/i.test(remote.host)) return "";
    const path = remote.pathname.match(/^\/vol\d+\/part\d+\/(\d+)\/images\/[\w-]+\/\d+\.(?:webp|jpe?g|png)$/i);
    return path && path[1] === String(article) ? remote.href : "";
  } catch (_) {
    return "";
  }
}

function renderDrawerProductImage(card) {
  const image = $("#drawerProductImage");
  const placeholder = $("#drawerProductPlaceholder");
  const initial = (card.title || "Т").slice(0, 1).toUpperCase();
  image.onload = image.onerror = null;
  image.removeAttribute("src");
  image.classList.add("hidden");
  placeholder.classList.remove("hidden");
  placeholder.textContent = initial;
  const url = safeImageUrl(card.photo_url, card.nm_id);
  if (!url) return;
  const remote = new URL(url).origin !== window.location.origin;
  const chat = state.activeChat;
  const current = () => chat ? sameChat(chat, state.activeChat) : !state.activeChat;
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = "Показать фото";
  button.title = "Загрузить фото товара с сайта WB";
  button.style.cssText = "width:100%;padding:8px 3px;border:0;background:transparent;color:inherit;font-family:inherit;font-size:13px;font-weight:600;line-height:1.35";
  if (remote) placeholder.replaceChildren(button);
  const load = () => {
    if (!current() || (remote && !placeholder.contains(button))) return;
    button.disabled = true;
    button.textContent = "Загрузка…";
    image.referrerPolicy = "no-referrer";
    image.onload = () => {
      if (!current() || image.getAttribute("src") !== url) return;
      image.classList.remove("hidden");
      placeholder.classList.add("hidden");
    };
    image.onerror = () => {
      if (!current() || image.getAttribute("src") !== url) return;
      image.removeAttribute("src");
      button.disabled = false;
      button.textContent = "Повторить";
      button.title = "Не удалось загрузить фото товара. Повторить загрузку с WB";
    };
    image.src = url;
  };
  if (remote) button.addEventListener("click", load);
  load();
}

function statusLabel(status) {
  return ({ demo: "Демо", connected: "Подключён", partial: "Чаты подключены", syncing: "Обновление", ready: "Готов", error: "Ошибка", not_configured: "Нет токена" })[status] || status;
}

function toast(message, error = false) {
  const node = $("#toast");
  node.textContent = message;
  node.className = `toast${error ? " error" : ""}`;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => node.classList.add("hidden"), 3300);
}

function visibleAccounts() {
  const byId = new Map(state.accounts.map((account) => [account.id, account]));
  const ordered = Array.isArray(preferences.visibleAccounts) ? preferences.visibleAccounts : state.accounts.map((account) => account.id);
  return ordered.map((id) => byId.get(id)).filter(Boolean);
}

function applyPreferences() {
  const effectiveTheme = !state.developerMode && DEVELOPER_THEMES.has(preferences.theme) ? "light" : preferences.theme;
  document.documentElement.dataset.theme = effectiveTheme;
  document.documentElement.dataset.previews = preferences.showPreviews ? "on" : "off";
  if (state.chats.length > CHAT_WINDOW_LIMIT) scheduleChatWindow();
  localStorage.setItem("wbcrm.theme", preferences.theme);
  localStorage.setItem("wbcrm.saveDrafts", String(preferences.saveDrafts));
  localStorage.setItem("wbcrm.showPreviews", String(preferences.showPreviews));
  localStorage.setItem("wbcrm.sendMode", preferences.sendMode);

  $$('[data-theme-choice]').forEach((button) => {
    button.classList.toggle("active", button.dataset.themeChoice === effectiveTheme);
  });
  $("#saveDrafts").checked = preferences.saveDrafts;
  $("#showPreviews").checked = preferences.showPreviews;
  $("#sendMode").value = preferences.sendMode;
  updateDeveloperAccess();
}

function updateDeveloperAccess() {
  $("#developerThemes").classList.toggle("hidden", !state.developerMode);
}

async function loadDeveloperStatus() {
  // Experimental themes belong to the CRM owner; the page is rendered with that flag.
  state.developerMode = document.documentElement.dataset.ownerThemes === "yes";
  if (!state.developerMode && DEVELOPER_THEMES.has(preferences.theme)) {
    preferences.theme = "light";
    localStorage.setItem("wbcrm.theme", "light");
  }
  applyPreferences();
}

let cabinetPicker;

function buildAccountSelect() {
  cabinetPicker?.setVisible(state.accounts.length > 0);
  if (!visibleAccounts().length && state.accounts.length) {
    preferences.visibleAccounts = [state.accounts[0].id];
    localStorage.setItem("wbcrm.visibleAccounts", JSON.stringify(preferences.visibleAccounts));
  }
  const accounts = visibleAccounts();
  const allowed = new Set(accounts.map((account) => account.id));
  if (!allowed.has(state.accountId)) {
    state.accountId = allowed.has(preferences.defaultAccount) ? preferences.defaultAccount : (accounts[0]?.id || "");
    localStorage.setItem("wbcrm.account", state.accountId);
  }
  loadReplyTemplates(state.accountId);
  window.WbNavigationCounts?.render(accounts.find((item) => item.id === state.accountId));
  cabinetPicker.renderTabs(accounts, state.accountId);
}

async function loadAccounts(includeReadMarks = true, refreshIntegrations = true) {
  const params = new URLSearchParams();
  if (!includeReadMarks) params.set("include_read_marks", "false");
  const open = new Set(state.accountId && state.accountId !== "all" ? [state.accountId] : []);
  for (const account of visibleAccounts()) open.add(account.id);
  if (open.size) params.set("watch", [...open].join(","));
  const generation = readGeneration;
  const payload = await api(`/api/accounts${params.size ? `?${params}` : ""}`);
  if (generation !== readGeneration) return;
  if (includeReadMarks) {
    state.readMarksUpdatedAt = Date.now();
  } else {
    const previous = new Map(state.accounts.map((account) => [account.id, account.saved_read_counts]));
    for (const account of payload.accounts) account.saved_read_counts = previous.get(account.id);
  }
  const known = new Set(state.accounts.map(account => account.id));
  const registryChanged = state.accountsLoaded && (known.size !== payload.accounts.length || payload.accounts.some(account => !known.has(account.id)));
  state.accounts = payload.accounts;
  state.accountsLoaded = true;
  if (!Array.isArray(preferences.visibleAccounts)) {
    preferences.visibleAccounts = state.accounts.map((account) => account.id);
    localStorage.setItem("wbcrm.visibleAccounts", JSON.stringify(preferences.visibleAccounts));
  }
  buildAccountSelect();
  renderAccountDiagnostics();
  if (registryChanged && localStorage.getItem("appliedDefaults") === "null") {
    const additional = state.accounts.filter(a => !known.has(a.id)).map(a => a.id);
    if (additional.length) {
      preferences.visibleAccounts = [...new Set([...preferences.visibleAccounts, ...additional])];
      localStorage.setItem("wbcrm.visibleAccounts", JSON.stringify(preferences.visibleAccounts));
      buildAccountSelect();
    }
  }
  if (registryChanged && refreshIntegrations && !$("#settingsModal").classList.contains("hidden")
      && !document.querySelector('[data-settings-panel="integrations"]').classList.contains("hidden")) loadApiTokenSettings(true);
}

function renderAccountDiagnostics() {
  const allowed = new Set(preferences.visibleAccounts || []);
  $("#accountCards").innerHTML = state.accounts.map((account) => {
    const bridge = account.internal_bridge || {};
    const sourceSummary = (account.case_sources || []).map((source) => {
      const labels = {success: "готово", partial: "частично", error: "ошибка", pending: "ещё не проверен", running: "обновляется"};
      const stateLabel = labels[source.status] || source.status || "не запускался";
      const time = source.last_sync_at ? ` · ${formatTime(source.last_sync_at, true)}` : "";
      const error = source.last_error ? ` · ${source.last_error}` : "";
      return `<div><span>${escapeHtml(source.label || source.source)}</span><strong>${escapeHtml(stateLabel + time + error)}</strong></div>`;
    });
    const bridgeState = !bridge.enabled ? "Выключен" : (!bridge.adspower_profile_configured ? "Профиль AdsPower не указан" : (!bridge.paired ? "SID ещё не привязан" : "SID привязан"));
    return `
    <article class="account-card">
      <label class="account-visible-toggle" aria-label="Открыть вкладку ${escapeHtml(account.name)}"><input type="checkbox" class="account-visible" data-account-id="${account.id}" ${allowed.has(account.id) ? "checked" : ""}></label>
      <div class="account-main">
        <b>${escapeHtml(account.name)}</b>
        <small>${account.configured ? "Токен найден" : "Токен не настроен"} · чатов: ${account.chat_count} · непрочитано: ${account.unread_count}</small>
        ${account.last_error ? `<small>${escapeHtml(account.last_error)}</small>` : ""}
        <div class="account-diagnostics"><h4>Источники данных</h4>${sourceSummary.join("")}</div>
        <div class="account-diagnostics"><h4>Внутренний мост WB · AdsPower</h4>
          <div><span>Состояние</span><strong>${escapeHtml(bridgeState)}</strong></div>
          <div><span>Кабинет / SID</span><strong>${escapeHtml(bridge.supplier_id || "Не подтверждён")}</strong></div>
          <div><span>Последняя сессия</span><strong>${bridge.last_seen_at ? escapeHtml(formatTime(bridge.last_seen_at, true)) : "Не обнаружена"}</strong></div>
          <div><span>Последний response</span><strong>${bridge.last_observation_at ? escapeHtml(formatTime(bridge.last_observation_at, true)) : "Не обнаружен"}</strong></div>
          <div><span>Неизвестные схемы</span><strong>${Number(bridge.unknown_schema_count) || 0}</strong></div>
          <div><span>Исследование</span><strong>${bridge.discovery ? `Включено · ${Number(bridge.retention_days) || 30} дней` : "Выключено"}</strong></div>
        </div>
      </div>
      <em class="account-status ${account.status}">${statusLabel(account.status)}</em>
    </article>
  `;
  }).join("");

  const defaults = visibleAccounts();
  $("#defaultAccount").innerHTML = defaults.map((account) => `<option value="${account.id}">${escapeHtml(account.name)}</option>`).join("");
  if (!defaults.some((account) => account.id === preferences.defaultAccount)) {
    preferences.defaultAccount = defaults[0]?.id || "";
    localStorage.setItem("wbcrm.defaultAccount", preferences.defaultAccount);
  }
  $("#defaultAccount").value = preferences.defaultAccount;

  $$(".account-visible").forEach((input) => input.addEventListener("change", () => changeAccountVisibility(input)));
  const selected = state.accounts.filter((account) => account.id === state.accountId);
  const firstAccount = selected[0] || state.accounts[0];
  const demo = firstAccount?.mode === "demo";
  const syncing = selected.some((account) => account.status === "syncing");
  const failed = selected.find((account) => account.status === "error");
  const partial = selected.find((account) => account.status === "partial");
  const readOnly = !demo && firstAccount?.message_mode === "read_only";
  const pill = $("#modePill");
  pill.textContent = demo
    ? "ДЕМОРЕЖИМ"
    : (syncing ? "ЗАГРУЖАЕМ ЧАТЫ" : failed ? "ОШИБКА ПОДКЛЮЧЕНИЯ" : partial ? "ЧАТЫ ПОДКЛЮЧЕНЫ"
      : !firstAccount?.configured ? "API НЕ НАСТРОЕН" : readOnly ? "ТОЛЬКО ЧТЕНИЕ" : (statusLabel(firstAccount.status) || "API НЕ ПРОВЕРЕН").toUpperCase());
  pill.classList.toggle("read-only", readOnly && !syncing && !failed);
  pill.classList.toggle("syncing", syncing);
  pill.classList.toggle("account-error", Boolean(failed));
}

function prepareNotificationAudio() {
  if (localStorage.getItem("wbcrm.sound") === "off") return;
  const Audio = window.AudioContext || window.webkitAudioContext;
  if (!Audio) return;
  try {
    const context = state.audio || (state.audio = new Audio());
    if (context.state === "suspended") {
      context.resume().catch((error) => console.warn("Не удалось включить звук уведомлений", error));
    }
  } catch (error) {
    console.warn("Не удалось подготовить звук уведомлений", error);
  }
}

function notifyNewUnread(before) {
  const visible = visibleAccounts();
  const total = visible.reduce((sum, account) => sum + (Number(account.unread_count) || 0), 0);
  state.baseTitle = state.baseTitle || document.title;
  document.title = total ? `(${total}) ${state.baseTitle}` : state.baseTitle;
  const arrived = visible.some((account) => {
    const previous = before.get(account.id);
    return previous && (Number(account.unread_count) || 0) > 0
      && ((Number(account.unread_count) || 0) > (Number(previous.unread_count) || 0)
          || (typeof previous.incoming_revision === "string" && account.incoming_revision
              && account.incoming_revision !== previous.incoming_revision))
      && (document.hidden || account.id !== state.accountId);
  });
  if (!arrived || localStorage.getItem("wbcrm.sound") === "off") return;
  try {
    const context = state.audio || (state.audio = new (window.AudioContext || window.webkitAudioContext)());
    const tone = context.createOscillator(), gain = context.createGain();
    tone.frequency.value = 880;
    gain.gain.setValueAtTime(0.06, context.currentTime);
    gain.gain.exponentialRampToValueAtTime(0.0001, context.currentTime + 0.25);
    tone.connect(gain).connect(context.destination);
    tone.start();
    tone.stop(context.currentTime + 0.25);
  } catch (error) {
    console.warn("Не удалось воспроизвести уведомление", error);
  }
}

class ChatListSnapshotError extends Error {
  constructor() {
    super("Не удалось проверить согласованность страниц чатов. Проверьте сервер и обновите страницу.");
  }
}

function warnChatSnapshotLimited() {
  if (state.chatSnapshotLimited && !state.chatSnapshotWarningShown) {
    state.chatSnapshotWarningShown = true;
    toast(new ChatListSnapshotError().message, true);
  }
}

async function pollAccountState() {
  if (state.accountPollBusy) return;
  state.accountPollBusy = true;
  const before = new Map(state.accounts.map((account) => [account.id, account]));
  try {
    await loadAccounts(Date.now() - state.readMarksUpdatedAt >= 30000);
    notifyNewUnread(before);
    const relevantIds = new Set(state.accountId === "all"
      ? visibleAccounts().map((account) => account.id) : [state.accountId]);
    const dataChanged = state.accounts.some((account) => {
      const previous = before.get(account.id);
      return relevantIds.has(account.id)
        && account.data_revision
        && account.data_revision !== previous?.data_revision;
    });
    const newError = state.accounts.find((account) => {
      const previous = before.get(account.id);
      return account.status === "error" && previous?.status !== "error";
    });
    if (newError) toast(`${newError.name}: ${newError.last_error || "WB не подключил кабинет"}`, true);
    const forceFallback = dataChanged || state.retryChatRefresh;
    state.retryChatRefresh = true;
    await refreshChatListChanges(forceFallback);
    state.retryChatRefresh = false;
    if (!state.chatSnapshotLimited) state.chatSnapshotWarningShown = false;
    if (dataChanged) {
      if (state.activeChat) {
        await refreshChatCase(state.activeChat);
      }
    }
  } catch (error) {
    console.warn("Не удалось обновить состояние чатов; повторим автоматически", error);
    if (error instanceof ChatListSnapshotError && !state.chatSnapshotWarningShown) {
      state.chatSnapshotWarningShown = true;
      toast(error.message, true);
    }
  } finally {
    state.accountPollBusy = false;
    clearTimeout(state.accountPollTimer);
    state.accountPollTimer = setTimeout(pollAccountState, document.hidden ? 10000 : 2000);
  }
}

function startAccountWatcher() {
  clearTimeout(state.accountPollTimer);
  state.accountPollTimer = setTimeout(pollAccountState, 900);
}

async function changeAccountVisibility(input) {
  const changed = await setCabinetOpen(input.dataset.accountId, input.checked);
  if (!changed) input.checked = !input.checked;
}

async function setCabinetOpen(accountId, open) {
  if (!state.accounts.some((account) => account.id === accountId)) return false;
  const next = visibleAccounts().map(account => account.id);
  const position = next.indexOf(accountId);
  if (open && position < 0) next.push(accountId);
  if (!open && position >= 0) next.splice(position, 1);
  if (!next.length) {
    toast("Оставьте открытой хотя бы одну вкладку кабинета", true);
    return false;
  }
  await applyChatCabinets(next, false, open ? accountId : state.accountId);
  toast(open ? "Вкладка кабинета открыта" : "Вкладка кабинета закрыта");
  return true;
}

async function applyChatCabinets(ids, external = false, preferred = state.accountId) {
  preferences.visibleAccounts = ids;
  if (!external) WbCabinetPicker.saveOpen(localStorage, ids, state.accounts);
  const active = ids.includes(preferred) ? preferred : ids[0];
  if (active !== state.accountId) await switchAccount(active, false, !external);
  else { buildAccountSelect(); renderAccountDiagnostics(); }
}

function chatListCacheKey(query, accountId = state.accountId, readFilter = state.filter, filters = state.chatFilters) {
  return JSON.stringify([accountId, readFilter, query, filters]);
}

function chatListParams(query, {accountId = state.accountId, readFilter = state.filter, filters = state.chatFilters, cursor = null, limit = 300} = {}) {
  const params = new URLSearchParams({account_id: accountId, read_filter: readFilter, limit: String(limit)});
  if (query) params.set("q", query);
  for (const [key, value] of Object.entries(filters)) {
    if (value && value !== CHAT_FILTER_DEFAULTS[key]) params.set(key, value);
  }
  if (cursor) params.set("cursor", cursor);
  return params;
}

function syncChatFilterControls() {
  const form = $("#chatFilterForm");
  for (const [key, value] of Object.entries(state.chatFilters)) form.elements.namedItem(key).value = value;
  const missing = state.chatFilters.report_filter === "missing";
  $("#missingReportQuick").setAttribute("aria-pressed", String(missing));
  const count = Object.entries(state.chatFilters).filter(([key, value]) => value && value !== CHAT_FILTER_DEFAULTS[key]).length;
  $("#chatFilterActiveCount").textContent = count;
  $("#chatFilterActiveCount").hidden = !count;
}

function fitChatFilterPanel() {
  if (!$("#chatFilterPanel").open) return;
  requestAnimationFrame(() => {
    const form = $("#chatFilterForm");
    form.style.maxHeight = `${Math.max(150, window.innerHeight - form.getBoundingClientRect().top - 12)}px`;
  });
}

function saveChatFilters() {
  localStorage.setItem(`wbcrm.chatFilters.${state.accountId}`, JSON.stringify(state.chatFilters));
  syncChatFilterControls();
}

function chatFactsChanged() {
  state.chatLists.clear();
  state.chatsRequestId += 1;
  if (!$("#reportModal").classList.contains("hidden")) {
    state.pendingChatFilterRefresh = true;
    return;
  }
  loadChats({allowCache: false, silent: true}).catch((error) => toast(error.message, true));
}

function closeOverlay(node, {remember = true} = {}) {
  if (node.id === "settingsModal") {
    ++settingsRevision;
    window.WbSecurity?.close();
    if (remember && !settingsView) {
      localStorage.removeItem("wbcrm.settings.openTab");
      const current = new URL(location.href);
      current.searchParams.delete("settings");
      if (current.href !== location.href) history.replaceState(history.state, "", current);
    }
    node.querySelectorAll('input[type="password"]').forEach(input => { input.value = ""; });
  }
  if (node.id === "reportModal" || node.id === "askProductModal") {
    if (remember && node.dataset.storageKey) localStorage.removeItem(node.dataset.storageKey);
    delete node.dataset.storageKey;
  }
  if (node.id === "reportModal") {
    flushScheduledReportEdit();
    ++reportWindowRevision;
    activeReport = null;
    renderReplacementReview();
  }
  if (node.id === "orderDrawer") {
    if (remember && node.dataset.storageKey) {
      const tab = node.querySelector('[data-order-tab][aria-selected="true"]')?.dataset.orderTab || "order";
      localStorage.setItem(node.dataset.storageKey, JSON.stringify({open: false, tab}));
    }
    delete node.dataset.storageKey;
    WbReturnDecision.unmount($("#chatReturnDecision"));
  }
  node.classList.add("hidden");
  if (node.id === "settingsModal" && remember) notifyWorkspace("settings-closed");
  if (node.id === "reportModal" && state.pendingChatFilterRefresh) {
    state.pendingChatFilterRefresh = false;
    return loadChats({allowCache: false, silent: true}).catch((error) => toast(error.message, true));
  }
}

function uniqueChats(chats) {
  const seen = new Set();
  return chats.filter((chat) => {
    const key = `${chat.account_id}:${chat.id}`;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

function applyChatListPayload(payload, { append = false } = {}) {
  const allowed = new Set(visibleAccounts().map((account) => account.id));
  const incoming = (payload.chats || []).filter((chat) =>
    allowed.has(chat.account_id) && (state.accountId === "all" || chat.account_id === state.accountId));
  state.chats = uniqueChats(append ? [...state.chats, ...incoming] : incoming);
  state.chatCounts = payload.counts || { all: state.chats.length, new: 0, unread: 0, work: 0 };
  state.shownTotal = Number(payload.shown_total ?? state.chats.length);
  state.chatsTruncated = Boolean(payload.has_more ?? payload.truncated);
  state.chatNextCursor = payload.next_cursor || null;
  state.chatListRevision = payload.list_revision || null;
  state.chatListSnapshot = payload.list_snapshot || null;
  state.chatSnapshotLimited = !state.chatListSnapshot && state.chatsTruncated;
  const context = chatListCacheKey($("#searchInput").value.trim());
  const resetScroll = state.renderedChatListKey !== context;
  state.renderedChatListKey = context;
  renderChats(resetScroll);
}

async function restoreListSelection(refreshActive) {
  const saved = Number(localStorage.getItem(`wbcrm.active.${state.accountId}`));
  const currentId = state.activeChat?.id;
  const listed = state.chats.find((chat) => chat.id === currentId);
  const linked = state.linkedChat;
  const sameLink = linked && linked.id === currentId && linked.accountId === state.activeChat?.account_id
    && linked.listKey === chatListCacheKey($("#searchInput").value.trim());
  if (sameLink && !listed) {
    if (refreshActive) await openChat(currentId, false, {force: true, restoreWindow: false});
    return;
  }
  if (!sameLink) state.linkedChat = null;
  if (state.chatSnapshotLimited && saved && !state.chats.some(chat => chat.id === saved)) {
    clearConversation();
    return;
  }
  const candidate = listed
    || state.chats.find((chat) => chat.id === saved)
    || state.chats[0];
  const activeChanged = Boolean(
    candidate && state.activeChat && candidate.id === state.activeChat.id
    && (candidate.updated_at !== state.activeChat.updated_at
        || candidate.message_revision !== state.activeChat.message_revision
        || candidate.media_revision !== state.activeChat.media_revision)
  );
  if (candidate && sameChat(state.activeChat, candidate) && !activeChanged) {
    const messages = state.activeChat.messages || [];
    state.activeChat = { ...state.activeChat, ...candidate, messages };
    state.chatDetails.set(candidate.id, state.activeChat);
    renderChats();
    renderConversation();
  } else if (candidate) {
    await openChat(candidate.id, false, {force: refreshActive || activeChanged, restoreWindow: !refreshActive});
  } else {
    clearConversation();
  }
}

async function loadChats(options = {}) {
  if (settingsView) return;
  const requestId = ++state.chatsRequestId;
  state.chatListLoadingId = requestId;
  try {
    return await loadChatsRequest(options, requestId);
  } finally {
    if (state.chatListLoadingId === requestId) state.chatListLoadingId = 0;
  }
}

async function loadChatsRequest({ refreshActive = false, allowCache = true, silent = false, desiredDepth = 0 }, requestId) {
  const query = $("#searchInput").value.trim();
  const cacheKey = chatListCacheKey(query);
  const sameContext = state.renderedChatListKey === cacheKey;
  const cached = allowCache && !refreshActive ? state.chatLists.get(cacheKey) : null;
  const savedDepth = readJson(`wbcrm.listDepth.${state.accountId}`, null);
  const rememberedDepth = savedDepth?.key === cacheKey && Number.isSafeInteger(savedDepth.depth) && savedDepth.depth > 0
    ? savedDepth.depth : 0;
  const targetDepth = Math.max(desiredDepth,
    sameContext ? state.chats.length : Math.max(cached?.payload.chats.length || 0, rememberedDepth));
  if (cached && cached.payload.chats.length >= targetDepth) {
    applyChatListPayload(cached.payload);
    await restoreListSelection(false);
    warnChatSnapshotLimited();
    if (cached.payload.chats.length <= 300 && Date.now() - cached.loadedAt < 30000) return;
  }

  const params = chatListParams(query);
  if (!silent) {
    $("#chatList").classList.add("is-loading");
    $("#chatList").setAttribute("aria-busy", "true");
  }
  try {
    const current = () => requestId === state.chatsRequestId
      && cacheKey === chatListCacheKey($("#searchInput").value.trim());
    let payload;
    for (let attempt = 0; attempt < 2; attempt++) {
      payload = await api(`/api/chats?${params}`);
      if (!current()) return;
      let fresh = [...payload.chats];
      let next = payload.next_cursor;
      let more = Boolean(payload.has_more ?? payload.truncated);
      let revision = payload.list_revision;
      if (more && !next) throw new Error("Сервер не вернул курсор списка чатов. Повторите обновление.");
      let changed = false;
      while (fresh.length < targetDepth && more && next) {
        if (!payload.list_snapshot) {
          if (sameContext && state.chats.length) throw new ChatListSnapshotError();
          break;
        }
        const pageCursor = next;
        const pageLimit = Math.max(50, Math.min(300, targetDepth - fresh.length));
        const page = await api(`/api/chats?${chatListParams(query, {cursor: pageCursor, limit: pageLimit})}`);
        if (!current()) return;
        if (payload.list_snapshot && page.list_snapshot !== payload.list_snapshot) {
          changed = true;
          break;
        }
        const merged = uniqueChats([...fresh, ...(page.chats || [])]);
        if (merged.length === fresh.length || page.next_cursor === pageCursor) {
          throw new Error("Не удалось последовательно загрузить список чатов. Повторите обновление.");
        }
        fresh = merged;
        revision = page.list_revision;
        next = page.next_cursor || null;
        more = Boolean(page.has_more ?? page.truncated);
        if (more && !next) throw new Error("Сервер не вернул курсор списка чатов. Повторите обновление.");
      }
      if (changed) {
        if (attempt === 0) continue;
        throw new Error("Список чатов изменился во время загрузки. Повторите обновление.");
      }
      payload = {...payload, chats: fresh, has_more: more, truncated: more, next_cursor: next, list_revision: revision};
      break;
    }
    state.chatLists.set(cacheKey, { payload, loadedAt: Date.now() });
    applyChatListPayload(payload);
    state.lastFullChatRefresh = Date.now();
    await restoreListSelection(refreshActive);
    warnChatSnapshotLimited();
  } finally {
    if (requestId === state.chatsRequestId) {
      if (!silent) {
        $("#chatList").classList.remove("is-loading");
        $("#chatList").removeAttribute("aria-busy");
      }
    }
  }
}

async function refreshChatListChanges(forceFallback = false) {
  if (state.chatLoadMoreBusy || state.chatListLoadingId) return;
  const query = $("#searchInput").value.trim();
  const key = chatListCacheKey(query);
  if (key !== state.renderedChatListKey) return;
  const revision = state.chatListRevision;
  if (!revision) {
    if (forceFallback || Date.now() - state.lastFullChatRefresh >= 30000) {
      await loadChats({refreshActive: true, allowCache: false, silent: true});
    }
    return;
  }
  const chats = state.chats, requestId = state.chatsRequestId;
  const params = new URLSearchParams({account_id: state.accountId, since: revision});
  const current = () => requestId === state.chatsRequestId && key === chatListCacheKey($("#searchInput").value.trim())
      && revision === state.chatListRevision && chats === state.chats && !state.chatLoadMoreBusy && !state.chatListLoadingId;
  let result;
  try {
    result = await api(`/api/chat-list-changes?${params}`);
  } catch (error) {
    if (!current()) return;
    console.warn("Не удалось получить изменения чатов; выполняем полную загрузку", error);
    await loadChats({refreshActive: true, allowCache: false, silent: true});
    return;
  }
  if (!current()) return;
  if (result.kind === "unchanged" && typeof result.list_revision === "string" && typeof result.list_snapshot === "string") {
    state.chatListRevision = result.list_revision;
    state.chatListSnapshot = result.list_snapshot;
    return;
  }
  if (result.kind === "delta" && typeof result.list_revision === "string" && typeof result.list_snapshot === "string"
      && Array.isArray(result.upserts) && Array.isArray(result.removed) && Array.isArray(result.order)
      && typeof result.has_more === "boolean" && (result.has_more ? typeof result.next_cursor === "string" : result.next_cursor === null)
      && result.counts && Number.isInteger(result.counts.all) && Number.isInteger(result.counts.unread)) {
    const updated = new Map(chats.map(chat => [chat.id, chat]));
    for (const id of result.removed) updated.delete(id);
    for (const chat of result.upserts) {
      if (chat.account_id !== state.accountId) {
        await loadChats({refreshActive: true, allowCache: false, silent: true});
        return;
      }
      updated.set(chat.id, chat);
    }
    if (new Set(result.order).size === result.order.length && result.order.length === updated.size
        && (result.has_more ? result.counts.all > result.order.length : result.counts.all === result.order.length)
        && result.order.every(id => updated.has(id))) {
      const payload = {chats: result.order.map(id => updated.get(id)), counts: result.counts,
        shown_total: result.counts.all, has_more: result.has_more, next_cursor: result.next_cursor,
        list_revision: result.list_revision, list_snapshot: result.list_snapshot};
      state.chatLists.set(key, {payload, loadedAt: Date.now()});
      applyChatListPayload(payload);
      await restoreListSelection(false);
      return;
    }
  }
  await loadChats({refreshActive: true, allowCache: false, silent: true});
}

async function loadMoreChats() {
  if (state.chatLoadMoreBusy || !state.chatNextCursor || !state.chatsTruncated) return;
  const query = $("#searchInput").value.trim();
  const context = chatListCacheKey(query);
  if (context !== state.renderedChatListKey) return;
  const cursor = state.chatNextCursor;
  const requestId = state.chatsRequestId;
  if (!state.chatListSnapshot) throw new ChatListSnapshotError();
  state.chatLoadMoreBusy = true;
  const button = $("#chatList [data-load-more-chats]");
  if (button) { button.setAttribute("aria-disabled", "true"); button.textContent = "Загружаем…"; }
  try {
    const params = chatListParams(query, {cursor});
    const payload = await api(`/api/chats?${params}`);
    if (requestId !== state.chatsRequestId || context !== chatListCacheKey($("#searchInput").value.trim()) || cursor !== state.chatNextCursor) return;
    if (state.chatListSnapshot && payload.list_snapshot !== state.chatListSnapshot) {
      await loadChats({allowCache: false, desiredDepth: state.chats.length + (payload.chats?.length || 0)});
      return;
    }
    if (payload.next_cursor === cursor || !payload.chats?.length) {
      await loadChats({allowCache: false, desiredDepth: state.chats.length});
      return;
    }
    applyChatListPayload(payload, {append: true});
    localStorage.setItem(`wbcrm.listDepth.${state.accountId}`, JSON.stringify({key: context, depth: state.chats.length}));
    state.chatLists.set(context, {payload: {...payload, chats: state.chats,
      counts: state.chatCounts, shown_total: state.shownTotal,
      has_more: state.chatsTruncated, truncated: state.chatsTruncated,
      next_cursor: state.chatNextCursor, list_revision: state.chatListRevision,
      list_snapshot: state.chatListSnapshot}, loadedAt: Date.now()});
  } finally {
    state.chatLoadMoreBusy = false;
    const current = $("#chatList [data-load-more-chats]");
    if (current) { current.removeAttribute("aria-disabled"); current.textContent = "Загрузить ещё чаты"; }
  }
}

async function preloadVisibleAccountLists() {
  const accounts = visibleAccounts();
  await Promise.allSettled(accounts.map(async (account) => {
    const query = localStorage.getItem(`wbcrm.search.${account.id}`) || "";
    const savedFilter = localStorage.getItem(`wbcrm.filter.${account.id}`);
    const accountFilter = ["all", "unread"].includes(savedFilter) ? savedFilter : "all";
    const advanced = readChatFilters(account.id);
    const cacheKey = chatListCacheKey(query.trim(), account.id, accountFilter, advanced);
    if (state.chatLists.has(cacheKey)) return;
    const params = chatListParams(query.trim(), {accountId: account.id, readFilter: accountFilter, filters: advanced});
    const payload = await api(`/api/chats?${params}`);
    state.chatLists.set(cacheKey, { payload, loadedAt: Date.now() });
  }));
}

function scheduleChatWindow() {
  if (chatWindow.frame) return;
  chatWindow.frame = requestAnimationFrame(() => {
    chatWindow.frame = 0;
    renderChats(false, true);
    rememberChatAnchor();
  });
}

function rememberChatAnchor() {
  if (state.chatSnapshotLimited) return;
  const list = $("#chatList"), bounds = list.getBoundingClientRect();
  const row = [...list.querySelectorAll(".chat-virtual-row")].find((item) => {
    const rect = item.getBoundingClientRect();
    return rect.bottom > bounds.top && rect.top < bounds.bottom;
  });
  if (!row || !state.renderedChatListKey) return;
  const card = row.querySelector(".chat-card");
  localStorage.setItem(`wbcrm.listAnchor.${state.accountId}`, JSON.stringify({
    key: state.renderedChatListKey, id: card.dataset.chatId, offset: row.getBoundingClientRect().top - bounds.top,
  }));
}

function chatWindowOffsets(chats) {
  const offsets = [0];
  for (const chat of chats) {
    offsets.push(offsets[offsets.length - 1] + (chatWindow.heights.get(`${chat.account_id}:${chat.id}`) || CHAT_WINDOW_ESTIMATE));
  }
  return offsets;
}

function chatWindowIndex(offsets, position) {
  let low = 0, high = offsets.length - 1;
  while (low < high) {
    const middle = Math.floor((low + high + 1) / 2);
    if (offsets[middle] <= position) low = middle;
    else high = middle - 1;
  }
  return Math.min(low, offsets.length - 2);
}

function renderChats(resetScroll = false, scrollOnly = false) {
  const chats = state.filter === "unread" ? state.chats.filter(chat => chat.unread > 0) : state.chats;
  const list = $("#chatList");
  const previousScroll = resetScroll ? 0 : list.scrollTop;
  const focusedChat = list.contains(document.activeElement) ? document.activeElement?.dataset.chatId : null;
  const focusedMore = list.contains(document.activeElement) && document.activeElement?.matches("[data-load-more-chats]");
  $("#chatCount").textContent = state.filter === "unread" ? state.chatCounts.unread : state.shownTotal;
  $("#filterCountAll").textContent = state.chatCounts.all;
  $("#filterCountUnread").textContent = state.chatCounts.unread;

  if (!chats.length) {
    chatWindow.observer?.disconnect();
    chatWindow.range = "";
    list.innerHTML = `<div class="list-empty">По выбранным условиям диалогов нет.<br>Попробуйте изменить поиск или фильтр.</div>`;
    return;
  }
  const virtual = chats.length > CHAT_WINDOW_LIMIT;
  const signature = `${list.clientWidth}:${document.documentElement.dataset.previews || ""}:${window.devicePixelRatio}`;
  if (chatWindow.signature !== signature) {
    chatWindow.signature = signature;
    chatWindow.heights.clear();
    chatWindow.version++;
  }
  let start = 0, end = chats.length, offsets = null;
  if (virtual) {
    offsets = chatWindowOffsets(chats);
    const body = list.querySelector(".chat-virtual-rows");
    const bodyOffset = body ? body.getBoundingClientRect().top - list.getBoundingClientRect().top + list.scrollTop : 0;
    const top = Math.max(0, previousScroll - bodyOffset);
    start = Math.max(0, chatWindowIndex(offsets, top) - 8);
    end = Math.min(chats.length, start + CHAT_WINDOW_LIMIT,
                   chatWindowIndex(offsets, top + list.clientHeight) + 9);
    if (focusedChat && chats.some((chat, index) => String(chat.id) === focusedChat && (index < start || index >= end))) {
      end = Math.min(end, start + CHAT_WINDOW_LIMIT - 1);
    }
    const range = `${state.renderedChatListKey}:${start}:${end}:${chatWindow.version}`;
    if (scrollOnly && chatWindow.range === range) return;
    chatWindow.range = range;
  } else {
    if (scrollOnly) return;
    chatWindow.range = "";
  }
  const oldRows = [...list.querySelectorAll(".chat-virtual-row")];
  const listTop = list.getBoundingClientRect().top;
  const anchor = oldRows.find(row => row.getBoundingClientRect().bottom > listTop);
  const anchorKey = anchor?.dataset.virtualKey;
  const anchorTop = anchor?.getBoundingClientRect().top;
  const windowNote = state.chatsTruncated
    ? `<div class="list-window-note">Загружено ${chats.length} из ${state.shownTotal}. Прокрутите вниз, чтобы открыть остальные. Поиск работает по всей базе.</div>`
    : "";
  const renderCard = (chat) => {
    const photo = safeImageUrl(chat.product_photo_url, chat.article);
    return `
    <button class="chat-card ${state.activeChat?.id === chat.id ? "active" : ""}" data-chat-id="${chat.id}">
      <span class="chat-avatar">${escapeHtml((chat.buyer_name || "П").slice(0, 1).toUpperCase())}${photo ? `<img class="chat-product-photo" src="${escapeHtml(photo)}" alt="" loading="lazy" decoding="async" referrerpolicy="no-referrer">` : ""}</span>
      <div class="chat-top"><strong>${escapeHtml(chat.buyer_name)}</strong><span class="chat-side"><time title="Дата и время последнего сообщения · МСК">${formatChatDate(chat.updated_at)}</time>${chat.unread ? `<em class="unread">${chat.unread}</em>` : ""}</span></div>
      <div class="chat-account">${escapeHtml(chat.account_name)}</div>
      <p class="chat-preview">${escapeHtml(chat.preview || "Нет текстовых сообщений")}</p>
      <div class="chat-meta"><span class="chat-article">${escapeHtml(chat.article ? `WB ${chat.article}` : "Артикул не определён")}</span><span class="chat-product" title="${escapeHtml(chat.product || "Товар не определён")}">${escapeHtml(chat.product || "Товар не определён")}</span></div>
    </button>
  `;
  };
  const cards = chats.slice(start, end).map((chat) => {
    const card = renderCard(chat);
    return virtual ? `<div class="chat-virtual-row" data-virtual-key="${escapeHtml(`${chat.account_id}:${chat.id}`)}">${card}</div>` : card;
  }).join("");
  const pinnedChat = virtual && focusedChat && chats.find((chat, index) =>
    String(chat.id) === focusedChat && (index < start || index >= end));
  const pin = pinnedChat ? `<div class="chat-virtual-pin">${renderCard(pinnedChat)}</div>` : "";
  const body = virtual
    ? `<div class="chat-virtual-rows"><div aria-hidden="true" style="height:${offsets[start]}px"></div>${cards}<div aria-hidden="true" style="height:${offsets[chats.length] - offsets[end]}px"></div></div>${pin}`
    : cards;
  chatWindow.observer?.disconnect();
  list.innerHTML = windowNote + body + (state.chatsTruncated && state.chatNextCursor ? `<button type="button" class="load-more-chats" data-load-more-chats ${state.chatLoadMoreBusy ? 'aria-disabled="true"' : ""}>${state.chatLoadMoreBusy ? "Загружаем…" : "Загрузить ещё чаты"}</button>` : "");
  list.scrollTop = previousScroll;
  if (!resetScroll && anchorKey) {
    const replacement = [...list.querySelectorAll(".chat-virtual-row")].find(row => row.dataset.virtualKey === anchorKey);
    if (replacement) list.scrollTop += replacement.getBoundingClientRect().top - anchorTop;
  }
  if (focusedChat) list.querySelector(`.chat-card[data-chat-id="${CSS.escape(focusedChat)}"]`)?.focus({preventScroll: true});
  if (focusedMore) (list.querySelector("[data-load-more-chats]") || [...list.querySelectorAll(".chat-card")].pop())?.focus({preventScroll: true});
  if (virtual && window.ResizeObserver) {
    chatWindow.observer ||= new ResizeObserver((entries) => {
      let changed = false;
      for (const entry of entries) {
        const key = entry.target.dataset.virtualKey, height = entry.target.getBoundingClientRect().height;
        if (height > 0 && Math.abs((chatWindow.heights.get(key) || CHAT_WINDOW_ESTIMATE) - height) > 0.5) {
          chatWindow.heights.set(key, height);
          changed = true;
        }
      }
      if (changed) { chatWindow.version++; scheduleChatWindow(); }
    });
    list.querySelectorAll(".chat-virtual-row").forEach(row => chatWindow.observer.observe(row));
  }
  list.querySelector("[data-load-more-chats]")?.addEventListener("click", () => loadMoreChats().catch((error) => toast(error.message, true)));
}

function clearConversation() {
  window.WbChatAttachments?.setChat(null, false);
  $(".chat-grid").classList.remove("mobile-chat-open");
  window.ChatTiming?.reset();
  state.chatRequestId += 1;
  state.activeChat = null;
  resetInternalNote();
  hideChatWindows();
  $("#conversationContent").classList.add("hidden");
  $("#emptyConversation").classList.remove("hidden");
  $("#caseSidebarEmpty").classList.remove("hidden");
  $("#caseSidebarContent").classList.add("hidden");
}

function showCaseTab(tab) {
  if (state.activeChat) localStorage.setItem(`wbcrm.caseTab.${state.activeChat.account_id}.${state.activeChat.id}`, tab);
  $$('[data-case-tab]').forEach((button) => {
    const active = button.dataset.caseTab === tab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
  $$('[data-case-page]').forEach((page) => page.classList.toggle("hidden", page.dataset.casePage !== tab));
}

async function openCaseSection(tab) {
  if (!state.activeChat) return;
  if (getComputedStyle($("#caseSidebar")).display !== "none") {
    showCaseTab(tab);
    $("#caseSidebar").scrollTop = 0;
  } else {
    await openOrderDrawer(tab);
  }
}

function reviewTextChanged(review) {
  const first = review?.first_saved_version;
  const current = review?.current_version;
  return Boolean(first && current && JSON.stringify(first) !== JSON.stringify(current));
}

function caseReviewChange(review) {
  const versions = review?.version_details;
  if (versions?.first_version?.source_feedback_id && versions?.current_version?.source_feedback_id) return "Есть дополнение WB";
  const before = versions?.first_version?.rating;
  const after = versions?.current_version?.rating;
  if (Number.isInteger(before) && Number.isInteger(after) && before !== after) {
    return reviewTextChanged(review) ? "Изменились текст и оценка" : "Изменилась оценка";
  }
  return reviewTextChanged(review) ? "Текст менялся" : "";
}

function renderDrawerReviewAnswer(review) {
  const card = $("#drawerSellerAnswerCard");
  const body = $("#drawerSellerAnswer");
  const meta = $("#drawerSellerAnswerMeta");
  const current = review.answer_state || (review.seller_answer ? "answered" : "unknown");
  const answer = current === "answered" ? review.seller_answer : null;
  const previous = review.previous_seller_answer;
  const linked = !review.candidate_feedback_ids?.length && Boolean(review.feedback_id || answer || previous);
  card.classList.toggle("hidden", !linked);
  card.querySelector("[data-previous-answer]")?.remove();
  card.dataset.reviewAnswerState = current;
  body.textContent = meta.textContent = "";
  if (!linked) return;
  if (current === "answered") {
    body.textContent = answer?.text || "WB подтвердил ответ, но не передал его текст.";
    meta.textContent = [({official: "Официальный API WB", internal: "Кабинет WB"})[answer?.source],
      answer?.status, answer?.updated_at && formatTime(answer.updated_at, true)].filter(Boolean).join(" · ");
  } else {
    body.textContent = current === "unanswered" ? "Без ответа"
      : current === "rating_only" ? "Только оценка" : "Статус ответа неизвестен";
  }
  if (previous?.text) {
    const history = document.createElement("details");
    history.dataset.previousAnswer = "";
    const summary = document.createElement("summary");
    summary.textContent = "Ранее сохранённый ответ" + (previous.updated_at ? " · " + formatTime(previous.updated_at, true) : "");
    const text = document.createElement("p");
    text.textContent = previous.text;
    history.append(summary, text);
    card.append(history);
  }
}

function currentReviewRating(review, context) {
  const version = review?.version_details?.current_version;
  if (version?.source_feedback_id) return version.rating;
  return version?.rating ?? context.review_rating;
}

function renderCaseReviewVersions(root, review, context, accountId) {
  const versions = review.version_details || {};
  const first = versions.first_version || {};
  const current = {...versions.current_version, rating: currentReviewRating(review, context)};
  const ambiguous = Boolean(review.candidate_feedback_ids?.length);
  const linked = Boolean(first.source_feedback_id && current.source_feedback_id &&
    first.source_feedback_id !== current.source_feedback_id);
  const firstText = (review.first_saved_version || context.original_review || "").trim();
  const currentText = (review.current_version || context.current_review || "").trim();
  const hasRating = version => Number.isInteger(version.rating) && version.rating >= 1 && version.rating <= 5;
  const hasFirst = Boolean(firstText || hasRating(first));
  const hasCurrent = Boolean(currentText || hasRating(current));
  const supplement = linked || ["original", "supplement"].includes(review.feedback_role);
  const showFirst = hasFirst && (!hasCurrent || supplement || firstText !== currentText ||
    (hasRating(first) && first.rating !== current.rating));
  root.querySelector("[data-first-title]").textContent = first.kind === "wb_original" ? "Исходный отзыв WB" : "Первая версия, сохранённая CRM";
  root.querySelector("[data-current-title]").textContent = linked ? "Дополнение WB" : showFirst ? "Текущая версия в CRM" : "Отзыв покупателя";
  const renderVersion = (slot, version, text, fallback) => {
    const meta = [];
    if (slot === "current" && !version.published_at && !linked && summaryDay(review.published_at)) {
      meta.push(`Опубликован ${summaryDay(review.published_at)}`);
    }
    if (Number.isInteger(version.rating) && version.rating >= 1 && version.rating <= 5) meta.push(`${"★".repeat(version.rating)} · ${version.rating} из 5`);
    if (version.source_feedback_id) meta.push(`ID WB ${version.source_feedback_id}`);
    const time = version.published_at || version.observed_at;
    if (time) {
      const utc = /^\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?$/.test(time) ? time + "Z" : time;
      const date = new Date(utc);
      if (!Number.isNaN(date.getTime())) {
        const label = date.toLocaleString("ru-RU", {timeZone: "Europe/Moscow", dateStyle: "medium", timeStyle: "short"});
        meta.push(`${version.published_at ? "Опубликован" : "Сохранено в CRM"} ${label} МСК`);
      }
    }
    root.querySelector(`[data-${slot}-meta]`).textContent = meta.join(" · ");
    root.querySelector(`[data-${slot}-text]`).textContent = text || fallback;
    root.querySelector(`[data-${slot}-block]`).classList.toggle("hidden",
      ambiguous || (slot === "first" ? !showFirst : !hasCurrent));
  };
  renderVersion("first", first, firstText, "Первоначальный текст не передан.");
  renderVersion("current", current, currentText,
    !linked && review.answer_state === "rating_only" ? "Покупатель оставил оценку без комментария." : "Текущий текст не передан.");
  const links = root.querySelector("[data-review-links]");
  links.replaceChildren();
  if (!ambiguous && review.feedback_id) {
    const facts = document.createElement("dl");
    for (const [label, raw] of [["Исключение из рейтинга · код WB", review.rating_exclusion_raw],
      ["Статус жалобы · код WB", review.complaint_status_raw]]) {
      if (raw == null || raw === false || raw === "" || (typeof raw === "object" && !Object.keys(raw).length)) continue;
      const line = document.createElement("div");
      const name = document.createElement("dt");
      const value = document.createElement("dd");
      name.textContent = label;
      const codes = Array.isArray(raw) ? raw : [raw];
      value.textContent = codes.map(code => typeof code === "object" ? JSON.stringify(code) : String(code)).join(", ");
      line.append(name, value);
      facts.append(line);
    }
    if (facts.childElementCount) {
      const card = document.createElement("section");
      const title = document.createElement("h3");
      card.className = "info-card";
      title.textContent = `Данные WB по отзыву ${review.feedback_id}`;
      card.append(title, facts);
      links.append(card);
    }
  }
  if (ambiguous) {
    const note = document.createElement("p");
    note.textContent = "С заказом связано несколько отзывов. Выберите нужный по номеру WB.";
    links.append(note);
  }
  const ids = ambiguous ? review.candidate_feedback_ids : (review.feedback_id ? [review.feedback_id] : []);
  for (const id of ids) {
    const link = document.createElement("a");
    link.href = "/workspace?" + new URLSearchParams({section: "reviews", account_id: accountId, feedback_id: id});
    link.textContent = ambiguous ? `Открыть отзыв ${id}` : "Открыть отзыв";
    link.title = `ID WB ${id}`;
    const line = document.createElement("p");
    line.append(link);
    links.append(line);
  }
}

function summaryDay(value) {
  if (typeof value !== "string") return "";
  const day = value.match(/^(\d{4})-(\d{2})-(\d{2})(?:$|[T ])/);
  if (!day || !Number.isFinite(Date.parse(value))) return "";
  // Preserve the reported calendar day if the source omitted its time zone.
  if (!/(Z|[+-]\d\d:\d\d)$/i.test(value)) return `${day[3]}.${day[2]}.${day[1]}`;
  return new Intl.DateTimeFormat("ru-RU", {timeZone: "Europe/Moscow", day: "2-digit",
    month: "2-digit", year: "numeric"}).format(new Date(value));
}

function reviewLookup(review) {
  if (review?.feedback_id || review?.candidate_feedback_ids?.length) return;
  return ({
    loading: ["Отзывы загружаются", "Поиск ещё не завершён."],
    partial: ["История загружена частично", "Отзыв может находиться в ещё не полученной части истории."],
    no_saved_match: ["Пока не привязан", "В загруженных отзывах нет совпадения по номеру заказа."],
    unbound: ["Не удалось определить заказ", "Сначала нужно определить, к какому заказу относится чат."],
    unavailable: ["Обновить отзывы не удалось", "В сохранённых отзывах пока нет совпадения по номеру заказа."]
  })[review?.lookup];
}

function renderReviewLookup(root, review) {
  const lookup = review ? reviewLookup(review) : ["Загружаем отзыв…", ""];
  root.parentElement.classList.toggle("is-unlinked", !!lookup);
  root.parentElement.classList.toggle("has-review-options", !!review?.candidate_feedback_ids?.length);
  root.classList.toggle("hidden", !lookup);
  if (!lookup) return;
  if (!root.childElementCount) root.append($("#reviewLookupTemplate").content.cloneNode(true));
  root.querySelector("strong").textContent = review?.lookup === "no_saved_match" ? "Отзыв пока не привязан" : lookup[0];
  root.querySelector("p").textContent = lookup[1];
}

function returnLookup(order, claim) {
  if (!order.rid) return "Не удалось определить заказ";
  if ([claim.return_source_status, claim.return_history_source_status].includes("error")) return "Данные обновлены частично";
  return "Нет совпадения по заказу";
}

function renderHeaderContext(chat) {
  const card = chat.case_card;
  const order = card?.chat_context || {};
  const claim = card?.case_context || {};
  const review = card?.review || {};
  const show = (name, parts) => {
    const text = parts.filter(Boolean).join(" · ");
    const value = $(`#${name} span`);
    if (value.textContent !== text) value.textContent = text;
  };
  const nm = Object.hasOwn(order, "nm_id") ? order.nm_id : chat.article;
  const article = nm ? `WB ${nm}` : "Артикул не подтверждён";
  $("#buyerArticle").textContent = article;
  const title = Object.hasOwn(order, "product_title") ? order.product_title : card?.card?.title || chat.product;
  const product = title || "Товар не определён";
  if (!card) {
    show("headerOrder", [product, article, "Загрузка данных заказа…"]);
    show("headerReturn", ["Загрузка…"]);
    show("headerReview", ["Загрузка…"]);
    return;
  }
  const price = order.order_price != null && order.currency ? formatMoney(order.order_price, order.currency) : "";
  show("headerOrder", [title, article, order.rid ? summaryDay(order.order_date) : "Не удалось определить заказ",
    order.rid && price, order.rid && order.delivery_status && `Доставка WB: ${order.delivery_status}`]);

  const claims = card.return?.linked_claims || [];
  if (claims.length === 1) {
    show("headerReturn", ["Есть заявка", summaryDay(claims[0].created_at) || "Дата не передана", claim.return_status]);
  } else if (claims.length > 1) {
    const days = [...new Set(claims.map(item => summaryDay(item.created_at)).filter(Boolean))];
    show("headerReturn", [`Заявок: ${claims.length}`, ...days.slice(0, 2), days.length > 2 && `ещё дат: ${days.length - 2}`,
      claims.some(item => !summaryDay(item.created_at)) && "Есть заявки без даты"]);
  } else if (claim.return_operation_id) {
    show("headerReturn", ["В отчёте WB", summaryDay(claim.return_created_at) || "Дата не передана"]);
  } else {
    show("headerReturn", [returnLookup(order, claim)]);
  }

  if (review.feedback_id) {
    const rating = currentReviewRating(review, claim);
    const stars = Number.isInteger(rating) && rating >= 1 && rating <= 5 ? `${rating} из 5 ★` : "Оценка не передана";
    const supplement = review.feedback_role === "supplement" ? "Дополнение WB"
      : review.feedback_role === "original" ? "Есть дополнение WB" : "Дополнение не подтверждено";
    const publication = summaryDay(review.published_at);
    show("headerReview", [publication ? `Опубликован ${publication}` : "Дата публикации не передана", stars, supplement,
      review.status_explicit ? review.status_label : "Статус не передан WB"]);
  } else {
    show("headerReview", [review.candidate_feedback_ids?.length
      ? `Связанных отзывов: ${review.candidate_feedback_ids.length} · выбрать по ID` : reviewLookup(review)?.[0] || "Нет данных в CRM"]);
  }
}

function renderCaseSummary(chat) {
  if (!chat) return;
  $("#caseSidebarEmpty").classList.add("hidden");
  $("#caseSidebarContent").classList.remove("hidden");
  $("#caseSidebarAvatar").textContent = (chat.buyer_name || "П").slice(0, 1).toUpperCase();
  $("#caseSidebarBuyer").textContent = chat.buyer_name || "Покупатель";
  $("#caseSidebarAccount").textContent = chat.account_name || "Кабинет";
  const card = chat.case_card;
  const order = card?.chat_context || {};
  const context = card?.case_context || {};
  $("#caseSummaryProduct").textContent = card?.card?.title || chat.product || "Не передано WB";
  $("#caseSummaryArticle").textContent = chat.article ? `WB ${chat.article}` : "Не передан";
  $("#caseSummaryPrice").textContent = order.order_price != null && order.currency ? formatMoney(order.order_price, order.currency) : "Не передана";
  $("#caseSummaryDate").textContent = order.order_date ? formatCaseDate(order.order_date) : "Не передана";
  $("#caseSummaryOrderStatus").textContent = order.status || "Не передан WB";
  $("#caseSummaryOrderSource").textContent = card ? provenanceLabel(card.order?.blocks?.chat_order) : "Загрузка из локальной базы…";
  const claims = card?.return?.linked_numbers || [];
  $("#caseSummaryReturn").textContent = context.return_status || (claims.length > 1 ? `Связанных заявок: ${claims.length}` : !claims.length && card && !context.return_operation_id ? returnLookup(order, context) : "Не передан WB");
  $("#caseSummaryReturnDate").textContent = context.return_created_at ? formatCaseDate(context.return_created_at) : "Не передана";
  $("#caseSummaryReview").textContent = reviewLookup(card?.review)?.[0] || card?.review?.status_label || chat.review_status || "Статус не определён";
  const currentRating = currentReviewRating(card?.review, context);
  $("#caseSummaryRating").textContent = currentRating != null ? `${currentRating} из 5` : "Не передана";
  $("#caseSummaryReviewChanged").textContent = caseReviewChange(card?.review) || "Не подтверждены";
  const capability = card?.review?.supplement_capability;
  $("#reviewSupplementStatus").textContent = capability?.confirmed
    ? `${capability.has_child === true ? "WB уже передал дополнение. " : ""}${capability.allowed_when_observed ? "При последней проверке WB разрешал запрос. Отправка не подключена." : "При последней проверке WB не разрешал запрос дополнения."}`
    : "Доступность запроса пока не подтверждена. Отправка не подключена.";

  renderReviewLookup($("#caseReviewLookup"), card?.review);
  renderCaseReviewVersions($("#caseReviewVersions"), card?.review || {}, context, chat.account_id);
  $("#caseSummaryReviewObserved").textContent = card?.review?.observed_at ? formatTime(card.review.observed_at, true) : "Не передано";
  renderHeaderContext(chat);
  if (!card) {
    api(`/api/chats/${chat.id}/case-card?account_id=${encodeURIComponent(chat.account_id)}`).then((payload) => {
      if (!sameChat(chat, state.activeChat)) return;
      chat.case_card = payload;
      chat.case_context = payload.case_context || {};
      renderCaseSummary(chat);
    }).catch(() => {
      if (sameChat(chat, state.activeChat)) {
        $("#caseSummaryOrderSource").textContent = "Сохранённые данные пока недоступны";
        for (const value of $$(".chat-summary-item span")) value.textContent = "Не удалось загрузить данные";
      }
    });
  }
}

function sameChat(left, right) {
  return Boolean(left && right && left.id === right.id && left.account_id === right.account_id && left.wb_chat_id === right.wb_chat_id);
}

function workWindowKey(chat) {
  if (!chat?.account_id || !chat.wb_chat_id) return null;
  return `wbcrm.orderDrawer.${encodeURIComponent(chat.account_id)}:${encodeURIComponent(chat.wb_chat_id)}`;
}

function savedWorkWindow(chat) {
  const key = workWindowKey(chat);
  return key ? readJson(key, {}) : {};
}

function hideChatWindows(except = null) {
  for (const selector of ["#reportModal", "#askProductModal", "#orderDrawer"]) {
    const modal = $(selector);
    if (modal !== except && (modal.dataset.storageKey || !modal.classList.contains("hidden"))) {
      closeOverlay(modal, {remember: false});
    }
  }
}

function restoreChatWindow(chat) {
  if (localStorage.getItem("wbcrm.settings.openTab") || $(".backdrop:not(.hidden), .drawer-backdrop:not(.hidden)")) return;
  const saved = savedWorkWindow(chat);
  if (saved.kind === "report" && Number.isSafeInteger(saved.reportId) && saved.reportId > 0) {
    $(".chat-grid").classList.add("mobile-chat-open");
    openReportModal(saved.reportId, null, true);
  } else if (saved.kind === "question") {
    $(".chat-grid").classList.add("mobile-chat-open");
    openAskProductModal();
  } else if (saved.open === true) {
    $(".chat-grid").classList.add("mobile-chat-open");
    openOrderDrawer().catch((error) => toast(error.message, true));
  }
}

const chatReadAttempts = new Map();

async function markOpenedChatRead(detail) {
  const key = `${detail.account_id}:${detail.wb_chat_id}`;
  const attempt = Symbol(key);
  chatReadAttempts.set(key, attempt);
  try {
    let result;
    try {
      result = await api(`/api/chats/${detail.id}/read`, {
        method: "POST", body: JSON.stringify({message_revision: detail.message_revision}),
      });
    } catch (error) {
      if (error.status !== 409) throw error;
      if (chatReadAttempts.get(key) !== attempt) return;
      // A newer event arrived after opening. Refresh without acknowledging it.
      if (state.chatDetails.get(detail.id) === detail) state.chatDetails.delete(detail.id);
      if (sameChat(state.activeChat, detail)) toast(error.message);
    }
    if (chatReadAttempts.get(key) !== attempt) return;
    state.chatLists.clear();
    if (result) {
      detail.unread = 0;
      const account = state.accounts.find((item) => item.id === result.account_id);
      if (account && Number.isInteger(result.unread_count)) {
        account.unread_count = result.unread_count;
        buildAccountSelect();
      }
      if (sameChat(state.activeChat, detail)) {
        state.linkedChat = {id: detail.id, accountId: detail.account_id, listKey: chatListCacheKey($("#searchInput").value.trim())};
      }
    }
    if (state.accountId === detail.account_id || state.accountId === "all") {
      await loadChats({allowCache: false, silent: true, refreshActive: !result});
    }
  } catch (error) {
    if (chatReadAttempts.get(key) !== attempt) return;
    toast("Не удалось обновить прочтение: " + error.message, true);
    state.retryChatRefresh = true;
  } finally {
    if (chatReadAttempts.get(key) === attempt) chatReadAttempts.delete(key);
  }
}

function activateChat(detail, markRead, verified = false) {
  if (state.linkedChat?.id !== detail.id || state.linkedChat?.accountId !== detail.account_id) state.linkedChat = null;
  if (!sameChat(state.activeChat, detail)) hideChatWindows();
  state.activeChat = detail;
  showCaseTab(localStorage.getItem(`wbcrm.caseTab.${detail.account_id}.${detail.id}`) || "order");
  state.chatDetails.set(detail.id, detail);
  localStorage.setItem(`wbcrm.active.${state.accountId}`, String(detail.id));
  renderChats();
  renderConversation();
  if (!READ_ONLY && markRead && detail.unread) markOpenedChatRead(detail);
  renderCaseSummary(detail);
  if (verified && detail.case_card) restoreChatWindow(detail);
  loadInternalNote(detail);
}

async function openChat(chatId, markRead = true, {force = false, restoreWindow = true} = {}) {
  const requestId = ++state.chatRequestId;
  const listed = state.chats.find((chat) => chat.id === chatId);
  let cached = state.chatDetails.get(chatId);
  if (state.accountId !== "all" && ((listed && listed.account_id !== state.accountId) || (cached && cached.account_id !== state.accountId))) return;
  if (listed && !sameChat(cached, listed)) cached = null;
  const saved = cached && savedWorkWindow(cached);
  if (cached && !saved.open && !saved.kind && !force && (!listed || (cached.message_revision === listed.message_revision
      && cached.media_revision === listed.media_revision && cached.updated_at === listed.updated_at && cached.preview === listed.preview))) {
    activateChat(cached, markRead);
    return;
  }
  const expectedAccount = listed?.account_id || cached?.account_id || (state.accountId !== "all" ? state.accountId : null);
  const reportRevision = reportSummaryRevision;
  const detail = await api(`/api/chats/${chatId}${expectedAccount ? `?account_id=${encodeURIComponent(expectedAccount)}` : ""}`);
  if (requestId !== state.chatRequestId) return;
  if (detail.id !== chatId || (expectedAccount && detail.account_id !== expectedAccount)) return;
  if (sameChat(detail, state.activeChat) && reportRevision !== reportSummaryRevision && state.activeChat.report_summary) {
    detail.report_summary = state.activeChat.report_summary;
  } else if (detail.report_summary) reportSummaryRevision++;
  // An event with a new ID can belong to any older page. Reuse its cursor only
  // while both the message history and its attachments are unchanged.
  if (sameChat(cached, detail) && cached.message_revision === detail.message_revision
      && cached.media_revision === detail.media_revision && cached.messages?.length > detail.messages.length) {
    detail.messages = uniqueMessages([...detail.messages, ...cached.messages]).sort((a, b) =>
      Date.parse(a.occurred_at) - Date.parse(b.occurred_at) || a.id - b.id);
    detail.messages_has_more = cached.messages_has_more;
    detail.messages_truncated = cached.messages_has_more;
    detail.messages_next_cursor = cached.messages_next_cursor;
  }
  activateChat(detail, markRead, restoreWindow);
}

function uniqueMessages(messages) {
  const seen = new Set();
  return messages.filter((message) => {
    if (seen.has(message.id)) return false;
    seen.add(message.id);
    return true;
  });
}

// A confirmed send and the WB event have different IDs. Match only across
// these two sources within this chat, after merging pages. Keep every WB event.
function matchingUploads(local, echo) {
  const sent = local.sent_files || [];
  const received = echo.media_files || [];
  if (!sent.length) return !echo.attachment_url && !received.length;
  if (sent.length !== received.length) return false;
  const kinds = files => files.map(file => file.kind).sort().join(",");
  return kinds(sent) === kinds(received);
}

function visibleChatMessages(messages) {
  const outgoing = messages.filter(m => m.sender === "seller" && m.delivery_status === "sent" && (m.text || m.sent_files?.length));
  if (!outgoing.length) return messages;
  const echoes = messages.filter(m => m.sender === "seller" && m.delivery_status === "received"
    && !m.seller_portal);
  const hidden = new Set();
  for (const local of outgoing) {
    const sent = Date.parse(local.occurred_at);
    const index = echoes.findIndex(m => (m.text || "") === (local.text || "") &&
      Math.abs(Date.parse(m.occurred_at) - sent) <= 5000 && matchingUploads(local, m));
    if (index >= 0) {
      echoes.splice(index, 1);
      hidden.add(local.id);
    }
  }
  return messages.filter(m => !hidden.has(m.id));
}

const chatDay = new Intl.DateTimeFormat("ru-RU", {
  timeZone: "Europe/Moscow", day: "numeric", month: "long", year: "numeric"
});

function messageHistoryHtml(messages, accountId) {
  let previousDay = "";
  return messages.map(message => {
    const stamp = Date.parse(message.occurred_at);
    const day = stamp > 0 && Number.isFinite(stamp) ? chatDay.format(stamp) : "";
    const divider = day && day !== previousDay ? '<div class="date-label chat-day" role="separator" aria-label="' + day + '">' + day + '</div>' : "";
    if (day) previousDay = day;
    return divider + messageHtml(message, accountId);
  }).join("");
}

function messageHtml(message, accountId) {
  const files = WbCustomerMedia.entries(message, "chat", accountId);
  const uploads = (message.sent_files || []).map(file =>
    '<div class="attachment-pill">' + (file.kind === "photo" ? "Фото" : "PDF") + " · " +
      escapeHtml(file.name) + "</div>").join("");
  return `<div class="message-row ${message.sender}" data-message-id="${escapeHtml(message.id)}"><article class="bubble">
      ${message.text || (!files.length && !uploads) ? "<p>" + escapeHtml(message.text || "Вложение без текста") + "</p>" : ""}
      ${uploads}${WbCustomerMedia.chatLinks(files)}
      <footer><span class="${message.delivery_status === "simulated" ? "simulated" : ""}">${message.delivery_status === "simulated" ? "демо" : ""}</span><time>${formatTime(message.occurred_at)}</time></footer>
    </article></div>`;
}

function pendingChatHistory(chat, hasMore) {
  // The WB list has no sender. Only render conversation text from events.
  if (hasMore || chat.messages.length) return "";
  return '<div class="date-label chat-history-pending" role="status">История сообщений пока не загружена</div>';
}

function renderMessageHistory(chat, anchor = null) {
  const node = $("#messages");
  const sameHistory = node.dataset.historyKey === JSON.stringify([chat.account_id, chat.id]);
  const focusedId = sameHistory && node.contains(document.activeElement) ? document.activeElement.dataset.messageId : null;
  const followLatest = sameHistory && node.clientHeight > 0 && node.scrollHeight - node.clientHeight - node.scrollTop <= 24;
  node.dataset.historyKey = JSON.stringify([chat.account_id, chat.id]);
  const hasMore = Boolean(chat.messages_has_more ?? chat.messages_truncated);
  const visible = visibleChatMessages(chat.messages);
  const previousPhotos = new Map();
  if (sameHistory) {
    for (const img of node.querySelectorAll(".chat-photo img[src]")) {
      if (!img.complete || img.naturalWidth) previousPhotos.set(img.parentElement.href, img.parentElement);
    }
  }
  const savedScroll = localStorage.getItem(`wbcrm.messageScroll.${chat.account_id}.${chat.id}`);
  state.restoringMessageScroll = true;
  node.innerHTML = (hasMore ? `<div class="date-label">Загружено ${visible.length} сообщений · есть более ранние</div>` : "")
    + (hasMore && chat.messages_next_cursor ? `<button type="button" class="older-messages" data-load-older ${state.messageLoadBusy ? "disabled" : ""}>Загрузить ранние сообщения</button>` : "")
    + messageHistoryHtml(visible, chat.account_id)
    + pendingChatHistory(chat, hasMore);
  WbCustomerMedia.showChatPhotos?.(node, previousPhotos);
  // A background refresh replaces the rows. Preserve keyboard focus only
  // when the message itself was still focused in this exact conversation.
  if (focusedId) {
    const row = node.querySelector(`[data-message-id="${CSS.escape(focusedId)}"]`);
    if (row) {
      row.tabIndex = -1;
      row.focus({preventScroll: true});
    }
  }
  node.querySelector("[data-load-older]")?.addEventListener("click", () => loadOlderMessages().catch((error) => toast(error.message, true)));
  requestAnimationFrame(() => {
    if (state.activeChat?.id !== chat.id || state.activeChat?.account_id !== chat.account_id) return;
    node.scrollTop = anchor ? anchor.top + node.scrollHeight - anchor.height : followLatest || savedScroll === null ? node.scrollHeight : Number(savedScroll) || 0;
    window.ChatTiming?.rendered(node, chat);
    localStorage.setItem(`wbcrm.messageScroll.${chat.account_id}.${chat.id}`, String(node.scrollTop));
    state.restoringMessageScroll = false;
  });
}

async function loadOlderMessages() {
  const chat = state.activeChat;
  if (!chat || state.messageLoadBusy || !chat.messages_next_cursor || !chat.messages_has_more) return;
  const requestId = state.chatRequestId;
  const cursor = chat.messages_next_cursor;
  const node = $("#messages");
  const anchor = {top: node.scrollTop, height: node.scrollHeight};
  state.messageLoadBusy = true;
  const button = node.querySelector("[data-load-older]");
  if (button) { button.disabled = true; button.textContent = "Загружаем…"; }
  try {
    const params = new URLSearchParams({account_id: chat.account_id, cursor, limit: "250"});
    const payload = await api(`/api/chats/${chat.id}/messages?${params}`);
    if (requestId !== state.chatRequestId || state.activeChat?.id !== chat.id || state.activeChat?.account_id !== chat.account_id || cursor !== state.activeChat.messages_next_cursor) return;
    const seen = new Set(chat.messages.map((message) => message.id));
    const older = (payload.messages || []).filter((message) => !seen.has(message.id));
    chat.messages = uniqueMessages([...older, ...chat.messages]);
    chat.messages_has_more = Boolean(payload.has_more && payload.next_cursor && payload.next_cursor !== cursor);
    chat.messages_truncated = chat.messages_has_more;
    chat.messages_next_cursor = chat.messages_has_more ? payload.next_cursor : null;
    state.chatDetails.set(chat.id, chat);
    renderMessageHistory(chat, anchor);
    if ($("#orderDrawer")?.classList.contains("hidden") === false) renderDialogMedia(chat);
  } finally {
    state.messageLoadBusy = false;
    const current = $("#messages [data-load-older]");
    if (current) { current.disabled = false; current.textContent = "Загрузить ранние сообщения"; }
  }
}

function renderConversation() {
  const chat = state.activeChat;
  if (!chat) return clearConversation();
  $("#emptyConversation").classList.add("hidden");
  $("#conversationContent").classList.remove("hidden");
  $("#buyerAvatar").textContent = (chat.buyer_name || "П").slice(0, 1).toUpperCase();
  $("#buyerName").textContent = chat.buyer_name;
  $("#buyerAccount").textContent = chat.account_name;
  renderHeaderContext(chat);
  renderChatReport(chat);
  $("#drawerProduct").textContent = chat.product || "Товар не определён";
  $("#drawerArticle").textContent = [chat.article && `WB ${chat.article}`, chat.seller_article].filter(Boolean).join(" · ") || "Артикулы не получены";
  $("#orderSubtitle").textContent = `${chat.buyer_name} · ${chat.account_name}`;

  const account = state.accounts.find((item) => item.id === chat.account_id);
  const canSend = !READ_ONLY && account?.can_send_messages !== false;
  const input = $("#messageInput");
  const sendButton = $("#sendButton");
  input.disabled = !canSend;
  input.placeholder = canSend ? "Сообщение покупателю…" : "Безопасный режим: отправка сообщений отключена";
  sendButton.disabled = !canSend || sendingChats.has(sendIntentKey(chat));
  window.WbChatAttachments?.setChat(chat, canSend);
  sendButton.innerHTML = canSend ? "Отправить <kbd>Ctrl ↵</kbd>" : "Только чтение";
  $("#newSendIntent").hidden = !canSend || !localStorage.getItem(sendIntentKey(chat));
  $(".composer").classList.toggle("read-only", !canSend);

  renderMessageHistory(chat);

  const draftKey = `wbcrm.draft.${chat.account_id}.${chat.id}`;
  const draftOwner = JSON.stringify([chat.account_id, chat.id, chat.wb_chat_id]);
  if (input.dataset.draftOwner !== draftOwner) {
    input.value = canSend && preferences.saveDrafts ? (localStorage.getItem(draftKey) || "") : "";
    input.dataset.draftOwner = draftOwner;
  }
  $("#draftState").textContent = !canSend
    ? (READ_ONLY ? "Только просмотр: изменения и отправка отключены" : "Данные WB загружаются, любые исходящие действия заблокированы")
    : (preferences.saveDrafts ? `${input.value.trim() ? "Черновик · " : ""}${chat.account_name}` : "Сохранение черновиков отключено");
}

function resetProductDrawer(chat) {
  renderSellerProduct(null);
  renderProductFeedback(null);
  renderSalesReport(null);
  renderSalesReport(null, []);
  $("#drawerProduct").textContent = chat.product || "Товар не определён";
  $("#drawerArticle").textContent = [chat.article && `WB ${chat.article}`, chat.seller_article].filter(Boolean).join(" · ") || "Артикулы не получены";
  $("#drawerProductSource").textContent = "Товар";
  $("#drawerProductTags").innerHTML = "";
  renderDrawerProductImage({title: chat.product});
  $("#productApiState").className = "product-api-state";
  $("#productApiState").textContent = "Показываем сохранённые данные. Обновление WB выполняется в фоне.";
  ["#drawerOrderProvenance", "#drawerPriceProvenance", "#drawerProductProvenance"].forEach((selector) => { $(selector).textContent = "Источник не определён"; });
  ["#drawerOrderPrice", "#drawerOrderId", "#drawerOrderRid", "#drawerOrderDate", "#drawerOrderStatus", "#drawerSaleModel", "#drawerWarehouse", "#drawerOffice", "#drawerNeedRefund", "#drawerBasePrice", "#drawerDiscountedPrice", "#drawerClubPrice", "#drawerDiscount", "#drawerBrand", "#drawerSubject", "#drawerVendorCode", "#drawerDimensions", "#drawerWeight", "#drawerProductUpdated"].forEach((selector) => { $(selector).textContent = "—"; });
  $("#drawerSizePrices").replaceChildren();
  $("#drawerClubDiscount").textContent = "—";
  $("#drawerDescription").textContent = "Описание не передано";
  $("#drawerCharacteristics").innerHTML = "";
  ["#reviewOrderFacts", "#productOrderCard", "#productPriceCard", "#productDetailsCard", "#productDescriptionCard"].forEach((selector) => $(selector).classList.add("hidden"));
}

function provenanceLabel(block) {
  const source = ({
    demo: "Демонстрационные данные", chat: "Событие чата WB", marketplace: "Официальный Marketplace API",
    wb: "Официальный API WB", partial: "Частичные данные официального API WB",
    internal: "Кабинет WB", internal_archive: "Внутренний архив кабинета",
  })[block?.source] || "Не передано WB";
  const when = block?.observed_at ? " · " + formatCaseDate(block.observed_at) : "";
  return source + when + (block?.stale ? " · Часть данных из прошлой загрузки" : "");
}

function returnDisplayKey(date, amount, currency) {
  const day = formatCaseDate(date).slice(0, 10);
  if (day === "—" || !/^[A-Z]{3}$/.test(currency || "") || !/^[-+]?\d+(?:\.\d{1,2})?$/.test(String(amount))) return null;
  const cents = Math.round(Number(amount) * 100);
  return Number.isSafeInteger(cents) ? [day, cents, currency].join("|") : null;
}

function renderSalesReport(report, operations = null) {
  const returnsOnly = operations !== null;
  const prefix = returnsOnly ? "#drawerSalesReturns" : "#drawerSalesReport";
  const rows = Array.isArray(report?.rows)
    ? report.rows.filter(row => row?.operation === "return" || (!returnsOnly && row?.operation === "sale")) : [];
  let visible = rows;
  if (returnsOnly) {
    // Presentation only. Without a shared operation ID, leave ambiguous groups separate.
    const historyKeys = operations.map(item => returnDisplayKey(item.date, item.amount, item.currency));
    const reportKeys = rows.map(row => returnDisplayKey(row.event_date, row.amount, row.currency));
    visible = rows.filter((row, index) => {
      const key = reportKeys[index];
      return !key || !historyKeys.includes(key) || historyKeys.indexOf(key) !== historyKeys.lastIndexOf(key)
        || reportKeys.indexOf(key) !== reportKeys.lastIndexOf(key);
    });
    $("#drawerSalesReturnsOverlap").classList.toggle("hidden", visible.length === rows.length);
  }
  $(prefix).classList.toggle("hidden", !rows.length);
  const stamp = rows.length && report.observed_at ? formatCaseDate(report.observed_at) : "—";
  const observed = $(prefix + "Observed");
  observed.textContent = [returnsOnly && rows.length ? "Только просмотр" : "", stamp === "—" ? "" : "Загружено " + stamp + " мск"].filter(Boolean).join(" · ");
  observed.classList.toggle("hidden", !observed.textContent);
  $(prefix + "Rows").innerHTML = visible.map(row => {
    const sale = row.operation === "sale";
    const fields = [
      [sale ? "Сумма реализации по отчёту" : "Сумма возврата по отчёту", formatMoney(row.amount, row.currency || null)],
      ...(sale && row.calculated_price ? [["Цена по отчёту WB (расчётная)", formatMoney(row.calculated_price, row.currency || null)]] : []),
      ["Дата заказа", formatCaseDate(row.order_date)],
      [sale ? "Дата продажи" : "Дата возврата", formatCaseDate(row.event_date)],
      ["Склад из отчёта", row.warehouse || "—"],
    ];
    return "<dl>" + fields.map(([label, value]) =>
      `<div><dt>${label}</dt><dd>${escapeHtml(String(value))}</dd></div>`).join("") + "</dl>";
  }).join("");
  return rows.length > 0;
}

function renderSellerProduct(payload) {
  const section = $("#drawerSellerProduct");
  if (!section) return;
  const content = $("#drawerSellerProductContent");
  section.classList.add("hidden");
  content.replaceChildren();
  const seller = payload?.seller_product;
  const article = String(seller?.nm_id ?? "");
  if (!/^[1-9]\d*$/.test(article)) return;
  const {catalog, prices, detail, metrics, public: publicCard} = seller;
  const ids = [payload.card?.nm_id, payload.chat_context?.nm_id, catalog?.nmID, catalog?.nmId, prices?.nmID, prices?.nmId, detail?.nmID, metrics?.nmID, publicCard?.nmID];
  if (ids.some(id => id != null && id !== "" && String(id) !== article)) return;

  const element = (tag, text) => {
    const el = document.createElement(tag);
    if (text != null) el.textContent = text;
    return el;
  };
  const list = values => Array.isArray(values) ? values.filter(Boolean).join(", ") : "";
  const positive = n => Number.isFinite(n) && n > 0;
  const percent = n => Number.isFinite(n) ? n.toLocaleString("ru-RU") + " %" : "";
  const money = (n, currency) => positive(n) ? formatMoney(n, currency || null) : "";
  const fields = (source, labels) => Object.entries(labels).map(([key, label]) => [label, source?.[key]]);
  const basics = source => [
    ...fields(source, {title: "Название", vendorCode: "Артикул продавца", brand: "Бренд", subject: "Предмет"}),
    ["Цвета", list(source.colors)]
  ];
  const block = (key, title, source, groups, note) => {
    const details = element("details");
    details.dataset.sellerBlock = key;
    details.append(element("summary", title));
    if (note) details.append(element("p", note));
    for (const rows of groups) {
      const dl = element("dl");
      for (const [label, value] of rows) {
        if (value == null || value === "" || typeof value === "object") continue;
        const row = element("div");
        const text = typeof value === "boolean" ? (value ? "Да" : "Нет")
          : typeof value === "number" ? value.toLocaleString("ru-RU", {useGrouping: false}) : value;
        row.append(element("dt", label), element("dd", text));
        dl.append(row);
      }
      if (dl.childElementCount) details.append(dl);
    }
    if (!details.querySelector("dl")) return;
    const observed = formatCaseDate(source.observed_at);
    if (observed !== "—") details.append(element("p", "Загружено " + observed + " мск"));
    content.append(details);
  };
  if (publicCard) {
    block("public-card", "Публичная карточка WB", publicCard, [[
      ...basics(publicCard), ["Родительская категория",publicCard.parent],
      ["Описание",publicCard.description],
      ["Обновлена в WB",publicCard.updateAt && formatCaseDate(publicCard.updateAt)]
    ]], "Текущие публичные сведения о товаре. Они не подтверждают цену и характеристики конкретной покупки.");
    if (Array.isArray(publicCard.characteristics)) {
      block("public-characteristics","Характеристики публичной карточки",publicCard,[
        publicCard.characteristics.map(item=>[item.name,item.value])
      ]);
    }
  }
  const priceNote = "Текущие цены на момент загрузки. Цена покупки указана отдельно в заказе.";
  if (metrics) {
    const dateLabel = value => /^[0-9]{4}-[0-9]{2}-[0-9]{2}$/.test(value || "") ? value.split("-").reverse().join(".") : "—";
    const funnel = metrics.funnel;
    if (funnel) {
      block("funnel", "Воронка продаж WB", metrics, [[
        ["Период WB", dateLabel(funnel.start) + " — " + dateLabel(funnel.end)],
        ...fields(funnel, {openCardCount:"Переходы в карточку", addToCartCount:"Добавления в корзину",
          orderCount:"Заказы", buyoutCount:"Выкупы"}),
        ["Конверсия в корзину WB", percent(funnel.addToCartPercent)],
        ["Конверсия в заказ WB", percent(funnel.orderPercent)],
        ["Процент выкупа WB", percent(funnel.buyoutPercent)]
      ]], "Срез по товару из кабинета WB за указанный период. Не сумма заказов, найденных в чатах CRM.");
    }
    const daily = metrics.orderHistory;
    if (Array.isArray(daily?.orders)) {
      block("daily-orders", "Заказы по дням", metrics, [
        daily.orders.map(item=>[dateLabel(item.dt),item.count])
      ], "Даты WB: " + dateLabel(daily.start) + " — " + dateLabel(daily.end) +
        ". Период может отличаться от воронки; сегодняшний день ещё не завершён.");
    }
    const history = metrics.priceHistory;
    if (history?.available) {
      block("price-history", "История цен выкупа", metrics, [[
        ["Период истории", dateLabel(history.firstDt) + " — " + dateLabel(history.lastDt)],
        ["Минимальная цена WB", money(history.minPrice, history.currency)],
        ["Максимальная цена WB", money(history.maxPrice, history.currency)]
      ], (history.prices || []).map(item=>[dateLabel(item.dt),money(item.price,history.currency)])],
      "История товара из WB, суммы в рублях. Даты точек переданы источником. Это не цена конкретной покупки и не текущая цена предложения.");
    } else if (history?.available === false) {
      block("price-history-empty", "История цен выкупа", metrics, [[["Данные", "WB вернул пустую историю цен."]]]);
    }
  }
  if (detail) {
    block("full", "Полная карточка из Seller", detail, [[
      ...basics(detail), ["Родительская категория", detail.parent], ["ТН ВЭД", detail.tnved],
      ["Описание", detail.description], ["ID объединённой карточки", detail.imtID]
    ], [
      ...fields(detail.dimensions, {length: "Длина упаковки, см", width: "Ширина упаковки, см",
        height: "Высота упаковки, см", weightBrutto: "Вес брутто, кг"}),
      ...fields(detail, {isDimensionsApprovedByUser: "Габариты подтверждены продавцом",
        needKiz: "Требуется КИЗ", kizMarked: "Товар маркирован КИЗ", isKizUserMarked: "КИЗ отмечен продавцом",
        isAdult: "Для взрослых", isSellerPaysForDelivery: "Доставка за счёт продавца"})
    ]], "Сведения текущей карточки товара. Они не подтверждают характеристики или цену на дату покупки.");
    const validDocumentDate = value => typeof value === "string" && /^[1-9]\d{3}-/.test(value)
      ? formatCaseDate(value) : "";
    block("full-options", "Бренд, размерная сетка и медиа", detail, [[
      ["ID бренда WB", detail.brandInfo?.id],
      ["Отметка бренда WB активна", detail.brandInfo?.originalMark?.isActive],
      ["Срок отметки бренда WB", validDocumentDate(detail.brandInfo?.originalMark?.expiredAt)],
      ...fields(detail, {isRegionalSizes: "Региональная размерная сетка", isSwatchTryOn: "Примерка — признак WB",
        hasPhotoTags: "Метки на фото", isAutoplayingVideo: "Автозапуск видео в карточке",
        isAutoplayingCatalogVideo: "Автозапуск видео в каталоге",
        isBlockedAdultAttribute: "Изменение признака «Для взрослых» заблокировано"})
    ], fields(detail.autoplay, {enableJamAutoplayingVideo: "Автозапуск видео — опция Джем",
      enableTariffProductCardAutoplayingVideo: "Автозапуск по тарифу — карточка",
      enableTariffCatalogAutoplayingVideo: "Автозапуск по тарифу — каталог"})],
    "Признаки из полной карточки Seller на момент загрузки. Они не подтверждают подключение или оплату тарифа.");
    if (detail.documents) {
      const docs = detail.documents;
      block("full-document-checks", "Проверка документов полной карточки", detail, [[
        ["Проверены все документы", docs.overallVerdict?.isFullyChecked],
        ["Код результата WB", docs.overallVerdict?.status], ["Причина WB", docs.overallVerdict?.reason],
        ["Дата проверки", validDocumentDate(docs.overallVerdict?.createdAt)]
      ], ...(Array.isArray(docs.items) ? docs.items.map((doc, index) => [
        ["Документ", index + 1], ["Номер", doc.number], ["Код типа WB", doc.type],
        ["Действует с", validDocumentDate(doc.startDate)], ["Действует до", validDocumentDate(doc.endDate)],
        ["Добавлен", validDocumentDate(doc.createdAt)], ["Документ проверен", doc.verdict?.verified],
        ["Код результата WB", doc.verdict?.status], ["Причина WB", doc.verdict?.reason],
        ["Дата проверки", validDocumentDate(doc.verdict?.createdAt)]
      ]) : [])], "Результаты из полной карточки. Коды WB показаны без предположений об одобрении. Файлы документов не скачиваются.");
    }
    if (Array.isArray(detail.characteristics)) {
      block("full-characteristics", "Характеристики из Seller", detail, [
        detail.characteristics.map(item => [item.name, item.value])
      ]);
    }
    if (Array.isArray(detail.sizes)) {
      block("full-sizes", "Варианты и баркоды полной карточки", detail, detail.sizes.map(size => [
        ...fields(size, {chrtID: "ID варианта", techSize: "Размер продавца", wbSize: "Размер WB"}),
        ["Штрихкоды", list(size.skus)], ["Цена в карточке", money(size.price, size.currency)]
      ]), "Текущая карточка. Цена покупки указана отдельно.");
    }
    if (Array.isArray(detail.legals)) {
      block("full-legals", "Реквизиты документов товара", detail, detail.legals.map(doc => [
        ["Номер", doc.number], ["Код типа WB", doc.type], ["Статус WB", doc.verdict?.status],
        ["Действует с", doc.startDate && formatCaseDate(doc.startDate)],
        ["Действует до", doc.endDate && formatCaseDate(doc.endDate)], ["Бессрочный", doc.isEndless]
      ]));
    }
  }
  if (catalog) {
    const meta = catalog.meta;
    block("catalog", catalog.inBasket ? "Карточка в корзине WB" : "Карточка и остатки", catalog, [[
      ...basics(catalog), ["ID объединённой карточки", catalog.imtID], ["Остаток, шт.", catalog.stocks],
      ["Скидка", percent(catalog.discount)], ["Обновлено в WB", catalog.updateAt && formatCaseDate(catalog.updateAt)],
      ["Рейтинг товара в каталоге", positive(catalog.feedbackRating) ? catalog.feedbackRating.toLocaleString("ru-RU") : ""],
      ["Отзывы в каталоге", catalog.feedbacks?.count],
      ["Оценка по отзывам в каталоге", positive(catalog.feedbacks?.rating) ? catalog.feedbacks.rating.toLocaleString("ru-RU") : ""]
    ]]);
    if (Array.isArray(catalog.sizes)) {
      block("sizes", "Размеры и штрихкоды", catalog, catalog.sizes.filter(Boolean).map(size => [
        ...fields(size, {sizeID: "ID размера", techSize: "Размер продавца", wbSize: "Размер WB"}),
        ["Штрихкоды", list(size.skus)], [catalog.inBasket ? "Цена в карточке" : "Текущая цена", money(size.currentPrice, size.currency)]
      ]), catalog.inBasket ? "Данные из корзины WB на момент загрузки." : priceNote);
    }
    block("checks", "Проверки и опции карточки", catalog, [[
      ...fields(meta?.ratingData, {isCardRated: "Карточка оценена", rating: "Оценка карточки WB"}),
      ...fields(meta, {dimensionsWarning: "Предупреждение о габаритах", hasDimensionDeviation: "Отклонение габаритов",
        tnvedWarning: "Предупреждение о ТН ВЭД", needKiz: "Требуется КИЗ", needUIN: "Требуется УИН",
        noWeightBruttoWarning: "Предупреждение об отсутствии веса брутто", hasWeightBruttoDeviation: "Отклонение веса брутто",
        richModerationFail: "Рич-контент отклонён", hasCutoutPhoto: "Фото без фона", withABTest: "A/B-тест"}),
      ...fields(catalog.externalBan, {isBan: "Блокировка", isProcessing: "Блокировка в обработке", reasonRu: "Причина блокировки"}),
      ["Обновление блокировки", catalog.externalBan?.updateAt && formatCaseDate(catalog.externalBan.updateAt)],
      ...fields(catalog.certificate, {status: "Код статуса сертификата", isProcessing: "Сертификат в обработке"})
    ], fields(catalog.hasPaidOptions, {hasPhotoTags: "Метки на фото", hasRichContent: "Рич-контент",
      hasAutoplayVideo: "Автозапуск видео", hasClientTryOn: "Примерка"})]);
  }
  if (catalog) {
    const fieldLabels = {title: "Название", characteristics: "Характеристики", image: "Изображения"};
    const messages = {MessageBrandDuplicated: "Бренд повторяется в названии",
      MessageMissingCharcs: "Не заполнены характеристики", MessageNeedKiz: "Замечание к маркировке КИЗ",
      MessageNotEnoughImgs: "Недостаточно изображений"};
    const detailText = values => Array.isArray(values) ? values.filter(v => typeof v === "string")
      .map(v => messages[v] || v).join(" · ") : "";
    const errors = catalog.meta?.ratingData?.errors;
    if (Array.isArray(errors)) {
      block("quality", "Замечания к карточке", catalog, errors.map(error => [
        ["Раздел", fieldLabels[error.field] || error.field],
        ["Замечания WB", detailText(error.details)],
        ["Замечания к фото", Array.isArray(error.image_details)
          ? error.image_details.map(item => detailText(item.messages)).filter(Boolean).join(" · ") : ""]
      ]), "Проверка заполнения карточки. Это не рейтинг покупателей. Неизвестные коды WB показаны без расшифровки.");
    }
    const docs = catalog.documents;
    if (docs) {
      const verdict = (value, overall = false) => [
        ["Код результата WB", value?.status], ["Причина WB", value?.reason],
        [overall ? "Проверены все документы" : "Документ проверен", overall ? value?.isFullyChecked : value?.verified],
        ["Дата проверки", value?.createdAt && formatCaseDate(value.createdAt)]
      ];
      block("documents", "Документы и проверки WB", catalog, [
        verdict(docs.overallVerdict, true),
        ...(Array.isArray(docs.items) ? docs.items.map((item, index) => [
          ["Документ", index + 1], ["Код типа WB", item.type], ["Виртуальный документ", item.isVirtual],
          ["Дата добавления", item.createdAt && formatCaseDate(item.createdAt)], ...verdict(item.verdict)
        ]) : [])
      ], "Результаты проверки из кабинета. Числовые коды WB не заменяем предположениями об одобрении.");
    }
  }
  if (prices) {
    const amounts = values => Array.isArray(values) ? [...new Set(values.filter(positive))].map(n => money(n, prices.isoCode4217)).join(" · ") : "";
    block("prices", "Текущие цены и скидки", prices, [[
      ["До скидки", amounts(prices.prices)], ["Со скидкой", amounts(prices.discountedPrices)],
      ["С WB Клубом", amounts(prices.clubDiscountedPrices)], ["Скидка", percent(prices.discount)],
      ["Доп. скидка WB Клуба", percent(prices.addClubDiscount)],
      ["Конкурентная цена", money(prices.competitivePrice, prices.isoCode4217)],
      ...fields(prices, {editableSizePrice: "Можно менять цену по размерам", isCompetitivePrice: "Цена конкурентна",
        isClientPersonalDiscountDisabled: "Персональная скидка отключена"}),
      ["Карантин цен", prices.quarantine?.applied],
      ["Автоматическое изменение скидки заблокировано", prices.autoDiscountLock?.locked]
    ], [...basics(prices), ["Родительская категория", prices.subjectParent], ["Код валюты", prices.isoCode4217]]], priceNote);
  }
  if (prices?.quarantine) {
    const limits = prices.quarantine;
    block("limits", "Пороги проверки цены WB", prices, [[
      ["Жёсткий порог", money(limits.hardLimit, prices.isoCode4217)],
      ["Мягкий порог", money(limits.softLimit, prices.isoCode4217)],
      ["Жёсткий порог, %", percent(limits.hardPercent)],
      ["Мягкий порог, %", percent(limits.softPercent)]
    ]], "Параметры проверки цены, переданные WB. Текущий карантин указан отдельно; эти пороги не являются ценой покупки.");
  }
  if (Array.isArray(prices?.promotions)) {
    block("promotions", "Акции из кабинета", prices, prices.promotions.map(promo => [
      ["Акция", promo.name], ["Тип WB", promo.type], ["ID акции", promo.id],
      ["До", promo.endDate && formatCaseDate(promo.endDate)],
      ["Цена входа", money(promo.entryPrice, prices.isoCode4217)],
      ["Плановая цена", money(promo.planPrice, prices.isoCode4217)],
      ["Преимущества", list(promo.advantages)]
    ]), "Условия из раздела цен. Наличие акции в ответе WB само по себе не подтверждает участие товара.");
  }
  const photos = Array.isArray(catalog?.productImages)
    ? [...new Set(catalog.productImages.map(url => safeImageUrl(url, article)).filter(Boolean))].slice(0, 40) : [];
  if (photos.length) {
    const details = element("details");
    details.dataset.sellerBlock = "photos";
    details.append(element("summary", "Фото товара · " + photos.length));
    const button = element("button", "Загрузить фото товара");
    button.type = "button";
    button.className = "secondary";
    const gallery = element("div");
    gallery.className = "seller-product-gallery";
    const selected = state.activeChat;
    button.addEventListener("click", () => {
      if (!content.contains(details) || (selected ? !sameChat(selected, state.activeChat) : !!state.activeChat)) return;
      button.remove();
      for (const [index, url] of photos.entries()) {
        const image = element("img");
        image.alt = "Фото товара " + (index + 1);
        image.referrerPolicy = "no-referrer";
        image.loading = "lazy";
        image.addEventListener("error", () => image.replaceWith(element("p", "Фото " + (index + 1) + " недоступно")));
        image.src = url;
        gallery.append(image);
      }
    });
    details.append(element("p", "Изображения карточки, не фотографии покупателя. Загружаются с WB по нажатию."), button, gallery);
    content.append(details);
  }
  if (!content.childElementCount) return;
  content.prepend(element("p", "Артикул WB " + article));
  section.classList.remove("hidden");
}

function renderProductFeedback(payload) {
  const section = $("#drawerProductFeedback");
  if (!section) return;
  const content = $("#drawerProductFeedbackContent");
  section.classList.add("hidden");
  content.replaceChildren();
  const report = payload?.product_feedback;
  const article = String(report?.nm_id ?? "");
  if (!/^[1-9]\d*$/.test(article)) return;
  const ids = [payload.card?.nm_id, payload.chat_context?.nm_id];
  if (ids.some(id => id != null && id !== "" && String(id) !== article)) return;

  const validCount = n => Number.isSafeInteger(n) && n >= 0;
  const count = n => validCount(n) ? n.toLocaleString("ru-RU") : "—";
  const rating = report.feedback_rating;
  const rated = Number.isFinite(rating) && rating > 0 && rating <= 5;
  const stars = Array.isArray(report.stars) && report.stars.length === 5 ? report.stars : [];
  const hasStars = stars.some(validCount);
  if (!validCount(report.feedback_count) && !rated && !hasStars) return;
  // WB supplies the five buckets from one to five stars. Missing buckets are unknown.
  const total = stars.every(validCount) ? stars.reduce((sum, n) => sum + n, 0) : null;
  const bars = hasStars ? [5, 4, 3, 2, 1].map(score => {
    const n = stars[score - 1];
    const width = total && n ? n / total * 100 : 0;
    return `<div class="feedback-bar" data-score="${score}"><span>${score} ★</span>
      <span class="feedback-track" aria-hidden="true"><i style="width:${width}%"></i></span><b>${count(n)}</b></div>`;
  }).join("") : "";
  const period = [report.period_from, report.period_to].map(formatCaseDate);
  const observed = formatCaseDate(report.observed_at);
  const statuses = [["Исключено", report.disqualified], ["Заблокировано", report.blocked],
    ["Заморожено", report.frozen]].filter(([, n]) => validCount(n)).map(([label, n]) => [label, count(n)]);
  if (typeof report.is_shadowed === "boolean") statuses.push(["Пометка WB «isShadowed»", report.is_shadowed ? "Да" : "Нет"]);
  content.innerHTML = `
    <p class="feedback-scope">Сводка по артикулу WB ${article} для всех покупателей. Отзыв по заказу проверяется отдельно во вкладке «Отзыв».</p>
    <div class="feedback-totals"><span>Всего отзывов<strong>${count(report.feedback_count)}</strong></span>
      ${rated ? `<span>Рейтинг WB<strong>${rating.toLocaleString("ru-RU", {maximumFractionDigits: 2})} ★</strong></span>` : ""}</div>
    ${bars ? `<div class="feedback-bars">${bars}</div>` : ""}
    <p class="block-provenance">Отчёт WB Seller по отзывам${period.includes("—") ? "" : " · " + period.join(" – ")}
      ${observed === "—" ? "" : "<br>Загружено " + observed + " мск"}</p>
    ${statuses.length ? `<details><summary>Дополнительные данные WB</summary><dl>${statuses.map(([label, value]) =>
      `<div><dt>${label}</dt><dd>${value}</dd></div>`).join("")}</dl></details>` : ""}`;
  section.classList.remove("hidden");
}

function renderProductInfo(payload) {
  renderSellerProduct(payload);
  renderProductFeedback(payload);
  renderSalesReport(payload.sales_report);
  const card = payload.card || {};
  const price = payload.price;
  const blocks = payload.order?.blocks || {};
  $("#drawerProductSource").textContent = provenanceLabel(blocks.product || {source: payload.source});
  $("#drawerOrderProvenance").textContent = provenanceLabel(blocks.chat_order);
  $("#drawerPriceProvenance").textContent = provenanceLabel(blocks.price);
  $("#drawerProductProvenance").textContent = provenanceLabel(blocks.product);
  $("#drawerProduct").textContent = card.title || "Товар не определён";
  $("#drawerArticle").textContent = [card.nm_id && `WB ${card.nm_id}`, card.vendor_code].filter(Boolean).join(" · ") || "Артикулы не получены";
  $("#drawerProductTags").innerHTML = [card.brand, card.subject].filter(Boolean).map((item) => `<span>${escapeHtml(item)}</span>`).join("");

  renderDrawerProductImage(card);

  $("#drawerBrand").textContent = card.brand || "—";
  $("#drawerSubject").textContent = card.subject || "—";
  $("#drawerVendorCode").textContent = card.vendor_code || "—";
  const dimensions = card.dimensions || {};
  const dimensionParts = [dimensions.length, dimensions.width, dimensions.height];
  const dimensionLabels = ["Длина", "Ширина", "Высота"];
  $("#drawerDimensions").textContent = dimensionParts.every(value => value != null)
    ? `${dimensionParts.join(" × ")} см`
    : dimensionParts.map((value, i) => value == null ? "" : `${dimensionLabels[i]} ${value} см`).filter(Boolean).join(" · ") || "—";
  $("#drawerWeight").textContent = dimensions.weight != null ? `${dimensions.weight} кг` : "—";
  $("#drawerProductUpdated").textContent = card.updated_at ? formatCaseDate(card.updated_at) : "—";
  $("#productDetailsCard").classList.remove("hidden");

  const order = payload.chat_context || {};
  const reviewOrder = order.review_order || {};
  $("#reviewOrderFacts").classList.toggle("hidden", !(reviewOrder.status || reviewOrder.last_order_date));
  $("#reviewOrderDate").textContent = formatCaseDate(reviewOrder.last_order_date);
  $("#reviewOrderStatus").textContent = reviewOrder.status || "Не передан WB";
  const reviewLabels = {title: "название", vendor_code: "артикул продавца", brand: "бренд", subject: "категория",
    description: "описание", characteristics: "характеристики", "dimensions.length": "длина",
    "dimensions.width": "ширина", "dimensions.height": "высота", "dimensions.weight": "вес"};
  if (order.product_review_fields?.length) {
    const fields = order.product_review_fields.map(name => reviewLabels[name]).filter(Boolean);
    $("#drawerProductProvenance").textContent += " · Из отзыва WB — " + fields.join(", ");
    if (order.product_review_fields.includes("title")) $("#drawerProductSource").textContent = "Связанный отзыв WB";
  }
  if (order.product_seller_fields?.length) {
    const fields = order.product_seller_fields.map(name => name === "photo_url" ? "фото" : reviewLabels[name]).filter(Boolean);
    $("#drawerProductProvenance").textContent += " · Из кабинета WB Seller — " + fields.join(", ");
    if (order.product_seller_fields.includes("title")) $("#drawerProductSource").textContent = "Карточка WB Seller";
  }
  if (order.product_public_fields?.length) {
    const fields = order.product_public_fields.map(name => reviewLabels[name]).filter(Boolean);
    $("#drawerProductProvenance").textContent += " · Из публичной карточки WB — " + fields.join(", ");
    if (order.product_public_fields.includes("title")) $("#drawerProductSource").textContent = "Публичная карточка WB";
  }
  if (order.product_sales_fields?.length) {
    const fields = order.product_sales_fields.map(name => reviewLabels[name]).filter(Boolean);
    $("#drawerProductProvenance").textContent += " · Из отчёта о реализации WB — " + fields.join(", ");
    if (order.product_sales_fields.includes("title")) $("#drawerProductSource").textContent = "Отчёт о реализации WB";
  }
  if (order.order_price != null && blocks.chat_order?.source === "marketplace") {
    $("#drawerOrderProvenance").textContent += " · Цена покупки из чата WB";
  }
  $("#drawerOrderPrice").textContent = formatMoney(order.order_price, order.currency || null);
  $("#drawerOrderId").textContent = order.order_id || "—";
  $("#drawerOrderRid").textContent = order.rid || "—";
  $("#drawerOrderDate").textContent = order.order_date ? formatCaseDate(order.order_date) : "—";
  if (order.date_sources?.order_date === "claim") $("#drawerOrderDate").textContent += " · из заявки";
  if (order.order_date && order.date_sources?.order_date === "sales_report") $("#drawerOrderDate").textContent += " · из отчёта WB";
    if (order.order_date && order.date_sources?.order_date === "review_response") $("#drawerOrderDate").textContent += " · по отзыву WB";
  const timeline = [
    ["Доставлен", order.delivered_at],
    ["Дата доставки из заявки", order.delivery_from_claim],
    ["Отмена", order.cancelled_at],
    ["Возврат", order.returned_at],
    ...(order.operation_dates || []).map(day => ["Возврат по отчёту WB", day]),
  ];
  $("#drawerOrderEvents").innerHTML = timeline.filter(([, day]) => day).map(([name, day]) =>
    `<div><dt>${escapeHtml(name)}</dt><dd>${escapeHtml(formatCaseDate(day))}</dd></div>`).join("");
  $("#drawerOrderStatus").textContent = order.status || "—";
  $("#drawerDeliveryStatus").textContent = order.delivery_status || "Не передан WB";
  $("#drawerSaleModel").textContent = order.sale_model || "—";
  $("#drawerWarehouse").textContent = order.warehouse || "—";
  if (order.warehouse && order.warehouse_source === "sales_report") $("#drawerWarehouse").textContent += " · из отчёта WB";
  $("#drawerOffice").textContent = order.office || "—";
  $("#drawerNeedRefund").textContent = order.need_refund === true ? "Да" : (order.need_refund === false ? "Нет" : "—");
  $("#productOrderCard").classList.remove("hidden");
  for (const id of ["drawerOrderId", "drawerSaleModel", "drawerWarehouse", "drawerOffice", "drawerNeedRefund", "drawerOrderStatus"]) {
    const field = $("#" + id);
    field.parentElement.classList.toggle("hidden", field.textContent === "—");
  }
  $("#drawerOrderMissing").classList.toggle("hidden", Boolean(order.order_date || order.order_price != null || order.delivery_status));

  for (const key of ["drawerBasePrice", "drawerDiscountedPrice", "drawerClubPrice", "drawerDiscount", "drawerClubDiscount"]) {
    $("#" + key).textContent = "—";
  }
  $("#drawerSizePrices").replaceChildren();
  if (price) {
    const legacyRuble = price.currency === "RUB" && price.currency_confirmed == null && blocks.price?.source !== "demo";
    const currency = price.currency_confirmed === false || legacyRuble ? null : price.currency || null;
    const sizes = Array.isArray(price.sizes) ? price.sizes.filter(size => size && typeof size === "object") : [];
    const priceLabel = key => {
      const values = new Set(sizes.map(size => size[key]).filter(value => value != null));
      return (values.size > 1 && price[key] != null ? "от " : "") + formatMoney(price[key], currency);
    };
    $("#drawerBasePrice").textContent = priceLabel("price");
    $("#drawerDiscountedPrice").textContent = priceLabel("discounted_price");
    $("#drawerClubPrice").textContent = priceLabel("club_price");
    $("#drawerDiscount").textContent = price.discount != null ? `${price.discount}%` : "—";
    $("#drawerClubDiscount").textContent = price.club_discount != null ? `${price.club_discount}%` : "—";
    if (sizes.length) {
      const columns = [["price", "Цена продавца"], ["discounted_price", "Со скидкой продавца"], ["club_price", "WB Клуб"]];
      const sizeRows = sizes.map(size => {
        const name = String(size.name ?? "").trim();
        const title = !name || name === "Размер не указан" ? "Размер не указан" : `Размер · ${name}`;
        const rows = columns.filter(([key]) => size[key] != null).map(([key, label]) =>
          `<div><dt>${label}</dt><dd>${escapeHtml(formatMoney(size[key], currency))}</dd></div>`).join("");
        return `<section class="drawer-size-price"><h4>${escapeHtml(title)}</h4>${rows ? `<dl>${rows}</dl>` : "<p>Цена не передана</p>"}</section>`;
      }).join("");
      $("#drawerSizePrices").innerHTML = `<details ${sizes.length <= 3 ? "open" : ""}>
        <summary>Цены по размерам · ${sizes.length}</summary>${sizeRows}</details>`;
    }
  }
  $("#productPriceCard").classList.toggle("hidden", !price);

  const characteristics = Array.isArray(card.characteristics) ? card.characteristics : [];
  $("#drawerDescription").textContent = card.description || "Описание не передано";
  $("#drawerCharacteristics").innerHTML = characteristics.map((item) => `
    <div><span>${escapeHtml(item.name)}</span><b>${escapeHtml(item.value)}</b></div>
  `).join("");
  $("#productDescriptionCard").classList.toggle("hidden", !card.description && !characteristics.length);
  $("#productDetailsCard").classList.toggle("hidden", !(card.brand || card.vendor_code || card.subject || card.updated_at ||
    dimensionParts.some(value => value != null) || dimensions.weight != null));

  const warnings = Array.isArray(payload.warnings) ? payload.warnings : [];
  const freshness = payload.freshness || {};
  const updatedLabel = blocks.product?.stale || blocks.price?.stale ? "Часть сведений сохранена при предыдущем обновлении" : freshness.product || freshness.order
    ? `Обновлено ${formatTime(freshness.product || freshness.order, true)}`
    : "Обновление поставлено в фоновую очередь";
  $("#productApiState").className = `product-api-state ${warnings.length ? "warning" : "success"}`;
  const photoUrl = safeImageUrl(card.photo_url, card.nm_id);
  const photoNotice = photoUrl && new URL(photoUrl).origin !== window.location.origin
    ? "Фото загружается с CDN WB." : "При открытии запросов к WB нет.";
  $("#productApiState").textContent = warnings.length
    ? `${warnings.join(" · ")} · ${updatedLabel}. ${photoNotice}`
    : `Данные сохранены локально · ${updatedLabel}. ${photoNotice}`;
}

function showOrderTab(tab) {
  if (!["order", "return", "review", "photo", "note"].includes(tab)) tab = "order";
  const key = $("#orderDrawer").dataset.storageKey;
  if (key) localStorage.setItem(key, JSON.stringify({open: true, tab}));
  $$('[data-order-tab]').forEach((button) => {
    const active = button.dataset.orderTab === tab;
    button.classList.toggle("active", active);
    button.setAttribute("aria-selected", String(active));
  });
  $$('[data-order-panel]').forEach((panel) => panel.classList.toggle("hidden", panel.dataset.orderPanel !== tab));
  if (tab === "return" && state.activeChat) renderDrawerClaim(state.activeChat, state.activeChat.case_card || {});
}

function renderCaseTabs(chat, payload = chat.case_card || {}) {
  const context = payload.case_context || chat.case_context || {};
  const returnNumber = context.return_request_number;
  const claim = context.return_details || {};
  $("#drawerReturnNumber").textContent = returnNumber || "Не передан";
  $("#drawerReturnStatus").textContent = context.return_status || "Не передан";
  const created = Object.hasOwn(context, "return_claim_created_at") ? context.return_claim_created_at
    : claim.created_at || (returnNumber ? context.return_created_at : null);
  $("#drawerReturnCreated").textContent = created ? formatCaseDate(created) : "Не передано";
  $("#drawerReturnNmId").textContent = context.return_nm_id || chat.article || "Не передан";
  $("#drawerReturnSource").textContent = context.return_source || "Не передан";
  $("#drawerReturnFreshness").textContent = payload.freshness?.return ? formatTime(payload.freshness.return, true) : "Не передано";
  const historicalReturn = ["internal", "internal_archive", "report"].includes(payload.return?.source);
  $("#returnReadOnly").classList.toggle("hidden", !historicalReturn);
  renderDrawerClaim(chat, payload);
  const operations = context.return_operations ?? (context.return_operation_id ? [{
    id: context.return_operation_id, date: context.return_created_at, amount: context.return_amount, currency: context.return_currency
  }] : []);
  const hasReportedReturn = renderSalesReport(payload.sales_report, operations);
  $("#drawerReturnHistory").classList.toggle("hidden", !operations.length);
  $("#drawerReturnOperations").innerHTML = operations.map(item =>
    `<div><dt>${escapeHtml(item.id)} · ${escapeHtml(formatCaseDate(item.date))}</dt><dd>${escapeHtml(formatMoney(item.amount, item.currency || null))}</dd></div>`
  ).join("");
  for (const key of ["drawerReturnNumber", "drawerReturnCreated"]) {
    $("#" + key).parentElement.classList.toggle("hidden", !returnNumber);
  }
  $("#drawerReturnDescription").textContent = claim.comment || "";
  $("#drawerReturnDescriptionCard").classList.toggle("hidden", !claim.comment);
  const returnExtras = [
    ["Причина возврата", claim.reason],
    ["Основание WB", context.return_action_reason],
    ["Код причины WB", claim.reason ? null : context.return_reason_code],
    ["Комментарий WB", context.return_wb_comment],
    ["Решение", claim.decision_label],
    ["Подробности решения", claim.status_detail_label],
    ["Обновлена", claim.updated_at && formatCaseDate(claim.updated_at)],
    ["Дата заказа", claim.order_at && formatCaseDate(claim.order_at)],
    ["Дата выкупа", claim.buyout_at && formatCaseDate(claim.buyout_at)],
    ["Дата доставки", claim.delivery_at && formatCaseDate(claim.delivery_at)],
    ["Размер", claim.size_name],
    ["Номер заказа WB", context.return_marketplace_order_id],
    ["Стоимость в заявке WB", context.return_claim_currency && context.return_claim_price != null
      ? formatMoney(context.return_claim_price, context.return_claim_currency) : null],
  ].filter(([, value]) => value !== null && value !== undefined && value !== "");
  $("#drawerReturnExtraCard").classList.toggle("hidden", returnExtras.length === 0);
  $("#drawerReturnExtras").innerHTML = returnExtras.map(([label, value]) => `<div><dt>${escapeHtml(label)}</dt><dd>${escapeHtml(typeof value === "object" ? JSON.stringify(value) : String(value))}</dd></div>`).join("");
  const hasReturn = Boolean(returnNumber || operations.length);
  $("#drawerReturnNumber").closest("section").classList.toggle("hidden", !hasReturn);
  $("#drawerReturnHeading").textContent = returnNumber ? "Заявка покупателя" : operations.length || hasReportedReturn ? "Возврат по заказу" : "Возврат";
  const noLinkedClaim = !returnNumber && !payload.return?.linked_numbers?.length && !payload.return?.linked_claims?.length;
  const notice = hasReportedReturn && noLinkedClaim
    ? "В отчёте WB есть операция возврата. Связанная заявка покупателя пока не найдена в CRM."
    : context.return_notice;
  $("#drawerReturnNotice").textContent = notice || "";
  $("#drawerReturnNotice").classList.toggle("hidden", !notice);

  const review = payload.review || {};
  renderReviewLookup($("#drawerReviewLookup"), payload.review);
  $("#drawerReviewStatus").closest("section").classList.toggle("hidden", !!review.candidate_feedback_ids?.length);
  $("#drawerReviewPublished").textContent = formatCaseDate(review.published_at);
  const reviewLabel = review.status_label || context.review_status || chat.review_status;
  $("#drawerReviewStatus").textContent = !reviewLabel || ["none", "null", "unknown"].includes(String(reviewLabel).toLowerCase()) ? "Статус не определён" : reviewLabel;
  $("#drawerReviewSource").textContent = ({official: "Официальный API", internal: "Кабинет WB", history: "Локальная история", demo: "Демонстрационные данные"})[review.status_source] || "Не подтверждён";
  $("#drawerReviewRaw").textContent = review.status_raw || (review.status_source === "demo" ? "Демонстрационный режим · WB не опрашивался" : (review.status_explicit ? "WB не передал текстовое значение" : "Явное поле статуса отсутствует в подтверждённом ответе"));
  $("#drawerReviewObserved").textContent = review.observed_at ? formatCaseDate(review.observed_at) : "—";
  const currentRating = currentReviewRating(review, context);
  $("#drawerReviewRating").textContent = currentRating != null ? `${currentRating} из 5` : "Не передана";
  renderCaseReviewVersions($("#drawerVersionPair"), review, context, chat.account_id);
  renderDrawerReviewAnswer(review);
  const conflicts = review.conflicts || [];
  $("#drawerReviewConflict").classList.toggle("hidden", conflicts.length === 0);
  $("#drawerReviewConflictText").innerHTML = conflicts.map((item) => {
    const source = ({official: "Официальный API", internal: "Кабинет WB", history: "Локальная история"})[item.source] || item.source;
    return `<div><b>${escapeHtml(source || "Источник")}</b>: ${escapeHtml(item.status || "Не определён")} · ${escapeHtml(formatTime(item.observed_at, true))}</div>`;
  }).join("");

  const reviewFiles = WbCustomerMedia.entries(review, "review", chat.account_id);
  const returnFiles = WbCustomerMedia.entries(context, "return", chat.account_id);
  $("#reviewMediaCard").classList.toggle("hidden", !reviewFiles.length);
  $("#drawerReviewMedia").innerHTML = WbCustomerMedia.chatLinks(reviewFiles, true);
  $("#returnMediaCard").classList.toggle("hidden", !returnFiles.length);
  $("#drawerReturnMedia").innerHTML = WbCustomerMedia.chatLinks(returnFiles, true);
  renderDialogMedia(chat);
}

function renderDialogMedia(chat) {
  const more = Boolean(chat.messages_has_more && chat.messages_next_cursor);
  const earlier = $("#drawerEarlierPhotos");
  earlier.classList.toggle("hidden", !more);
  earlier.onclick = async () => {
    if (!sameChat(chat, state.activeChat)) return;
    earlier.disabled = true;
    try { await loadOlderMessages(); } catch (error) { toast(error.message, true); }
    finally { earlier.disabled = false; }
  };
  const attachments = (chat.messages || []).flatMap(message => WbCustomerMedia.entries(message, "chat", chat.account_id));
  $("#drawerPhotos").innerHTML = WbCustomerMedia.chatLinks(attachments, true)
    || `<div class="drawer-empty-state">${more ? "В загруженной части переписки вложений нет." : "В сохранённых сообщениях вложений нет."}</div>`;
}

// Both note editors belong to the same chat. Keep late GET/PUT replies away from a new owner.
let noteEditor = null;
const pendingNoteSaves = new Set();
const draftNoteLabel = "Есть несохранённый локальный черновик · покупатель это не увидит";

function displayInternalNote(text, message, ready, saving = false) {
  for (const field of [$("#internalNoteText"), $("#quickNoteText")]) {
    if (field.value !== text) field.value = text;
    field.disabled = !ready;
    field.readOnly = READ_ONLY;
  }
  $("#saveInternalNote").disabled = $("#saveQuickNote").disabled = READ_ONLY || !ready || saving;
  $("#internalNoteState").textContent = $("#quickNoteState").textContent = message;
}

function resetInternalNote() {
  noteEditor = null;
  displayInternalNote("", "", false);
}

function noteIsActive(editor) {
  return editor === noteEditor && sameChat(editor?.chat, state.activeChat);
}

function editInternalNote(field) {
  if (!noteEditor?.ready || !noteIsActive(noteEditor)) return;
  const draftKey = `${state.activeChat.account_id}:${state.activeChat.id}`;
  state.noteDrafts.set(draftKey, field.value);
  displayInternalNote(field.value, draftNoteLabel, true, pendingNoteSaves.has(draftKey));
}

async function loadInternalNote(chat) {
  if (!sameChat(chat, state.activeChat)) return;
  const key = chatKey(chat);
  if (sameChat(noteEditor?.chat, chat) && (noteEditor.loading || pendingNoteSaves.has(key)
      || (noteEditor.ready && state.noteDrafts.has(key)))) return;
  const editor = noteEditor = {chat, ready: false, loading: true};
  displayInternalNote(state.noteDrafts.get(key) ?? "", "Загружаем локальную заметку…", false);
  // Switching back during a save must not race a stale read against the pending write.
  if (pendingNoteSaves.has(key)) return;
  try {
    const payload = await api(`/api/chats/${chat.id}/note?account_id=${encodeURIComponent(chat.account_id)}`);
    if (!noteIsActive(editor)) return;
    if (payload.chat_id !== chat.id || payload.account_id !== chat.account_id) {
      throw new Error("Не удалось подтвердить принадлежность заметки к чату");
    }
    editor.ready = true;
    const draft = state.noteDrafts.get(key);
    const message = draft !== undefined ? draftNoteLabel
      : (payload.updated_at ? `Сохранено ${formatTime(payload.updated_at, true)} · покупатель это не увидит` : "Заметка пока не сохранена · покупатель это не увидит");
    displayInternalNote(draft ?? payload.text ?? "", message, true);
  } catch (error) {
    if (noteIsActive(editor)) displayInternalNote(state.noteDrafts.get(key) ?? "", error.message, false);
  } finally {
    editor.loading = false;
  }
}

async function saveInternalNote(fromQuick = false) {
  if (!noteEditor?.ready || !noteIsActive(noteEditor)) return;
  const chat = state.activeChat;
  const draftKey = chatKey(chat);
  if (pendingNoteSaves.has(draftKey)) return;
  const text = fromQuick ? $("#quickNoteText").value : $("#internalNoteText").value;
  pendingNoteSaves.add(draftKey);
  displayInternalNote(text, "Сохраняем заметку…", true, true);
  try {
    const payload = await api(`/api/chats/${chat.id}/note`, {method: "PUT", body: JSON.stringify({account_id: chat.account_id, text})});
    if (!payload.ok || payload.chat_id !== chat.id || payload.account_id !== chat.account_id) {
      throw new Error("Сохранение заметки не подтверждено");
    }
    if (state.noteDrafts.get(draftKey) === text) state.noteDrafts.delete(draftKey);
    if (sameChat(chat, noteEditor?.chat) && sameChat(chat, state.activeChat)) {
      noteEditor.loading = false;
      noteEditor.ready = true;
      const draft = state.noteDrafts.get(draftKey);
      displayInternalNote(draft ?? text, draft !== undefined ? draftNoteLabel
        : `Сохранено ${formatTime(payload.updated_at, true)} · покупатель это не увидит`, true);
      if (draft === undefined) toast("Внутренняя заметка сохранена");
    }
    chatFactsChanged();
  } catch (error) {
    if (sameChat(chat, noteEditor?.chat) && sameChat(chat, state.activeChat)) {
      noteEditor.loading = false;
      noteEditor.ready = true;
      displayInternalNote(state.noteDrafts.get(draftKey) ?? text, error.message, true);
      toast(error.message, true);
    }
  } finally { pendingNoteSaves.delete(draftKey); }
}

const selectedClaims = new Map();
let activeCaseRequest = 0;

function chatKey(chat) { return chat.account_id + ":" + chat.id; }

async function refreshChatCase(chat) {
  const key = chatKey(chat);
  const selected = selectedClaims.get(key);
  const revision = ++activeCaseRequest;
  const reportRevision = reportSummaryRevision;
  const query = new URLSearchParams({account_id: chat.account_id});
  if (selected) query.set("return_number", selected);
  const card = await api(`/api/chats/${chat.id}/case-card?${query}`);
  if (!sameChat(chat, state.activeChat) || chatKey(state.activeChat) !== key || activeCaseRequest !== revision) return;
  const visible = state.activeChat;
  if (card.report_summary && reportRevision === reportSummaryRevision) {
    reportSummaryRevision++;
    visible.report_summary = card.report_summary;
    renderChatReport(visible);
  }
  visible.case_card = card;
  visible.case_context = card.case_context || {};
  renderCaseSummary(visible);
  if (!$("#orderDrawer").classList.contains("hidden")) {
    renderProductInfo(card);
    renderCaseTabs(visible, card);
  }
}

function renderDrawerClaim(chat, card) {
  const root = $("#chatReturnDecision");
  const ids = card.return?.linked_numbers || [];
  const id = card.case_context?.return_request_number;
  WbReturnDeadlines.configure(card.return?.deadline_warning);
  WbReturnDeadlines.mount($("#drawerReturnDeadline"), id && ids.includes(id) ? card.case_context.return_details?.auto_approve_at : null);
  const picker = $("#drawerClaimNumber");
  $("#drawerClaimPicker").classList.toggle("hidden", ids.length < 2);
  if (ids.length > 1) {
    picker.replaceChildren(new Option("Выбрать заявку", ""), ...ids.map((number) => new Option(number, number)));
    picker.value = id || "";
  }
  const link = $("#drawerClaimLink");
  if (id && ids.includes(id)) {
    link.href = "/workspace?" + new URLSearchParams({section: "returns", account_id: chat.account_id, request_number: id});
    link.classList.remove("hidden");
    if (!$('[data-order-panel="return"]').classList.contains("hidden") && !$("#orderDrawer").classList.contains("hidden")) {
      WbReturnDecision.mount(root, {accountId: chat.account_id, requestNumber: id, onChanged: () => {
        chatFactsChanged();
        if (state.activeChat && chatKey(state.activeChat) === chatKey(chat)) return refreshChatCase(state.activeChat);
      }});
    }
  } else {
    link.removeAttribute("href");
    link.classList.add("hidden");
    WbReturnDecision.unmount(root);
  }
}

async function loadSelectedClaim(chat, selected) {
  const card = chat.case_card || {};
  const pending = {...card, case_context: {review_rating: card.case_context?.review_rating,
    return_notice: "Загрузка заявки…"}, return: {linked_numbers: card.return?.linked_numbers || []},
    freshness: {...card.freshness, return: null}};
  chat.case_card = pending;
  chat.case_context = pending.case_context;
  resetProductDrawer(chat);
  if (card.card) renderProductInfo(pending);
  renderCaseTabs(chat, pending);
  $("#drawerClaimNumber").value = selected || "";
  try { await refreshChatCase(chat); }
  catch (error) {
    if (!sameChat(chat, state.activeChat) || state.activeChat.case_card !== pending) return;
    selectedClaims.delete(chatKey(chat));
    $("#drawerClaimNumber").value = "";
    pending.case_context.return_notice = "Не удалось загрузить заявку. Выберите её ещё раз.";
    $("#drawerReturnNotice").textContent = pending.case_context.return_notice;
  }
}

async function openOrderDrawer(tab) {
  const chat = state.activeChat;
  if (!chat) return;
  const drawer = $("#orderDrawer");
  hideChatWindows(drawer);
  const key = workWindowKey(chat);
  if (key) drawer.dataset.storageKey = key;
  drawer.classList.remove("hidden");
  showOrderTab(tab || savedWorkWindow(chat).tab || "order");
  loadInternalNote(chat);
  const cached = chat.case_card;
  const selected = selectedClaims.get(chatKey(chat));
  if (selected && cached?.case_context?.return_request_number !== selected) {
    await loadSelectedClaim(chat, selected);
    return;
  }
  if (cached) {
    renderCaseTabs(chat, cached);
    renderProductInfo(cached);
    return;
  }
  resetProductDrawer(chat);
  renderCaseTabs(chat);
  try {
    await refreshChatCase(chat);
  } catch (error) {
    if (!sameChat(chat, state.activeChat)) return;
    if (!state.activeChat.case_card) {
      for (const root of [$("#drawerReviewLookup"), $("#caseReviewLookup")]) {
        renderReviewLookup(root, null);
        root.querySelector("strong").textContent = "Не удалось загрузить отзыв";
        root.querySelector("p").textContent = "Закройте карточку и откройте её снова.";
      }
    }
    $("#productApiState").className = "product-api-state warning";
    $("#productApiState").textContent = error.message;
  }
}

async function switchAccount(accountId, showNotice = true, persistActive = true) {
  if (!visibleAccounts().some((account) => account.id === accountId)) return;
  const transitionId = state.accountSwitchId = (state.accountSwitchId || 0) + 1;
  const previousAccount = state.accountId;
  if (!state.chatSnapshotLimited) localStorage.setItem(`wbcrm.listScroll.${previousAccount}`, String($("#chatList").scrollTop));
  if (state.activeChat) localStorage.setItem(`wbcrm.messageScroll.${state.activeChat.account_id}.${state.activeChat.id}`, String($("#messages").scrollTop));
  const targetListScroll = Number(localStorage.getItem(`wbcrm.listScroll.${accountId}`)) || 0;
  state.accountId = accountId;
  const url = new URL(location.href);
  ++state.chatRequestId;
  state.chats = [];
  state.chatCounts = {all: 0, unread: 0};
  state.shownTotal = 0;
  state.chatNextCursor = null;
  state.chatsTruncated = false;
  state.renderedChatListKey = null;
  renderChats(true);
  if (url.searchParams.has("account_id")) {
    url.searchParams.set("account_id", accountId);
    for (const key of ["chat_id","report_id","request_number","operation_id"]) url.searchParams.delete(key);
    history.replaceState(history.state, "", url);
  }
  const savedFilter = localStorage.getItem(`wbcrm.filter.${accountId}`);
  state.filter = ["all", "unread"].includes(savedFilter) ? savedFilter : "all";
  state.chatFilters = readChatFilters(accountId);
  syncChatFilterControls();
  $("#chatFilterPanel").open = false;
  $$(".filters button[data-filter]").forEach((button) => button.classList.toggle("active", button.dataset.filter === state.filter));
  if (persistActive) localStorage.setItem("wbcrm.account", accountId);
  state.activeChat = null;
  clearConversation();
  buildAccountSelect();
  $("#searchInput").value = localStorage.getItem(`wbcrm.search.${accountId}`) || "";
  try {
    await loadChats();
  } catch (error) {
    if (state.accountId === accountId && state.accountSwitchId === transitionId) {
      $("#chatList").innerHTML = '<div class="list-empty">Не удалось загрузить кабинет. Нажмите «Обновить» или выберите другой ИП.</div>';
      toast(error.message, true);
    }
    return;
  }
  if (state.accountId !== accountId || state.accountSwitchId !== transitionId) return;
  requestAnimationFrame(() => {
    if (state.accountId === accountId) $("#chatList").scrollTop = targetListScroll;
  });
  renderAccountDiagnostics();
  if (showNotice) toast("Кабинет переключён — его состояние восстановлено");
}

function setSyncButton(busy) {
  const button = $("#syncButton");
  button.disabled = busy;
  button.innerHTML = busy
    ? `<svg><use href="#icon-refresh"></use></svg>Обновляем…`
    : `<svg><use href="#icon-refresh"></use></svg>Обновить`;
}

async function syncNow() {
  setSyncButton(true);
  await new Promise((resolve) => requestAnimationFrame(resolve));
  try {
    await api(`/api/accounts/${state.accountId}/sync`, { method: "POST" });
    await loadAccounts();
    await loadChats({ refreshActive: true, allowCache: false });
    toast("Синхронизация завершена");
  } catch (error) {
    await loadAccounts().catch(() => {});
    toast(error.message, true);
  } finally {
    setSyncButton(false);
  }
}

const sendingChats = new Set();

function sendIntentKey(chat) {
  return `wbcrm.send.${encodeURIComponent(chat.account_id)}.${encodeURIComponent(chat.wb_chat_id)}`;
}

function intentLookup(chat, requestId) {
  const query = new URLSearchParams({account_id: chat.account_id, wb_chat_id: chat.wb_chat_id});
  if (requestId) query.set("request_id", requestId);
  return api(`/api/chats/${chat.id}/send-intent?${query}`, {cache: "no-store"});
}

async function newSendIntent() {
  const chat = state.activeChat;
  if (!chat || $("#sendButton").disabled) return;
  try {
    const key = sendIntentKey(chat);
    const value = localStorage.getItem(key);
    if (!value) return;
    const intent = JSON.parse(value);
    const latest = await intentLookup(chat, intent.request_id);
    const labels = {sent: "WB принял предыдущую отправку.", protected_before_restore: "Попытка зарегистрирована до восстановления.",
      pending: "Исход предыдущей попытки ещё не установлен.",
      indeterminate: "Исход предыдущей попытки неизвестен."};
    if (state.activeChat?.id !== chat.id || localStorage.getItem(key) !== value) return;
    if (!window.confirm((labels[latest.status] || "В текущей базе квитанция не найдена.") +
        "\n\nВы сверили переписку в WB и хотите подготовить отдельное сообщение?")) return;
    localStorage.removeItem(key);
    $("#newSendIntent").hidden = true;
    $("#messageInput").focus();
    toast("Новая попытка подготовлена. Проверьте текст перед отправкой");
  } catch (error) {
    toast(error.message, true);
  }
}

function chatMessageBody(text, intent, files) {
  if (!files.length) return JSON.stringify({text, ...intent});
  const form = new FormData();
  for (const [name, value] of Object.entries({text, ...intent})) {
    if (value != null) form.append(name, value);
  }
  for (const file of files) form.append("file", file);
  return form;
}

async function sendMessage() {
  const chat = state.activeChat;
  const input = $("#messageInput");
  const text = input.value.trim();
  const account = state.accounts.find((item) => item.id === chat?.account_id);
  const attachments = window.WbChatAttachments;
  const files = attachments?.files(chat) || [];
  if (!chat || (!text && !files.length) || READ_ONLY) return;
  if (state.accountId !== "all" && chat.account_id !== state.accountId) return toast("Кабинет изменился. Откройте диалог заново.", true);
  if (account?.can_send_messages === false) return toast("CRM работает только на чтение", true);
  const button = $("#sendButton");
  const key = sendIntentKey(chat);
  if (button.disabled || sendingChats.has(key)) return;
  sendingChats.add(key);
  button.disabled = true;
  attachments?.setBusy(chat, true);
  try {
    let intent = JSON.parse(localStorage.getItem(key) || "null");
    if (!intent) {
      const {restore_epoch, account_id, wb_chat_id} = await intentLookup(chat);
      // Random UUIDv4 also works on private HTTP origins without crypto.randomUUID.
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      bytes[6] = (bytes[6] & 15) | 64;
      bytes[8] = (bytes[8] & 63) | 128;
      const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
      const request_id = [hex.slice(0,8), hex.slice(8,12), hex.slice(12,16), hex.slice(16,20), hex.slice(20)].join("-");
      intent = JSON.parse(localStorage.getItem(key) || "null") || {request_id, restore_epoch, account_id, wb_chat_id};
      localStorage.setItem(key, JSON.stringify(intent));
    }
    if (!sameChat(state.activeChat, chat) || (state.accountId !== "all" && state.accountId !== chat.account_id)) return;
    const selected = attachments?.files(chat) || [];
    if (selected.length !== files.length || files.some((file, i) => file !== selected[i])) {
      return toast("Вложения изменились. Проверьте сообщение перед отправкой.", true);
    }
    const payload = await api(`/api/chats/${chat.id}/messages`, {
      method: "POST", body: chatMessageBody(text, intent, files)
    });
    if (files.length) attachments.clear(chat);
    if (JSON.parse(localStorage.getItem(key) || "null")?.request_id === intent.request_id) localStorage.removeItem(key);
    // The operator may have switched chats or edited the draft while WB replied.
    const draftKey = `wbcrm.draft.${chat.account_id}.${chat.id}`;
    if (localStorage.getItem(draftKey)?.trim() === text) localStorage.removeItem(draftKey);
    if (sameChat(state.activeChat, chat) && input.value.trim() === text) input.value = "";
    state.chatDetails.delete(chat.id);
    await loadChats({ refreshActive: true });
    toast(payload.simulated ? "Сообщение добавлено в демонстрационном режиме" : "Сообщение отправлено в WB");
  } catch (error) {
    toast(error.message, true);
  } finally {
    sendingChats.delete(key);
    attachments?.setBusy(chat, false);
    const active = state.accounts.find(item => item.id === state.activeChat?.account_id);
    button.disabled = READ_ONLY || !state.activeChat || active?.can_send_messages === false ||
      sendingChats.has(sendIntentKey(state.activeChat));
    if (state.activeChat) $("#newSendIntent").hidden = button.disabled || !localStorage.getItem(sendIntentKey(state.activeChat));
  }
}


let settingsRevision = 0;

function showSettingsTab(tab) {
  ++settingsRevision;
  const tabs = $$("[data-settings-tab]");
  if (!tabs.some(button => button.dataset.settingsTab === tab && !button.hidden && !button.disabled)) tab = "appearance";
  if (!settingsView) localStorage.setItem("wbcrm.settings.openTab", tab);
  $$("[data-settings-tab]").forEach((button) => button.classList.toggle("active", button.dataset.settingsTab === tab));
  $$("[data-settings-panel]").forEach((panel) => panel.classList.toggle("hidden", panel.dataset.settingsPanel !== tab));
  if (tab === "accounts") window.WbCabinetPreferences?.open();
  if (tab === "security") window.WbSecurity?.open();
  else window.WbSecurity?.close();
  if (tab === "integrations") loadApiTokenSettings();
  if (tab === "templates") loadReplyTemplates(state.accountId, true);
  if (tab === "sources") window.SyncSources?.load(state.accountId);
  if (tab === "ai") loadAISettings();
}

let selectedAIAccountId = localStorage.getItem("wbcrm.ai-settings.account") || "";
let aiRead = 0;

function aiToggle(scope, agent, enabled, title, detail, accountId = "") {
  return `<label class="ai-toggle-row"><span><b>${escapeHtml(title)}</b>${detail ? `<small>${escapeHtml(detail)}</small>` : ""}</span><input type="checkbox" data-ai-toggle data-scope="${scope}" data-agent="${agent}" data-account="${escapeHtml(accountId)}" ${enabled ? "checked" : ""}></label>`;
}

function renderAISettings(payload) {
  const container = $("#aiSettingsContent");
  const opened = new Set(Array.from(container.querySelectorAll("details[open]"), node => node.dataset.aiFold));
  const accounts = payload.accounts || [];
  if (!accounts.some((account) => account.id === selectedAIAccountId)) selectedAIAccountId = accounts[0]?.id || "";
  const selected = accounts.find((account) => account.id === selectedAIAccountId);
  const agentNames = new Map((payload.agents || []).map((agent) => [agent.id, agent.name]));
  const global = payload.global || {};
  const globalRows = (payload.agents || []).map((agent) => aiToggle("global", agent.id, global[agent.id], agent.name,
    global["all"] ? "Общее разрешение для всех кабинетов" : "Общая автоматизация остановлена")).join("");
  const accountRows = selected ? (payload.agents || []).map((agent) => {
    const detail = WbAIControls.agentState(payload, selected, agent.id);
    return aiToggle("account", agent.id, selected.enabled?.[agent.id], agent.name, detail, selected.id);
  }).join("") : '<p class="settings-muted">Подключённых кабинетов пока нет.</p>';
  const history = (payload.history || []).map((item) => {
    const area = item.scope === "global" ? "Все кабинеты" : (accounts.find((account) => account.id === item.account_id)?.name || item.account_id);
    const agent = item.agent === "all" ? "Общий переключатель" : (agentNames.get(item.agent) || item.agent);
    const change = item.event_type === "unavailable_policy"
      ? `При недоступности AI · ${WbAISettingsPanel.nameOf(item.before_mode, item.scope)} → ${WbAISettingsPanel.nameOf(item.after_mode, item.scope)}`
      : item.after_enabled ? "Разрешено" : "Остановлено";
    return `<div class="ai-history-row"><span><b>${escapeHtml(area)} · ${escapeHtml(agent)}</b><small>${escapeHtml(item.actor_name || "Неизвестный сотрудник")} · ${escapeHtml(WbAISettingsPanel.time(item.changed_at))} МСК</small></span><strong>${escapeHtml(change)}</strong></div>`;
  }).join("");
  container.innerHTML = `
    <div class="ai-connection" data-connected="${payload.connected === true}"><span class="ai-connection-dot" aria-hidden="true"></span><span><b>${escapeHtml(payload.connection_status || (payload.connected ? "Исполнитель AI подключён" : "Исполнитель AI не подключён"))}</b><small>${global.all ? "Общая автоматизация разрешена. Для каждого агента действуют разрешения кабинета." : "Общая пауза для всех кабинетов. Разрешения агентов и кабинетов сохранены."}</small></span></div>
    ${!payload.editable ? `<p class="ai-readonly-note">${payload.signed_in ? "Общие настройки AI меняет только владелец CRM." : "Для изменения настроек сначала создайте учётную запись руководителя."}</p>` : ""}
    <div class="ai-settings-grid">
      <section class="ai-settings-group"><h4>Для всей CRM</h4><p>Общее отключение останавливает все разрешения, сохраняя выбор каждого кабинета.</p>
        ${aiToggle("global", "all", global["all"], "Разрешить автоматизацию", "Главный переключатель")}
        <div class="ai-agent-list">${globalRows}</div>
      </section>
      <section class="ai-settings-group"><div class="ai-account-heading"><h4>По кабинету</h4><select id="aiAccountSelect" aria-label="Кабинет AI">${accounts.map((account) => `<option value="${escapeHtml(account.id)}" ${account.id === selectedAIAccountId ? "selected" : ""}>${escapeHtml(account.name)}</option>`).join("")}</select></div>
        ${selected ? aiToggle("account", "all", selected.enabled?.all, "Разрешить для кабинета", "Сохраняется независимо от общего переключателя", selected.id) : ""}
        <div class="ai-agent-list">${accountRows}</div>
      </section>
    </div>
    <details class="ai-history" data-ai-fold="policy" ${opened.has("policy") ? "open" : ""}><summary>При недоступности AI</summary>
      ${WbAISettingsPanel.policies(payload, selected)}</details>
    <section class="ai-settings-group"><h4>Локальные обращения AI${selected ? " · " + escapeHtml(selected.name) : ""}</h4>
      <div id="aiLocalWork"></div></section>
    <details class="ai-history" data-ai-fold="history" ${opened.has("history") ? "open" : ""}><summary>История изменений <span>${(payload.history || []).length}</span></summary>${history || '<p class="settings-muted">Изменений ещё не было.</p>'}</details>`;
  WbAISettingsPanel.mountWork(container.querySelector("#aiLocalWork"), selected, payload.agents, payload.signed_in === true);
  if (!payload.editable) container.querySelectorAll("[data-ai-toggle], [data-ai-policy]").forEach((input) => { input.disabled = true; });
  container.querySelector("#aiAccountSelect")?.addEventListener("change", (event) => {
    selectedAIAccountId = event.target.value;
    localStorage.setItem("wbcrm.ai-settings.account", selectedAIAccountId);
    renderAISettings(payload);
  });
  container.querySelectorAll("[data-ai-toggle], [data-ai-policy]").forEach((input) => input.addEventListener("change", async () => {
    const policy = input.hasAttribute("data-ai-policy");
    const {scope, account, agent} = input.dataset;
    const changed = policy ? {mode: input.value || null, expected_revision: Number(input.dataset.revision)} :
      {enabled: input.checked, expected_revision: WbAIControls.revision(payload, scope, account, agent)};
    const selector = `[data-ai-${policy ? "policy" : "toggle"}][data-scope="${scope}"][data-agent="${agent}"]`;
    container.querySelectorAll("[data-ai-toggle], [data-ai-policy], #aiAccountSelect").forEach((control) => { control.disabled = true; });
    try {
      const updated = await WbAIControls.update(policy ? "/api/ai-settings/unavailable" : "/api/ai-settings",
        {scope, account_id: account || null, agent, ...changed});
      renderAISettings(updated);
      toast("Настройка сохранена.");
    } catch (error) {
      await loadAISettings();
      toast(error.message || "Сохранение настройки не подтверждено.", true);
    }
    container.querySelector(selector)?.focus({preventScroll: true});
  }));
}

async function loadAISettings() {
  const request = ++aiRead;
  try {
    const payload = await api("/api/ai-settings", {cache: "no-store"});
    if (request === aiRead) renderAISettings(payload);
  } catch (error) {
    if (request === aiRead) $("#aiSettingsContent").innerHTML = `<p class="ai-readonly-note">${escapeHtml(error.message || "Не удалось загрузить настройки")}</p><button id="retryAISettings">Повторить</button>`;
    $("#retryAISettings")?.addEventListener("click", loadAISettings, {once: true});
  }
}

let integrationsRequest = 0;

async function loadApiTokenSettings(preserveInputs = false) {
  const request = ++integrationsRequest;
  const container = $("#apiTokenCards");
  if (!container || container.hidden) return;
  const registration = $("#cabinetRegistration");
  if (!preserveInputs) {
    if (registration) registration.hidden = true;
    container.innerHTML = `<p class="settings-muted">Проверяем настройки на этом ноутбуке…</p>`;
  }
  try {
    const payload = await api("/api/local-settings/api-tokens", { cache: "no-store" });
    if (request !== integrationsRequest) return;
    if (registration) registration.hidden = payload.can_register !== true;
    const accounts = payload.accounts || [];
    const role = JSON.stringify([payload.can_manage_tokens === true, payload.can_register === true,
      payload.can_manage_write_permissions === true]);
    const existing = new Set();
    if (preserveInputs && role === container.dataset.integrationRole) {
      for (const card of container.querySelectorAll("[data-token-account]")) {
        if (accounts.some(account => account.id === card.dataset.tokenAccount)) existing.add(card.dataset.tokenAccount);
        else card.remove();
      }
    }
    container.dataset.integrationRole = role;
    const markup = accounts.filter(account => !existing.has(account.id)).map(account => {
      const {id, name} = account;
      const runtime = state.accounts.find((item) => item.id === id) || {};
      const demo = runtime.mode === "demo";
      const tokenLabels = {unbound: "Нужна привязка SID", test_token: "Тестовый токен", expired: "Срок API-токена истёк", mismatch: "API-токен другого кабинета",
        invalid: "Некорректный API-токен", unreadable: "Не удалось прочитать сохранённый API-токен"};
      const tokenLabel = tokenLabels[account.token_state] || (account.configured ? "API-токен настроен" : "API-токен не настроен");
      const lastTry = account.last_sync_at || runtime.last_sync_at;
      const syncStatus = account.enabled === false ? "Загрузка отключена" : demo ? "Демо: загрузка из WB отключена" : account.configured
        ? `Синхронизация API: ${statusLabel(account.api_status || runtime.status) || "пока не проверялась"}` : "Синхронизация API недоступна";
      const syncTime = lastTry ? ` · последняя попытка ${formatTime(lastTry, true)}` : "";
      const sourceLabels = {success: "Готово", partial: "Частично", error: "Ошибка", pending: "Ожидает", running: "Обновляется"};
      const sources = (runtime.case_sources || []).map((source) => `<div><dt>${escapeHtml(source.label || source.source)}</dt><dd>${escapeHtml(sourceLabels[source.status] || source.status || "Не проверен")}${source.last_sync_at ? ` · ${escapeHtml(formatTime(source.last_sync_at, true))}` : ""}</dd></div>`).join("");
      const bridge = runtime.internal_bridge || {};
      const paired = account.adspower_paired ?? bridge.paired;
      const profileConfigured = account.adspower_profile_configured ?? bridge.adspower_profile_configured;
      const f12Status = paired ? `Привязка подтверждена${bridge.last_observation_at ? " · последний ответ " + formatTime(bridge.last_observation_at, true) : bridge.observation_count === 0 ? " · сохранённых ответов пока нет" : ""}`
        : paired === false ? "Привязка не подтверждена" : "Сведений о привязке пока нет";
      return `<article class="api-token-card" data-token-account="${escapeHtml(id)}">
        <div class="api-token-card-head"><strong>${escapeHtml(name)}</strong><span class="api-token-state">${tokenLabel}</span></div>
        ${payload.can_manage_tokens === true && !account.token_managed_by_environment ? `<label>API-токен WB<input type="password" class="api-token-input" autocomplete="new-password" spellcheck="false" placeholder="Введите новый токен"></label>
        <button type="button" class="api-token-save">${account.token_stored ? "Заменить токен" : "Сохранить токен"}</button>` : ""}
        <div class="api-sync-row"><span>${escapeHtml(syncStatus + syncTime)}${account.api_last_success_at ? " · успешное обновление " + escapeHtml(formatTime(account.api_last_success_at, true)) : ""}</span><button type="button" class="api-sync-now" ${!account.configured || demo || account.enabled === false ? "disabled" : ""}>Обновить данные</button></div>
        <dl class="api-source-list">${sources}
          <div><dt>Профиль AdsPower</dt><dd data-profile-state>${profileConfigured == null ? "Нет сведений" : profileConfigured ? "Указан в CRM" : "Не указан"}</dd></div>
          <div><dt>Сессия WB / F12</dt><dd data-profile-session>${escapeHtml(f12Status)}</dd></div>
        </dl>
        ${payload.can_manage_write_permissions === true && account.enabled !== false && !account.read_only_activation ? `<details class="adspower-profile" data-write-permissions>
          <summary>Разрешения действий WB</summary>
          <p class="settings-muted">Для каждого действия нужен отдельный допуск кабинета и общий флаг сервера.
            Перед реальной отправкой согласуйте конкретный случай. Уже начатый запрос отменить нельзя.</p>
          <div data-write-content><p class="settings-muted">Откройте раздел, чтобы проверить разрешения.</p></div>
          <p data-write-message class="settings-muted" role="status"></p>
        </details>` : ""}
        ${payload.can_register === true && account.token_sid_registered ? `<details class="adspower-profile">
          <summary>Профиль AdsPower</summary>
          <div class="profile-cabinet-id">
            <label>ID кабинета для запуска моста<input data-bridge-account readonly value="${escapeHtml(id)}"></label>
            <button type="button" data-copy-bridge-account>Скопировать ID</button>
          </div>
          <small data-copy-status role="status"></small>
          <form data-profile-form data-version="${Number(account.adspower_profile_version) || 0}">
            <label>ID профиля AdsPower<input name="profile_id" value="${escapeHtml(account.adspower_profile_id)}" maxlength="80"
              pattern="([A-Za-z0-9_]|-)+" title="Латинские буквы, цифры, дефис или подчёркивание" autocomplete="off" spellcheck="false"></label>
            <label>Название продавца в WB<input name="entity_name" value="${escapeHtml(account.adspower_entity_name || name)}" maxlength="160" autocomplete="off"></label>
            <small>CRM сохранит настройку для следующего запуска профиля. Чтобы снять настройку, очистите ID профиля.</small>
            <button type="submit">Сохранить настройку профиля</button><span data-profile-message role="status"></span>
          </form></details>` : ""}
      </article>`;
    }).join("");
    if (existing.size) container.insertAdjacentHTML("beforeend", markup);
    else container.innerHTML = markup || '<p class="settings-muted">В CRM пока нет подключённых кабинетов.</p>';
    container.querySelectorAll("[data-token-account]:not([data-bound])").forEach((card) => {
      card.dataset.bound = "true";
      card.querySelector(".api-token-save")?.addEventListener("click", () => saveApiToken(card));
      card.querySelector(".api-sync-now").addEventListener("click", () => syncApiAccount(card));
      card.querySelector("[data-copy-bridge-account]")?.addEventListener("click", async () => {
        const input = card.querySelector("[data-bridge-account]"), status = card.querySelector("[data-copy-status]");
        try {
          await navigator.clipboard.writeText(input.value);
          status.textContent = "ID кабинета скопирован.";
        } catch (_) {
          input.select();
          status.textContent = "ID выделен. Нажмите Ctrl+C, чтобы скопировать.";
        }
      });
      card.querySelector("[data-profile-form]")?.addEventListener("submit", saveAdsPowerProfile);
      card.querySelector("[data-write-permissions]")?.addEventListener("toggle", (event) => {
        if (event.currentTarget.open) loadCabinetWritePermissions(card);
      });
    });
  } catch (_) {
    if (request === integrationsRequest && !preserveInputs) container.innerHTML = `<p class="settings-muted">Не удалось загрузить настройки интеграций.</p>`;
  }
}

const cabinetWriteLabels = {chat: "Сообщения в чат", review: "Ответы на отзывы",
  question: "Ответы на вопросы", return: "Решения по возвратам"};

async function loadCabinetWritePermissions(card) {
  const content = card.querySelector("[data-write-content]");
  const message = card.querySelector("[data-write-message]");
  const request = String(Number(content.dataset.request || 0) + 1);
  content.dataset.request = request;
  content.innerHTML = `<p class="settings-muted">Проверяем разрешения…</p>`;
  try {
    const data = await api(`/api/local-settings/cabinets/${encodeURIComponent(card.dataset.tokenAccount)}/write-permissions`, {cache: "no-store"});
    if (content.dataset.request !== request) return false;
    content.innerHTML = Object.entries(cabinetWriteLabels).map(([kind, label]) => {
      const enabled = data.permissions?.[kind] === true;
      const globalEnabled = data.global_enabled?.[kind] === true;
      return `<div class="cabinet-write-row"><div><strong>${label}</strong>
        <div>Допуск кабинета: ${enabled ? "включён" : "выключен"} · общий флаг: ${globalEnabled ? "включён" : "выключен"}</div></div>
        <button type="button" data-write-kind="${kind}" data-enabled="${enabled}">${enabled ? "Выключить" : "Разрешить"}</button></div>`;
    }).join("");
    content.querySelectorAll("[data-write-kind]").forEach(button => button.addEventListener("click", () => changeCabinetWritePermission(card, button)));
    message.textContent = "";
    return true;
  } catch (_) {
    if (content.dataset.request !== request) return false;
    content.innerHTML = `<p class="settings-muted">Не удалось проверить разрешения. Закройте и откройте раздел снова.</p>`;
    return false;
  }
}

async function changeCabinetWritePermission(card, button) {
  const content = card.querySelector("[data-write-content]");
  const message = card.querySelector("[data-write-message]");
  const kind = button.dataset.writeKind, previous = button.dataset.enabled === "true";
  if (!previous && !window.confirm(`Разрешить «${cabinetWriteLabels[kind]}» для кабинета «${card.querySelector("strong").textContent}»? Реальные действия допускаются только по согласованному случаю.`)) return;
  content.querySelectorAll("button").forEach(control => { control.disabled = true; });
  message.textContent = "Сохраняем разрешение…";
  try {
    await api(`/api/local-settings/cabinets/${encodeURIComponent(card.dataset.tokenAccount)}/write-permissions/${kind}`, {
      method: "PUT", body: JSON.stringify({enabled: !previous, expected_enabled: previous}),
    });
  } catch (_) {
    const loaded = await loadCabinetWritePermissions(card);
    message.textContent = loaded ? "Изменение не подтверждено или настройка уже изменилась. Показано текущее состояние."
      : "Изменение не подтверждено. Повторно откройте раздел и проверьте состояние.";
    return;
  }
  const loaded = await loadCabinetWritePermissions(card);
  message.textContent = loaded ? "Разрешение сохранено. Общие флаги и проверки WB продолжают действовать."
    : "Разрешение сохранено, но проверить текущее состояние не удалось. Повторно откройте раздел.";
  try {
    await loadAccounts();
  } catch (_) {
    message.textContent = "Разрешение сохранено, но обновить состояние кабинетов не удалось. Обновите страницу.";
  }
}

async function saveAdsPowerProfile(event) {
  event.preventDefault();
  const form = event.currentTarget, card = form.closest("[data-token-account]");
  const button = form.querySelector("[type=submit]"), message = form.querySelector("[data-profile-message]");
  if (button.disabled) return;
  button.disabled = true;
  message.textContent = "Сохраняем…";
  const update = data => {
    const changed = Number(form.dataset.version) !== data.adspower_profile_version;
    form.dataset.version = String(data.adspower_profile_version);
    form.elements.profile_id.value = data.adspower_profile_id || "";
    form.elements.entity_name.value = data.adspower_entity_name || card.querySelector("strong").textContent;
    card.querySelector("[data-profile-state]").textContent = data.adspower_profile_configured ? "Указан в CRM" : "Не указан";
    if (changed || typeof data.adspower_paired === "boolean") {
      card.querySelector("[data-profile-session]").textContent = data.adspower_paired ? "Привязка подтверждена" : "Привязка не подтверждена";
    }
  };
  try {
    const data = await api(`/api/local-settings/cabinets/${encodeURIComponent(card.dataset.tokenAccount)}/adspower`, {
      method: "PUT", body: JSON.stringify({profile_id: form.elements.profile_id.value.trim(),
        entity_name: form.elements.entity_name.value.trim(), version: Number(form.dataset.version)}),
    });
    update(data);
    message.textContent = data.adspower_profile_configured ? "Настройка профиля сохранена." : "Настройка профиля снята.";
    loadAccounts().catch(() => {});
  } catch (error) {
    if (error.message === "profile_config_changed") {
      try {
        const fresh = await api("/api/local-settings/api-tokens", {cache: "no-store"});
        const current = fresh.accounts.find(account => account.id === card.dataset.tokenAccount);
        if (fresh.can_register && current) {
          update(current);
          message.textContent = "Другой руководитель изменил настройку. Показаны сохранённые значения. Проверьте их перед повторным сохранением.";
        } else await loadApiTokenSettings();
      } catch (_) { message.textContent = "Настройка изменилась. Откройте раздел заново, чтобы увидеть сохранённые значения."; }
    } else {
      message.textContent = error.message === "profile_id_in_use" ? "Этот профиль уже указан у другого кабинета."
        : error.message === "manager_required" ? "Менять профиль может только руководитель." : "Не удалось сохранить настройку. Проверьте ID профиля и название продавца.";
    }
  } finally { button.disabled = false; }
}

async function registerCabinet(event) {
  event.preventDefault();
  const form = event.currentTarget, registration = $("#cabinetRegistration"), message = $("#cabinetRegistrationStatus");
  const button = form.querySelector("[type=submit]");
  if (registration.hidden || button.disabled) return;
  const name = form.elements.name.value.trim(), supplier_id = form.elements.supplier_id.value.trim();
  if (!name) { form.elements.name.value = ""; form.reportValidity(); return; }
  button.disabled = true;
  message.hidden = false;
  message.textContent = "Регистрируем кабинет…";
  try {
    const result = await api("/api/local-settings/cabinets", {method: "POST", body: JSON.stringify({name, supplier_id})});
    message.textContent = result.created ? `Кабинет «${result.name}» зарегистрирован.` : `Кабинет «${result.name}» уже зарегистрирован.`;
    form.reset();
    registration.open = false;
    try {
      await loadAccounts(true, false);
      const open = visibleAccounts().map(account => account.id);
      if (result.created && state.accounts.some(a => a.id === result.account_id) && !open.includes(result.account_id)) {
        await applyChatCabinets([...open, result.account_id]);
      }
    } catch (_) { message.textContent += " Обновите список кабинетов."; }
    window.localStorage.setItem("wbcrm.cabinet-registry.changed", String(Date.now()));
    await loadApiTokenSettings(result.created);
    const card = $("#apiTokenCards").querySelector(`[data-token-account="${CSS.escape(result.account_id)}"]`);
    card?.querySelector(".api-token-input")?.focus();
  } catch (error) {
    const messages = {cabinet_name_in_use: "Это название уже занято. Укажите другое название.",
      supplier_id_in_use: "Кабинет с этим SID уже зарегистрирован под другим названием.",
      account_disabled: "Кабинет отключён. Обратитесь к администратору CRM.",
      manager_required: "Регистрировать кабинеты может только руководитель."};
    message.textContent = messages[error.message] || "Регистрация не подтверждена. Проверьте название и SID и повторите попытку.";
    if (error.message === "manager_required") registration.hidden = true;
  } finally { button.disabled = false; }
}

async function saveApiToken(card) {
  const input = card.querySelector(".api-token-input");
  const button = card.querySelector(".api-token-save");
  const token = input.value.trim();
  if (!token) return toast("Введите API-токен WB", true);
  button.disabled = true;
  try {
    const result = await api("/api/local-settings/api-tokens", { method: "POST", body: JSON.stringify({ account_id: card.dataset.tokenAccount, token }) });
    input.value = "";
    window.dispatchEvent(new CustomEvent("wbcrm-token-saved", {detail: card.dataset.tokenAccount}));
    toast(result.cabinet_verified ? "Токен сохранён. SID токена совпадает с SID кабинета." : "Токен сохранён.");
    await loadApiTokenSettings();
    await loadAccounts();
  } catch (error) {
    input.value = "";
    button.disabled = false;
    const messages = {
      supplier_binding_required: "Сначала укажите SID в разделе проверки подключения ИП.",
      token_managed_by_environment: "Токен задан в настройках службы.",
      wb_token_sandbox_only: "Для синхронизации нужен рабочий токен WB.",
      wb_token_format_invalid: "WB-токен имеет неверный формат. Скопируйте его целиком из кабинета WB.",
      wb_token_identity_unavailable: "В токене не найден ID кабинета WB. Проверьте, что это API-токен продавца.",
      wb_token_expired: "Срок действия WB-токена истёк. Создайте новый токен.",
      wb_token_other_cabinet: "Токен принадлежит другому кабинету WB. Выберите правильный кабинет в CRM.",
      supplier_id_in_use: "SID этого токена уже указан у другого кабинета.",
    };
    toast(messages[error.message] || "Не удалось сохранить токен. Проверьте локальные настройки CRM.", true);
  }
}

async function syncApiAccount(card) {
  const button = card.querySelector(".api-sync-now");
  const accountId = card.dataset.tokenAccount;
  button.disabled = true;
  button.textContent = "Обновляем…";
  try {
    const result = await api(`/api/accounts/${accountId}/sync`, { method: "POST" });
    await loadAccounts();
    if (state.accountId === accountId || state.accountId === "all") await loadChats({ refreshActive: true, allowCache: false });
    if (result.status === "not_configured") toast("Для загрузки нужен API-токен WB", true);
    else if (result.status === "error") toast("Загрузка завершилась с ошибкой. Проверьте статусы источников.", true);
    else if (result.status === "partial" || result.case?.status === "partial") toast("Данные загружены частично. Проверьте статусы источников.", true);
    else if (result.status === "connected" || result.status === "success") toast("Данные кабинета обновлены");
    else if (result.status === "syncing") toast("Обновление уже выполняется");
    else if (["waiting", "backoff"].includes(result.status)) toast("Обновление отложено. Проверьте раздел «Источники данных».");
    else toast("Обновление не подтверждено. Проверьте подключение кабинета.", true);
  } catch (_) {
    toast("Не удалось обновить данные кабинета", true);
  } finally {
    await loadAccounts().catch(() => {});
    await loadApiTokenSettings();
  }
}

function aiDraftKey() {
  const key = workWindowKey(state.activeChat);
  return key ? key + ".aiDraft" : null;
}

function openAskProductModal() {
  const key = aiDraftKey();
  if (!key) return;
  const modal = $("#askProductModal");
  hideChatWindows(modal);
  modal.dataset.storageKey = workWindowKey(state.activeChat);
  localStorage.setItem(modal.dataset.storageKey, JSON.stringify({kind: "question"}));
  const draft = readJson(key, {});
  $("#aiArticle").value = typeof draft.article === "string" ? draft.article : "";
  $("#aiQuestion").value = typeof draft.question === "string" ? draft.question : "";
  modal.classList.remove("hidden");
  $("#aiArticle").focus();
}

function saveAiQuestionDraft() {
  const key = aiDraftKey();
  if (!key) return;
  const article = $("#aiArticle").value.trim();
  const question = $("#aiQuestion").value.trim();
  if (!article || !question) return toast("Введите артикул и вопрос", true);
  localStorage.setItem(key, JSON.stringify({ article, question }));
  closeOverlay($("#askProductModal"));
  toast("Черновик вопроса сохранён в этом браузере");
}

async function openSettings(tab = "appearance") {
  const revision = ++settingsRevision;
  hideChatWindows();
  await loadDeveloperStatus();
  if (revision !== settingsRevision) return;
  renderAccountDiagnostics();
  renderTemplates();
  applyPreferences();
  showSettingsTab(tab);
  $("#settingsModal").classList.remove("hidden");
}

let readGeneration = 0;
async function readAllChats() {
  const button = $("#readAllChats");
  if (READ_ONLY || button.disabled) return;
  button.disabled = true;
  try {
    await api("/api/chats/read-all", {method:"POST"});
    readGeneration++;
    state.chatsRequestId++;
    state.chatListRevision = null;
    state.chatLists.clear();
    chatReadAttempts.clear();
    for (const chat of [...state.chats, ...state.chatDetails.values()]) chat.unread = 0;
    if (state.activeChat) state.activeChat.unread = 0;
    for (const account of state.accounts) account.unread_count = 0;
    state.chatCounts.unread = 0;
    if (state.filter === "unread") {
      state.chats = [];
      state.shownTotal = 0;
      state.chatNextCursor = null;
      state.chatsTruncated = false;
    }
    buildAccountSelect();
    renderAccountDiagnostics();
    renderChats();
    toast("Все чаты отмечены прочитанными");
    await Promise.all([loadChats({allowCache:false,silent:true}), loadAccounts(false,false)])
      .catch(() => { state.retryChatRefresh = true; });
  } catch (error) {
    toast("Не удалось отметить чаты: " + error.message, true);
  } finally {
    button.disabled = false;
  }
}

function bindEvents() {
  $("#readAllChats")?.addEventListener("click",readAllChats);
  document.addEventListener("pointerdown", prepareNotificationAudio, {passive: true});
  document.addEventListener("keydown", prepareNotificationAudio);
  window.addEventListener("wbcrm-cabinet-preferences", async ({detail}) => {
    try {
      const ids = detail.visible_account_ids ?? detail.accounts.map(a => a.id);
      if (!ids.length) return;
      localStorage.setItem("appliedDefaults", JSON.stringify(detail.visible_account_ids));
      localStorage.setItem("wbcrm.visibleAccounts", JSON.stringify(ids));
      await applyChatCabinets(ids);
    } catch (error) { toast(error.message, true); }
  });
  cabinetPicker = WbCabinetPicker.bind({
    accounts: () => state.accounts, selected: () => visibleAccounts().map(account => account.id),
    apply: (ids, external) => applyChatCabinets(ids, external).catch(error => toast(error.message, true)),
  });
  window.addEventListener("storage", event => {
    if (event.key === "wbcrm.cabinet-registry.changed") {
      loadAccounts().then(() => {
        const saved = readJson("wbcrm.visibleAccounts", null);
        const ids = Array.isArray(saved) && saved.filter(id => state.accounts.some(account => account.id === id));
        if (ids?.length) return applyChatCabinets(ids, true);
      }).catch(() => {});
    }
    if (event.key === "wbcrm.ai-settings.changed" && !$("#settingsModal").classList.contains("hidden")
        && !document.querySelector('[data-settings-panel="ai"]').classList.contains("hidden")) loadAISettings();
  });
  $("#messages").addEventListener("scroll", () => {
    if (state.activeChat && !state.restoringMessageScroll) {
      localStorage.setItem(`wbcrm.messageScroll.${state.activeChat.account_id}.${state.activeChat.id}`, String($("#messages").scrollTop));
      if ($("#messages").scrollTop < 50) loadOlderMessages().catch((error) => toast(error.message, true));
    }
  });
  $("#chatList").addEventListener("scroll", () => {
    const list = $("#chatList");
    if (!state.chatSnapshotLimited) localStorage.setItem(`wbcrm.listScroll.${state.accountId}`, String(list.scrollTop));
    const key = chatListCacheKey($("#searchInput").value.trim());
    if (!state.chatSnapshotLimited && state.renderedChatListKey === key && state.chats.length) {
      localStorage.setItem(`wbcrm.listDepth.${state.accountId}`, JSON.stringify({key, depth: state.chats.length}));
    }
    scheduleChatWindow();
    if (list.scrollHeight - list.scrollTop - list.clientHeight < 120) loadMoreChats().catch((error) => toast(error.message, true));
  });
  window.addEventListener("resize", scheduleChatWindow);
  $("#chatList").addEventListener("keydown", (event) => {
    if (event.key !== "Tab" || event.altKey || event.ctrlKey || event.metaKey) return;
    const card = event.target.closest(".chat-card");
    if (!card) return;
    const chats = state.filter === "unread" ? state.chats.filter(chat => chat.unread > 0) : state.chats;
    if (chats.length <= CHAT_WINDOW_LIMIT) return;
    const index = chats.findIndex(chat => String(chat.id) === card.dataset.chatId);
    const next = index + (event.shiftKey ? -1 : 1);
    if (index < 0 || next < 0 || next >= chats.length) return;
    const list = $("#chatList");
    const existing = list.querySelector(`.chat-card[data-chat-id="${CSS.escape(String(chats[next].id))}"]`);
    if (existing) {
      if (card.closest(".chat-virtual-pin")) { event.preventDefault(); existing.focus(); }
      return;
    }
    event.preventDefault();
    const body = list.querySelector(".chat-virtual-rows");
    const bodyOffset = body.getBoundingClientRect().top - list.getBoundingClientRect().top + list.scrollTop;
    list.scrollTop = bodyOffset + chatWindowOffsets(chats)[next];
    renderChats(false, true);
    list.querySelector(`.chat-card[data-chat-id="${CSS.escape(String(chats[next].id))}"]`)?.focus();
  });
  $("#chatList").addEventListener("error", (event) => {
    if (event.target.matches?.(".chat-product-photo")) event.target.remove();
  }, true);
  $("#cabinetTabs").addEventListener("click", (event) => {
    const close = event.target.closest("[data-close-cabinet]");
    if (close) { setCabinetOpen(close.dataset.closeCabinet, false); return; }
    const tab = event.target.closest("[data-account-tab]");
    if (tab && tab.dataset.accountTab !== state.accountId) switchAccount(tab.dataset.accountTab);
  });
  $("#chatList").addEventListener("click", async (event) => {
    const card = event.target.closest(".chat-card");
    if (!card) return;
    const chatId = Number(card.dataset.chatId);
    try {
      await openChat(chatId);
      if (state.activeChat?.id === chatId) $(".chat-grid").classList.add("mobile-chat-open");
    } catch (error) {
      toast(error.message, true);
    }
  });
  $("#mobileChatBack")?.addEventListener("click", () => {
    $(".chat-grid").classList.remove("mobile-chat-open");
    $("#chatList .chat-card.active")?.focus({preventScroll: true});
  });
  document.addEventListener("keydown", (event) => {
    if (!event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
    const match = /^Digit([1-9])$/.exec(event.code);
    const target = match && visibleAccounts()[Number(match[1]) - 1];
    if (!target || target.id === state.accountId) return;
    event.preventDefault();
    switchAccount(target.id).catch((error) => toast(error.message, true));
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const modal = $(".backdrop:not(.hidden), .drawer-backdrop:not(.hidden)");
    if (modal) closeOverlay(modal);
  });
  $("#syncButton").addEventListener("click", syncNow);
  $("#settingsButton").addEventListener("click", () => openSettings());
  $("#settingsButton").disabled = false;
  $("#orderButton").addEventListener("click", () => openCaseSection("order"));
  $("#reportButton").addEventListener("click", () => {
    const summary = state.activeChat?.report_summary;
    if (summary?.status === "missing" && summary.can_create !== true) return;
    openReportModal(summary?.id || null, null, false, summary?.status === "missing");
  });
  $("#finishFollowUp").addEventListener("click", finishReportFollowUp);
  $("#toggleReportExclusion").addEventListener("click", toggleReportExclusion);
  $("#newReport").addEventListener("click", newReport);
  $("#addReportOperation").addEventListener("click", () => openOperationForm());
  $("#cancelReportOperation").addEventListener("click", hideOperationForm);
  $("#reportOperationForm").addEventListener("submit", submitReportOperation);
  $("#reportOperationForm").elements.namedItem("operation_type").addEventListener("change", updateOperationFields);
  $("#reportOperationsList").addEventListener("click", (event) => {
    const edit = event.target.closest("[data-edit-operation]");
    const voidButton = event.target.closest("[data-void-operation]");
    if (edit) {
      const operation = activeReport?.operations?.find((item) => item.id === Number(edit.dataset.editOperation));
      if (operation) openOperationForm(operation);
    }
    if (voidButton) voidReportOperation(Number(voidButton.dataset.voidOperation));
  });
  $("#reportHistory").addEventListener("toggle", () => { if ($("#reportHistory").open) loadReportHistory().catch(() => {}); });
  $("#reportForm").addEventListener("input", () => {
    if (reportEditor?.conflict && activeReport?.can_edit) {
      renderReplacementReview();
      const values = reportFields();
      for (const key of Object.keys(values)) if (reportEditor.values[key] !== values[key]) reportEditor.touched.add(key);
      reportEditor.values = values;
      rememberReport(reportEditor);
      return;
    }
    const edit = reportEdit();
    if (!edit) return;
    $("#reportSaveState").textContent = "Сохраняем…";
    clearTimeout(reportSaveTimers.get(edit.reportId));
    reportSaveTimers.set(edit.reportId, setTimeout(() => saveReport(null, edit).catch(() => {}), 650));
  });
  $("#reportForm").addEventListener("change", () => saveReport().catch(() => {}));
  $("#useSavedReport").addEventListener("click", () => resolveReportEdit(true));
  $("#keepReportEdit").addEventListener("click", () => resolveReportEdit(false));
  $("#retryReportEdit").addEventListener("click", () => saveReport().catch(() => {}));
  window.addEventListener("pagehide", flushScheduledReportEdit);
  document.addEventListener("visibilitychange", () => { if (document.hidden) flushScheduledReportEdit(); });
  $("#completeReport").addEventListener("click", async () => {
    const report = activeReport, revision = reportWindowRevision;
    if (!report || !report.can_edit || report.status === "complete") return;
    try {
      await saveReport("complete");
      if (isOpenReport(report, revision)) { await loadChatReports(); toast("Отчёт завершён"); }
    } catch (error) { if (isOpenReport(report, revision)) toast(error.message, true); }
  });
  $("#headerReturn").addEventListener("click", () => openOrderDrawer("return"));
  $("#headerReview").addEventListener("click", () => openOrderDrawer("review"));
  $("#headerOrder").addEventListener("click", () => openOrderDrawer("order"));
  $("#askProductAI").addEventListener("click", openAskProductModal);
  $("#askProductModal").addEventListener("input", () => {
    const key = aiDraftKey();
    if (preferences.saveDrafts && key && $("#askProductModal").dataset.storageKey === workWindowKey(state.activeChat)) {
      localStorage.setItem(key, JSON.stringify({article: $("#aiArticle").value, question: $("#aiQuestion").value}));
    }
  });
  $("#saveAiDraft").addEventListener("click", saveAiQuestionDraft);
  $("#caseSummaryOpen").addEventListener("click", async () => {
    const tab = document.querySelector("[data-case-tab][aria-selected=true]")?.dataset.caseTab || "order";
    await openOrderDrawer(tab);
  });
  $$('[data-case-tab]').forEach((button) => button.addEventListener("click", () => showCaseTab(button.dataset.caseTab)));
  $("#saveInternalNote").addEventListener("click", () => saveInternalNote(false));
  $("#saveQuickNote").addEventListener("click", () => saveInternalNote(true));
  $("#drawerClaimNumber").addEventListener("change", (event) => {
    WbReturnDeadlines.mount($("#drawerReturnDeadline"), null);
    const chat = state.activeChat;
    if (!chat) return;
    selectedClaims.set(chatKey(chat), event.target.value);
    loadSelectedClaim(chat, event.target.value).catch((error) => toast(error.message, true));
  });
  WbReturnDecision.watch(({accountId, requestNumber}) => {
    const chat = state.activeChat;
    if (chat?.account_id === accountId && chat.case_card?.return?.linked_numbers?.includes(requestNumber)) {
      chatFactsChanged();
      refreshChatCase(chat).catch((error) => toast(error.message, true));
    }
  });
  $$('[data-order-tab]').forEach((button) => button.addEventListener("click", () => showOrderTab(button.dataset.orderTab)));
  $$('[data-close]').forEach((button) => button.addEventListener("click", () => closeOverlay($(`#${button.dataset.close}`))));
  $$(".backdrop, .drawer-backdrop").forEach((node) => node.addEventListener("click", (event) => { if (event.target === node) closeOverlay(node); }));
  $$(".filters button[data-filter]").forEach((button) => button.addEventListener("click", async () => {
    if (button.dataset.filter === state.filter) return;
    $$(".filters button[data-filter]").forEach((item) => item.classList.remove("active"));
    button.classList.add("active");
    state.filter = button.dataset.filter;
    localStorage.setItem(`wbcrm.filter.${state.accountId}`, state.filter);
    try {
      await loadChats();
    } catch (error) {
      toast(error.message, true);
    }
  }));
  $("#missingReportQuick").addEventListener("click", () => {
    state.chatFilters.report_filter = state.chatFilters.report_filter === "missing" ? "all" : "missing";
    saveChatFilters();
    loadChats({allowCache: false}).catch((error) => toast(error.message, true));
  });
  $("#chatFilterForm").addEventListener("change", (event) => {
    const form = event.currentTarget;
    if (event.target.name === "review_filter" && form.elements.review_filter.value === "absent") {
      form.elements.review_rating.value = "";
      form.elements.review_status.value = "";
    }
    if (event.target.name === "return_filter" && form.elements.return_filter.value === "absent") form.elements.return_status.value = "";
  });
  $("#chatFilterForm").addEventListener("submit", (event) => {
    event.preventDefault();
    const form = event.currentTarget;
    const next = normalizeChatFilters(Object.fromEntries(new FormData(form)));
    if (next.date_from && next.date_to && next.date_from > next.date_to) {
      form.elements.date_to.setCustomValidity("Дата «По» должна быть не раньше даты «С».");
      form.elements.date_to.reportValidity();
      form.elements.date_to.setCustomValidity("");
      return;
    }
    state.chatFilters = next;
    saveChatFilters();
    $("#chatFilterPanel").open = false;
    loadChats({allowCache: false}).catch((error) => toast(error.message, true));
  });
  $("#resetChatFilters").addEventListener("click", () => {
    state.chatFilters = {...CHAT_FILTER_DEFAULTS};
    saveChatFilters();
    $("#chatFilterPanel").open = false;
    loadChats({allowCache: false}).catch((error) => toast(error.message, true));
  });
  document.addEventListener("click", (event) => {
    const panel = $("#chatFilterPanel");
    if (panel.open && !panel.contains(event.target)) panel.open = false;
  });
  $("#chatFilterPanel").addEventListener("keydown", (event) => {
    if (event.key === "Escape") { $("#chatFilterPanel").open = false; $("#chatFilterPanel summary").focus(); }
  });
  $("#chatFilterPanel").addEventListener("toggle", fitChatFilterPanel);
  window.addEventListener("resize", fitChatFilterPanel);
  $$("[data-settings-tab]").forEach((button) => button.addEventListener("click", () => showSettingsTab(button.dataset.settingsTab)));
  $("#cabinetRegistrationForm")?.addEventListener("submit", registerCabinet);
  $$('[data-theme-choice]').forEach((button) => button.addEventListener("click", () => {
    if (DEVELOPER_THEMES.has(button.dataset.themeChoice) && !state.developerMode) {
      toast("Экспериментальные темы доступны только владельцу CRM", true);
      return;
    }
    preferences.theme = button.dataset.themeChoice;
    applyPreferences();
  }));
  $("#saveDrafts").addEventListener("change", (event) => { preferences.saveDrafts = event.target.checked; applyPreferences(); renderConversation(); });
  $("#showPreviews").addEventListener("change", (event) => { preferences.showPreviews = event.target.checked; applyPreferences(); });
  $("#sendMode").addEventListener("change", (event) => { preferences.sendMode = event.target.value; applyPreferences(); });
  $("#defaultAccount").addEventListener("change", (event) => {
    preferences.defaultAccount = event.target.value;
    localStorage.setItem("wbcrm.defaultAccount", preferences.defaultAccount);
    toast("Кабинет при запуске сохранён");
  });
  $("#addTemplate").addEventListener("click", addTemplate);
  $("#searchInput").addEventListener("input", () => {
    localStorage.setItem(`wbcrm.search.${state.accountId}`, $("#searchInput").value);
    clearTimeout(state.searchTimer);
    state.searchTimer = setTimeout(() => loadChats().catch((error) => toast(error.message, true)), 280);
  });
  $("#messageInput").addEventListener("input", () => {
    if (!state.activeChat || !preferences.saveDrafts) return;
    $("#draftState").textContent = ($("#messageInput").value.trim() ? "Черновик · " : "") + state.activeChat.account_name;
    localStorage.setItem(`wbcrm.draft.${state.activeChat.account_id}.${state.activeChat.id}`, $("#messageInput").value);
  });
  $("#internalNoteText").addEventListener("input", (event) => editInternalNote(event.target));
  $("#quickNoteText").addEventListener("input", (event) => editInternalNote(event.target));
  $("#messageInput").addEventListener("keydown", (event) => {
    const ctrlSend = preferences.sendMode === "ctrl" && event.key === "Enter" && (event.ctrlKey || event.metaKey);
    const enterSend = preferences.sendMode === "enter" && event.key === "Enter" && !event.shiftKey;
    if (ctrlSend || enterSend) { event.preventDefault(); sendMessage(); }
  });
  $("#sendButton").addEventListener("click", sendMessage);
  $("#newSendIntent").addEventListener("click", newSendIntent);
}

async function start() {
  // Restoring the last panel must never reset edits made while the first chat list loads.
  const initialSettingsRevision = settingsRevision;
  bindEvents();
  renderTemplates();
  try {
    await loadDeveloperStatus();
    const link = new URLSearchParams(window.location.search);
    if (settingsView) {
      await loadAccounts(false);
      const tab = link.get("settings");
      const cabinet = link.get("account_id");
      if (tab === "ai" && state.accounts.some(row => row.id === cabinet)) selectedAIAccountId = cabinet;
      await openSettings(tab);
      notifyWorkspace("settings-ready");
      return;
    }
    await loadAccounts();
    const requestedAccount = link.get("account_id");
    const requestedChat = link.get("chat_id");
    const linkedAccount = state.accounts.find((account) => account.id === requestedAccount);
    if (linkedAccount) {
      if (!preferences.visibleAccounts.includes(linkedAccount.id)) {
        preferences.visibleAccounts.push(linkedAccount.id);
        localStorage.setItem("wbcrm.visibleAccounts", JSON.stringify(preferences.visibleAccounts));
      }
      state.accountId = linkedAccount.id;
      localStorage.setItem("wbcrm.account", linkedAccount.id);
      state.filter = localStorage.getItem(`wbcrm.filter.${state.accountId}`) || "all";
      state.chatFilters = readChatFilters(state.accountId);
      buildAccountSelect();
    }
    if (!["all", "unread"].includes(state.filter)) state.filter = "all";
    state.chatFilters = readChatFilters(state.accountId);
    syncChatFilterControls();
    $$(".filters button[data-filter]").forEach((button) => button.classList.toggle("active", button.dataset.filter === state.filter));
    $("#searchInput").value = localStorage.getItem(`wbcrm.search.${state.accountId}`) || "";
    const savedListKey = chatListCacheKey($("#searchInput").value.trim());
    const savedListDepth = readJson(`wbcrm.listDepth.${state.accountId}`, null);
    const savedListAnchor = readJson(`wbcrm.listAnchor.${state.accountId}`, null);
    const savedListScroll = savedListDepth?.key === savedListKey
      ? Number(localStorage.getItem(`wbcrm.listScroll.${state.accountId}`)) || 0 : 0;
    await loadChats();
    if (!state.chatSnapshotLimited && savedListScroll && savedListKey === chatListCacheKey($("#searchInput").value.trim())) {
      requestAnimationFrame(() => {
        if (savedListKey !== chatListCacheKey($("#searchInput").value.trim())) return;
        const list = $("#chatList");
        const chats = state.filter === "unread" ? state.chats.filter(chat => chat.unread > 0) : state.chats;
        const anchorIndex = savedListAnchor?.key === savedListKey
          ? chats.findIndex(chat => String(chat.id) === savedListAnchor.id) : -1;
        const body = list.querySelector(".chat-virtual-rows");
        if (anchorIndex >= 0 && body && Number.isFinite(savedListAnchor.offset)) {
          const bodyOffset = body.getBoundingClientRect().top - list.getBoundingClientRect().top + list.scrollTop;
          list.scrollTop = bodyOffset + chatWindowOffsets(chats)[anchorIndex] - savedListAnchor.offset;
          renderChats(false, true);
          const row = list.querySelector(`.chat-virtual-row .chat-card[data-chat-id="${CSS.escape(savedListAnchor.id)}"]`)?.parentElement;
          if (row) list.scrollTop += row.getBoundingClientRect().top - list.getBoundingClientRect().top - savedListAnchor.offset;
        } else {
          list.scrollTop = savedListScroll;
        }
      });
    }
    if (requestedChat && linkedAccount && /^\d+$/.test(requestedChat)) {
      try {
        const detail = await api(`/api/chats/${Number(requestedChat)}?account_id=${encodeURIComponent(linkedAccount.id)}`);
        if (detail.account_id === linkedAccount.id) {
          state.chatRequestId++;
          state.linkedChat = {id: detail.id, accountId: detail.account_id, listKey: chatListCacheKey($("#searchInput").value.trim())};
          const number = link.get("request_number");
          if (number && detail.case_card?.return?.linked_numbers?.includes(number)) selectedClaims.set(chatKey(detail), number);
          const previous = savedWorkWindow(detail);
          const resumingWindow = previous.open || previous.kind || localStorage.getItem("wbcrm.settings.openTab");
          const navigation = performance.getEntriesByType("navigation")[0]?.type;
          activateChat(detail, !resumingWindow && navigation === "navigate", true);
          $(".chat-grid").classList.add("mobile-chat-open");
          const requestedReport = link.get("report_id");
          if (requestedReport && /^\d+$/.test(requestedReport)) openReportModal(Number(requestedReport), link.get("operation_id"));
        }
        else toast("Этот чат относится к другому кабинету", true);
      } catch (_) {
        toast("Чат по ссылке не найден", true);
      }
    } else if (requestedChat || (requestedAccount && !linkedAccount)) {
      toast("Не удалось открыть кабинет или чат по ссылке", true);
    }
    const requestedTab = link.get("settings");
    if (requestedTab === "ai" && linkedAccount) selectedAIAccountId = linkedAccount.id;
    const settingsTab = ["ai", "integrations", "accounts", "security", "sources"].includes(requestedTab) ? requestedTab : localStorage.getItem("wbcrm.settings.openTab");
    if (settingsTab && !link.has("report_id") && initialSettingsRevision === settingsRevision) {
      await openSettings(settingsTab);
    }
    preloadVisibleAccountLists().catch(() => {});
    startAccountWatcher();
  } catch (error) {
    notifyWorkspace("settings-error");
    toast(`Не удалось запустить интерфейс: ${error.message}`, true);
  }
}

start();
