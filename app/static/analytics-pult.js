"use strict";

// «Общий пульт»: готовая аналитика CRM-пульта коллеги (все его кабинеты).
// Данные приходят с /api/analytics/pult; CRM ходит на сервер пульта по ключу только для чтения.
window.WbPultAnalytics = (() => {
  const groups = [
    ["Отзывы и вопросы", [["metrics","reviews","Отзывы"],["metrics","additions","Дополнения"],["metrics","questions","Вопросы"],["metrics","answered_reviews","Ответы на отзывы"],
      ["metrics","average","Средняя оценка"],["metrics","negative_percent","Негатив 1–3★"]]],
    ["Очередь сейчас", [["current","unanswered","Обращения без ответа"],["current","waiting_chats","Чаты ждут ответа"],["unique","value","Уникальные диалоги"]]],
    ["Жалобы", [["metrics","submitted","Подано"],["metrics","approved","Одобрено"],["metrics","rejected","Отклонено"],
      ["metrics","pending","На рассмотрении"],["metrics","approval_percent","Доля одобренных"]]],
    ["Возвраты", [["metrics","returns","Заявки"],["metrics","returns_resolved","Решённые"],["metrics","return_known_rub","Сумма по известным ценам"]]],
  ];
  const percent = new Set(["negative_percent","approval_percent"]);
  const cabinetColumns = [["metrics","reviews","Отзывы"],["metrics","average","Средняя"],["metrics","negative_percent","Негатив"],
    ["metrics","submitted","Жалоб подано"],["metrics","approval_percent","Одобрено"],["metrics","returns","Возвраты"],
    ["metrics","return_known_rub","Сумма возвратов"],["current","unanswered","Без ответа"],["current","waiting_chats","Чаты ждут"]];
  const prefs = "wbcrm.pult";
  const revisions = new WeakMap();
  const categories = {main:"Основные",fix:"Фикс",unknown:"Без категории"};
  const kinds = {products:"Товары",dialogs:"Диалоги",operators:"Сотрудники",returns:"Возвраты"};
  const detailIds = {products:"Артикул",dialogs:"Диалог",operators:"Сотрудник",returns:"Заявка"};
  const metricNames = Object.fromEntries(groups.flatMap(([,items]) => items.map(([,key,label]) => [key,label])));
  for (let i=1;i<=5;i++) metricNames["star_"+i]=i+"★";

  function node(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text != null) el.textContent = text;
    return el;
  }
  function format(key, value) {
    if (typeof value !== "number" || !Number.isFinite(value)) return "—";
    const n = Number(value);
    if (key === "return_known_rub") return n.toLocaleString("ru-RU", {maximumFractionDigits: 0}) + "\u00a0₽";
    if (percent.has(key)) return n.toLocaleString("ru-RU", {maximumFractionDigits: 1}) + "\u00a0%";
    if (key === "average") return n.toLocaleString("ru-RU", {maximumFractionDigits: 2}) + "\u00a0★";
    return n.toLocaleString("ru-RU", {maximumFractionDigits: 0});
  }
  const dateLabel = value => value ? value.split("-").reverse().join(".") : "";
  const today = () => new Intl.DateTimeFormat("sv-SE", {timeZone: "Europe/Moscow", year: "numeric", month: "2-digit", day: "2-digit"}).format(new Date());

  function query(ctx, choice, refresh) {
    const q = new URLSearchParams({group: choice.group, cabinet_ids: choice.cabinet, articles: choice.articles});
    if (["today","7","30","3months"].includes(ctx.period)) q.set("period",ctx.period);
    else if (ctx.period === "all" || !ctx.dateFrom || !ctx.dateTo) q.set("period", "all");
    else {
      const end = ctx.dateTo > today() ? today() : ctx.dateTo;
      if (ctx.dateFrom > end) return null;
      q.set("date_from", ctx.dateFrom); q.set("date_to", end);
    }
    if (refresh) q.set("refresh", "true");
    return q;
  }
  function value(payload, source, key, row) {
    if (source === "unique") return payload.unique_dialogs?.[key];
    return (row || payload)[source]?.[key];
  }
  function table(label, headers, rows) {
    const wrap = node("div", "pult-table-wrap");
    wrap.tabIndex = 0;
    wrap.setAttribute("role", "region");
    wrap.setAttribute("aria-label", label);
    const t = node("table", "pult-table");
    const head = node("tr");
    headers.forEach((h, i) => head.append(node("th", i ? "num" : "", h)));
    const thead = node("thead");
    thead.append(head);
    t.append(thead);
    const body = node("tbody");
    rows.forEach(cells => {
      const tr = node("tr");
      cells.forEach((c, i) => {
        const cell = node(i ? "td" : "th", i ? "num" : "", c);
        if (!i) cell.scope = "row";
        tr.append(cell);
      });
      body.append(tr);
    });
    t.append(body);
    wrap.append(t);
    return wrap;
  }
  function stars(metrics) {
    const block = node("section", "pult-stars");
    block.append(node("h2", "", "Оценки по звёздам"));
    const counts = [1,2,3,4,5].map(n => metrics["star_" + n]);
    const total = counts.every(Number.isFinite) ? counts.reduce((sum,n) => sum+n, 0) : null;
    for (const n of [5,4,3,2,1]) {
      const count = metrics["star_" + n];
      const line = node("div", "pult-star");
      const bar = node("span", "pult-star-bar");
      bar.style.setProperty("--share", total ? (100 * count / total) + "%" : "0%");
      bar.setAttribute("aria-hidden", "true");
      line.append(node("span", "", n + "★"), bar, node("strong", "", format("count", count)));
      block.append(line);
    }
    return block;
  }
  function chart(dynamics) {
    const block = node("section", "ov-chart");
    block.append(node("h2", "", "Отзывы по периодам"));
    if (!dynamics.some(d => Number.isFinite(d.metrics?.reviews))) { block.append(node("p", "muted", "За период нет данных.")); return block; }
    const plot = node("div", dynamics.length > 60 ? "ov-bars pult-bars--dense" : "ov-bars");
    const max = Math.max(...dynamics.map(d => Number(d.metrics?.reviews) || 0), 1);
    dynamics.forEach(d => {
      const bar = node("span", "ov-bar");
      bar.style.setProperty("--height", (100 * (Number(d.metrics?.reviews) || 0) / max) + "%");
      bar.title = dateLabel(d.date) + " · " + format("reviews", d.metrics?.reviews);
      plot.append(bar);
    });
    plot.setAttribute("aria-hidden", "true");
    const axis = node("div", "ov-axis");
    axis.append(node("span", "", dateLabel(dynamics[0].date)), node("span", "", dateLabel(dynamics[dynamics.length - 1].date)));
    block.append(plot, axis);
    return block;
  }

  function button(label, click) {
    const control = node("button", "ov-action", label);
    control.type = "button";
    control.onclick = click;
    return control;
  }
  function picker(label, control) {
    const box = node("label", "ov-picker");
    box.append(node("span", "", label), control);
    return box;
  }
  function options(entries, current, label) {
    const select = node("select");
    select.setAttribute("aria-label", label);
    for (const [id, text] of Object.entries(entries)) select.add(new Option(text, id));
    select.value = current;
    return select;
  }
  function cabinetFilter(catalog, choice, save) {
    const box = node("details", "pult-cabinets");
    const ids = new Set(choice.cabinet === "all" ? [] : choice.cabinet.split(","));
    const title = ids.size === 1 ? catalog.find(c => ids.has(c.code))?.name : null;
    const summary = node("summary");
    const selection = title || (ids.size ? "Выбрано " + ids.size : "Все кабинеты");
    summary.append(node("span", "", selection));
    if (title) summary.title = title;
    const form = node("form", "pult-cabinet-options");
    const list = node("fieldset");
    list.append(node("legend", "", "Кабинеты пульта"));
    const bulk = node("div", "cabinet-bulk");
    const selectAll = button("Выбрать все", () => select(true));
    const clear = button("Снять выбор", () => select(false));
    bulk.append(selectAll, clear);
    const rows = node("div", "pult-cabinet-list");
    const checks = catalog.map(row => {
      const label = node("label"), input = node("input");
      input.type = "checkbox"; input.value = row.code;
      input.checked = choice.cabinet === "all" || ids.has(row.code);
      label.append(input, row.name || row.code); rows.append(label);
      return input;
    });
    const count = node("div", "pult-cabinet-count");
    count.setAttribute("role", "status");
    const apply = button("Применить", null);
    apply.type = "submit";
    function select(checked) {
      checks.forEach(input => {input.checked = checked;});
      update();
    }
    function update() {
      const n = checks.filter(input => input.checked).length;
      selectAll.disabled = n === checks.length;
      clear.disabled = apply.disabled = !n;
      count.textContent = !checks.length ? "Нет доступных кабинетов" :
        n ? "Выбрано " + n + " из " + checks.length : "Выберите хотя бы один кабинет";
    }
    list.append(bulk, rows, count);
    list.onchange = update;
    update();
    form.onsubmit = event => {
      event.preventDefault();
      const selected = checks.filter(input => input.checked).map(input => input.value);
      if (!selected.length) return;
      box.open = false;
      save(selected.length === checks.length ? "all" : selected.sort().join(","));
    };
    form.append(list, apply); box.append(summary, form);
    box.onkeydown = event => { if (event.key === "Escape") {box.open = false; summary.focus();} };
    const field = node("div", "pult-cabinet-control");
    const label = node("span", "", "Кабинеты");
    label.id = "pultCabinetLabel";
    summary.id = "pultCabinetSelection";
    summary.setAttribute("aria-labelledby", label.id + " " + summary.id);
    field.append(label, box);
    return field;
  }
  async function get(path, excel = false) {
    const response = await fetch(path,{cache:"no-store"});
    if (!response.ok) {
      const message = {401:"Войдите в CRM повторно.",403:"Нет доступа к этой операции.",501:"Источник пока не поддерживает эту операцию."};
      throw Object.assign(new Error(message[response.status] || "Не удалось получить данные пульта."),{status:response.status});
    }
    if (!excel) return response.json();
    if (!response.headers.get("content-type")?.includes("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"))
      throw new Error("Источник не вернул файл Excel.");
    return response.blob();
  }
  function detailPanel(filters, current, denied) {
    const block = node("section","ov-detail pult-list"), control = options(kinds,"products","Вид детализации");
    const result = node("div"), notice = node("p","ov-note");
    notice.setAttribute("role","status");
    let revision = 0;
    async function load(page) {
      const id = ++revision, params = new URLSearchParams(filters);
      params.delete("refresh"); params.set("kind",control.value); params.set("page",page); params.set("size","25");
      notice.textContent = "Загружаем записи…"; result.replaceChildren();
      try {
        const data = await get("/api/analytics/pult/details?" + params);
        if (revision !== id || !current() || !block.isConnected) return;
        const items = data.items || [];
        const columns = [["id",detailIds[data.kind]],["cabinet","Кабинет"]];
        if (data.kind === "returns") columns.push(["date","Дата"],["status","Статус"]);
        const visibleMetrics = Object.keys(metricNames).filter(key => items.some(row => Object.hasOwn(row.metrics || {},key)));
        const rows = items.map(row => [...columns.map(([key]) => row[key] ?? "—"),
          ...visibleMetrics.map(key => format(key,row.metrics?.[key]))]);
        notice.textContent = Number.isInteger(data.total) ? "Записей: " + data.total : "";
        if (items.length) result.append(table("Детализация · " + kinds[control.value],
          [...columns.map(([,label]) => label),...visibleMetrics.map(key => metricNames[key])],rows));
        else result.append(node("p","ov-note","Для выбранных условий записей нет."));
        const previous = button("Назад",() => load(page-1)), next = button("Далее",() => load(page+1));
        previous.disabled = page <= 1; next.disabled = !Number.isInteger(data.total) || page * data.size >= data.total;
        const nav = node("nav","pult-pages"); nav.setAttribute("aria-label","Страницы детализации");
        nav.append(previous,node("span","","Страница " + page),next); result.append(nav);
      } catch (error) {
        if (revision !== id || !current() || !block.isConnected) return;
        if ([401,403].includes(error.status)) return denied(error);
        notice.textContent = error.message || "Не удалось загрузить записи.";
        result.append(button("Повторить",() => load(page)));
      }
    }
    block.append(node("h2","","Детализация"),picker("Вид",control),button("Показать записи",() => load(1)),notice,result);
    control.onchange = () => load(1);
    return block;
  }
  async function display(container, ctx, refresh = false) {
    const version = (revisions.get(container) || 0) + 1;
    revisions.set(container,version);
    const current = () => ctx.isCurrent() && revisions.get(container) === version && container.isConnected;
    const choice = {group:"day",cabinet:"all",articles:"main",...readJson(prefs,{})};
    if (!["day","week","month"].includes(choice.group)) choice.group = "day";
    if (!/^(all|[a-z0-9_]{1,40}(,[a-z0-9_]{1,40})*)$/.test(choice.cabinet)) choice.cabinet = "all";
    if (!Object.hasOwn(categories,choice.articles)) choice.articles = "main";
    // Keep the date control mounted while loading, including empty and failed periods.
    const head = node("div", "pult-head");
    const fields = node("div", "ov-controls pult-fields");
    const results = node("div", "an-view");
    if (ctx.periodForm) fields.append(ctx.periodForm);
    head.append(fields);
    results.append(node("p", "an-empty", "Загрузка данных…"));
    results.firstChild.setAttribute("role", "status");
    container.replaceChildren(head, results);
    const q = query(ctx, choice, refresh);
    if (!q) {
      results.replaceChildren(node("section", "card an-empty", "Выбранный период ещё не наступил."));
      return;
    }
    function denied(error) {
      if (!current()) return;
      if (!ctx.periodForm) head.remove();
      else for (const control of [...fields.children]) if (control !== ctx.periodForm) control.remove();
      head.querySelector(".ov-note")?.remove();
      WbAnalyticsWorkspace.error(results,error);
    }
    let status, payload;
    try {
      status = await get("/api/analytics/pult/status");
      if (!current()) return;
      if (!status.permissions?.view) return denied(new Error("Нет права на просмотр общего пульта."));
      if (!status.configured) {
        const card = node("section", "card an-empty");
        card.append(node("h2", "", "Общий пульт не подключён"),
          node("p", "", "Подключение источника настраивает администратор CRM."));
        results.replaceChildren(card);
        return;
      }
      payload = await get("/api/analytics/pult?" + q);
    } catch (error) {
      return denied(error);
    }
    if (!current()) return;
    const actions = node("div", "pult-actions");
    const group = options({day:"По дням",week:"По неделям",month:"По месяцам"},choice.group,"Группировка");
    const articles = options(categories,choice.articles,"Категория артикулов");
    const save = (cabinet = choice.cabinet) => {
      localStorage.setItem(prefs, JSON.stringify({cabinet,group:group.value,articles:articles.value}));
      reload(false);
    };
    group.onchange = () => save(); articles.onchange = () => save();
    const refreshButton = button("Обновить отчёт",() => reload(true));
    refreshButton.hidden = document.documentElement.dataset.readOnly === "yes";
    fields.prepend(cabinetFilter(payload.catalog || [],choice,save));
    fields.append(picker("Группировка",group),picker("Артикулы",articles));
    actions.append(refreshButton);

    const [[feedbackTitle, feedbackItems], ...activityGroups] = groups;
    const reviewGroup = node("section", "ov-detail pult-group");
    const cards = node("div", "ov-cards");
    for (const [source, key, label] of feedbackItems) {
      const card = node("div", "ov-card pult-card");
      card.append(node("span", "ov-card-title", label), node("strong", "", format(key, value(payload, source, key))));
      cards.append(card);
    }
    reviewGroup.append(node("h2", "", feedbackTitle), cards, stars(payload.metrics || {}));

    const summary = node("div", "ov-detail pult-summary");
    const columns = node("div", "pult-summary-groups");
    for (const [title, items] of activityGroups) {
      const section = node("section");
      const list = node("dl");
      for (const [source, key, label] of items) {
        const row = node("div");
        const amount = value(payload, source, key);
        const result = node("dd", "", format(key, amount));
        if (source === "unique" && Number.isFinite(amount) && payload.unique_dialogs?.exact_for_selected === false) {
          const from = dateLabel(payload.unique_dialogs.available_from);
          const to = dateLabel(payload.unique_dialogs.available_to);
          const range = from && to ? (from === to ? from : from + " – " + to)
            : from ? "с " + from : to ? "по " + to : "За часть периода";
          const note = node("small", "pult-dialog-range", range);
          if (from && to) note.title = "Точный период для уникальных диалогов: " + range;
          result.append(node("br"), note);
        }
        row.append(node("dt", "", label), result);
        list.append(row);
      }
      section.append(node("h2", "", title), list);
      columns.append(section);
    }
    summary.append(columns);

    const byCabinet = node("section", "ov-detail pult-by-cabinet");
    byCabinet.append(node("h2", "", "По кабинетам"), table("Показатели по кабинетам", ["Кабинет", ...cabinetColumns.map(c => c[2])],
      (payload.cabinets || []).map(row => [row.name || row.code, ...cabinetColumns.map(([s, k]) => format(k, row[s]?.[k]))])));
    const dynamics = payload.dynamics || [];
    const dyn = node("section", "ov-detail pult-dynamics");
    dyn.append(chart(dynamics));
    const caps = payload.capabilities || status.capabilities || {};
    const exportStatus = node("p","ov-note");
    exportStatus.setAttribute("role","status");
    const excel = button("Скачать Excel", async () => {
      excel.disabled = true;
      exportStatus.textContent = "Готовим файл…";
      try {
        const query = new URLSearchParams(q); query.delete("refresh");
        const file = await get("/api/analytics/pult/export.xlsx?" + query,true);
        if (!current()) return;
        const href = URL.createObjectURL(file), link = node("a");
        link.href = href; link.download = "Аналитика пульта.xlsx";
        container.append(link); link.click(); link.remove();
        window.setTimeout(() => URL.revokeObjectURL(href),30000);
        exportStatus.textContent = "Файл готов.";
      } catch (error) {
        if (!current()) return;
        if ([401,403].includes(error.status)) return denied(error);
        exportStatus.textContent = error.message || "Не удалось получить Excel.";
      } finally { excel.disabled = false; }
    });
    const canExport = Boolean(status.permissions.export && caps.excel);
    if (canExport) actions.append(excel);
    if (!refreshButton.hidden || canExport) fields.append(actions);
    if (canExport) head.append(exportStatus);
    results.replaceChildren(reviewGroup, summary, byCabinet, dyn);
    if (caps.details) results.append(detailPanel(q,current,denied));

    function reload(force) {
      container.setAttribute("aria-busy", "true");
      const request = display(container,ctx,force), loadingVersion = revisions.get(container);
      request.catch(error => { if (ctx.isCurrent() && revisions.get(container) === loadingVersion) WbAnalyticsWorkspace.error(container,error); })
        .finally(() => { if (revisions.get(container) === loadingVersion) container.removeAttribute("aria-busy"); });
    }
  }
  return {display};
})();
