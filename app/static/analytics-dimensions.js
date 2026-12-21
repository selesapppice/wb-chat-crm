"use strict";

window.WbAnalyticsDimensions = (() => {
  const productMetrics = {negative_reviews: "Негативные отзывы", reviews: "Все отзывы", return_claims: "Заявки на возврат",
    buyouts: "Подтверждённые выкупы", buyouts_returned: "Вернули из выкупленных", return_rate_pct: "Доля возвратов от выкупов",
    orders: "Загружено заказов", orders_with_claim: "Заказы с заявкой", orders_claim_pct: "Доля заказов с заявкой",
    orders_returned: "Возвращённые заказы", returned_orders_pct: "Доля возвращённых заказов", history_returns: "Возвраты по дате события",
    approved_claims: "Одобрено заявок", rejected_claims: "Отклонено заявок", operations: "Фактические операции",
    amount_kopecks: "Сумма операций", refund_amount_kopecks: "Вернули покупателям", expense_amount_kopecks: "Расходы на решение проблем", reports: "Отчёты"};
  const staffMetrics = {total: "Всего обработано", chat: "Обработано чатов", chat_participations: "Участие в чатах",
    chat_completions: "Завершено отчётов", review: "Отзывы", question: "Вопросы", covered_negative: "Перекрытый негатив"};
  const staffTypes = {chat: "Чаты", review: "Отзывы", question: "Вопросы"};
  const orderRatios = {orders_claim_pct: "orders_with_claim", returned_orders_pct: "orders_returned", return_rate_pct: "buyouts_returned"};
  const number = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});
  const money = new Intl.NumberFormat("ru-RU", {style: "currency", currency: "RUB", maximumFractionDigits: 2});
  const pageSize = 20;
  const esc = value => escapeHtml(value);
  const value = (metric, n) => n == null || !Number.isFinite(Number(n)) ? "—" :
    metric.endsWith("_kopecks") ? money.format(n / 100) : metric.endsWith("_pct") ? number.format(n) + "%" : number.format(n);
  function day(iso) {
    if (!/^\d{4}-\d{2}-\d{2}/.test(iso || "")) return "—";
    if (iso.length === 10) return iso.split("-").reverse().join(".");
    const time = new Date(iso);
    return Number.isNaN(time.valueOf()) ? "—" : time.toLocaleDateString("ru-RU",{timeZone:"Europe/Moscow"});
  }
  const options = (values, chosen) => Object.entries(values).map(([id,label]) => `<option value="${id}" ${chosen === id ? "selected" : ""}>${esc(label)}</option>`).join("");
  function settingsKey(tab) { return "wbcrm.analytics.detail." + state.analyticsAccount + "." + tab; }
  function read(tab) { return readJson(settingsKey(tab), {}); }
  function store(tab, patch) { const next = {...read(tab), ...patch}; localStorage.setItem(settingsKey(tab), JSON.stringify(next)); return next; }
  function resetPages() { for (const tab of ["products", "staff"]) store(tab, {page: 1, groupPage: 1}); }
  function table(headers, rows, caption) {
    if (!rows.length) return `<p class="an-empty">${esc(caption)}</p>`;
    return `<div class="an-table-wrap" tabindex="0" aria-label="${esc(headers.join(", "))}"><table class="source-table an-table"><thead><tr>${headers.map(h=>`<th scope="col">${esc(h)}</th>`).join("")}</tr></thead><tbody>${rows.map(cells=>`<tr>${cells.map(c=>`<td>${c}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
  }
  function pages(key, page, total, size) {
    const n = Math.ceil(total / size);
    if (n < 2) return "";
    return `<nav class="list-pages" aria-label="Страницы ${key === "page" ? "исходных записей" : "таблицы"}">
      <button type="button" data-an-page="${key}" value="${page-1}" ${page <= 1 ? "disabled" : ""}><i class="ws-glyph ws-back" aria-hidden="true"></i>Назад</button>
      <span>${page} из ${n}</span><button type="button" data-an-page="${key}" value="${page+1}" ${page >= n ? "disabled" : ""}>Далее<i class="ws-glyph ws-next" aria-hidden="true"></i></button></nav>`;
  }
  function chart(points, metric, label) {
    let rows = (points || []).filter(r => r.date && r[metric] != null && Number.isFinite(Number(r[metric]))).sort((a,b)=>a.date.localeCompare(b.date));
    if (!rows.length) return "";
    let interval = "дням";
    if (rows.length > 45) {
      const monthly = new Map();
      const numerator = orderRatios[metric];
      for (const row of rows) {
        const key = row.date.slice(0,7);
        const bucket = monthly.get(key) || {date:key, sum:0, count:0};
        if (numerator) {
          // A monthly share must be weighted by the number of orders on each day.
          bucket.sum += Number(row[numerator]);
          bucket.count += Number(metric === "return_rate_pct" ? row.buyouts : row.orders);
        } else bucket.sum += Number(row[metric]);
        monthly.set(key, bucket);
      }
      rows = Array.from(monthly.values(), ({date, sum, count}) => ({
        date, [metric]: numerator ? (count ? Math.round((metric === "return_rate_pct" ? 10000 : 1000) * sum / count) / (metric === "return_rate_pct" ? 100 : 10) : null) : sum,
      })).filter(r=>r[metric] != null);
      if (!rows.length) return "";
      interval = "месяцам";
    }
    const dateName = date => date.length === 7 ? date.slice(5) + "." + date.slice(0,4) : day(date);
    const max = Math.max(1, ...rows.map(row=>Number(row[metric])));
    return `<section class="card an-chart"><div class="an-title"><h3>${esc(label)} по ${interval}</h3></div>
      <div class="an-chart-window"><dl class="an-bars">
        ${rows.map(r=>`<div><dt><time datetime="${esc(r.date)}">${esc(dateName(r.date))}</time></dt>
          <dd><span class="an-bar-scale" aria-hidden="true"><i style="height:${Math.max(0,100*Number(r[metric])/max)}%"></i></span>
          <strong>${esc(value(metric,r[metric]))}</strong></dd></div>`).join("")}
      </dl></div></section>`;
  }
  function kpis(totals, fields, metrics) {
    return `<div class="an-kpis">${fields.map(key=>`<div><span>${esc(metrics[key])}</span><strong>${esc(value(key,totals?.[key]))}</strong></div>`).join("")}</div>`;
  }
  function trail(items) {
    return `<nav class="an-trail" aria-label="Уровень детализации">${items.map(([name,level],i) =>
      i === items.length-1 ? `<strong aria-current="page">${esc(name)}</strong>` : `<span class="an-trail-step"><button type="button" data-an-up="${level}">${esc(name)}</button><i class="ws-glyph ws-detail" aria-hidden="true"></i></span>`).join("")}</nav>`;
  }
  function metricChoice(metrics, metric) {
    return `<label class="an-choice">Показатель<select class="select" data-an-setting="metric">${options(metrics,metric)}</select></label>`;
  }
  function reasons(title, rows) {
    if (!rows?.length) return "";
    return `<section class="card"><h3>${esc(title)}</h3>${table(["Причина","Количество","Доля"], rows.map(r=>[esc(r.label || r.code || "Не указана"),esc(value("count",r.count)),esc(value("share_pct",r.share_pct))]),"")}</section>`;
  }
  function orderSummary(totals, undated, period) {
    if (totals?.orders == null) return "";
    const {orders, orders_with_claim: linked, orders_returned: returned} = totals;
    const missing = undated?.history_returns ?? undated?.history;
    const share = (count, key) => orders
      ? esc(value("orders", count)) + " из " + esc(value("orders", orders)) + " · " + esc(value(key, totals[key]))
      : "—";
    return `<div data-an-orders>
      <section class="an-order-results" data-an-buyouts>
        <h3>Выкупы за период</h3>
        <p>Только с подтверждённой датой продажи WB</p>
        <div>Выкуплено<strong>${esc(value("buyouts", totals.buyouts))}</strong></div>
        <div>Вернули на сегодня<strong>${esc(value("buyouts_returned", totals.buyouts_returned))}</strong></div>
        <div>Доля возвратов<strong>${esc(value("return_rate_pct", totals.return_rate_pct))}</strong></div>
      </section>
      <section class="an-order-results">
        <h3>Заказы за период</h3>
        <p>${orders ? "По дате оформления, только загруженные позиции" : "Нет загруженных заказов WB"}</p>
        <div>Загружено<strong>${esc(value("orders",orders))}</strong></div>
        <div>С заявкой на возврат<strong>${share(linked,"orders_claim_pct")}</strong></div>
        <div data-an-returns>Возвращено<strong>${share(returned,"returned_orders_pct")}</strong></div>
      </section>
      <div data-an-history-returns>
        <h3>Возвраты за период <strong>${esc(value("history_returns",totals.history_returns))}</strong></h3>
        <p>По дате возврата, включая заказы прошлых периодов. К показателям выше не прибавляются.</p>
        ${missing ? `<p>Без даты WB · ${esc(value("history_returns",missing))}. ${period === "all" ? "Входят в итог за всё время, на графике не показаны." : "В этот период не входят."}</p>` : ""}
      </div>
    </div>`;
  }
  function productPanel(data, prefs, ctx) {
    const metric = Object.hasOwn(productMetrics,prefs.metric) ? prefs.metric : "negative_reviews";
    const path = prefs.path || {};
    const multi = WbAnalyticsCabinets.isMultiple(ctx.accountId);
    const trailItems = [[ctx.accountId === "all" ? "Отдел КС" : WbAnalyticsCabinets.label(ctx.accountId),"root"]];
    if (multi && path.account) trailItems.push([accountName(path.account),"account"]);
    if (path.category !== undefined) trailItems.push([path.category || "Без категории","category"]);
    if (path.article !== undefined) trailItems.push([path.title || path.article || "Без артикула","article"]);
    const level = path.article !== undefined ? "leaf" : path.category !== undefined ? "article" : path.account || !multi ? "category" : "account";
    const groups = ({account:data.by_account, category:data.by_category, article:data.by_product})[level] || [];
    const groupTitle = {account:"Кабинеты",category:"Категории",article:"Товары"}[level];
    const title = {account:"Кабинет",category:"Категория",article:"Товар и артикул WB"}[level];
    const orderFields = ["buyouts", "buyouts_returned", "return_rate_pct"].includes(metric) ? ["buyouts", "buyouts_returned", "return_rate_pct"] :
      ["orders_with_claim","orders_claim_pct"].includes(metric) ? ["orders","orders_with_claim","orders_claim_pct"] :
      metric === "history_returns" ? ["history_returns","return_claims","orders_returned"] : ["orders","orders_returned","returned_orders_pct"];
    const moneyFields = ["refund_amount_kopecks","expense_amount_kopecks","amount_kopecks"];
    const columns = moneyFields.includes(metric) ? [metric, ...moneyFields.filter(k=>k !== metric)] : orderFields.includes(metric) ? [metric, ...orderFields.filter(k=>k !== metric)] :
      [metric, "negative_share_pct", "expense_share_pct"];
    const labels = {...productMetrics, negative_share_pct:"Доля негатива", expense_share_pct:"Доля суммы операций"};
    const groupPage = Math.max(1,Math.min(prefs.groupPage || 1, Math.ceil(groups.length/pageSize)));
    const groupRows = groups.slice((groupPage-1)*pageSize,groupPage*pageSize).map((r,i)=>{
      const name = level === "account" ? r.account_name || accountName(r.account_id) : level === "category" ? r.category || "Без категории" : [r.product_name,r.article].filter(Boolean).join(" · ") || "Без артикула";
      return [`<button type="button" class="an-drill" data-an-row="${i+(groupPage-1)*pageSize}"><span>${esc(name)}</span><i class="ws-glyph ws-detail" aria-hidden="true"></i></button>`, ...columns.map(k=>esc(value(k,r[k])))];
    });
    const expenses = data.expense_types || [];
    return {html:`<section class="card an-lead an-products">${trail(trailItems)}<div class="an-title"><h2>${esc(path.article !== undefined ? path.title || path.article || "Товар без артикула" : "Качество товаров и расходы")}</h2>${metricChoice(productMetrics,metric)}</div>
      ${kpis(data.totals,Array.from(new Set([metric,"refund_amount_kopecks","expense_amount_kopecks","amount_kopecks","negative_reviews","return_claims","operations"])).slice(0,4),productMetrics)}${orderSummary(data.totals,data.undated,ctx.period)}</section>
      ${groupTitle ? `<section class="card"><h3>${groupTitle}</h3>${table([title,...columns.map(k=>labels[k])],groupRows,"За выбранный период записей на этом уровне нет.")}
        ${pages("groupPage",groupPage,groups.length,pageSize)}</section>` : ""}
      <section id="seller-fg" class="card fg-products" data-fg-panel></section>
      ${chart(data.by_day,metric,productMetrics[metric])}
      ${expenses.length ? `<section class="card"><h3>Операции по видам</h3>${table(["Вид операции","Операций","Сумма"], expenses.map(x=>[esc(x.label || x.code),esc(value("count",x.count)),esc(value("amount_kopecks",x.amount_kopecks))]),"")}</section>` : ""}
      ${reasons("Причины негатива",data.negative_reasons?.primary)}${reasons("Дополнительные причины негатива",data.negative_reasons?.additional)}${reasons("Причины возврата",data.return_reasons)}`,
      drill: idx => {
        const row = groups[idx]; if (!row) return null;
        if (level === "account") return WbAnalyticsCabinets.includes(ctx.accountId,row.account_id)
          ? {path:{account:row.account_id}} : null;
        if (level === "category") return {path:{...path,category:row.category || ""}};
        return {path:{...path,article:row.article || "",title:row.product_name || ""}};
      }};
  }
  function chatCoverage(cov, selected) {
    const count = (measure, label, n = cov[measure + "_chats"]) => {
      const content = `<span>${esc(label)}</span> <strong>${esc(value("chat", n))}</strong>`;
      return `<span data-an-queue="${measure}">${content}</span>`;
    };
    const incomplete = !cov.complete;
    const percent = !incomplete && cov.unread_chats > 0 ? cov.percent : null;
    const note = incomplete
      ? `Период охвачен частично. ${cov.observed_since ? "Наблюдение по всем выбранным кабинетам с " + esc(day(cov.observed_since)) + ". " : ""}Доля не рассчитана.`
      : !cov.unread_chats ? "За период непрочитанных чатов не было." : "";
    const checks = cov.source_context;
    const gap = checks?.longest_pause_seconds;
    const warning = checks?.without_checks
      ? "В части выбранных кабинетов нет успешных проверок WB за период."
      : gap ? "В загрузке чатов WB были перерывы. Самый длинный за период — " +
        (gap < 120 ? gap + " с" : gap < 3600 ? Math.round(gap / 60) + " мин" : number.format(Math.round(gap / 360) / 10) + " ч") + "." : "";
    return `<section class="card an-coverage" data-an-coverage>
      <div class="an-title"><h3>Охват прочтения чатов</h3>${count("current","Непрочитано сейчас",cov.current_unread_chats)}</div>
      <div class="an-coverage-result">
        <strong class="an-percent" data-an-rate>${esc(value("share_pct", percent))}</strong>
        ${count("read", selected ? "Прочитано сотрудником" : "Прочитано")}
        ${count("unread", "Уникальных чатов в очереди")}
      </div>
      ${note ? `<p class="an-scope muted">${note} ${cov.baseline_chats > 0 ? count("baseline","В очереди при начале наблюдения") : ""}</p>` : ""}
      ${warning ? `<p class="an-scope" data-an-queue-note>${esc(warning)} Охват рассчитан только по очереди CRM.</p>` : ""}
      <div class="an-queue-grid">
        ${count("opening","На начало периода")}
        ${count("entered","Вошли за период")}
        ${count("repeated","Из них были на начало")}
        ${count("ending","На конец периода")}
      </div>
    </section>`;
  }
  function staffPanel(data, prefs) {
    const subgroup = prefs.kind;
    const chats = !subgroup || subgroup === "chat";
    const fields = {chat:["chat","chat_participations","chat_completions"], review:["review","covered_negative"],
      question:["question"]}[subgroup] || Object.keys(staffMetrics);
    const metrics = Object.fromEntries(fields.map(key=>[key,staffMetrics[key]]));
    const metric = Object.hasOwn(metrics,prefs.metric) ? prefs.metric : fields[0];
    const employees = data.employees || [];
    const selected = prefs.employee !== undefined && prefs.employee !== "";
    const heading = selected ? prefs.name || "Автор не установлен" : "Сотрудники";
    const back = selected ? '<nav class="an-trail" aria-label="Уровень детализации"><button type="button" data-an-up="root">Все сотрудники</button><i class="ws-glyph ws-detail" aria-hidden="true"></i></nav>' : "";
    const cov = data.coverage || {};
    const credit = subgroup ? "" : `<div data-an-chat-credit>
      <p class="an-scope">Участие в чатах — <strong>${esc(value("chat_participations",data.totals?.chat_participations))}</strong>
        · Завершено отчётов — <strong>${esc(value("chat_completions",data.totals?.chat_completions))}</strong></p>
    </div>`;
    const coverage = chats ? chatCoverage(cov, selected) : "";
    return {html:`<section class="card an-lead an-staff">${back}<div class="an-title"><h2>${esc(heading)}</h2>
      <div class="an-options"><label class="an-choice">Тип обращения<select class="select" data-an-setting="kind">${options({"":"Все обращения",...staffTypes},prefs.kind || "")}</select></label>
      ${metricChoice(metrics,metric)}</div></div>${kpis(data.totals,subgroup ? fields : ["chat","review","question","covered_negative"],staffMetrics)}${credit}</section>
      <section class="card"><h3>${selected ? "Результаты за период" : "Сотрудники за период"}</h3>
      ${table(["Сотрудник", ...Object.values(metrics), ...(chats ? ["Прочитано чатов"] : [])],employees.map((e,i)=>[selected ? esc(e.employee_name || "Автор не установлен") :
        `<button class="an-drill" type="button" data-an-row="${i}"><span>${esc(e.employee_name || "Автор не установлен")}</span><i class="ws-glyph ws-detail" aria-hidden="true"></i></button>`, ...fields.map(k=>esc(value(k,e[k]))), ...(chats ? [esc(value("read_chats",e.read_chats))] : [])]),"Обработанных обращений за период не найдено.")}</section>
      ${chart(data.timeline,metric,staffMetrics[metric])}${coverage}`,
      drill: idx=>{const e=employees[idx]; return e ? {employee:String(e.employee_id ?? 0),name:e.employee_name || "Автор не установлен"} : null;}};
  }
  async function display(main,ctx,tab) {
    const isStaff = tab === "staff";
    if (ctx.period === "shift" && (!ctx.shiftFrom || !ctx.shiftTo)) {
      main.innerHTML='<section class="card an-empty"><h2>Работа за смену</h2><p>Укажите начало и конец смены и нажмите «Применить».</p></section>';
      return;
    }
    let prefs = read(tab), generation = 0, lastQuery = "", lastResult;
    async function refresh(patch = {}) {
      prefs = store(tab,patch);
      if (!isStaff && prefs.path?.account && (!WbAnalyticsCabinets.isMultiple(ctx.accountId) ||
          !WbAnalyticsCabinets.includes(ctx.accountId,prefs.path.account))) {
        prefs = store(tab,{path:{},page:1,groupPage:1});
      }
      const current = ++generation, q = new URLSearchParams(ctx.query);
      q.set("page",1); q.set("page_size",1);
      if (isStaff) {
        if (prefs.employee !== undefined && prefs.employee !== "") q.set("employee_id",prefs.employee);
        if (prefs.kind) q.set("kind",prefs.kind);
      } else {
        const path = prefs.path || {};
        if (path.account) q.set("account_id",path.account);
        for (const key of ["category","article"]) {
          if (path[key] !== undefined) q.set(path[key] ? key : key+"_unknown",path[key] || "true");
        }
      }
      main.setAttribute("aria-busy","true");
      if (!main.childElementCount) main.innerHTML='<p class="an-empty" role="status">Загрузка показателей…</p>';
      try {
        const path = isStaff ? "/api/workspace/analytics/staff?" : "/api/analytics/products?";
        const queryKey = q.toString();
        const data = lastQuery === queryKey ? lastResult : await getJson(path+q);
        if (!ctx.isCurrent() || current !== generation) return;
        lastQuery = queryKey;
        lastResult = data;
        const panel = isStaff ? staffPanel(data,prefs) : productPanel(data,prefs,ctx);
        const active = main.contains(document.activeElement) ? document.activeElement?.dataset.anSetting : "";
        const previousFG = main.querySelector("[data-fg-panel]");
        main.innerHTML=panel.html;
        if (!isStaff) {
          const fgQuery = new URLSearchParams(q);
          for (const key of ["page", "page_size", "source_kind"]) fgQuery.delete(key);
          const fg = main.querySelector("[data-fg-panel]");
          if (previousFG?.dataset.query === fgQuery.toString()) fg.replaceWith(previousFG);
          else WbFeedbackProducts.mount(fg, ctx, fgQuery);
        }
        if (active) main.querySelector(`[data-an-setting="${CSS.escape(active)}"]`)?.focus({preventScroll:true});
        main.onchange = event => {
          const key = event.target.dataset.anSetting;
          if (key === "metric") refresh({metric:event.target.value});
          else if (key) refresh({[key]:event.target.value,groupPage:1});
        };
        main.onclick=event=>{
          const b=event.target.closest("button"); if(!b) return;
          if (b.dataset.anPage) return refresh({[b.dataset.anPage]:Number(b.value)});
          if (b.dataset.anRow !== undefined) {
            const change=panel.drill(Number(b.dataset.anRow));
            if(change) return refresh({...change,page:1,groupPage:1});
          }
          if (b.dataset.anUp) {
            if (isStaff) return refresh({employee:"",name:"",page:1});
            const path = {...prefs.path}, up=b.dataset.anUp;
            delete path.article; delete path.title;
            if (up !== "category") delete path.category;
            if (up === "root") delete path.account;
            return refresh({path,page:1,groupPage:1});
          }
        };
      } catch(ex) {
        if (ctx.isCurrent() && current === generation) WbAnalyticsWorkspace.error(main,ex);
      } finally { if (ctx.isCurrent() && current === generation) main.removeAttribute("aria-busy"); }
    }
    await refresh();
  }
  function claimReasons(rows) {
    return '<h2>Причины заявок за период</h2>' + table(["Причина обращения","Заявок","Доля заявок"],
      rows.map(x=>[esc(x.label || x.code || "Не указана"),esc(value("count",x.count)),esc(value("share_pct",x.share_pct))]),"За выбранный период причины обращений не сохранены.");
  }
  return {display, resetPages, claimReasons};
})();
