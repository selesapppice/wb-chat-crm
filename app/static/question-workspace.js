"use strict";

window.WbQuestionWorkspace = (() => {
  const {productCover, articleNumbers, articleWithDate, reviewDate: date, extraFilters, bindExtraFilters, showExtraFilters} = WbReviewWorkspace;
  const esc = (value) => escapeHtml(value);
  let filterTimer;

  function toolbar() {
    const root = $("#toolbar");
    if (root.firstElementChild?.dataset.questionToolbar !== state.account) {
      root.innerHTML = `<div class="review-toolbar" data-question-toolbar="${esc(state.account)}">
        <nav class="analytics-tabs review-modes" aria-label="Вид списка вопросов"><button type="button" data-question-mode="all">Все вопросы</button><button type="button" data-question-mode="products">По товарам</button></nav>
        <div class="review-filters question-main-filters feedback-main-filters">
          <label class="review-search">Поиск<input class="search" id="workspaceSearch" type="search" maxlength="120" placeholder="Текст вопроса, ID или товар"></label>
          <label>Ответ в WB<select class="select" id="questionStatusFilter"><option value="all">Все вопросы</option><option value="false">Подтверждённо без ответа</option><option value="unknown">Ответ не определён</option><option value="true">С ответом</option></select></label>
          <button type="button" class="button-link feedback-filter-toggle" data-question-more aria-controls="questionExtraFilters">Ещё фильтры</button></div>
        ${extraFilters("question", `
          <label>Артикул<input class="select" id="articleFilter" type="search" placeholder="WB или продавца"></label>`)}</div>`;
      bindExtraFilters(root, "question", () => clearTimeout(filterTimer));
      for (const [id, field] of Object.entries({workspaceSearch: "search", questionStatusFilter: "questionStatus"})) {
        const input = document.getElementById(id);
        input.value = state[field];
        const typing = input.type === "search";
        input.addEventListener(typing ? "input" : "change", () => {
          state[field] = input.value;
          showExtraFilters(root, "question");
          state.questionPage = state.questionProductPage = 1;
          state.request++;
          clearTimeout(filterTimer);
          saveWorkspaceSection();
          if (typing) filterTimer = setTimeout(() => { if (input.isConnected) render(); }, 220);
          else render();
        });
      }
      root.querySelectorAll("[data-question-mode]").forEach((button) => button.addEventListener("click", () => {
        if (state.questionMode === button.dataset.questionMode) return;
        state.questionMode = button.dataset.questionMode;
        state.questionPage = 1;
        render();
      }));
    }
    showExtraFilters(root, "question");
    root.querySelectorAll("[data-question-mode]").forEach((button) => {
      const active = button.dataset.questionMode === state.questionMode;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", active);
    });
  }

  function queryParams() {
    const query = new URLSearchParams({account_id: state.account});
    for (const [key, value] of [["q", state.search.trim()], ["article", state.article.trim()],
      ["answered", ["true", "false"].includes(state.questionStatus) ? state.questionStatus : ""], ["answer_unknown", state.questionStatus === "unknown" ? "true" : ""], ["date_from", state.dateFrom], ["date_to", state.dateTo]]) {
      if (value) query.set(key, value);
    }
    return query;
  }

  function productDetails(item) {
    const info = item.product_details || {};
    const entries = [["Название", item.product_name], ["Артикул WB", item.nm_id], ["Артикул продавца", item.supplier_article],
      ["Бренд", info.brand], ["Категория", info.subject], ["Описание", info.description]];
    for (const char of info.characteristics || []) {
      if (char.name) entries.push([char.name, Array.isArray(char.value) ? char.value.join(", ") : char.value]);
    }
    for (const [key, label] of Object.entries({length: "Длина упаковки, см", width: "Ширина упаковки, см", height: "Высота упаковки, см", weight: "Вес, кг"})) {
      entries.push([label, info.dimensions?.[key]]);
    }
    const fields = entries.filter(([, value]) => value != null && String(value).trim()).map(([label, value]) =>
      `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join("");
    return `<section class="question-facts"><h3>Карточка товара</h3>${fields ? `<dl class="review-facts">${fields}</dl>` : '<p class="review-meta">Данных о товаре пока нет.</p>'}</section>`;
  }

  const wbIndicators = [
    ["sales_impact", "Влияет на продажи", "M3 17l6-6 4 4 8-9m-7 0h7v7"],
    ["product_specs", "Характеристики из карточки", "M4 4h16v16H4z M8 9h8M8 14h5"],
  ];

  function indicatorBadges(item) {
    if (!Array.isArray(item.wb_indicators)) return "";
    const confirmed = wbIndicators.filter(([code]) => item.wb_indicators.includes(code));
    if (!confirmed.length) return "";
    const stamp = item.wb_indicators_at;
    const when = typeof stamp === "string" && Number.isFinite(Date.parse(stamp)) ? " · " + date(stamp) : "";
    const hint = esc("Отметка в кабинете WB" + when);
    return `<div class="question-indicators" role="group" aria-label="Отметки в кабинете WB">${confirmed.map(([code, label, icon]) =>
      `<span data-wb-indicator="${code}" title="${hint}"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="${icon}"/></svg>${label}</span>`
    ).join("")}</div>`;
  }

  function card(item, opened = false) {
    const answered = item.is_answered === true;
    const href = "/workspace?" + new URLSearchParams({section: "questions", account_id: item.account_id, question_id: item.question_id});
    return `<article class="card review-card question-card" data-question-id="${esc(item.question_id)}">
      <header class="review-card-heading">${productCover(item, "question")}
        <div class="review-product-title"><h2>${esc(item.product_name || "Вопрос о товаре")}</h2>${articleWithDate(item)}</div></header>
      ${indicatorBadges(item)}
      <div class="question-thread">
        <section class="question-message">
          <div class="question-message-head">
            <h3>Вопрос покупателя</h3>
            <div class="review-row-actions">
              <span class="tag ${item.is_answered === false ? "orange" : answered ? "answered" : ""}">${answered ? "С ответом" : item.is_answered === false ? "Без ответа" : "Статус ответа не передан"}</span>
              ${item.was_viewed === false ? '<span class="tag">Не просмотрен в WB</span>' : ""}
              ${opened ? `<span class="review-meta">ID вопроса · ${esc(item.question_id)}</span>` : ""}
            </div>
          </div>
          <p class="question-text">${esc(item.text || "Текст вопроса не передан WB")}</p>
        </section>
        ${item.answer_text ? `<section class="question-message question-answer review-copy">
          <div class="question-message-head">
            <h3>Ответ продавца</h3>
            ${item.answer_created_at ? `<time class="review-meta" datetime="${esc(item.answer_created_at)}">${esc(date(item.answer_created_at))}</time>` : ""}
          </div>
          <p>${esc(item.answer_text)}</p>
        </section>` : ""}
      </div>
      ${replyEditor("question", item)}
      ${opened ? productDetails(item) : `<a class="question-open" href="${esc(href)}" data-open-question="${esc(item.question_id)}">Вопрос и карточка товара<i class="ws-glyph ws-next" aria-hidden="true"></i></a>`}
    </article>`;
  }

  function pagination(payload, products = false) {
    if (payload.pages < 2) return "";
    const attr = products ? "data-question-product-page" : "data-question-page";
    const noun = products ? "товаров" : "вопросов";
    return `<nav class="list-pages review-pages" aria-label="Страницы ${noun}">
      <button type="button" ${attr}="${payload.page - 1}" ${payload.page <= 1 ? "disabled" : ""} aria-label="Предыдущая страница ${noun}"><i class="ws-glyph ws-back" aria-hidden="true"></i></button>
      <span>${esc(payload.page)} / ${esc(payload.pages)}</span><button type="button" ${attr}="${payload.page + 1}" ${!payload.has_more ? "disabled" : ""} aria-label="Следующая страница ${noun}"><i class="ws-glyph ws-next" aria-hidden="true"></i></button></nav>`;
  }

  function catalogPane(catalog, selected) {
    const rows = catalog.items.map((row) => `<button type="button" class="review-product-row" data-question-product="${esc(row.nm_id)}" aria-pressed="${row === selected}">
      ${productCover(row, "question")}<span><strong>${esc(row.product_name || "Название не передано")}</strong><small>${articleNumbers(row)}</small></span>
      <span class="review-count" aria-label="Вопросов: ${esc(row.question_count)}">${esc(row.question_count)}</span></button>`).join("");
    return `<aside class="card review-catalog" aria-label="Товары с вопросами"><h2>Товары <small>${esc(catalog.total)}</small></h2>
      <div class="review-product-scroll" data-question-catalog-page="${esc(catalog.page)}">${rows || '<p class="review-meta">Товаров с вопросами по этим условиям нет.</p>'}</div>${pagination(catalog, true)}</aside>`;
  }

  function empty(payload) {
    const title = payload.has_saved_questions ? "Вопросов по этим условиям нет" : "Сохранённых вопросов нет";
    return `<section class="card empty"><h2>${title}</h2>${payload.message ? `<p>${esc(payload.message)}</p>` : ""}</section>`;
  }

  function protectInteraction() {
    return state.section === "questions" && Boolean(document.activeElement?.closest("#toolbar, #content, #cabinetTabs, #cabinetMenu")
      || $("#toolbar .feedback-extra-filters[open]") || $("#content details[open]") || window.getSelection()?.isCollapsed === false);
  }

  function setFocus(selector) {
    if (state.section === "questions") document.querySelector(selector)?.focus({preventScroll: true});
  }

  async function returnToList() {
    const previous = state.questionId;
    state.questionId = "";
    await render(state.questionListScroll);
    setFocus(`[data-open-question="${CSS.escape(previous)}"]`);
  }

  async function display(request, background) {
    clearTimeout(filterTimer);
    const active = () => state.request === request && !(background && protectInteraction());
    const content = $("#content"), note = $("#sourceNote");
    if (state.questionId) {
      if (!$("#toolbar [data-question-list]")) {
        $("#toolbar").innerHTML = '<button type="button" class="button-link review-back" data-question-list><i class="ws-glyph ws-back" aria-hidden="true"></i>К списку вопросов</button>';
        $("[data-question-list]").addEventListener("click", () => {
          if (history.state?.questionFromAccount === state.account) history.back();
          else returnToList();
        });
      }
      const query = new URLSearchParams({account_id: state.account, question_id: state.questionId});
      const payload = await getJson("/api/workspace/questions?" + query);
      if (!active()) return;
      stashEditors();
      showCatalogFreshness(note);
      content.innerHTML = payload.items.length ? card(payload.items[0], true)
        : `<section class="card empty"><h2>Вопрос не найден в этом кабинете</h2><details><summary>Данные WB</summary><p class="review-meta">ID вопроса · ${esc(state.questionId)}</p></details></section>`;
      return;
    }
    toolbar();
    if (state.dateFrom && state.dateTo && state.dateFrom > state.dateTo) {
      note.textContent = "Начало периода должно быть раньше окончания или совпадать с ним.";
      content.replaceChildren();
      return;
    }
    const query = queryParams();
    let catalog, selected;
    if (state.questionMode === "products") {
      query.set("page", state.questionProductPage);
      query.set("page_size", 25);
      catalog = await getJson("/api/workspace/question-products?" + query);
      if (!active()) return;
      if (catalog.pages < state.questionProductPage) { state.questionProductPage = Math.max(1, catalog.pages); return render(); }
      selected = catalog.items.find((row) => String(row.nm_id) === state.questionProduct) || catalog.items[0];
      if (selected) {
        if (String(selected.nm_id) !== state.questionProduct) state.questionPage = 1;
        state.questionProduct = String(selected.nm_id);
        query.set("account_id", selected.account_id);
        query.set("nm_id", selected.nm_id);
      } else state.questionProduct = "";
    }
    query.set("page", state.questionPage);
    query.set("page_size", 50);
    const payload = !catalog || selected ? await getJson("/api/workspace/questions?" + query) : null;
    if (!active()) return;
    if (payload && payload.pages < state.questionPage) { state.questionPage = Math.max(1, payload.pages); return render(); }
    const oldScroller = content.querySelector("[data-question-catalog-page]");
    const offset = oldScroller?.dataset.questionCatalogPage === String(state.questionProductPage) ? oldScroller.scrollTop : null;
    stashEditors();
    showCatalogFreshness(note);
    const list = payload?.items.length
      ? `<section class="review-results" aria-label="Список вопросов"><p class="review-list-title">${selected ? `Артикул ${esc(selected.nm_id)} · ` : ""}Найдено вопросов <strong>${esc(payload.total)}</strong></p>
        ${payload.items.map((item) => card(item)).join("")}${pagination(payload)}</section>` : empty(payload || catalog);
    content.innerHTML = selected ? `<div class="review-columns">${catalogPane(catalog, selected)}${list}</div>` : list;
    const scroller = content.querySelector("[data-question-catalog-page]");
    if (scroller) scroller.scrollTop = offset ?? scroller.querySelector("[aria-pressed=true]")?.offsetTop ?? 0;
  }

  document.getElementById("content").addEventListener("click", async (event) => {
    if (state.section !== "questions") return;
    const link = event.target.closest("[data-open-question]");
    if (link) {
      if (event.button !== 0 || event.ctrlKey || event.shiftKey || event.altKey || event.metaKey) return;
      event.preventDefault();
      state.questionListScroll = window.scrollY;
      saveWorkspaceSection();
      state.questionId = link.dataset.openQuestion;
      history.pushState({questionFromAccount: state.account}, "", link.href);
      await render(0);
      setFocus("[data-question-list]");
      return;
    }
    const button = event.target.closest("[data-question-product], [data-question-product-page], [data-question-page]");
    if (!button) return;
    const {questionProduct, questionProductPage, questionPage} = button.dataset;
    if (questionProduct !== undefined) {
      if (state.questionProduct === questionProduct) return;
      state.questionProduct = questionProduct;
      state.questionPage = 1;
    } else if (questionProductPage) {
      state.questionProductPage = Number(questionProductPage);
      state.questionProduct = "";
      state.questionPage = 1;
    } else state.questionPage = Number(questionPage);
    await render(questionProduct ? null : 0);
    setFocus(questionPage ? "[data-open-question]" : "[data-question-product][aria-pressed=true]");
  });

  window.addEventListener("popstate", async () => {
    const url = new URL(location.href);
    if (url.searchParams.get("section") !== "questions" || !state.meta) return;
    const account = url.searchParams.get("account_id");
    if (!state.meta.accounts.some((item) => item.id === account)) return;
    const previous = state.questionId;
    state.activeCabinet = account;
    state.section = "questions";
    if (!state.openCabinets.includes(account)) state.openCabinets.push(account);
    restoreWorkspaceSection(account, "questions");
    state.questionId = url.searchParams.get("question_id") || "";
    renderCabinetTabs();
    await render(state.questionId ? 0 : state.questionListScroll);
    if (state.questionId) setFocus("[data-question-list]");
    else if (previous) setFocus(`[data-open-question="${CSS.escape(previous)}"]`);
  });

  return Object.freeze({display, protectInteraction});
})();
