"use strict";

window.WbReviewWorkspace = (() => {
  const esc = (value) => escapeHtml(value);
  let filterTimer;
  const moscowFormat = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow", day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  });

  function reviewDate(value) {
    if (!value) return "";
    const raw = String(value);
    if (/^\d{4}-\d\d-\d\d$/.test(raw)) return raw.split("-").reverse().join(".");
    const instant = new Date(/^\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?$/.test(raw) ? raw.replace(" ", "T") + "Z" : raw);
    return Number.isNaN(instant.getTime()) ? raw : moscowFormat.format(instant) + " МСК";
  }

  function filters() {
    const query = new URLSearchParams({account_id: state.account});
    for (const [field, value] of [
      ["q", state.search.trim()], ["rating", state.rating === "all" ? "" : state.rating],
      ["nm_id", state.article.trim()], ["date_from", state.dateFrom], ["date_to", state.dateTo],
      ["status", state.reviewStatus], ["answer_state", state.reviewAnswer],
    ]) {
      if (value) query.set(field, value);
    }
    return query;
  }

  function extraFilters(kind, fields) {
    return `<dialog class="review-filters feedback-extra-filters" id="${kind}ExtraFilters" aria-labelledby="${kind}ExtraTitle">
      <header>
        <h2 id="${kind}ExtraTitle">Ещё фильтры</h2>
        <button type="button" data-close-extra aria-label="Закрыть фильтры">
          <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M6 6l12 12M6 18 18 6"/></svg>
        </button>
      </header>
      ${fields}
      ${WbRangePicker.button()}
      <footer>
        <button type="button" data-reset-extra>Сбросить</button>
        <button type="button" data-apply-extra>${kind === "review" ? "Показать отзывы" : "Показать вопросы"}</button>
      </footer>
    </dialog>`;
  }

  function showExtraFilters(root, kind) {
    const button = root.querySelector('[data-' + kind + '-more]');
    const count = [state.article.trim(), state.dateFrom || state.dateTo,
      kind === "review" && state.reviewStatus,
      kind === "review" && state.rating && state.rating !== "all"].filter(Boolean).length;
    button.textContent = "Ещё фильтры" + (count ? " · " + count : "");
    button.setAttribute("aria-expanded", root.querySelector(".feedback-extra-filters").open);
  }

  function bindExtraFilters(root, kind, beforeApply) {
    const button = root.querySelector('[data-' + kind + '-more]');
    const panel = root.querySelector("#" + button.getAttribute("aria-controls"));
    const article = panel.querySelector("#articleFilter");
    const rating = panel.querySelector("#ratingFilter");
    const status = panel.querySelector("#reviewStatusFilter");
    const toolbar = button.closest(".review-toolbar");
    let from, to;
    button.setAttribute("aria-haspopup", "dialog");

    function position() {
      if (!panel.open) return;
      const rect = button.getBoundingClientRect();
      const edge = 12;
      const x = Math.min(rect.right, document.documentElement.clientWidth - edge) - panel.offsetWidth;
      const y = Math.min(rect.bottom + 8, innerHeight - edge - panel.offsetHeight);
      panel.style.setProperty("--panel-x", Math.max(edge, x) + "px");
      panel.style.setProperty("--panel-y", Math.max(edge, y) + "px");
    }
    function apply(reset) {
      if (!panel.open || !panel.isConnected || toolbar.dataset[kind + "Toolbar"] !== state.account) return;
      state.article = reset ? "" : article.value.trim();
      state.dateFrom = reset ? "" : from;
      state.dateTo = reset ? "" : to;
      if (kind === "review") {
        state.reviewStatus = reset ? "" : status.value;
        state.rating = reset ? "all" : rating.value;
      }
      beforeApply();
      state[kind + "Page"] = state[kind + "ProductPage"] = 1;
      state.request++;
      panel.close();
      showExtraFilters(root,kind);
      saveWorkspaceSection();
      render();
    }

    button.addEventListener("click", () => {
      article.value = state.article;
      if (rating) rating.value = state.rating;
      if (status) status.value = state.reviewStatus;
      from = state.dateFrom;
      to = state.dateTo;
      WbRangePicker.bind(panel, from, to, (start, end) => {from = start; to = end;});
      panel.showModal();
      panel.scrollTop = 0;
      position();
      button.setAttribute("aria-expanded", "true");
    });
    // The toolbar is retained across list refreshes. Only committed fields belong to section state.
    const layout = new ResizeObserver(position);
    layout.observe(panel);
    layout.observe(toolbar);
    panel.addEventListener("close", () => button.setAttribute("aria-expanded", panel.open));
    panel.querySelector("[data-close-extra]").onclick = () => panel.close();
    panel.querySelector("[data-apply-extra]").onclick = () => apply(false);
    panel.querySelector("[data-reset-extra]").onclick = () => apply(true);
    article.addEventListener("keydown", event => {
      if (event.isComposing) return;
      // Search fields otherwise consume Escape to clear their contents first.
      if (event.key === "Escape") {
        event.preventDefault();
        panel.close();
      } else if (event.key === "Enter") {
        event.preventDefault();
        apply(false);
      }
    });
    panel.addEventListener("click", event => {
      if (event.target !== panel) return;
      const box = panel.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right ||
          event.clientY < box.top || event.clientY > box.bottom) panel.close();
    });
  }

  function toolbar() {
    const root = $("#toolbar");
    // Keep the real input nodes while the list changes, including their caret and focus.
    if (root.firstElementChild?.dataset.reviewToolbar === state.account) {
      showExtraFilters(root, "review");
      return;
    }
    root.innerHTML = `<div class="review-toolbar" data-review-toolbar="${esc(state.account)}">
      <nav class="analytics-tabs review-modes" aria-label="Вид списка отзывов"><button type="button" data-review-mode="all">Все отзывы</button><button type="button" data-review-mode="products">По товарам</button></nav>
      <div class="review-filters feedback-main-filters">
        <label class="review-search">Поиск<input id="workspaceSearch" class="search" type="search" maxlength="120" placeholder="Текст, товар или артикул продавца"></label>
        <label>Ответ в WB<select id="reviewAnswerFilter" class="select">
          <option value="">Все отзывы</option><option value="answered">Есть ответ</option><option value="unanswered">Без ответа</option>
          <option value="rating_only">Только оценка</option><option value="unknown">Ответ не определён</option>
        </select></label>
        <button type="button" class="button-link feedback-filter-toggle" data-review-more aria-controls="reviewExtraFilters">Ещё фильтры</button>
      </div>
      ${extraFilters("review", `
        <label>Оценка<select id="ratingFilter" class="select"><option value="all">Все оценки</option>${[1,2,3,4,5].map((n) => `<option value="${n}">${n} ★</option>`).join("")}</select></label>
        <label>Статус WB<select id="reviewStatusFilter" class="select"><option value="">Все статусы</option></select></label>
        <label>Артикул WB<input id="articleFilter" class="select" type="search" placeholder="Артикул"></label>`)}</div>`;
    bindExtraFilters(root, "review", () => clearTimeout(filterTimer));
    showExtraFilters(root, "review");
    const controls = {workspaceSearch: "search", reviewAnswerFilter: "reviewAnswer"};
    for (const [id, field] of Object.entries(controls)) {
      const input = document.getElementById(id);
      input.value = state[field];
      const debounce = input.type === "search";
      input.addEventListener(debounce ? "input" : "change", () => {
        state[field] = input.value;
        showExtraFilters(root, "review");
        state.reviewPage = state.reviewProductPage = 1;
        state.request++;
        clearTimeout(filterTimer);
        saveWorkspaceSection();
        if (debounce) filterTimer = setTimeout(() => { if (input.isConnected) render(); }, 220);
        else render();
      });
    }
    root.querySelectorAll("[data-review-mode]").forEach((button) => {
      button.addEventListener("click", () => {
        if (state.reviewMode === button.dataset.reviewMode) return;
        state.reviewMode = button.dataset.reviewMode;
        state.reviewPage = 1;
        render();
      });
    });
  }

  function statusOptions(options) {
    const select = $("#reviewStatusFilter");
    const rows = options || [];
    const html = '<option value="">Все статусы</option>' + rows.map((row) =>
      `<option value="${esc(row.value)}">${esc(row.label)}</option>`).join("");
    const editing = select.closest("dialog[open]");
    const selection = editing ? select.value : state.reviewStatus;
    if (select.innerHTML !== html) select.innerHTML = html;
    // A previous selection may disappear when WB data is updated.
    if (state.reviewStatus && !rows.some((row) => row.value === state.reviewStatus)) {
      state.reviewStatus = "";
      state.reviewPage = state.reviewProductPage = 1;
      render();
      return false;
    }
    select.value = rows.some(row => String(row.value) === selection) ? selection : "";
    return true;
  }

  function productPhoto(value) {
    const url = safeMediaUrl(value);
    return url ? `<img class="review-product-photo" loading="lazy" referrerpolicy="no-referrer" src="${esc(url)}" alt="">` : "";
  }

  function productCover(item, source) {
    if (!Object.hasOwn(item, "product_cover")) return productPhoto(item.product_photo_url || item.photo_url);
    const src = item.product_cover;
    if (typeof src !== "string" || !/^\/api\/media\/[\w-]+\/(?:review|question)\/[1-9]\d*\/[a-f0-9]{64}$/.test(src)
        || src.split("/")[3] !== item.account_id || src.split("/")[4] !== source) return "";
    return `<img class="review-product-photo review-cover" src="${esc(src)}" loading="lazy" decoding="async" referrerpolicy="no-referrer" alt="Фото товара WB ${esc(item.nm_id || "")}">`;
  }
  document.addEventListener("error", event => {
    if (event.target.matches?.("img.review-cover")) event.target.remove();
  }, true);

  function articleNumbers(item) {
    return [item.nm_id && `WB ${esc(item.nm_id)}`, item.supplier_article && `Продавец · ${esc(item.supplier_article)}`].filter(Boolean).join(" · ");
  }

  function ratingMarkup(rating) {
    return Number.isInteger(rating) && rating >= 1 && rating <= 5
      ? `<span class="stars" aria-label="Оценка ${rating} из 5">${stars(rating)}</span>`
      : '<span class="review-meta">Оценка не передана</span>';
  }

  function answerState(item) {
    if (["answered", "unanswered", "rating_only", "unknown"].includes(item.answer_state)) return item.answer_state;
    return item.seller_answer ? "answered" : "unknown";
  }

  function answerBadge(item) {
    const current = answerState(item);
    const labels = {answered: "Есть ответ продавца", unanswered: "Без ответа", unknown: "Статус ответа неизвестен", rating_only: "Только оценка"};
    const tone = current === "answered" ? " green" : current === "unanswered" ? " orange" : "";
    return `<span class="tag${tone}" data-review-answer-state="${current}">${labels[current]}</span>`;
  }

  function answerContent(item) {
    const current = answerState(item);
    let content = "";
    if (current === "answered") {
      const date = reviewDate(item.seller_answer_updated_at);
      content = `<section data-current-answer>${copyBlock("Ответ продавца", item.seller_answer || "Ответ есть. Текст пока недоступен.")}
        ${date ? `<p class="review-meta">Ответ обновлён ${esc(date)}</p>` : ""}</section>`;
    }
    if (!item.previous_seller_answer) return content;
    const date = reviewDate(item.previous_seller_answer_updated_at);
    return content + `<details class="review-original" data-previous-answer>
      <summary>Ранее сохранённый ответ${date ? " · " + esc(date) : ""}</summary>
      <div class="review-copy"><p>${esc(item.previous_seller_answer)}</p></div></details>`;
  }

  function articleWithDate(item) {
    const date = reviewDate(item.created_at);
    const article = articleNumbers(item);
    const parts = [article && `<span>${article}</span>`,
      date && `<time datetime="${esc(item.created_at)}">${esc(date)}</time>`].filter(Boolean);
    return parts.length ? `<p class="review-meta article-with-date">${parts.join(" ")}</p>` : "";
  }

  function reviewHeader(item, showOpen = false) {
    return `<div class="review-card-heading">${productCover(item, "review")}
      <div class="review-product-title"><h2>${esc(item.product_name || "Отзыв о товаре")}</h2>${articleWithDate(item)}</div>
      ${showOpen ? `<a class="review-open" href="${esc(reviewHref(item))}" data-open-review="${esc(item.feedback_id)}">Открыть отзыв</a>` : ""}</div>
      <div class="review-rating">${ratingMarkup(item.rating)}
      ${answerBadge(item)}
      ${item.was_viewed === false ? '<span class="tag orange">Не просмотрен в WB</span>' : ""}
      ${item.status && item.status !== "Статус не определён" ? `<span class="tag">${esc(item.status)}</span>` : ""}</div>`;
  }

  function reviewHref(item) {
    return "/workspace?" + new URLSearchParams({section: "reviews", account_id: item.account_id, feedback_id: item.feedback_id});
  }

  function compactCard(item) {
    const snippets = [[null, item.text], ["Достоинства", item.pros], ["Недостатки", item.cons]].filter(([, value]) => value);
    return `<article class="card review-card" data-review-id="${esc(item.feedback_id)}">
      ${reviewHeader(item, true)}
      ${answerState(item) === "rating_only" && !snippets.length ? "" : `<div class="review-snippets">${snippets.length ? snippets.map(([label, value]) => `<p>${label ? `<b>${label}</b> ` : ""}${esc(value)}</p>`).join("") : '<p class="review-meta">Отзыв без текста</p>'}</div>`}
      ${WbNegativeControls.reviewMarkup(item)}${replyEditor("review", item)}
    </article>`;
  }

  function versionText(version) {
    const content = copyBlock("Комментарий", version.text) + copyBlock("Достоинства", version.pros) + copyBlock("Недостатки", version.cons);
    return content || '<p class="review-meta">Текст не передан</p>';
  }

  function relation(label, value) {
    return value == null || value === "" ? "" : `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`;
  }

  function connections(item) {
    const order = item.order;
    const orderFacts = order ? relation("Заказ WB", order.order_id || order.rid) + relation("Статус заказа WB", order.status)
      + relation("Дата заказа", reviewDate(order.order_date))
      + relation("Цена заказа", order.order_price != null && order.currency ? amountLabel(order.order_price, order.currency) : order.order_price) : "";
    const rows = relation("RID", item.rid) + orderFacts
      + (item.returns || []).map((r) => relation("Заявка на возврат", [r.request_number, r.status].filter(Boolean).join(" · "))).join("")
      + (item.return_history || []).map((r) => relation("Возврат по отчёту WB", [reviewDate(r.event_date),
        r.amount != null && r.currency ? amountLabel(r.amount, r.currency) : r.amount].filter((v) => v != null && v !== "").join(" · "))).join("");
    return rows || item.chat_id ? `<section class="review-related"><h3>Заказ, чат и возврат</h3><dl class="review-facts">${rows}</dl>${chatLink(item.account_id, item.chat_id)}</section>` : "";
  }

  function detailCard(item) {
    const first = item.first_version;
    const current = item.current_version || item;
    const paired = first?.source_feedback_id && current.source_feedback_id;
    const supplement = item.feedback_role === "supplement";
    const firstTitle = first?.kind === "wb_original" ? "Первоначальный отзыв WB"
      : supplement ? "Первая версия дополнения, сохранённая CRM" : "Первая версия, сохранённая CRM";
    const entryDates = version => relation("ID WB", version.source_feedback_id)
      + relation("Опубликован в WB", reviewDate(version.published_at)) + relation("Получен CRM", reviewDate(version.observed_at));
    const original = first && first.kind !== "unavailable"
      ? `<details class="review-original"${paired ? " open" : ""}><summary>${firstTitle}</summary>
        ${Number.isInteger(first.rating) ? ratingMarkup(first.rating) : ""}
        ${paired ? `<dl class="review-facts">${entryDates(first)}</dl>` : first.observed_at ? `<p class="review-meta">Сохранена ${esc(reviewDate(first.observed_at))}</p>` : ""}${versionText(first)}</details>` : "";
    const facts = relation("ID отзыва", item.feedback_id) + relation("Категория", item.category_key)
      + (paired ? "" : relation("Получен CRM", reviewDate(current.observed_at)))
      + relation("Исключение из рейтинга · код WB", item.rating_exclusion_raw)
      + relation("Статус жалобы · код WB", item.complaint_status_raw);
    const title = paired || supplement ? "Дополнение покупателя" : "Текущий отзыв";
    return `<article class="card review-card review-detail" data-review-id="${esc(item.feedback_id)}">
      ${reviewHeader(item)}
      <section><h3>${title}</h3>${paired ? ratingMarkup(current.rating) + `<dl class="review-facts">${entryDates(current)}</dl>` : ""}${!paired && answerState(item) === "rating_only" && !current.text && !current.pros && !current.cons ? '<p class="review-meta">Покупатель оставил оценку без комментария.</p>' : versionText(current)}</section>${original}
      ${supplement && first?.kind !== "wb_original" ? '<p class="review-meta">Исходный отзыв пока недоступен.</p>' : ""}
      ${paired ? `<p class="review-meta">Вы отвечаете на ${supplement ? "дополнение" : "первоначальный отзыв"}.</p>` : ""}
      ${answerContent(item)}
      ${mediaBlock(item)}
      ${connections(item)}
      ${facts ? `<details class="review-metadata"><summary>Данные WB</summary><dl class="review-facts">${facts}</dl></details>` : ""}
      <div class="pending-integration"><button type="button" disabled aria-describedby="manualComplaintHint">Пожаловаться на отзыв</button><small id="manualComplaintHint">Ожидает подключения к WB</small></div>
      <button type="button" class="button-link" data-pult-operation="complaint" data-pult-account="${esc(item.account_id)}" data-pult-record="${esc(item.feedback_id)}">ИИ-черновик жалобы</button>
      ${WbNegativeControls.reviewMarkup(item)}${replyEditor("review", item)}
    </article>`;
  }

  function pager(payload, products = false) {
    if (!payload || payload.pages <= 1) return "";
    const attr = products ? "data-product-page" : "data-review-page";
    const noun = products ? "товаров" : "отзывов";
    return `<nav class="list-pages review-pages" aria-label="Страницы ${noun}">
      <button type="button" ${attr}="${payload.page - 1}" ${payload.page <= 1 ? "disabled" : ""} aria-label="Предыдущая страница ${noun}"><i class="ws-glyph ws-back" aria-hidden="true"></i></button>
      <span>${payload.page} / ${payload.pages}</span>
      <button type="button" ${attr}="${payload.page + 1}" ${!payload.has_more ? "disabled" : ""} aria-label="Следующая страница ${noun}"><i class="ws-glyph ws-next" aria-hidden="true"></i></button></nav>`;
  }

  function list(payload) {
    return payload.items.length ? payload.items.map(compactCard).join("") + pager(payload)
      : '<div class="card empty"><h2>Отзывов по этим условиям нет</h2><p>Попробуйте изменить фильтры.</p></div>';
  }

  function productPane(catalog, selected) {
    const rows = catalog.items.map((p) => `<button type="button" class="review-product-row" data-review-product="${esc(p.nm_id)}" aria-pressed="${p === selected}">
      ${productCover(p, "review")}<span><strong>${esc(p.product_name || "Название не передано")}</strong><small>${articleNumbers(p)}</small></span>
      <span class="review-count" aria-label="Записей отзывов и дополнений: ${esc(p.review_count)}">${esc(p.review_count)}</span></button>`).join("");
    return `<aside class="card review-catalog" aria-label="Товары с отзывами"><h2>Товары <small>${esc(catalog.total)}</small></h2>
      <div class="review-product-scroll">${rows || '<p class="review-meta">Товаров с отзывами по этим условиям нет.</p>'}</div>${pager(catalog, true)}</aside>`;
  }

  function goBack() {
    if (history.state?.reviewFromList) {
      history.back();
      return;
    }
    state.linkedFeedbackId = "";
    render(restoreWorkspaceSection(state.activeCabinet, "reviews"));
  }

  function focusReview(feedbackId) {
    $(`[data-open-review="${CSS.escape(feedbackId)}"]`)?.focus({preventScroll: true});
  }

  function bindContent() {
    const content = $("#content");
    WbNegativeControls.activateReviewCards(content);
    content.querySelectorAll("[data-open-review]").forEach((link) => link.addEventListener("click", async (event) => {
      if (event.button !== 0 || event.ctrlKey || event.shiftKey || event.altKey || event.metaKey) return;
      event.preventDefault();
      saveWorkspaceSection();
      state.linkedFeedbackId = link.dataset.openReview;
      history.pushState({reviewFromList: true}, "", link.href);
      await render(0);
      $("[data-review-list]")?.focus({preventScroll: true});
    }));
    content.querySelectorAll("[data-review-product], [data-product-page], [data-review-page]").forEach((button) => {
      button.addEventListener("click", async () => {
        const {reviewProduct, productPage, reviewPage} = button.dataset;
        if (reviewProduct !== undefined) {
          if (state.reviewProduct === reviewProduct) return;
          state.reviewProduct = reviewProduct;
          state.reviewPage = 1;
        } else if (productPage) {
          state.reviewProductPage = Number(productPage);
          state.reviewProduct = "";
          state.reviewPage = 1;
        } else state.reviewPage = Number(reviewPage);
        await render(productPage || reviewPage ? 0 : null);
        if (state.section !== "reviews" || state.linkedFeedbackId) return;
        if (reviewProduct || productPage) $("[data-review-product][aria-pressed=true]")?.focus({preventScroll:true});
        else content.querySelector("[data-open-review]")?.focus({preventScroll:true});
      });
    });
  }

  function protectInteraction() {
    return state.section === "reviews" && Boolean(document.activeElement?.closest("#toolbar, #content, #cabinetTabs, #cabinetMenu")
      || $("#toolbar .feedback-extra-filters[open]") || $("#content details[open]") || window.getSelection()?.isCollapsed === false);
  }

  function showFgReturn(item) {
    const toolbar = $("#toolbar");
    const previous = toolbar.querySelector("[data-back-to-fg]");
    const url = new URL(location.href);
    const origin = new URLSearchParams(url.hash.slice(1));
    const scope = origin.get("from_fg");
    const cabinet = origin.get("cabinet");
    const isCabinet = (id) => state.meta.accounts.some((account) => account.id === id);
    const ids = scope?.split(",") || [];
    if (!item || item.feedback_id !== url.searchParams.get("feedback_id") || item.account_id !== state.account
        || (scope !== "all" && (!ids.includes(item.account_id) || !ids.every(isCabinet)
          || ids.length > 50 || new Set(ids).size !== ids.length)) || !isCabinet(cabinet)) {
      previous?.remove();
      return;
    }
    const query = new URLSearchParams({section: "analytics", panel: "products", account_id: scope, active_cabinet: cabinet});
    const link = previous || document.createElement("a");
    link.href = "/workspace?" + query + "#seller-fg";
    if (!previous) {
      link.dataset.backToFg = "";
      link.className = "button-link review-back";
      link.textContent = "Назад к аналитике";
      toolbar.append(link);
    }
  }

  async function display(request, background = false) {
    clearTimeout(filterTimer);
    const content = $("#content");
    const active = () => request === state.request && !(background && protectInteraction());
    const note = $("#sourceNote");
    if (state.linkedFeedbackId) {
      const feedbackId = state.linkedFeedbackId;
      if (!$("#toolbar [data-review-list]")) {
        $("#toolbar").innerHTML = '<button type="button" class="button-link review-back" data-review-list><i class="ws-glyph ws-back" aria-hidden="true"></i>К списку отзывов</button>';
        $("[data-review-list]").addEventListener("click", goBack);
      }
      const query = new URLSearchParams({account_id: state.account, feedback_id: feedbackId});
      const payload = await getJson("/api/workspace/reviews?" + query);
      if (!active()) return;
      showFgReturn(payload.items[0]);
      showCatalogFreshness(note);
      content.innerHTML = payload.items.length ? detailCard(payload.items[0])
        : `<section class="card empty"><h2>Отзыв пока не загружен</h2><details><summary>Данные WB</summary><p class="review-meta">ID отзыва · ${esc(feedbackId)}</p></details></section>`;
      WbNegativeControls.activateReviewCards(content);
      return;
    }
    toolbar();
    const grouped = state.reviewMode === "products";
    document.querySelectorAll("[data-review-mode]").forEach((button) => {
      const selected = button.dataset.reviewMode === (grouped ? "products" : "all");
      button.classList.toggle("active", selected);
      button.setAttribute("aria-pressed", selected);
    });
    if (state.dateFrom && state.dateTo && state.dateFrom > state.dateTo) {
      note.textContent = "Начало периода должно быть раньше окончания или совпадать с ним.";
      content.replaceChildren();
      return;
    }
    const query = filters();
    let catalog = null;
    let selected = null;
    if (grouped) {
      query.set("page", state.reviewProductPage);
      query.set("page_size", 25);
      catalog = await getJson("/api/workspace/review-products?" + query);
      if (!active()) return;
      if (catalog.pages < state.reviewProductPage) { state.reviewProductPage = Math.max(1, catalog.pages); return render(); }
      selected = catalog.items.find((p) => String(p.nm_id) === state.reviewProduct) || catalog.items[0];
      if (selected) {
        if (String(selected.nm_id) !== state.reviewProduct) state.reviewPage = 1;
        state.reviewProduct = String(selected.nm_id);
        query.set("account_id", selected.account_id);
        query.set("nm_id", selected.nm_id);
      } else state.reviewProduct = "";
    }
    query.set("page", state.reviewPage);
    query.set("page_size", 50);
    const payload = !grouped || selected ? await getJson("/api/workspace/reviews?" + query) : null;
    if (!active()) return;
    if (payload && payload.pages < state.reviewPage) { state.reviewPage = Math.max(1, payload.pages); return render(); }
    if (!statusOptions((catalog || payload).status_options)) return;
    const oldScroller = content.querySelector(".review-product-scroll");
    const oldOffset = oldScroller?.dataset.page === String(state.reviewProductPage) ? oldScroller.scrollTop : 0;
    stashEditors();
    showCatalogFreshness(note);
    const results = payload?.items.length ? `<section class="review-results" aria-label="Список отзывов">
      <p class="review-list-title">${selected ? `Артикул ${esc(selected.nm_id)} · ` : ""}Найдено отзывов <strong>${esc(payload.total)}</strong></p>
      ${list(payload)}</section>` : list(payload || catalog);
    content.innerHTML = selected ? `<div class="review-columns">${productPane(catalog, selected)}${results}</div>` : results;
    const scroller = content.querySelector(".review-product-scroll");
    if (scroller) {
      scroller.dataset.page = state.reviewProductPage;
      scroller.scrollTop = oldOffset;
      if (!oldOffset) {
        const current = scroller.querySelector("[aria-pressed=true]");
        if (current) scroller.scrollTop = current.offsetTop;
      }
    }
    bindContent();
  }

  window.addEventListener("popstate", async () => {
    const url = new URL(location.href);
    if (url.searchParams.get("section") !== "reviews" || !state.meta) return;
    const account = url.searchParams.get("account_id");
    if (!state.meta.accounts.some((item) => item.id === account)) return;
    const previous = state.linkedFeedbackId;
    state.activeCabinet = account;
    if (!state.openCabinets.includes(account)) state.openCabinets.push(account);
    state.section = "reviews";
    state.linkedFeedbackId = url.searchParams.get("feedback_id") || "";
    renderCabinetTabs();
    const scrollY = restoreWorkspaceSection(account, "reviews");
    await render(state.linkedFeedbackId ? 0 : scrollY);
    if (!state.linkedFeedbackId && previous) focusReview(previous);
  });

  return Object.freeze({display, protectInteraction, productPhoto, productCover, articleNumbers, articleWithDate, reviewDate, answerState, extraFilters, bindExtraFilters, showExtraFilters});
})();
