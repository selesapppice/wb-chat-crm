"use strict";

// The history screen and its Excel file intentionally share one filter builder.
window.WbReportWorkspace = (() => {
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[char]));
  const count = (value) => new Intl.NumberFormat("ru-RU").format(Number(value) || 0);
  const money = (kopecks) => new Intl.NumberFormat("ru-RU", {
    style: "currency", currency: "RUB", maximumFractionDigits: 2,
  }).format((Number(kopecks) || 0) / 100);
  const moscowToday = () => new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Europe/Moscow", year: "numeric", month: "2-digit", day: "2-digit",
  }).format(new Date());
  const shortDate = (value) => /^\d{4}-\d{2}-\d{2}$/.test(String(value || ""))
    ? `${value.slice(8, 10)}.${value.slice(5, 7)}.${value.slice(0, 4)}` : String(value || "");
  const resultLabels = {
    unresolved: "Не определён", deleted: "Удалён покупателем", rating_raised: "Повышена оценка",
    supplemented: "Отзыв дополнен", complaint_approved: "Жалоба одобрена", excluded: "Исключён из рейтинга",
    temporarily_hidden: "Временно скрыт (промежуточный результат)",
    generated: "Сгенерирован", other: "Другой результат",
  };
  const counters = [
    ["reports", "Отчёты"], ["completed", "Завершено"], ["drafts", "Черновики"],
    ["operations", "Операции"],
  ];
  const splitAmounts = [
    ["refund_amount_kopecks", "Возвраты покупателям"],
    ["expense_amount_kopecks", "Расходы на решение проблем"],
  ];
  const amounts = [...splitAmounts, ["amount_kopecks", "Сумма операций"]];
  const metricLabels = [...counters, ...amounts];
  const lacksSplit = totals => totals && splitAmounts.some(([key]) => !Number.isFinite(totals[key]));
  let reasonCatalog = null;
  const screens = new WeakMap();

  function scope(state) {
    const {crmUserScope, restoreEpoch, reportsAll, canExport, readOnly} = document.documentElement.dataset;
    const account = state.reportView === "summary" ? state.reportSummaryAccount : state.reportAccount || state.activeCabinet;
    return JSON.stringify([crmUserScope, restoreEpoch, hasHistory(), reportsAll, canExport, readOnly, state.activeCabinet,
      state.meta?.accounts?.map(item => item.id).sort(), state.reportView, account]);
  }

  function scopeChanged(state) {
    const screen = screens.get(document.querySelector("#reportResults"));
    return Boolean(screen && screen.scope !== scope(state));
  }

  function showPrevious(state, error) {
    const panel = document.querySelector("#reportResults");
    if ((error.status && error.status < 500) || !screens.get(panel)?.markup || panel.inert || scopeChanged(state)) return false;
    const note = document.querySelector("#sourceNote");
    note.classList.add("error");
    note.innerHTML = 'Не удалось обновить отчёты. Показаны предыдущие данные. <button type="button" class="report-apply" id="reportRetry">Повторить</button>';
    note.querySelector("button").onclick = () => document.querySelector("#refreshReport").click();
    return true;
  }

  function verifyRows(ctx, rows) {
    const account = ctx.params.get("account_id");
    const allowed = ctx.state.meta?.accounts;
    if (scopeChanged(ctx.state) || rows.some(row => (account !== "all" && row.account_id !== account)
        || (allowed && !allowed.some(item => item.id === row.account_id)))) {
      throw Object.assign(new Error("Изменился доступ к кабинетам. Обновите раздел."), {status: 403});
    }
  }

  function publish(ctx, title, markup) {
    const {panel, screen} = ctx;
    // A user can start writing after the timer sent its request.
    if (ctx.background && editingReport(panel)) return false;
    const note = document.querySelector("#sourceNote");
    note.classList.remove("error");
    if (note.textContent !== title) note.textContent = title;
    screen.query = ctx.query;
    if (ctx.background && screen.markup === markup) return false;
    screen.markup = markup;
    panel.innerHTML = markup;
    return true;
  }

  function option(value, label, active) {
    return `<option value="${esc(value)}" ${String(value) === String(active) ? "selected" : ""}>${esc(label)}</option>`;
  }

  function accountOptions(state, active) {
    return option("all", "Все кабинеты", active) + (state.meta?.accounts || [])
      .map((item) => option(item.id, item.name, active)).join("");
  }

  function historyParams(state) {
    const params = new URLSearchParams({
      account_id: state.reportAccount || state.activeCabinet,
      status: state.reportStatus,
      employee: state.reportEmployee.trim(),
      q: state.search.trim(),
      article: state.reportArticle.trim(),
      category: state.reportCategory.trim(),
      reason: state.reportReason.trim(),
      result: state.reportResult,
      expenses: state.reportExpenses,
    });
    if (state.reportDateFrom) params.set("date_from", state.reportDateFrom);
    if (state.reportDateTo) params.set("date_to", state.reportDateTo);
    return params;
  }

  function summaryParams(state) {
    const params = new URLSearchParams({
      account_id: state.reportSummaryAccount,
      period: state.reportPeriod,
      anchor: state.reportAnchor || moscowToday(),
      employee: state.reportSummaryEmployee.trim(),
      article: state.reportSummaryArticle.trim(),
    });
    if (state.reportPeriod === "custom") {
      if (state.reportSummaryDateFrom) params.set("date_from", state.reportSummaryDateFrom);
      if (state.reportSummaryDateTo) params.set("date_to", state.reportSummaryDateTo);
    }
    return params;
  }

  const hasHistory = () => document.documentElement.dataset.reportHistory === "yes";

  function shell(view, controls) {
    const tabs = hasHistory();
    return `<section class="report-workspace">
      ${tabs ? `<nav class="report-view-tabs" role="tablist" aria-label="Разделы отчётов">
        <button type="button" role="tab" id="report-tab-history" aria-controls="reportPanel" data-report-view="history" tabindex="${view === "history" ? 0 : -1}" aria-selected="${view === "history"}" class="${view === "history" ? "active" : ""}">История</button>
        <button type="button" role="tab" id="report-tab-summary" aria-controls="reportPanel" data-report-view="summary" tabindex="${view === "summary" ? 0 : -1}" aria-selected="${view === "summary"}" class="${view === "summary" ? "active" : ""}">Сводка</button>
      </nav>` : ""}
      <div id="reportPanel" ${tabs ? `role="tabpanel" aria-labelledby="report-tab-${view}"` : 'role="region" aria-label="Сводка отчётов"'}>
      <div class="report-view-intro">
        ${hasHistory() ? `<span aria-hidden="${view !== "history"}">Фильтры истории действуют и при выгрузке в Excel.</span>` : ""}
        <span aria-hidden="${view !== "summary"}">Отчёты и операции за период. По умолчанию — сегодня по Москве.</span>
      </div>
      ${controls}
      <div id="reportResults" class="report-results" aria-live="polite"><span class="report-loading" role="status">Загружаем отчёты…</span></div>
      </div>
    </section>`;
  }

  function historyControls(state) {
    const account = state.reportAccount || state.activeCabinet;
    return `<form id="reportHistoryFilters" class="report-filter-panel">
      <div class="report-filter-grid">
        <label>Кабинет<select name="account" class="select">${accountOptions(state, account)}</select></label>
        <label>Поиск<input name="q" class="search" type="search" value="${esc(state.search)}" placeholder="Товар, покупатель, комментарий"></label>
        <label>Имя в отчёте<input name="employee" class="search" type="search" value="${esc(state.reportEmployee)}" placeholder="Имя из карточки"></label>
        <label>Статус<select name="status" class="select">${option("all", "Любой", state.reportStatus)}${option("draft", "Черновик", state.reportStatus)}${option("complete", "Завершён", state.reportStatus)}</select></label>
        ${WbRangePicker.button("Даты")}
        <input type="hidden" name="date_from" value="${esc(state.reportDateFrom)}">
        <input type="hidden" name="date_to" value="${esc(state.reportDateTo)}">
      </div>
      <details id="reportAdvanced" class="report-advanced" ${state.reportAdvanced ? "open" : ""}>
        <summary>Дополнительные фильтры <span>товар, причина, результат, расходы</span></summary>
        <div class="report-filter-grid report-filter-grid-extra">
          <label>Артикул WB<input name="article" class="search" type="search" value="${esc(state.reportArticle)}" placeholder="Точное значение"></label>
          <label>Категория<input name="category" class="search" type="search" value="${esc(state.reportCategory)}" placeholder="Точное название"></label>
          <label>Причина негатива<input name="reason" class="search" type="search" list="reportReasonCodes" value="${esc(state.reportReason)}" placeholder="Код причины"></label>
          <label>Результат<select name="result" class="select">${option("all", "Любой", state.reportResult)}${Object.entries(resultLabels).map(([code, label]) => option(code, label, state.reportResult)).join("")}</select></label>
          <label>Расходы<select name="expenses" class="select">${option("all", "Любые", state.reportExpenses)}${option("yes", "Есть расходы", state.reportExpenses)}${option("no", "Без расходов", state.reportExpenses)}</select></label>
          <label>Записей на странице<select name="page_size" class="select">${[25, 50, 100].map((size) => option(size, String(size), state.reportPageSize)).join("")}</select></label>
        </div><datalist id="reportReasonCodes">${(reasonCatalog || []).map((item) => `<option value="${esc(item.code)}" label="${esc(item.label)}"></option>`).join("")}</datalist>
      </details>
      <div class="report-filter-actions">
        <button class="report-apply" type="submit">Показать</button>
        <button class="report-clear" type="button" id="reportHistoryClear">Сбросить</button>
        <span class="report-pending" hidden>Примените фильтры перед выгрузкой.</span>
        ${document.documentElement.dataset.canExport === "no" ? "" : `<a class="report-export-button" id="reportHistoryExcel" href="/api/report-export.xlsx?${esc(historyParams(state))}" download>Скачать Excel</a>`}
      </div>
    </form>`;
  }

  function summaryControls(state) {
    const custom = state.reportPeriod === "custom";
    return `<form id="reportSummaryFilters" class="report-filter-panel">
      ${state.comparisonReturn ? `<button type="button" class="report-clear" data-comparison-back><i class="ws-glyph ws-back" aria-hidden="true"></i> Вернуться к периоду ${esc(state.comparisonReturn.label)}</button>` : ""}
      <div class="report-filter-grid">
        <label>Кабинет<select name="account" class="select">${accountOptions(state, state.reportSummaryAccount)}</select></label>
        <label>Период<select name="period" class="select">${option("day", "День", state.reportPeriod)}${option("week", "Неделя", state.reportPeriod)}${option("month", "Месяц", state.reportPeriod)}${option("custom", "Свой период", state.reportPeriod)}</select></label>
        <label class="report-anchor-field" ${custom ? "hidden" : ""}>Дата<input name="anchor" class="select" type="date" value="${esc(state.reportAnchor || moscowToday())}"></label>
        <label class="wb-range-field report-custom-field" ${custom ? "" : "hidden"}>Даты<button type="button" class="select" data-range-picker aria-haspopup="dialog"></button></label>
        <input type="hidden" name="date_from" value="${esc(state.reportSummaryDateFrom)}">
        <input type="hidden" name="date_to" value="${esc(state.reportSummaryDateTo)}">
        <label>${document.documentElement.dataset.reportsAll === "no" ? "Моя работа" : "Исполнитель или автор операции"}<input name="employee" class="search" type="search" value="${document.documentElement.dataset.reportsAll === "no" ? "" : esc(state.reportSummaryEmployee)}" ${document.documentElement.dataset.reportsAll === "no" ? 'disabled placeholder="Только ваши результаты"' : 'placeholder="Имя или #ID сотрудника"'}></label>
        <label>Артикул WB<input name="article" class="search" type="search" value="${esc(state.reportSummaryArticle)}" placeholder="Точное значение"></label>
      </div>
      <div class="report-filter-actions">
        <button class="report-apply" type="submit">Показать</button>
        <button class="report-clear" type="button" id="reportSummaryClear">Сегодня</button>
        <span class="report-pending" hidden>Примените фильтры перед выгрузкой.</span>
        ${document.documentElement.dataset.canExport === "no" ? "" : `<a class="report-export-button" id="reportSummaryExcel" href="/api/report-period.xlsx?${esc(summaryParams(state))}" download>Скачать Excel</a>`}
      </div>
    </form>`;
  }

  function reportCard(item, accountName) {
    const result = resultLabels[item.negative_result] || item.negative_result || "Не указан";
    const href = `/?account_id=${encodeURIComponent(item.account_id)}&chat_id=${encodeURIComponent(item.chat_id)}&report_id=${encodeURIComponent(item.id)}`;
    const reviewUrl = id => id ? `/workspace?${new URLSearchParams({section: "reviews", account_id: item.account_id, feedback_id: id})}` : "";
    const reviewLink = reviewUrl(item.review_feedback_id);
    const generated = item.negative_result === "generated";
    const replacementLink = generated ? reviewUrl(item.replacement_feedback_id) : "";
    const verified = replacementLink && item.replacement_verified === true;
    return `<article class="card report-history-card">
      <div class="card-head"><div><div class="tag-row"><span class="tag purple">${esc(accountName(item.account_id))}</span><span class="tag">${item.status === "complete" ? "Завершён" : "Черновик"}</span></div>
      <h2>${esc(item.product_name || "Товар не указан")}</h2></div><time>${esc(shortDate(item.report_date) || "Дата не указана")}</time></div>
      <div class="report-card-facts">
        <span><small>Имя в отчёте</small><strong>${esc(item.employee_name || "Не указано")}</strong></span>
        <span><small>Артикул WB</small><strong>${esc(item.nm_id || "Не передан")}</strong></span>
        <span><small>Результат по негативу</small><strong>${esc(result)}</strong></span>
        ${generated ? `<span><small>Новый отзыв WB</small><strong>${verified ? "Подтверждён" : "Не подтверждён"}</strong>${item.replacement_note ? `<small>${esc(item.replacement_note)}</small>` : ""}</span>` : ""}
      </div>
      <div class="report-card-links">
        <a class="button-link" href="${href}">Открыть в чате<i class="ws-glyph ws-link" aria-hidden="true"></i></a>
        ${reviewLink ? `<a class="button-link" href="${esc(reviewLink)}">${generated ? "Исходный отзыв" : "Открыть отзыв"}<i class="ws-glyph ws-link" aria-hidden="true"></i></a>` : ""}
        ${replacementLink ? `<a class="button-link" href="${esc(replacementLink)}">Открыть новый отзыв<i class="ws-glyph ws-link" aria-hidden="true"></i></a>` : ""}
      </div>
    </article>`;
  }

  function table(title, rows, key, keyLabel, accountName) {
    const items = Array.isArray(rows) ? rows : [];
    const showAccount = key === "employee" || key === "article";
    if (!items.length) return `<section class="card report-table-card"><h2>${title}</h2><p class="muted">За выбранный период записей нет.</p></section>`;
    return `<section class="card report-table-card"><h2>${title}</h2><div class="report-table-scroll" tabindex="0" role="region" aria-label="${title}"><table class="report-table">
      <thead><tr><th scope="col">${keyLabel}</th>${showAccount ? '<th scope="col">Кабинет</th>' : ""}${metricLabels.map(([, label]) => `<th scope="col">${label}</th>`).join("")}</tr></thead>
      <tbody>${items.map((item) => `<tr><th scope="row">${esc(key === "account_id" ? accountName(item.account_id) : key === "date" ? shortDate(item.date) : item[key] || "Не указано")}</th>${showAccount ? `<td class="report-table-account">${esc(accountName(item.account_id))}</td>` : ""}${metricLabels.map(([metric]) => `<td data-report-metric="${metric}">${esc(metricNumber(metric,item[metric]))}</td>`).join("")}</tr>`).join("")}</tbody>
    </table></div></section>`;
  }

  async function loadReasons(ctx) {
    if (reasonCatalog) return;
    const account = ctx.params.get("account_id");
    const id = account === "all" ? ctx.state.activeCabinet : account;
    if (!id) return;
    try {
      const payload = await ctx.getJson(`/api/negative-feedback/reasons?account_id=${encodeURIComponent(id)}`);
      if (!Array.isArray(payload.reasons) || ctx.request !== ctx.state.request || scopeChanged(ctx.state)) return;
      reasonCatalog = payload.reasons;
      const list = document.querySelector("#reportReasonCodes");
      if (list) list.innerHTML = reasonCatalog.map((item) => `<option value="${esc(item.code)}" label="${esc(item.label)}"></option>`).join("");
    } catch (_) {
      // Manual exact codes remain usable when the optional catalogue is unavailable.
    }
  }

  function bindTabs(ctx) {
    const tabs = Array.from(document.querySelectorAll("[data-report-view]"));
    tabs.forEach((button, index) => {
      button.addEventListener("keydown", event => {
        const next = {ArrowLeft:(index + tabs.length - 1) % tabs.length, ArrowRight:(index + 1) % tabs.length,
          Home:0, End:tabs.length - 1}[event.key];
        if (next === undefined) return;
        event.preventDefault();
        tabs[next].click();
      });
      button.addEventListener("click", () => {
        if (button.dataset.reportView === ctx.state.reportView) return;
        ctx.state.reportView = button.dataset.reportView;
        ctx.rerender();
        document.querySelector(".report-view-tabs [aria-selected=true]")?.focus({preventScroll:true});
      });
    });
  }

  function bindPendingFilters(form) {
    const exportLink = form.querySelector(".report-export-button");
    const pending = form.querySelector(".report-pending");
    const markPending = () => {
      pending.hidden = false;
      exportLink?.setAttribute("aria-disabled", "true");
    };
    form.addEventListener("input", markPending);
    form.addEventListener("change", markPending);
    exportLink?.addEventListener("click", (event) => {
      if (exportLink.getAttribute("aria-disabled") !== "true") return;
      event.preventDefault();
      form.querySelector('button[type="submit"]').focus();
    });
  }

  function bindHistory(ctx) {
    const {state} = ctx;
    const form = document.querySelector("#reportHistoryFilters");
    WbRangePicker.bindForm(form);
    bindPendingFilters(form);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const fields = new FormData(form);
      if (fields.get("date_from") && fields.get("date_to") && fields.get("date_from") > fields.get("date_to")) {
        form.querySelector("[data-range-picker]").click();
        return;
      }
      state.reportAccount = String(fields.get("account") || state.activeCabinet);
      state.search = String(fields.get("q") || "");
      state.reportEmployee = String(fields.get("employee") || "");
      state.reportStatus = String(fields.get("status") || "all");
      state.reportDateFrom = String(fields.get("date_from") || "");
      state.reportDateTo = String(fields.get("date_to") || "");
      state.reportArticle = String(fields.get("article") || "");
      state.reportCategory = String(fields.get("category") || "");
      state.reportReason = String(fields.get("reason") || "");
      state.reportResult = String(fields.get("result") || "all");
      state.reportExpenses = String(fields.get("expenses") || "all");
      state.reportPageSize = Number(fields.get("page_size")) || 25;
      state.reportAdvanced = form.querySelector("#reportAdvanced").open;
      state.reportPage = 1;
      form.dataset.applied = "true";
      ctx.rerender();
    });
    form.querySelector("#reportAdvanced").addEventListener("toggle", (event) => {state.reportAdvanced = event.target.open;});
    form.querySelector("#reportHistoryClear").addEventListener("click", () => {
      form.dataset.reset = "true";
      Object.assign(state, {search: "", reportAccount: "", reportEmployee: "", reportStatus: "all",
        reportDateFrom: "", reportDateTo: "", reportArticle: "", reportCategory: "",
        reportReason: "", reportResult: "all", reportExpenses: "all", reportPage: 1,
        reportPageSize: 25, reportAdvanced: false});
      ctx.rerender();
    });
  }

  function bindSummary(ctx) {
    const {state} = ctx;
    const form = document.querySelector("#reportSummaryFilters");
    bindPendingFilters(form);
    form.querySelector("[data-comparison-back]")?.addEventListener("click", () => {
      if (!canSwitchSummary()) return;
      Object.assign(state, state.comparisonReturn.filters);
      delete state.comparisonReturn;
      ctx.rerender(0);
    });
    const period = form.elements.period;
    const picker = form.querySelector("[data-range-picker]");
    const {date_from: start, date_to: end} = form.elements;
    WbRangePicker.show(picker, start.value, end.value);
    let previous = period.value;
    function displayPeriod() {
      const custom = period.value === "custom";
      form.querySelector(".report-anchor-field").hidden = custom;
      form.querySelector(".report-custom-field").hidden = !custom;
      previous = period.value;
    }
    function choose(trigger) {
      WbRangePicker.open(trigger, {
        from:start.value || form.elements.anchor.value, to:end.value || form.elements.anchor.value,
        apply(a,b) {
          start.value = a; end.value = b;
          period.value = "custom";
          displayPeriod();
          WbRangePicker.show(picker,a,b);
          picker.focus({preventScroll:true});
          start.dispatchEvent(new Event("input",{bubbles:true}));
        }
      });
    }
    picker.onclick = () => choose(picker);
    period.addEventListener("input", e => { if (period.value === "custom") e.stopPropagation(); });
    period.addEventListener("change", e => {
      if (period.value !== "custom") { displayPeriod(); return; }
      e.stopPropagation();
      period.value = previous;
      choose(period);
    });
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const fields = new FormData(form);
      const custom = fields.get("period") === "custom";
      if (custom && (!start.value || !end.value || start.value > end.value)) {
        choose(picker);
        return;
      }
      delete state.comparisonReturn;
      state.reportSummaryAccount = String(fields.get("account") || "all");
      state.reportPeriod = String(fields.get("period") || "day");
      state.reportAnchor = String(fields.get("anchor") || moscowToday());
      state.reportSummaryDateFrom = String(fields.get("date_from") || "");
      state.reportSummaryDateTo = String(fields.get("date_to") || "");
      state.reportSummaryEmployee = String(fields.get("employee") || "");
      state.reportSummaryArticle = String(fields.get("article") || "");
      form.dataset.applied = "true";
      ctx.rerender();
    });
    form.querySelector("#reportSummaryClear").addEventListener("click", () => {
      form.dataset.reset = "true";
      delete state.comparisonReturn;
      Object.assign(state, {reportSummaryAccount: "all", reportPeriod: "day", reportAnchor: "",
        reportSummaryDateFrom: "", reportSummaryDateTo: "", reportSummaryEmployee: "", reportSummaryArticle: ""});
      ctx.rerender();
    });
  }

  async function renderHistory(ctx) {
    const {state, request, getJson, accountName} = ctx;
    loadReasons(ctx);
    const payload = await getJson(`/api/reports?${ctx.query}`);
    if (request !== state.request || !ctx.panel.isConnected) return;
    const total = Number(payload.total) || 0;
    const page = Number(payload.page) || Number(state.reportPage) || 1;
    const size = Number(payload.page_size) || Number(state.reportPageSize) || 25;
    const pages = Math.max(1, Math.ceil(total / size));
    const rows = Array.isArray(payload.reports) ? payload.reports : [];
    verifyRows(ctx, rows);
    const title = `Отчётов: ${count(total)}. Страница ${page} из ${pages}.`;
    const markup = `${rows.length
      ? `<div class="report-history-list">${rows.map((item) => reportCard(item, accountName)).join("")}</div>`
      : `<section class="card empty"><h2>Записей по этим условиям нет</h2><p>Измените фильтры или создайте отчёт из чата.</p></section>`}
      <nav class="list-pages report-pages" aria-label="Страницы истории отчётов">
        <button type="button" data-report-page="${page - 1}" ${page <= 1 ? "disabled" : ""}><i class="ws-glyph ws-back" aria-hidden="true"></i>Назад</button>
        <span>${total ? `${count((page - 1) * size + 1)}–${count(Math.min(total, page * size))} из ${count(total)}` : "0 записей"}</span>
        <button type="button" data-report-page="${page + 1}" ${page >= pages || !payload.has_more ? "disabled" : ""}>Далее<i class="ws-glyph ws-next" aria-hidden="true"></i></button>
      </nav>`;
    if (!publish(ctx, title, markup)) return;
    ctx.panel.querySelectorAll("[data-report-page]").forEach((button) => button.addEventListener("click", () => {
      state.reportPage = Number(button.dataset.reportPage);
      ctx.rerender(0);
    }));
  }

  function metricNumber(key, value, signed = false) {
    if (!Number.isFinite(value)) return "—";
    return (signed && value > 0 ? "+" : "") + (key.endsWith("_kopecks") ? money(value) : count(value));
  }

  function comparisonDay(day) {
    const changed = metricLabels.filter(([key]) => Number.isFinite(day.delta?.[key]) && day.delta[key] !== 0);
    const change = day.changed === null ? esc(day.reason || "Недостаточно данных для сравнения")
      : changed.length ? changed.map(([key, label]) =>
        `<span>${esc(label)} <strong>${esc(metricNumber(key, day.delta[key], true))}</strong></span>`).join("")
        : "Без изменений";
    return `<li><button type="button" class="report-clear" data-compare-day="${esc(day.day)}"
        aria-label="Открыть сводку за ${esc(shortDate(day.day))}">${esc(shortDate(day.day))} <i class="ws-glyph ws-next" aria-hidden="true"></i></button>
        <div class="comparison-changes">${change}${lacksSplit(day.saved) ? "<span>Возвраты и расходы отдельно — нет данных</span>" : ""}</div></li>`;
  }

  function comparisonHtml(data) {
    if (!data?.days_saved) return "";
    const partial = data.days_compared < data.days_total;
    const missing = data.days_total - data.days_saved;
    const coverage = [
      `Дней в сравнении — ${count(data.days_compared)} из ${count(data.days_total)}`,
      missing > 0 && `без сохранённого итога — ${count(missing)}`,
      data.days_unavailable > 0 && `нельзя сравнить — ${count(data.days_unavailable)}`,
    ].filter(Boolean).join(" · ");
    const multiple = data.days_total > 1;
    const legacy = data.days.some(day => lacksSplit(day.saved)) || lacksSplit(data.saved);
    const summary = data.days_compared > 0 ? `
      <div class="report-table-scroll" tabindex="0" role="region" aria-label="Сравнение по дням"><table aria-label="Сравнение за дни с сохранёнными итогами" class="report-table">
        <thead><tr><th scope="col">Показатель</th><th scope="col">Сохранено</th><th scope="col">В сводке</th><th scope="col">Разница</th></tr></thead>
        <tbody>${metricLabels.map(([key, label]) => `<tr data-comparison-metric="${key}">
          <th scope="row">${esc(label)}</th><td>${esc(metricNumber(key, data.saved?.[key]))}</td>
          <td>${esc(metricNumber(key, data.current?.[key]))}</td><td><span data-delta class="${data.delta?.[key] ? "has-change" : ""}">${esc(metricNumber(key, data.delta?.[key], true))}</span></td>
        </tr>`).join("")}</tbody>
      </table></div>
      <p>Разница показывает, как изменилась сводка по сравнению с сохранёнными итогами. Статус и исполнитель определяются на конец выбранного периода и могут отличаться от данных на конец дня.</p>`
      : `<p>${esc(!multiple && data.days[0]?.reason || "Для сравнения недостаточно данных.")}</p>`;
    return `<section class="card report-comparison" id="reportComparison" aria-label="Сверка дневных итогов">
      <header><h3>Сверка дневных итогов</h3>${data.days_compared ? `<span>${data.days_changed ? "Дней с изменениями — " + count(data.days_changed) : legacy ? "Доступные показатели совпадают" : "Итоги совпадают"}</span>` : ""}</header>
      <p data-comparison-coverage class="${partial ? "is-partial" : ""}">${esc(coverage)}${partial ? ". Дни без сопоставимых данных исключены из обеих сумм." : ""}</p>
      ${legacy ? '<p data-comparison-legacy>В старых итогах сохранена только общая сумма операций. Прочерк означает, что разбивка недоступна.</p>' : ""}
      ${summary}
      ${multiple ? `<details data-comparison-days><summary>Сохранённые итоги по дням · ${count(data.days_saved)}</summary>
        <ul>${data.days.map(comparisonDay).join("")}</ul></details>` : ""}
    </section>`;
  }

  function canSwitchSummary() {
    const filters = document.querySelector("#reportSummaryFilters");
    if (filters.querySelector(".report-pending:not([hidden])")) {
      filters.querySelector('[type="submit"]').focus();
      return false;
    }
    return true;
  }

  function bindComparison(ctx, payload) {
    const openDay = day => {
      if (!canSwitchSummary()) return;
      const state = ctx.state;
      if (state.reportPeriod !== "day") {
        const keys = ["reportPeriod", "reportAnchor", "reportSummaryDateFrom", "reportSummaryDateTo",
          "reportSummaryAccount", "reportSummaryEmployee", "reportSummaryArticle"];
        state.comparisonReturn = {
          filters: Object.fromEntries(keys.map(key => [key, state[key]])),
          label: `${shortDate(payload.date_from)} — ${shortDate(payload.date_to)}`,
        };
      }
      state.reportPeriod = "day";
      state.reportAnchor = day;
      ctx.rerender(0);
    };
    document.querySelector("[data-comparison-days]")?.addEventListener("click", event => {
      const button = event.target.closest("[data-compare-day]");
      if (button) openDay(button.dataset.compareDay);
    });
  }

  async function renderSummary(ctx) {
    const {state, request, getJson, accountName} = ctx;
    const params = ctx.params;
    const payload = await getJson(`/api/report-period?${params}`);
    if (request !== state.request || !ctx.panel.isConnected) return;
    verifyRows(ctx, [payload.by_account, payload.by_employee, payload.by_product].filter(Array.isArray).flat());
    const totals = payload.totals || {};
    const work = payload.work_in_period;
    const figures = metrics => metrics.map(([key, label]) =>
      `<div class="report-summary-metric" data-report-metric="${key}"><small>${label}</small><strong>${esc(metricNumber(key,totals[key]))}</strong></div>`
    ).join("");
    const title = `Период: ${shortDate(payload.date_from)} — ${shortDate(payload.date_to)}.`;
    const markup = `
      <section class="card report-summary-metrics" aria-label="Итоги за период">
        <div class="report-counters">${figures(counters)}</div>
        <div class="report-amounts">${figures(amounts)}</div>
      </section>
      <p class="report-fact-note">Сумма операций включает возвраты через ЛК и вне ЛК, а также расходы на решение проблем.${payload.undated_operations ? ` Операций без даты вне расчёта — ${esc(count(payload.undated_operations))}.` : ""}</p>
      ${work ? `<section class="report-prior-work card" aria-label="Работа по прежним обращениям">
        <h3>Работа по прежним обращениям</h3>
        <dl><div><dt>Завершений отчётов прошлых дней</dt><dd>${esc(count(work.completed_later))}</dd></div>
        <div><dt>Повторных обработок</dt><dd>${esc(count(work.follow_ups))}</dd></div></dl>
        <p>Считаем действия за выбранный период по Москве. Каждый отчёт и каждый расход по-прежнему учитываем один раз.</p>
      </section>` : ""}
      ${comparisonHtml(payload.daily?.comparison)}
      ${table("По кабинетам", payload.by_account, "account_id", "Кабинет", accountName)}
      <p class="report-fact-note">${esc(payload.attribution_note || "")}</p>
      ${table("По сотрудникам", payload.by_employee, "employee", "Сотрудник", accountName)}
      ${table("По товарам", payload.by_product, "article", "Артикул WB", accountName)}
      ${table("По дням", payload.by_day, "date", "Дата", accountName)}`;
    if (!publish(ctx, title, markup)) return;
    bindComparison(ctx, payload);
  }

  async function render(ctx) {
    const {state, request} = ctx;
    const view = hasHistory() && state.reportView === "history" ? "history" : "summary";
    state.reportView = view;
    const history = view === "history";
    const note = document.querySelector("#sourceNote");
    const controls = () => history ? historyControls(state) : summaryControls(state);
    const accounts = state.meta?.accounts;
    if (accounts && state.reportAccount && state.reportAccount !== "all"
        && !accounts.some(account => account.id === state.reportAccount)) state.reportAccount = "";
    if (accounts && !accounts.some(account => account.id === state.reportSummaryAccount)) state.reportSummaryAccount = "all";
    ctx.params = history ? historyParams(state) : summaryParams(state);
    const query = new URLSearchParams(ctx.params);
    if (history) {
      query.set("page_size", state.reportPageSize);
      query.set("page", Math.max(1, Number(state.reportPage) || 1));
    }
    ctx.query = query.toString();
    const scopeKey = scope(state);
    let panel = document.querySelector("#reportResults");
    let screen = screens.get(panel);
    const fresh = screen?.scope !== scopeKey;
    if (fresh) {
      reasonCatalog = null;
      note.classList.remove("error");
      note.textContent = "";
      document.querySelector("#content").innerHTML = shell(view, controls());
      panel = document.querySelector("#reportResults");
      screen = {scope: scopeKey};
      screens.set(panel, screen);
      bindTabs(ctx);
    }
    ctx.screen = screen;
    ctx.panel = panel;
    const form = document.querySelector(".report-filter-panel");
    const filterKey = JSON.stringify([ctx.params.toString(), state.reportPageSize, state.comparisonReturn?.label]);
    if (form.dataset.applied && !form.querySelector("[data-comparison-back]")) {
      delete form.dataset.applied;
      form.querySelector(".report-pending").hidden = true;
      const link = form.querySelector(".report-export-button");
      if (link) {
        link.search = ctx.params.toString();
        link.removeAttribute("aria-disabled");
      }
    } else if (fresh || filterKey !== screen.filters || form.dataset.reset) {
      if (!fresh) form.outerHTML = controls();
      if (history) bindHistory(ctx); else bindSummary(ctx);
    }
    screen.filters = filterKey;
    panel.inert = Boolean(screen.markup && screen.query !== ctx.query);
    panel.setAttribute("aria-busy", "true");
    try {
      if (accounts && !accounts.length) throw Object.assign(new Error("Нет доступных кабинетов."), {status: 403});
      if (history) await renderHistory(ctx); else await renderSummary(ctx);
    } catch (error) {
      if (request !== state.request || !panel.isConnected) return;
      if (showPrevious(state, error)) return;
      note.classList.add("error");
      screen.markup = null;
      note.textContent = "Отчёты недоступны";
      panel.innerHTML = `<section class="card empty"><h2>Раздел не открылся</h2><p>${esc(error.message || "Повторите попытку")}</p><button type="button" class="report-apply" id="reportRetry">Повторить</button></section>`;
      document.querySelector("#reportRetry").addEventListener("click", () => {
        ctx.rerender();
        document.querySelector(".report-view-tabs [aria-selected=true]")?.focus();
      });
    } finally {
      if (request === state.request && panel.isConnected) {
        panel.inert = false;
        panel.removeAttribute("aria-busy");
      }
    }
  }

  function editingReport(panel) {
    return panel.contains(document.activeElement) || Boolean(panel.querySelector("[data-comparison-days][open]"));
  }

  function protectInteraction() {
    const panel = document.querySelector("#reportResults");
    return Boolean(panel && (panel.hasAttribute("aria-busy") || editingReport(panel)
      || document.querySelector(".report-filter-panel .report-pending:not([hidden])")));
  }

  return {render, historyParams, summaryParams, protectInteraction, scopeChanged, showPrevious};
})();
