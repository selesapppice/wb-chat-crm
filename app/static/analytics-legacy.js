"use strict";

window.WbAnalyticsLegacy = (() => {
  function reportQuery(ctx) {
    const query = new URLSearchParams({account_id:ctx.accountId});
    if (ctx.dateFrom && ctx.dateTo) { query.set("date_from",ctx.dateFrom); query.set("date_to",ctx.dateTo); }
    return query;
  }
  const negativeGroups = {all:"Поступило", handled:"Результаты за период",
    covered:"Перекрыто за период", remaining:"Из поступивших без результата"};
  const quantity = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 1});
  const numberText = n => Number.isFinite(n) ? quantity.format(n) : "—";

  function negativeSummary(totals) {
    if (!totals) return "";
    const rate = totals.all > 0 && Number.isFinite(totals.percent) ? totals.percent : null;
    return `<section class="card an-negative" data-an-negative>
      <div class="an-title"><h2>Работа с негативом</h2>
        <span class="an-negative-rate">Из поступивших перекрыто <strong data-negative-percent>${rate === null ? "—" : numberText(rate) + "%"}</strong></span>
      </div>
      <div class="an-negative-counts">${Object.entries(negativeGroups).map(([key,label]) =>
        `<button type="button" data-negative-group="${key}" aria-expanded="false">
          <span>${label}</span><strong>${numberText(totals[key])}</strong>
        </button>`).join("")}</div>
      ${rate === null ? "" : `<progress max="100" value="${Math.max(0,Math.min(100,rate))}" aria-label="Доля перекрытых отзывов по отчётам"></progress>`}
      <p class="an-scope muted">Результаты считаем по дате подтверждённой записи, включая работу со старыми отзывами. Остаток и процент — только среди поступивших за период. Каждый отзыв учитываем один раз. ${totals.undated_outcomes ? `Без подтверждённой даты результата: ${numberText(totals.undated_outcomes)}; в даты периода не включены.` : ""}</p>
      <details hidden data-negative-panel><summary data-negative-close>Скрыть записи</summary>
        <div data-negative-records role="region" aria-label="Отзывы за период" aria-live="polite"></div>
      </details>
    </section>`;
  }

  function negativeLink(href, label, path) {
    if (typeof href === "string" && href.startsWith("/")) {
      try {
        const url = new URL(href, location.origin);
        if (url.origin === location.origin && url.pathname === path) {
          return `<a href="${escapeHtml(url.pathname + url.search)}">${escapeHtml(label)}</a>`;
        }
      } catch { /* A source without a valid CRM address stays plain text. */ }
    }
    return escapeHtml(label);
  }

  function negativeList(group, data) {
    const {items, total, page, page_size: size} = data;
    const pages = Math.max(1, Math.ceil(total / size));
    function replacement(row) {
      const outcome = row.outcome_code ?? row.outcome;
      if (outcome && outcome !== "generated") return "";
      const id = row.replacement_feedback_id;
      const verified = row.replacement_verified;
      const note = row.replacement_note || (verified === true ? "Связь подтверждена" :
        verified === false && (id || outcome === "generated") ? "Связь не подтверждена" : "");
      if (!id && !note) return "";
      return `<small data-negative-replacement>
        ${id ? negativeLink(row.replacement_href, "Новый отзыв · " + id, "/workspace") : ""}
        ${note ? `<span>${escapeHtml(note)}</span>` : ""}
      </small>`;
    }
    const line = row => {
      const day = /^\d{4}-\d{2}-\d{2}$/.test(row.day || "") ? row.day.split("-").reverse().join(".") : "—";
      const outcome = row.outcome_label || "Нет отметки";
      return `<tr><td>${day}<small>${escapeHtml(accountName(row.account_id))}</small></td>
        <td>${negativeLink(row.review_href,row.feedback_id,"/workspace")}<small>Артикул WB · ${escapeHtml(row.article || "—")}</small></td>
        <td>${numberText(row.rating)} → ${numberText(row.current_rating)}<small>Порог · ${numberText(row.threshold)}</small></td>
        <td>${row.report_href ? negativeLink(row.report_href,outcome,"/") : escapeHtml(outcome)}
          ${row.outcome_label ? `<small>${row.counts_as_final ? "Учтено как перекрытие" : "Без перекрытия"}</small>` : ""}
          ${replacement(row)}</td>
        <td>${escapeHtml(row.wb_status || "Статус не передан")}</td></tr>`;
    };
    return `<h3 tabindex="-1">${negativeGroups[group]} · ${numberText(total)}</h3>
      ${items.length ? `<div class="an-table-wrap" tabindex="0" aria-label="Негативные отзывы">
        <table class="source-table an-table"><thead><tr><th>Дата и кабинет</th><th>Отзыв и товар</th>
          <th>Оценка тогда → сейчас</th><th>Отметка сотрудника</th><th>Последний статус WB</th>
        </tr></thead><tbody>${items.map(line).join("")}</tbody></table></div>` :
        '<p class="an-scope muted">В этой группе за выбранный период отзывов нет.</p>'}
      ${pages > 1 ? `<nav class="list-pages" aria-label="Страницы негативных отзывов">
        <button type="button" data-negative-page="${page-1}" ${page <= 1 ? "disabled" : ""}><i class="ws-glyph ws-back" aria-hidden="true"></i>Назад</button>
        <span>${page} из ${pages}</span>
        <button type="button" data-negative-page="${page+1}" ${page >= pages ? "disabled" : ""}>Далее<i class="ws-glyph ws-next" aria-hidden="true"></i></button>
      </nav>` : ""}`;
  }

  function bindNegativeSummary(root, ctx) {
    if (!root) return;
    const details = root.querySelector("[data-negative-panel]");
    const body = root.querySelector("[data-negative-records]");
    const buttons = root.querySelectorAll("[data-negative-group]");
    let revision = 0, group = "", page = 1;
    let download;
    const updateDownload = () => {
      if (!download) return;
      const query = new URLSearchParams(ctx.query);
      query.set("account_id", ctx.accountId);
      query.set("group", group || "covered");
      download.href = "/api/workspace/analytics/negative.xlsx?" + query;
      download.textContent = "Excel · " + negativeGroups[group || "covered"];
    };
    if (document.querySelector("#operationsNav")) {
      download = document.createElement("a");
      download.className = "button-link";
      download.setAttribute("download", "");
      root.querySelector(".an-title").append(download);
      updateDownload();
    }
    const pressed = () => buttons.forEach(b => b.setAttribute("aria-expanded",String(b.dataset.negativeGroup === group)));
    function close() {
      revision++;
      group = "";
      updateDownload();
      details.open = false;
      details.hidden = true;
      body.replaceChildren();
      pressed();
    }
    async function show(nextGroup, nextPage) {
      const token = ++revision;
      const current = () => token === revision && details.open && ctx.isCurrent();
      group = nextGroup;
      updateDownload();
      page = nextPage;
      pressed();
      details.hidden = false;
      details.open = true;
      body.textContent = "Загружаем отзывы…";
      const query = reportQuery(ctx);
      query.set("negative_group",group);
      query.set("negative_page",String(page));
      try {
        const data = await getJson("/api/report-summary?" + query);
        if (!current()) return;
        body.innerHTML = negativeList(group,data);
        if (document.activeElement === document.body) {
          body.querySelector("h3").focus({preventScroll:true});
          details.scrollIntoView({block:"start"});
        }
      } catch {
        if (current()) body.innerHTML = '<p role="alert">Не удалось загрузить отзывы.</p><button type="button" class="button-link" data-negative-retry>Повторить</button>';
      }
    }
    root.onclick = event => {
      const button = event.target.closest("button");
      if (!button) return;
      const key = button.dataset.negativeGroup;
      if (key) return group === key ? close() : show(key, 1);
      if (button.dataset.negativePage) return show(group, Number(button.dataset.negativePage));
      if (button.hasAttribute("data-negative-retry")) return show(group, page);
    };
    details.ontoggle = () => {
      if (!details.open && group) {
        root.querySelector(`[data-negative-group="${group}"]`).focus({preventScroll:true});
        close();
      }
    };
  }
  function reportLinks(scope) {
    if (!document.querySelector('[data-section="reports"]')) return "";
    const ids = scope === "all" ? ["all"] : scope.split(",").filter(id => WbAnalyticsCabinets.includes(scope,id));
    return ids.map(id => {
      const label = ids.length > 1 ? "Отчёты · " + accountName(id) : "Открыть отчёты";
      const view = document.documentElement.dataset.reportHistory === "yes" ? "history" : "summary";
      const query = new URLSearchParams({section:"reports",view,from:"analytics",account_id:id});
      return `<a class="button-link" data-analytics-report href="/workspace?${escapeHtml(query)}">${escapeHtml(label)}</a>`;
    }).join(" ");
  }
  async function display(container,ctx,tab) {
    const account=encodeURIComponent(ctx.accountId);
    if (tab === "sources" && !Object.hasOwn(WbAnalyticsWorkspace.tabs,tab)) return;
    const [payload, reports] = await Promise.all([
      tab === "reviews" ? null : getJson("/api/workspace/analytics?account_id=" + account),
      getJson("/api/report-summary?" + reportQuery(ctx)),
    ]);
    if (!ctx.isCurrent()) return;
    const trend = reports.negative_trend || [];
    const outcomes = reports.negative_outcomes || [];
    const handledNegative = outcomes.reduce((total, item) => total + item.incoming_negative, 0);
    const ratingTrend = reports.rating_trend || [];
    const maxTrend = Math.max(1, ...trend.flatMap((item) => [item.incoming, item.covered_reported]));
    const metricCards = (items) => items.map(([label, value, note]) => `<section class="card metric"><small>${escapeHtml(label)}</small><strong>${escapeHtml(value)}</strong><span>${escapeHtml(note)}</span></section>`).join("");

    if (tab === "reviews") {
      container.innerHTML = `<section class="card"><h2>Средняя оценка по неделям</h2><p class="muted">По дате публикации отзыва в WB. Показаны только сохранённые отзывы с оценкой и датой; число под столбцом — сколько отзывов попало в неделю.</p>${ratingTrend.length ? `<div class="rating-trend-chart">${ratingTrend.map((item) => `<div class="rating-trend-week" title="С ${escapeHtml(item.week_start)}: ${item.average} из 5, отзывов: ${item.count}"><strong>${escapeHtml(item.average)} ★</strong><div class="rating-trend-bar"><span style="height:${Math.round(item.average / 5 * 100)}%"></span></div><small>${escapeHtml(`${item.week_start.slice(8, 10)}.${item.week_start.slice(5, 7)}`)}</small><small>${item.count} отзывов</small></div>`).join("")}</div>` : '<p class="muted">У сохранённых отзывов пока нет даты публикации WB и оценки.</p>'}</section>`;
      return;
    }
    if (tab === "negative") {
      container.innerHTML = WbNegativeControls.thresholdPanel(ctx.accountId,state.meta.accounts) + negativeSummary(reports.negative_summary) + `<section class="card"><h2>Динамика негативных отзывов</h2><p class="muted">Фиолетовый — поступило по дате появления негатива; зелёный — результат подтверждён в истории отчёта на этой неделе, включая старые отзывы. Связь с отзывом проверена по точному ID; статус WB показан отдельно.</p>${trend.length ? `<div class="trend-chart">${trend.map((item) => `<div class="trend-week" title="С ${escapeHtml(item.week_start)}: ${item.incoming} негативных, ${item.covered_reported} отмечены в отчётах"><div class="trend-bars"><span class="trend-incoming" style="height:${Math.max(3, Math.round(item.incoming / maxTrend * 100))}%"></span><span class="trend-covered" style="height:${Math.max(0, Math.round(item.covered_reported / maxTrend * 100))}%"></span></div><strong>${item.incoming}</strong><small>${escapeHtml(`${item.week_start.slice(8, 10)}.${item.week_start.slice(5, 7)}.${item.week_start.slice(2, 4)}`)}</small></div>`).join("")}</div>` : '<p class="muted">За этот период нет отзывов с известной датой перехода в негатив.</p>'}</section><section class="card"><h2>Статусы жалоб на отзывы</h2><p class="muted">По всем сохранённым датам. Исходные статусы из сохранённых ответов кабинета WB. Статус review не означает одобрение жалобы.</p>${payload.complaint_statuses.length ? payload.complaint_statuses.map((item) => `<div class="text-row"><span>${escapeHtml(item.status_raw)}</span><strong>${item.count}</strong></div>`).join("") : '<p class="muted">Подтверждённых статусов жалоб пока нет.</p>'}</section>`;
      bindNegativeSummary(container.querySelector("[data-an-negative]"),ctx);
    container.insertAdjacentHTML("beforeend", `<section class="card" data-analytics-group="negative">
      <h2>Исходы работы с отзывами</h2>
      <p>Поступило негативных отзывов за период: <strong>${reports.reviews.negative ?? 0}</strong>.
      За период сотрудники подтвердили исход у <strong>${handledNegative}</strong> негативных отзывов, включая старые, в том числе окончательный у <strong>${reports.reviews.covered_negative_reported ?? 0}</strong>.</p>
      ${reports.unique_linked_reviews ? `<div class="an-table-wrap"><table class="source-table an-table"><thead><tr><th>Отмеченный исход</th><th>Все отзывы с исходом</th><th>Из них негатив, включая старый</th><th>Учёт перекрытия</th></tr></thead><tbody>
      ${outcomes.map((item) => `<tr><td>${escapeHtml(item.label)}</td><td>${item.reported}</td><td>${item.incoming_negative}</td><td>${item.code === "generated" ? "Подтверждено " + numberText(item.covered_count) + " из " + numberText(item.incoming_negative) : item.counts_as_final ? "Окончательный" : item.code === "temporarily_hidden" ? "Промежуточный" : "Вне перекрытия"}</td></tr>`).join("")}</tbody></table></div>` :
      '<p class="muted">За период нет завершённых отчётов с исходом и точным ID сохранённого отзыва.</p>'}
      <p class="muted">В одном кабинете каждый ID учитывается один раз по последнему подтверждённому исходу на конец периода. Дата результата берётся из истории изменений, а не из даты отчёта. Негатив определяется по порогу кабинета на дату события. Изменение рейтинга WB отслеживается отдельно.</p>
    </section>`);
    const reasons = reports.negative_reasons;
    if (reasons) {
      const card = document.createElement("section");
      card.className = "card";
      card.dataset.analyticsGroup = "negative";
      const title = document.createElement("h2");
      title.textContent = "Причины негатива";
      const summary = document.createElement("p");
      summary.className = "muted";
      summary.textContent = `Сотрудники указали причины у ${reasons.classified_reviews} из ${reports.reviews.negative} отзывов за выбранный период.`;
      card.append(title, summary);
      for (const [label, entries] of [["Основная причина", reasons.primary], ["Дополнительные причины", reasons.additional]]) {
        if (!entries.length) continue;
        const table = document.createElement("table");
        table.className = "source-table";
        const head = table.createTHead().insertRow();
        for (const heading of [label, "Отзывов"]) {
          const cell = document.createElement("th");
          cell.textContent = heading;
          head.append(cell);
        }
        const body = table.createTBody();
        for (const entry of entries) {
          const row = body.insertRow();
          row.insertCell().textContent = entry.label;
          row.insertCell().textContent = entry.count;
        }
        card.append(table);
      }
      container.append(card);
    }

      WbNegativeControls.activateThresholdPanel(container.querySelector("[data-negative-threshold]"),state.meta.accounts);
      return;
    }
    const counts=payload.counts;
    const secondaryMetrics = [
      ["Чаты", counts.chats, "Сохранены в CRM"],
      ["Непрочитанные", counts.unread_messages, "По сохранённым чатам"],
      ["Ответы продавца", counts.seller_answers_saved, "Ответ подтверждён по данным WB"],
      ["Отзывы за всё время", counts.reviews_saved, "Подтверждённые дополнения не считаются повторно"],
      ["Дополнения за всё время", counts.review_supplements, "С подтверждённой связью с исходным отзывом"],
      ["Средняя оценка за всё время", counts.average_saved_rating == null ? "—" : `${counts.average_saved_rating} ★`, "Все сохранённые оценки"],
      ["Удалены / исключены", counts.removed_explicit, "Только явный статус WB"],
      ["Старые возвраты", counts.return_history_saved, "Факты из отчёта WB"],
      ["Заказы в ленте", counts.feed_orders_saved, "Сохранены из кабинета; доступная лента WB ограничена по времени"],
      ["Возвраты в ленте", counts.feed_returns_saved, "Статусы return и returnDefective"],
      ["Доля возвратов в ленте", counts.feed_return_share_saved == null ? "—" : `${counts.feed_return_share_saved}%`, "Только среди сохранённых строк F12"],
      ["Отмены в ленте", counts.feed_cancellations_saved, "Статус cancel; не возвраты"],
      ["Заказы Analytics API", counts.official_orders_saved, "Официальная лента WB за доступный период"],
      ["Рейтинги товаров API", counts.official_item_ratings_saved, "Официальный агрегированный отчёт WB"],
      ["Товары в CRM", counts.products_saved, "Полнота данных зависит от загрузки каталога"],
      ["Вопросы", counts.questions_saved, "Сохранены в CRM"],
      ["Без ответа", counts.unanswered_questions_saved, "Отсутствие ответа подтверждено"],
      ["Ответ не определён", counts.unknown_question_answers, "Вопросы без подтверждённых сведений об ответе"],
      ["Завершённые отчёты", reports.completed, "Ручные отчёты сотрудников"],
      ["Фактические операции", reports.operation_count || 0, "Проведённые операции, отдельно от числа возвратов"],
      ["Возвраты через ЛК", reports.returns.in_lk?.count || 0, "Сохранённые фактические операции"],
      ["Возвраты вне ЛК", reports.returns.outside_lk?.count || 0, "Сохранённые фактические операции"],
      ["Частичные компенсации", reports.returns.partial_compensation?.count || 0, "Проведённые операции"],
      ...[["write_off", "Списания"], ["reverse_logistics", "Обратная логистика"], ["replacement", "Замена товара"]]
        .map(([code, label]) => {
          const entry = reports.returns[code];
          return [label, amountLabel((entry?.amount_kopecks || 0) / 100, "RUB"), `Операций за период: ${entry?.count || 0}`];
        }),
      ["Прочие расходы", reports.returns.other_expense?.count || 0, "Проведённые операции"],
      ["Сумма операций", reports.operation_count ? amountLabel(reports.operation_amount_kopecks / 100, "RUB") : "—", "Возвраты и дополнительные расходы разделены во вкладке «Финансы»"],
    ];

    const sourceNames = {feedback_internal: "Отзывы F12", questions_internal: "Вопросы F12",
      order_feed_internal: "Заказы F12", return_internal: "Возвраты F12", return_archive_internal: "Архив F12",
      chat_snapshot: "Чаты API", feedback_archive: "Архив отзывов API", feedback_links: "Связи отзывов API",
      finance_sales_auto: "Отчёт о реализации WB", finance_sales_manual: "Ограничение частоты отчёта",
      feedbacks: "Отзывы API", questions: "Вопросы API", returns: "Возвраты API", orders: "Заказы API",
      products: "Товары API", return_history: "История возвратов API", item_rating_api: "Рейтинг товаров API",
      order_feed_api: "Лента заказов API", catalog: "Каталог товаров API"};
    const sourceStates = {
      success: "успешно", running: "выполняется", unavailable: "нет доступа",
      partial: "частично", error: "ошибка", pending: "ожидает",
      manual: "отслеживается", backoff: "пауза",
    };
    const sourceRows = payload.sources.map(item => {
      const hasObservations = Number.isInteger(item.observations);
      const stateLabel = hasObservations
        ? `Сохранённых наблюдений: ${item.observations}`
        : `Состояние источника: ${sourceStates[item.status] || item.status}`;
      return `<tr><td>${escapeHtml(accountName(item.account_id))}</td>
        <td>${escapeHtml(sourceNames[item.source] || item.source)}</td>
        <td>${escapeHtml(stateLabel)}</td></tr>`;
    }).join("");
    container.innerHTML = `<section class="card"><h2>Состояние источников</h2>${payload.sources.length ? `<table class="source-table"><thead><tr><th>Кабинет</th><th>Источник</th><th>Состояние</th></tr></thead><tbody>${sourceRows}</tbody></table>` : '<p class="muted">Фоновая синхронизация пока не записала состояние источников.</p>'}</section>` + `<details class="card analytics-more"><summary>Сохранённые показатели</summary><p class="muted">Показаны только записи, уже полученные CRM. Ленты заказов WB ограничены доступным периодом и не подтверждают полноту старых покупок. Отчёты сотрудников и их операции ограничены выбранным периодом.</p><div class="metrics">${metricCards(secondaryMetrics)}</div></details>`;
    container.insertAdjacentHTML("beforeend",`<details class="card analytics-more"><summary>Отчёты, результаты и расходы по сотрудникам</summary><p class="muted">Завершённый отчёт засчитываем тому, кто вручную его завершил. Результат по отзыву учитываем по последней подтверждённой работе с ним. Расход относится к сотруднику, внесшему операцию. При отсутствии записи об исполнителе факт остаётся в группе «Автор не установлен».</p>${reports.employees.length ? `<table class="source-table"><thead><tr><th>Кабинет</th><th>Сотрудник</th><th>Отчётов</th><th>Через ЛК</th><th>Вне ЛК</th><th>Расходы</th><th>Отмеченные отзывы с ID</th></tr></thead><tbody>${reports.employees.map((item) => `<tr><td>${escapeHtml(accountName(item.account_id))}</td><td>${escapeHtml(item.name)}</td><td>${item.completed_reports}</td><td>${item.returns_in_lk}</td><td>${item.returns_outside_lk}</td><td>${item.operation_count ? escapeHtml(amountLabel(item.reported_amount_kopecks / 100, "RUB")) : "—"}<small class="metric-subline">${item.operation_count || 0} операций</small></td><td>${item.review_results_with_id}</td></tr>`).join("")}</tbody></table>` : '<p class="muted">Отчётов и операций за период пока нет.</p>'}<p class="muted">Уникальных отзывов с указанным ID и результатом по всем отчётам: ${reports.unique_linked_reviews}. Один и тот же ID отзыва в кабинете учитывается один раз.</p>${reportLinks(ctx.accountId)}</details>`);
  }
  return {display};
})();
