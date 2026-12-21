"use strict";

window.WbFeedbackProducts = (function feedbackProducts(){
  const esc = value => escapeHtml(value);
  const number = new Intl.NumberFormat("ru-RU");
  const count = v => Number.isInteger(v) ? number.format(v) : "—";
  const columns = [
    "Название товара",
    "ИП",
    "Артикул",
    "Рейтинг на клиентском сайте",
    "Количество отзывов на клиентском сайте",
    "Всего уникальных отзывов в Seller за всё время",
    "Отзывы, учтённые в рейтинге за всё время",
    "Рейтинг карточки по аналитике WB",
    "Количество отзывов покупателей, учтённых в рейтинге за последние 365 дней",
    "Дата обновления",
    "Остаток на складах WB",
    "Остаток на складах продавца"
  ];
  const rating = v => Number.isFinite(v) ? number.format(v) : "—";
  const timestamp = new Intl.DateTimeFormat("ru-RU", {
    timeZone:"Europe/Moscow", year:"numeric", month:"2-digit", day:"2-digit", hour:"2-digit", minute:"2-digit"
  });
  function updatedLabel(value) {
    if (!value) return "—";
    if (/^\d{4}-\d\d-\d\d$/.test(value)) return fgDayLabel(value);
    const date = new Date(value);
    return Number.isNaN(date.valueOf()) ? "—" : timestamp.format(date).replace(",", "");
  }
  let returning = location.hash === "#seller-fg" || Boolean(history.state?.fgCabinet);

  function stars(distribution, title) {
    if (!Array.isArray(distribution) || distribution.length !== 5) return `<p class="fg-trend-note">${esc(title)} · распределение не сохранено.</p>`;
    const n = distribution.reduce((sum, v) => sum + v, 0);
    const average = n ? new Intl.NumberFormat("ru-RU", {minimumFractionDigits:2, maximumFractionDigits:2})
      .format(distribution.reduce((sum, v, i) => sum + v * (i + 1), 0) / n) : "—";
    const bars = distribution.map((v, i) => `<div class="fg-stars-row"><span>${i+1} ★</span><meter min="0" max="${Math.max(n,1)}" value="${v}" aria-label="${i+1} звёзд"></meter><b>${count(v)}</b></div>`).reverse().join("");
    return `<section class="fg-stars"><h4>${esc(title)}</h4><p>Средняя оценка · <strong>${average}</strong> · оценок ${count(n)}</p>${bars}</section>`;
  }

  function pager(page, more, action, label) {
    if (page <= 1 && !more) return "";
    return `<nav class="list-pages" aria-label="${label}"><button type="button" ${action}="${page-1}" ${page<=1?"disabled":""}><i class="ws-glyph ws-back" aria-hidden="true"></i>Назад</button>
      <span>Страница ${page}</span><button type="button" ${action}="${page+1}" ${more?"":"disabled"}>Далее<i class="ws-glyph ws-next" aria-hidden="true"></i></button></nav>`;
  }

  function sourceHref(row, ctx) {
    if (!row.feedback_id || !row.href) return "";
    const url = new URL(row.href, location.origin);
    if (url.origin !== location.origin || url.pathname !== "/workspace" || url.searchParams.get("section") !== "reviews"
      || url.searchParams.get("account_id") !== row.account_id || url.searchParams.get("feedback_id") !== row.feedback_id) return "";
    url.hash = new URLSearchParams({from_fg:ctx.accountId, cabinet:state.activeCabinet});
    return url.pathname + url.search + url.hash;
  }

  function moscowDay(value) {
    if (!value) return "Дата не передана";
    if (/^\d{4}-\d\d-\d\d$/.test(value)) return fgDayLabel(value);
    const time = new Date(/[zZ]|[+-]\d\d:\d\d$/.test(value) ? value : value + "Z");
    return Number.isNaN(time.valueOf()) ? "Дата не передана" : time.toLocaleDateString("ru-RU", {timeZone:"Europe/Moscow"});
  }

  function mount(host, ctx, base) {
    const signature = base.toString();
    host.dataset.query = signature;
    const storeKey = "wbcrm.analytics.fg." + ctx.accountId;
    const prev = readJson(storeKey, {});
    let view = {...prev, ...(prev.signature === signature ? {} : {page:1,category:"",expanded:null}), signature};
    let serial = 0, records = [], inputTimer;
    const current = request => request === serial && host.isConnected && ctx.isCurrent();
    const save = patch => { view = {...view, ...patch}; localStorage.setItem(storeKey, JSON.stringify(view)); };
    const lockedCategory = base.has("category") || base.has("category_unknown");
    host.innerHTML = `<h2>Отзывы и рейтинг товаров</h2>
      <div class="fg-filter-row"><label>Категория<select class="select" data-fg-category ${lockedCategory?"disabled":""}></select></label>
        <label>Товар или артикул<input class="search" type="search" data-fg-search maxlength="120" placeholder="Название или артикул WB"></label></div>
      <div data-fg-results></div>`;
    const category = host.querySelector("[data-fg-category]"), search = host.querySelector("[data-fg-search]");
    const results = host.querySelector("[data-fg-results]");
    search.value = view.q || "";

    function categories(choices) {
      category.replaceChildren(new Option("Все категории",""));
      for (const opt of choices || []) category.add(new Option(opt || "Без категории", opt == null ? "unknown" : "value:" + opt));
      const selected = lockedCategory ? (base.has("category_unknown") ? "unknown" : "value:" + base.get("category")) : view.category || "";
      if (selected && ![...category.options].some(o => o.value === selected)) {
        category.add(new Option(selected === "unknown" ? "Без категории" : selected.slice(6), selected));
      }
      category.value = selected;
    }

    function sampleButton(row, measure, index) {
      if (!row.sample) return "—";
      const n = row.sample[measure === "F" ? "total_count" : "counted_count"];
      if (!n) return count(n);
      const expanded = view.expanded;
      const active = expanded?.account === row.account_id && expanded.nm === row.nm_id && expanded.tab === measure;
      return `<button type="button" class="an-drill" data-fg-open="${index}" data-mode="${measure}" aria-expanded="${active}"
        aria-label="${measure==="F"?"Отзывы за период":"Учтено за период"}, артикул ${esc(row.nm_id)}, ${esc(accountName(row.account_id))}">${measure==="F"?"Отзывы за период":"В рейтинге"} · ${count(n)}</button>`;
    }

    async function openRow(index, mode, detailPage, restoreFocus = false) {
      const row = records[index];
      if (!row) return;
      const request = serial;
      const active = {account:row.account_id, nm:row.nm_id, tab:mode, page:detailPage};
      save({expanded:active});
      results.querySelector(".fg-detail-row")?.remove();
      const mark = results.querySelector(`[data-fg-open="${index}"][data-mode="${mode}"]`);
      results.querySelectorAll("[data-fg-open]").forEach(b=>b.setAttribute("aria-expanded",String(b===mark)));
      if (!mark) return;
      const rowEl = mark.closest("tr");
      rowEl.insertAdjacentHTML("afterend", `<tr class="fg-detail-row"><td colspan="${columns.length}"><div class="fg-trend-panel" role="region" aria-label="Детали артикула ${esc(row.nm_id)}">Загружаем данные…</div></td></tr>`);
      const panel = rowEl.nextElementSibling.querySelector(".fg-trend-panel");
      const q = new URLSearchParams({account_id:row.account_id, nm_id:row.nm_id});
      for (const k of ["date_from","date_to"]) if (base.has(k)) q.set(k,base.get(k));
      try {
        if (mode === "trend") {
          q.set("limit","14");
          const data = await getJson("/api/workspace/seller-feedback-trend?" + q);
          if (!panel.isConnected || !current(request)) return;
          panel.innerHTML = fgTrendMarkup(data,row.account_id,String(row.nm_id)) +
            (row.full ? stars(row.full.counted_stars,"Оценки в рейтинге Seller · " + fgDayLabel(row.full.date)) : "") +
            (row.sample ? stars(row.sample.counted_stars,"Оценки в CRM за период") : "");
        } else {
          q.set("sample", mode); q.set("page",detailPage); q.set("page_size","15");
          const data = await getJson("/api/workspace/analytics/products/feedbacks?" + q);
          if (!panel.isConnected || !current(request)) return;
          const items = data.items.filter(x => x.account_id === row.account_id && String(x.nm_id) === String(row.nm_id));
          panel.innerHTML = `<h3>${mode==="F"?"Отзывы за период":"Учтённые в рейтинге отзывы"} · артикул ${esc(row.nm_id)}</h3><p>${esc(accountName(row.account_id))} · по дате публикации · ${count(data.total)} отзывов</p>` +
            (items.length ? items.map(item => {
              const href = sourceHref(item,ctx);
              const membership = mode === "F" ? (item.counted ? " · учтён в рейтинге" : " · не учтён в рейтинге") : "";
              return `<div class="text-row"><span>${esc(moscowDay(item.published_at))} · ${Number.isInteger(item.rating) ? `${item.rating} ★` : "Без оценки"}${membership}</span>
                <strong>${href ? `<a data-fg-source="${esc(item.feedback_id)}" href="${esc(href)}">Отзыв ${esc(item.feedback_id)}</a>` : esc(item.feedback_id)}</strong></div>`;
            }).join("") : '<p class="muted">По этим условиям отзывов нет.</p>') + pager(data.page,data.page<data.pages,"data-fg-detail-page","Страницы отзывов Seller");
          save({expanded:{...active, page:data.page}});
          if (returning && view.focusId) {
            const previous = panel.querySelector(`[data-fg-source="${CSS.escape(view.focusId)}"]`);
            if (previous) {
              returning = false;
              previous.focus({preventScroll:true});
              previous.scrollIntoView({block:"center"});
            }
          } else if (restoreFocus) panel.querySelector("[data-fg-source]")?.focus({preventScroll:true});
        }
      } catch {
        if (panel.isConnected && current(request)) panel.innerHTML = '<p>Не удалось загрузить данные артикула.</p><button class="button-link" data-fg-retry-row>Повторить</button>';
      }
    }

    function draw(data) {
      records = data.items;
      const totals = data.totals;
      categories(data.category_options);
      const rows = records.map((r,i) => {
        const sku = esc(r.nm_id);
        const metrics = r.metrics || {};
        const updated = metrics.updated_at || r.full?.observed_at || r.full?.date;
        const sample = r.sample?.total_count ? `<div class="fg-period-links">${sampleButton(r,"F",i)}${r.sample.counted_count ? sampleButton(r,"G",i) : ""}</div>` : "";
        return `<tr><td>${esc(r.product_name || "Без названия")}${sample}</td><td>${esc(accountName(r.account_id))}</td>
          <td><button type="button" class="fg-sku-button" data-fg-open="${i}" data-mode="trend" data-fg-trend="${sku}" aria-label="История отзывов по артикулу ${sku}" aria-expanded="false">${sku}</button></td>
          <td>${rating(metrics.public_rating)}</td><td>${count(metrics.public_count)}</td>
          <td>${count(r.full?.total_count)}</td><td>${count(r.full?.counted_count)}</td>
          <td>${rating(metrics.wb_rating)}</td><td>${count(metrics.wb_count)}</td>
          <td>${esc(updatedLabel(updated))}</td><td>${count(metrics.wb_stock)}</td><td>${count(metrics.seller_stock)}</td></tr>`;
      }).join("");
      results.innerHTML = `<div class="fg-kpis"><div><span>Товары с данными Seller</span><strong>${count(totals.covered_products)} из ${count(totals.products)}</strong></div>
        <div><span>Уникальные отзывы в Seller за всё время</span><strong data-fg-total>${count(totals.total_count)}</strong></div>
        <div><span>Учтено в рейтинге за всё время</span><strong data-fg-counted>${count(totals.counted_count)}</strong></div></div>` +
        (rows ? `<div class="fg-table-wrap" role="region" aria-label="Отзывы и рейтинг товаров" tabindex="0"><table class="source-table fg-table fg-result" aria-label="Отзывы и рейтинг товаров"><thead><tr>
          ${columns.map(label=>`<th scope="col">${label}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>` :
          '<p class="muted">По выбранным условиям товары не найдены.</p>') +
        pager(data.page,data.has_more,"data-fg-page","Страницы товаров Seller");
      const expanded = view.expanded;
      if (expanded) {
        const idx = records.findIndex(r=>r.account_id===expanded.account && r.nm_id===expanded.nm);
        if (idx >= 0) openRow(idx,expanded.tab,expanded.page || 1);
      }
    }

    async function loadRows() {
      const request = ++serial;
      const q = new URLSearchParams(base);
      if (view.q) q.set("q",view.q);
      if (!lockedCategory && view.category) {
        if (view.category === "unknown") q.set("category_unknown","true");
        else q.set("category",view.category.slice(6));
      }
      q.set("page",view.page || 1); q.set("page_size","25");
      results.setAttribute("aria-busy","true");
      results.textContent = "Загружаем показатели товаров…";
      try {
        const data = await getJson("/api/analytics/products/fg?" + q);
        if (!current(request)) return;
        const last = Math.max(1,Math.ceil(data.total/25));
        if (data.page > last) { save({page:last}); return loadRows(); }
        save({page:data.page}); draw(data);
      } catch {
        if (current(request)) results.innerHTML = '<p role="status">Не удалось загрузить показатели товаров.</p><button class="button-link" data-fg-retry>Повторить</button>';
      } finally { if (current(request)) results.removeAttribute("aria-busy"); }
    }

    category.onchange = () => { save({page:1,category:category.value,expanded:null}); loadRows(); };
    search.oninput = () => {
      clearTimeout(inputTimer);
      save({page:1,q:search.value.trim(),expanded:null});
      ++serial;
      inputTimer = setTimeout(()=>{if(host.isConnected) loadRows();},200);
    };
    results.onclick = event => {
      const source = event.target.closest("[data-fg-source]");
      if (source) {
        save({focusId:source.dataset.fgSource});
        history.replaceState({...history.state, fgCabinet:state.activeCabinet}, "", location.href);
        saveWorkspaceSection(); return;
      }
      const b = event.target.closest("button"); if (!b) return;
      if (b.hasAttribute("data-fg-retry")) return loadRows();
      if (b.dataset.fgPage) {save({page:Number(b.dataset.fgPage),expanded:null});return loadRows();}
      if (b.dataset.fgOpen !== undefined) {
        if (b.getAttribute("aria-expanded") === "true") {
          save({expanded:null}); results.querySelector(".fg-detail-row")?.remove(); b.setAttribute("aria-expanded","false"); return;
        }
        return openRow(Number(b.dataset.fgOpen),b.dataset.mode,1);
      }
      const ex = view.expanded;
      if (ex && (b.dataset.fgDetailPage || b.hasAttribute("data-fg-retry-row"))) {
        const idx = records.findIndex(r=>r.account_id===ex.account && r.nm_id===ex.nm);
        openRow(idx,ex.tab,Number(b.dataset.fgDetailPage) || ex.page,true);
      }
    };
    categories([]);
    return loadRows();
  }
  return {mount};
})();
