"use strict";

window.WbAnalyticsOverview = (() => {
  const sections = {
    reviews: {title: "Отзывы",
      metrics: {reviews: "Поступило отзывов", review_supplements: "Дополнений", average: "Средняя оценка", answer_pct: "С ответом, %", unanswered_pct: "Подтверждённо без ответа, %",
        review_answered: "Есть ответ", review_unanswered: "Подтверждённо без ответа",
        review_rating_only: "Только оценка без ответа", review_unknown: "Ответ не определён",
        hidden: "Временно скрыты", removed: "Удалены или сняты с публикации", rated: "С оценкой",
        stars_5: "5 звёзд", stars_4: "4 звезды", stars_3: "3 звезды", stars_2: "2 звезды", stars_1: "1 звезда"}},
    questions: {title: "Вопросы",
      metrics: {questions: "Поступило вопросов", question_answered: "С ответом", question_unanswered: "Подтверждённо без ответа", question_unknown: "Ответ не определён", question_pct: "Доля с ответом"}},
    complaints: {title: "Жалобы",
      metrics: {complaints: "Отзывов с жалобой", complaint_approved: "Одобрено", complaint_rejected: "Отклонено", complaint_pending: "На рассмотрении",
        complaint_other: "Другой статус WB", approval_pct: "Одобрено из рассмотренных"}},
    claims: {title: "Возвраты",
      metrics: {claims: "Поступило заявок", claim_approved: "Одобрено", claim_rejected: "Отклонено", claim_no_decision: "Решение не подтверждено",
        buyouts: "Подтверждённые выкупы", buyouts_returned: "Вернули из выкупленных", return_rate_pct: "Доля возвратов от выкупов",
        orders: "Загружено заказов", orders_with_claim: "Заказов со связанной заявкой", orders_claim_pct: "Доля загруженных заказов с заявкой",
        orders_returned: "Возвращённые заказы", returned_orders_pct: "Доля возвращённых заказов", history_returns: "Возвраты по дате события"}},
  };
  const percent = new Set(["answer_pct","unanswered_pct","question_pct","approval_pct","orders_claim_pct","returned_orders_pct","return_rate_pct"]);
  const orderMetrics = new Set(["orders","orders_with_claim","orders_claim_pct","orders_returned","returned_orders_pct"]);
  const buyoutMetrics = new Set(["buyouts", "buyouts_returned", "return_rate_pct"]);
  function undatedSource(metric, section) {
    if (buyoutMetrics.has(metric)) return "buyouts";
    if (orderMetrics.has(metric)) return "orders";
    if (metric === "history_returns" || metric === "review_supplements") return metric;
    return section === "complaints" ? "reviews" : section;
  }
  const returnCharts = [
    ["return_rate_pct", "buyouts_returned", "buyouts"],
    ["claims"],
    ["returned_orders_pct", "orders_returned", "orders"],
    ["history_returns"],
  ];
  const answerRates = new Set(["answer_pct", "unanswered_pct"]);
  const format = (key, n) => n == null ? (answerRates.has(key) ? "Нет данных" : "—") :
    n.toLocaleString("ru-RU") + (percent.has(key) ? " %" : key === "average" ? " ★" : "");
  const labelDate = value => value ? new Date(value + "T12:00:00Z").toLocaleDateString("ru-RU", {timeZone:"UTC"}) : "Дата не передана";
  function node(tag, className, value) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (value != null) el.textContent = value;
    return el;
  }
  function button(label, fn, className) {
    const el = node("button", className, label);
    el.type = "button";
    el.addEventListener("click", fn);
    return el;
  }
  function chart(payload, key, title, stats = null) {
    const block = node("section", "ov-chart");
    const unit = {day:"по дням", week:"по неделям", month:"по месяцам", year:"по годам"}[payload.interval];
    block.append(node("h2", "", title + " · " + unit));
    if (stats) block.append(stats);
    const points = stats ? payload.timeline : payload.timeline.filter(point => point.values[key] != null ||
      (answerRates.has(key) && point.values.reviews > 0));
    if (!points.length || (stats && !points.some(p => p.values[key] != null))) {
      block.append(node("p", "muted", "За этот период нет датированных записей для графика."));
      return block;
    }
    const plot = node("div", "ov-bars");
    const max = Math.max(...points.map(p => p.values[key] ?? 0), 1);
    for (const point of points) {
      const bar = node("span", "ov-bar");
      const value = point.values[key];
      bar.style.setProperty("--height", value == null ? "0px" : (100 * value / max) + "%");
      bar.title = labelDate(point.date) + " · " + format(key, value);
      if (stats) {
        const bin = node("span", "ov-bin");
        bin.title = bar.title;
        bin.setAttribute("role", "img");
        bin.setAttribute("aria-label", bar.title);
        bin.append(bar);
        plot.append(bin);
      } else plot.append(bar);
    }
    if (!stats) plot.setAttribute("aria-hidden", "true");
    const axis = node("div", "ov-axis");
    axis.append(node("span", "", labelDate(points[0].date)), node("span", "", labelDate(points[points.length - 1].date)));
    if (stats) {
      block.append(plot, axis);
      return block;
    }
    const details = node("details", "ov-chart-table");
    details.append(node("summary", "", "Значения по датам"));
    for (const point of points) {
      const line = node("div", "ov-line");
      line.append(node("span","",labelDate(point.date)), node("strong","",format(key,point.values[key])));
      details.append(line);
    }
    if (points.some(p => p.values[key] != null)) block.append(plot, axis);
    else block.append(node("p", "ov-note", "WB не передал достаточно данных для расчёта доли."));
    block.append(details);
    return block;
  }

  async function display(container, ctx, sectionKey = null) {
    const payload = await getJson("/api/workspace/analytics/overview?" + ctx.query);
    if (!ctx.isCurrent()) return;
    const preferenceKey = ["wbcrm", "overview", ctx.accountId, sectionKey || "all"].join(".");
    const saved = readJson(preferenceKey, {}) || {};
    let active = sectionKey || (Object.hasOwn(sections, saved.group) ? saved.group : "reviews");
    let metric = Object.hasOwn(sections[active].metrics, saved.metric) ? saved.metric : active;
    const cards = node("div", "ov-cards");
    const area = node("div", "ov-detail");
    const chats = node("section", "ov-chats");
    const counts = payload.chats;
    chats.append(node("h2", "", "Чаты покупателей"),
      node("span", "", "Обработано за период · " + format("count", counts.processed)),
      node("span", "", "Непрочитано сейчас · " + format("count", counts.current_unread_chats)),
      button("Открыть по сотрудникам", () => document.querySelector('#analyticsNavigation [data-analytics-tab="staff"]')?.click(), "ov-link"));
    if (sectionKey) container.replaceChildren(area);
    else container.replaceChildren(cards, area, chats);
    if (payload.as_of) {
      const stamp = new Date(payload.as_of);
      if (!Number.isNaN(stamp.valueOf())) container.prepend(node("p", "ov-note", "Расчёт на " +
        stamp.toLocaleString("ru-RU", {timeZone:"Europe/Moscow", dateStyle:"short", timeStyle:"short"}) + " МСК · по загруженным данным"));
    }
    if (sectionKey === "claims") {
      area.className = "ov-returns-grid";
      area.dataset.ovReturns = "";
      const v = payload.values;
      for (const [key, numerator, denominator] of returnCharts) {
        const title = sections.claims.metrics[key];
        const card = node("section", "ov-detail ov-return-card");
        card.dataset.ovReturnMetric = key;
        card.setAttribute("aria-label", title);
        const stats = node("div", "ov-return-stats");
        stats.append(node("strong", "ov-value", format(key, v[key])));
        if (denominator && v[denominator]) {
          stats.append(node("span", "", format(numerator, v[numerator]) + " из " + format(denominator, v[denominator])));
        }
        const controls = node("div", "ov-controls");
        const records = recordControls(key, controls);
        card.append(chart(payload, key, title, stats), controls, records);
        appendUndated(card, undatedSource(key, sectionKey));
        area.append(card);
      }
      return;
    }
    const tabs = {};
    for (const [key, section] of Object.entries(sections)) {
      const el = button("", () => {
        active = key;
        metric = key;
        remember();
        render();
      }, "ov-card");
      const title = key === "claims" ? "Возвраты · заявки" : section.title;
      el.append(node("span", "ov-card-title", title), node("strong", "", format(key,payload.values[key])));
      el.setAttribute("aria-label", title + " · " + format(key,payload.values[key]));
      tabs[key] = el;
      cards.append(el);
    }
    function remember() {
      localStorage.setItem(preferenceKey, JSON.stringify({group:active, metric}));
    }
    function render() {
      for (const [key, tab] of Object.entries(tabs)) tab.setAttribute("aria-pressed", String(key === active));
      const section = sections[active], picker = node("label", "ov-picker"), select = node("select");
      picker.append(node("span", "", "Показатель"), select);
      for (const [key, title] of Object.entries(section.metrics)) {
        const opt = node("option", "", title);
        opt.value = key;
        opt.selected = key === metric;
        select.append(opt);
      }
      select.addEventListener("change", () => { metric = select.value; remember(); render(); area.querySelector("select").focus(); });
      const controls = node("div", "ov-controls");
      const val = node("strong", "ov-value", format(metric, payload.values[metric]));
      controls.append(picker, val);
      const records = recordControls(metric, controls);
      area.replaceChildren(controls, records, chart(payload, metric, section.metrics[metric]));
      appendUndated(area, undatedSource(metric, active));
    }
    function appendUndated(parent, key) {
      if (ctx.period !== "all" && payload.undated[key]) {
        parent.append(node("p", "ov-note", "Без даты WB за пределами выборки · " + payload.undated[key].toLocaleString("ru-RU")));
      }
    }
    function recordControls(metric, controls) {
      let revision = 0;
      const records = node("div", "ov-records");
      const recordType = sections[active].title.toLocaleLowerCase("ru-RU");
      const toggle = button("Показать " + recordType, () => {
        const open = toggle.getAttribute("aria-expanded") !== "true";
        toggle.setAttribute("aria-expanded", String(open));
        toggle.textContent = (open ? "Скрыть " : "Показать ") + recordType;
        if (open) loadRecords(1); else { revision++; records.replaceChildren(); }
      }, "ov-action");
      toggle.setAttribute("aria-expanded", "false");
      controls.append(toggle);
      if (document.querySelector("#operationsNav")) {
        const query = new URLSearchParams(ctx.query);
        query.set("metric", metric);
        const download = node("a", "ov-action", "Скачать Excel");
        download.href = "/api/workspace/analytics/overview.xlsx?" + query;
        download.setAttribute("download", "");
        controls.append(download);
      }
      return records;
      async function loadRecords(page) {
        const seq = ++revision;
        const query = new URLSearchParams(ctx.query);
        query.set("metric", metric); query.set("page", String(page)); query.set("page_size", "12");
        records.setAttribute("aria-busy","true");
        try {
          const result = await getJson("/api/workspace/analytics/overview/records?" + query);
          if (!ctx.isCurrent() || seq !== revision) return;
          const heading = percent.has(metric) ? "Записи в числителе" : "Исходные записи";
          records.replaceChildren(node("h3", "", heading + " · " + result.total.toLocaleString("ru-RU")));
          for (const row of result.items) {
            const link = node(row.href ? "a" : "div", "ov-row");
            if (row.href) link.href = row.href;
            const name = node("span");
            name.append(node("strong", "", row.article ? "Артикул " + row.article : row.source_id),
              node("small", "", row.account + " · " + row.source_id));
            const right = node("span");
            right.append(node("strong", "", row.detail), node("small", "", labelDate(row.date)));
            link.append(name, right);
            records.append(link);
          }
          const pages = Math.ceil(result.total / result.page_size);
          if (pages > 1) {
            const nav = node("nav", "ov-pager");
            nav.setAttribute("aria-label","Страницы исходных записей");
            const prev = button("Назад", () => loadRecords(page-1), "ov-action"), next = button("Далее", () => loadRecords(page+1), "ov-action");
            prev.disabled = page <= 1; next.disabled = page >= pages;
            nav.append(prev,node("span","",page+" / "+pages),next);
            records.append(nav);
          }
        } catch (error) {
          if (ctx.isCurrent() && seq === revision) records.replaceChildren(node("p", "", error.message), button("Повторить", () => loadRecords(page), "ov-action"));
        } finally {
          if (seq === revision) records.removeAttribute("aria-busy");
        }
      }
    }
    render();
  }
  return {display};
})();
