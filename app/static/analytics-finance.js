"use strict";

window.WbFinance = (() => {
  const groups = {
    all: "Все операции", returns: "Вернули покупателям", expenses: "Расходы на решение проблем",
    duplicates: "Возможные дубли", unmatched: "Возвраты в ЛК без связи с заявкой",
    undated: "Операции без даты", claims_without_payment: "Заявки без выплаты в CRM",
    wb_history: "Возвраты по отчёту WB",
    wb_sales: "Возвраты в отчёте о реализации WB",
  };
  const notes = {
    duplicates: "Похожие операции требуют проверки. Все они пока включены в сумму.",
    unmatched: "У возврата через ЛК нет подтверждённой связи с заявкой по её точному номеру.",
    undated: "Здесь показаны операции без даты за всё время. В итогах за конкретные даты они не учитываются.",
    claims_without_payment: "Показаны заявки по дате создания в WB. Если в CRM нет связанной операции, выплата всё равно могла состояться.",
    wb_history: "Суммы из истории WB к операциям сотрудников не прибавляются.",
    wb_sales: "Это операции из отчёта о реализации WB, а не подтверждённые выплаты покупателям. Их суммы не прибавляются к операциям сотрудников.",
  };
  const esc = text => escapeHtml(text);
  const prices = new Intl.NumberFormat("ru-RU", {style:"currency", currency:"RUB", maximumFractionDigits:2});
  const integers = new Intl.NumberFormat("ru-RU");
  const count = n => Number.isFinite(n) ? integers.format(n) : "—";
  const money = n => Number.isFinite(n) ? prices.format(n / 100) : "—";
  const wbMoney = (amount, currency) => amount != null && /^[A-Z]{3}$/.test(currency || "") && Number.isFinite(Number(amount))
    ? new Intl.NumberFormat("ru-RU", {style:"currency", currency}).format(Number(amount)) : "Сумма не подтверждена";
  const day = iso => /^\d{4}-\d{2}-\d{2}$/.test(iso || "") ? iso.split("-").reverse().join(".") : "Без даты";

  function link(path, label) {
    if (typeof path === "string" && path.startsWith("/")) {
      try {
        const url = new URL(path, location.origin);
        if (url.origin === location.origin && ["/", "/workspace"].includes(url.pathname))
          return `<a href="${esc(url.pathname + url.search + url.hash)}">${esc(label)}</a>`;
      } catch { /* Keep the label if the local record has no usable link. */ }
    }
    return esc(label);
  }

  function summary(t, selected) {
    const empty = t.count === 0;
    const metric = (key, label, sum, caption) => `<button type="button" data-fin-group="${key}" aria-pressed="${selected.group === key && !selected.type}">
      <span>${label}</span><strong>${empty ? "—" : money(sum)}</strong>${empty ? "" : `<small>${caption}</small>`}</button>`;
    return `<section class="card fin-summary">
      <div class="fin-head"><h2>Возвраты и расходы</h2>
      <form data-fin-filter>
        <label>Артикул WB<input name="article" data-fin-article maxlength="80" class="select" placeholder="Все товары" value="${esc(selected.article)}"></label>
        <button type="submit" class="fin-apply">Применить</button>
        ${selected.article || selected.account ? '<button type="button" data-fin-reset>Сбросить</button>' : ""}
      </form></div>
      ${selected.account ? `<p class="fin-cabinet">Кабинет · ${esc(accountName(selected.account))}</p>` : ""}
      <div class="fin-metrics">
        ${metric("returns",groups.returns,t.return_amount_kopecks,"Возвратов · " + count(t.return_count) + " · В среднем " + money(t.return_average_kopecks))}
        ${metric("expenses",groups.expenses,t.expense_amount_kopecks,"Операций · " + count(t.expense_count))}
        ${metric("all",groups.all,t.amount_kopecks,"Операций · " + count(t.count))}
      </div>
      <p class="fin-note">${empty ? "Сотрудники ещё не внесли операции за период." : "В возвраты входят выплаты через личный кабинет WB и вне его. Частичные компенсации учитываются отдельно в расходах на решение проблем."}</p>
      ${selected.group !== "all" || selected.type ? '<p class="fin-note">Выбранный вид записей фильтрует список ниже. Сводка показывает все операции по кабинету, периоду и артикулу.</p>' : ""}
      <button type="button" class="fin-source" data-fin-group="wb_history" aria-pressed="${selected.group === "wb_history"}">
        <span><b>${groups.wb_history}</b><small>${notes.wb_history}</small></span>
        <strong>${count(t.wb_history_count)}</strong><i class="ws-glyph ws-down" aria-hidden="true"></i>
      </button>
      <button type="button" class="fin-source" data-fin-group="wb_sales" aria-pressed="${selected.group === "wb_sales"}">
        <span><b>${groups.wb_sales}</b><small>${notes.wb_sales}</small></span>
        <strong>${count(t.wb_sales_count)}</strong><i class="ws-glyph ws-down" aria-hidden="true"></i>
      </button>
      ${t.wb_sales_amounts?.length ? `<p class="fin-note">По отчёту о реализации WB: ${t.wb_sales_amounts.map(x => wbMoney(x.amount,x.currency)).join(" · ")}${t.wb_sales_amount_unknown_count ? ` · ${count(t.wb_sales_amount_unknown_count)} без суммы или валюты` : ""}. Эти суммы отдельно от выплат покупателям.</p>` : ""}
    </section>`;
  }

  function channels(rows, total, selected) {
    return `<section class="card"><h3>По видам операций</h3>
      <div class="fin-split">${rows.map(row => {
        const share = total > 0 ? Math.max(0, Math.min(100, row.amount_kopecks / total * 100)) : 0;
        return `<button type="button" data-fin-type="${esc(row.code)}" aria-pressed="${selected.type === row.code}">
          <span>${esc(row.label)} <small>· ${count(row.count)}</small></span><strong>${money(row.amount_kopecks)}</strong>
          <span class="fin-track" aria-hidden="true"><i style="width:${share}%"></i></span>
        </button>`;
      }).join("") || '<p class="fin-note">За период нет операций.</p>'}</div></section>`;
  }

  function products(rows) {
    return `<section class="card"><h3>По товарам</h3>
      ${rows.length ? `<div class="fin-products" tabindex="0" aria-label="Возвраты и расходы по товарам">
        ${rows.map((row, i) => {
          const tag = row.article ? "button" : "div";
          const header = row.name || (row.article ? "Артикул " + row.article : "Товар не указан");
          return `<${tag}${row.article ? ` type="button" data-fin-product="${i}"` : ""}>
            <span class="fin-title"><b>${esc(header)}</b><small>${esc(accountName(row.account_id))}${row.name && row.article ? " · " + esc(row.article) : ""}${row.name_source === "chat" ? " · Название из чата" : ""}</small></span>
            <span class="fin-return"><small>Возвраты · ${count(row.return_count)}</small><strong>${row.count === 0 ? "—" : money(row.return_amount_kopecks)}</strong></span>
            <span class="fin-expense"><small>Расходы · ${count(row.expense_count)}</small><strong>${row.count === 0 ? "—" : money(row.expense_amount_kopecks)}</strong></span>
            <small class="fin-product-history">Возвраты по отчёту WB · ${count(row.wb_history_count)}</small>
          </${tag}>`;
        }).join("")}
      </div>` : '<p class="fin-note">За период нет записей по товарам.</p>'}
    </section>`;
  }

  function checks(t, selected) {
    const entries = [["duplicates",t.duplicate_count],["unmatched",t.unmatched_count],
      ["undated",t.undated_count],["claims_without_payment",t.claims_without_payment]];
    return `<section class="card"><h3>Что проверить</h3><div class="fin-checks">
      ${entries.map(([key,n]) => `<button type="button" data-fin-group="${key}" aria-pressed="${selected.group === key}">
        <span>${groups[key]}</span><strong>${count(n)}</strong>
      </button>`).join("")}</div>
      <p class="fin-note">Дубли остаются в сумме до проверки. Заявки сопоставляем по точному номеру. Отсутствие записи в CRM не исключает выплату.</p>
    </section>`;
  }

  function issues(row) {
    const related = Array.isArray(row.related_ids) ? row.related_ids.filter(Number.isInteger) : [];
    if (!row.issues?.length && !related.length) return "";
    return `<div class="fin-issues">
      ${(row.issues || []).map(s=>`<span>${esc(s)}</span>`).join("")}
      ${related.length ? `<span>Связанные операции · ${related.map(id=>"№ " + id).join(", ")}</span>` : ""}
    </div>`;
  }

  function record(row, group) {
    const request = row.request_number ? "Заявка № " + row.request_number : "Заявка WB";
    if (group === "wb_sales") return `<li>
      <div><strong>Возврат по реализации WB · ${esc(row.rrd_id || "—")}</strong><small>${day(row.day)} · ${esc(accountName(row.account_id))}</small><small>${row.report_id ? `Отчёт № ${esc(row.report_id)}` : "Номер отчёта уточняется"}</small></div>
      <div>Артикул WB · ${esc(row.article || "—")}</div><strong class="fin-money">${esc(wbMoney(row.amount,row.currency))}</strong>
      ${row.href ? `<div class="fin-refs">${link(row.href,"Открыть чат")}</div>` : ""}
    </li>`;
    if (group === "wb_history") return `<li>
      <div><strong>Возврат WB · ${esc(row.sale_id || "—")}</strong><small>${day(row.day)} · ${esc(accountName(row.account_id))}</small></div>
      <div>Артикул WB · ${esc(row.article || "—")}</div>
      <div class="fin-refs">
        ${row.href ? link(row.href,"Открыть чат") : ""}
        ${row.request_number || row.claim_href ? link(row.claim_href,request) : ""}
      </div>${issues(row)}
    </li>`;
    const claimsOnly = group === "claims_without_payment";
    const heading = claimsOnly ? link(row.href || row.claim_href,request)
      : link(row.href, row.operation_id == null ? "Открыть отчёт" : "Операция № " + row.operation_id);
    const history = row.history_count > 1 ? "В истории WB несколько возвратов по заказу"
      : row.history_count > 0 ? "WB подтвердил возврат по заказу" : "";
    return `<li>
      <div><strong>${heading}</strong><small>${day(row.day)} · ${esc(accountName(row.account_id))}</small></div>
      <div>${esc(row.type_label || (claimsOnly ? "Заявка на возврат" : "Операция"))}
        <small>Артикул WB · ${esc(row.article || "—")}</small></div>
      ${claimsOnly ? "" : `<div class="fin-refs">
        ${row.report_id ? link(row.href,"Отчёт № " + row.report_id) : ""}
        ${row.request_number || row.claim_href ? link(row.claim_href,request) : ""}
      </div><strong class="fin-money">${money(row.amount_kopecks)}</strong>`}
      ${history ? `<small class="fin-history">${history} · Сумма из истории не прибавляется</small>` : ""}
      ${issues(row)}
    </li>`;
  }

  function records(data, selected, query) {
    const group = selected.group;
    const listClass = group === "claims_without_payment" ? "fin-claims" : ["wb_history","wb_sales"].includes(group) ? "fin-wb-history" : "";
    const pages = Math.max(1, Math.ceil(data.total / data.page_size));
    const type = data.channels.find(r=>r.code === selected.type)?.label;
    const excel = new URLSearchParams(query);
    excel.delete("page");
    excel.delete("page_size");
    return `<section class="card fin-records" data-fin-records>
      <div class="fin-head"><h3 tabindex="-1">${esc(type || groups[group])} · ${count(data.total)}</h3>
      <div class="fin-actions">
        ${group !== "all" || selected.type ? '<button type="button" data-fin-all>Все операции</button>' : ""}
        ${document.querySelector("#operationsNav") ? `<a data-fin-export download href="/api/analytics/finance.xlsx?${esc(excel)}">Скачать Excel</a>` : ""}
      </div></div>
      ${notes[group] ? `<p class="fin-note">${notes[group]}</p>` : ""}
      ${data.items.length ? `<ul class="${listClass}">${data.items.map(r=>record(r,group)).join("")}</ul>`
        : '<p class="an-empty">По выбранным условиям записей нет.</p>'}
      ${pages > 1 ? `<nav class="list-pages" aria-label="Страницы финансовых записей">
        <button type="button" data-fin-page="${data.page - 1}" ${data.page === 1 ? "disabled" : ""}><i class="ws-glyph ws-back" aria-hidden="true"></i>Назад</button>
        <span>${data.page} из ${pages}</span><button type="button" data-fin-page="${data.page + 1}" ${data.page >= pages ? "disabled" : ""}>Далее<i class="ws-glyph ws-next" aria-hidden="true"></i></button>
      </nav>` : ""}
    </section>`;
  }

  async function display(container,ctx) {
    const scope = document.documentElement.dataset;
    const multi = WbAnalyticsCabinets.isMultiple(ctx.accountId);
    const key = ["wbcrm.finance",scope.crmUserScope,scope.restoreEpoch,ctx.accountId].join(".");
    const initial = {group:"all",type:"",article:"",account:"",page:1};
    let selected = {...initial}, revision = 0;
    try {
      const previous = JSON.parse(sessionStorage.getItem(key));
      if (previous && Object.hasOwn(groups, previous.group)) {
        selected = {...initial,...previous};
        if (previous.range !== String(ctx.query)) selected.page = 1;
        if (!multi || !WbAnalyticsCabinets.includes(ctx.accountId,selected.account)) selected.account = "";
      }
    } catch { /* Storage can be unavailable in private windows. */ }

    async function refresh(change, focus = "") {
      const current = ++revision;
      const next = {...selected, page:1, ...change};
      const query = new URLSearchParams(ctx.query);
      if (next.account) query.set("account_id",next.account);
      if (next.article) query.set("article",next.article);
      if (next.type) query.set("operation_type",next.type);
      query.set("group",next.group);
      query.set("page",next.page);
      query.set("page_size","20");
      const active = () => current === revision && ctx.isCurrent();
      container.setAttribute("aria-busy","true");
      try {
        const request = new URLSearchParams(query);
        const saleId = new URL(location.href).searchParams.get("sale_id");
        if (saleId && !multi) request.set("sale_id", saleId);
        const data = await getJson("/api/analytics/finance?" + request);
        if (!active()) return;
        selected = {...next,page:data.page,range:String(ctx.query)};
        try { sessionStorage.setItem(key,JSON.stringify(selected)); } catch { /* In-memory filters still work. */ }
        container.innerHTML = `<div data-finance>
          ${request.has("sale_id") ? `<section class="card fin-records" data-fin-focus>
            <div class="fin-head"><h3>Возврат из аналитики</h3><button type="button" data-fin-dismiss>Закрыть</button></div>
            ${data.focused_return ? `<ul class="fin-wb-history">${record(data.focused_return,"wb_history")}</ul>
            <p class="fin-note">Запись открыта по ссылке. Фильтры ниже действуют на сводку. В суммы выплат эта запись не входит.</p>` :
            '<p class="fin-note">Запись в этом кабинете не найдена.</p>'}
          </section>` : ""}
          ${summary(data.totals,selected)}
          ${data.totals.count === 0 ? products(data.products) : `<div class="fin-slices">${channels(data.channels,data.totals.amount_kopecks,selected)}${products(data.products)}</div>`}
          ${checks(data.totals,selected)}
          ${records(data,selected,query)}
        </div>`;
        const form = container.querySelector("[data-fin-filter]");
        const article = form.elements.article;
        const download = container.querySelector("[data-fin-export]");
        const dirty = () => article.value.trim() !== selected.article;
        form.oninput = () => {
          if (download) download.setAttribute("aria-disabled",String(dirty()));
        };
        form.onsubmit = event => {
          event.preventDefault();
          refresh({...initial,article:article.value.trim(),account:selected.account},"summary");
        };
        container.onclick = event => {
          const exportLink = event.target.closest("[data-fin-export]");
          if (exportLink && (dirty() || container.getAttribute("aria-busy") === "true")) {
            event.preventDefault();
            if (dirty()) article.focus();
            return;
          }
          const b = event.target.closest("button");
          if (!b || b.disabled || b.type === "submit") return;
          const d = b.dataset;
          if (d.finDismiss !== undefined) {
            const url = new URL(location.href);
            url.searchParams.delete("sale_id");
            history.replaceState(history.state,"",url);
            b.closest("[data-fin-focus]").remove();
            return;
          }
          if (d.finReset !== undefined) return refresh(initial,"summary");
          if (d.finProduct !== undefined) {
            const row = data.products[Number(d.finProduct)];
            if (!row || !WbAnalyticsCabinets.includes(ctx.accountId,row.account_id)) return;
            const history = row.wb_history_count > 0 && (row.count === 0 || selected.group === "wb_history");
            return refresh({...initial,article:String(row.article),account:multi ? row.account_id : "",
              group:history ? "wb_history" : "all"},history ? "records" : "summary");
          }
          if (d.finPage) return refresh({page:Number(d.finPage)},"records");
          if (d.finGroup || d.finAll !== undefined || d.finType) {
            return refresh({group:d.finGroup || "all",type:d.finType || ""},"records");
          }
        };
        if (focus) {
          const target = focus === "records" ? container.querySelector("[data-fin-records] h3") : article;
          target.focus({preventScroll:true});
          target.closest("section").scrollIntoView({block:"start"});
        }
      } catch {
        if (!active()) return;
        container.onclick = null;
        container.innerHTML = '<section class="card an-empty" role="alert">Финансовые данные не загрузились. <button class="button-link" type="button">Повторить</button> <button class="button-link" type="button" data-fin-reset>Сбросить фильтры</button></section>';
        container.querySelector("button").onclick = () => refresh(change,focus);
        container.querySelector("[data-fin-reset]").onclick = () => refresh(initial);
      } finally {
        if (active()) container.removeAttribute("aria-busy");
      }
    }
    await refresh({page:selected.page});
  }
  return {display};
})();
