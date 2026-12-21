"use strict";

window.WbReturnWorkspace = (() => {
  const esc = (value) => escapeHtml(value);
  let filterTimer, watching = false;
  const summaries = new WeakMap();
  const returnSources = ["returns", "return_internal", "return_archive_internal", "return_history"];

  function showUpdateStatus() {
    const note = $("#sourceNote");
    const rows = state.meta.sources.filter(row => row.account_id === state.account && returnSources.includes(row.source)
      && (row.last_error || ["partial", "error", "failed", "unavailable", "blocked"].includes(row.status)));
    if (!rows.length) {
      note.replaceChildren();
      return;
    }
    let details = note.querySelector("details[data-return-updates]");
    if (!details) {
      details = document.createElement("details");
      details.dataset.returnUpdates = "";
      details.append(document.createElement("summary"), document.createElement("p"));
      note.replaceChildren(details);
    }
    const label = rows.some(row => row.status !== "partial") ? "Не все возвраты обновились" : "Возвраты загружены частично";
    if (details.firstElementChild.textContent !== label) details.firstElementChild.textContent = label;
    const diagnostics = sourceText(rows.map(row => row.source));
    if (details.lastElementChild.textContent !== diagnostics) details.lastElementChild.textContent = diagnostics;
  }

  function dateText(value) {
    if (!value) return "";
    const raw = String(value);
    // Legacy WB strings sometimes omit a timezone. Keep their original wall-clock time.
    const naive = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2})(?::\d{2}(?:\.\d+)?)?$/.exec(raw);
    return naive ? `${naive[3]}.${naive[2]}.${naive[1]} ${naive[4]}` : WbReviewWorkspace.reviewDate(raw);
  }

  function facts(rows) {
    const values = rows.filter(([, value]) => value != null && value !== "");
    return values.length ? `<dl class="return-facts">${values.map(([label, value]) => `<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>` : "";
  }

  function price(amount, currency) {
    return amount != null && currency ? amountLabel(amount, currency) : "";
  }

  function deadline(item) {
    return `<span data-claim-clock data-clock="${esc(item.auto_approve_at || "")}">${WbReturnDeadlines.clock(item.auto_approve_at)?.outerHTML || ""}</span>`;
  }

  function claimUrl(item) {
    return "/workspace?" + new URLSearchParams({section: "returns", account_id: item.account_id, request_number: item.request_number});
  }

  function cover(item) {
    const local = item.product_cover;
    const url = typeof local === "string" && /^\/api\/media\/[\w-]+\/return\/\d+\/[a-f0-9]{64}$/.test(local)
      && local.split("/")[3] === item.account_id ? local : Object.hasOwn(item, "product_cover") ? "" : safeMediaUrl(item.product_photo_url);
    return url ? `<img class="review-product-photo return-cover" loading="lazy" decoding="async" referrerpolicy="no-referrer"
      src="${esc(url)}" alt="Фото товара WB ${esc(item.nm_id || "")}">` : "";
  }

  function heading(item) {
    const identifiers = [`Заявка ${esc(item.request_number)}`,
      item.nm_id && `WB ${esc(item.nm_id)}`,
      item.supplier_article && `Продавец · ${esc(item.supplier_article)}`].filter(Boolean);
    return `<header class="review-card-heading">${cover(item)}
      <div class="review-product-title"><h2>${esc(item.product_name || "Заявка на возврат")}</h2>
        <p class="return-identity">${identifiers.map(value => `<span>${value}</span>`).join("")}</p></div>
      <span data-return-status class="${item.status_label ? "tag" : "review-meta"}">${esc(item.status_label || "Статус не определён")}</span></header>`;
  }

  function texts(item) {
    const lines = [["Причина возврата", item.reason], ["Комментарий покупателя", item.comment]];
    const content = lines.filter(([, value]) => value).map(([label, value]) =>
      `<div class="return-copy"><strong>${label}</strong><p>${esc(value)}</p></div>`).join("");
    return content ? `<div class="return-messages">${content}</div>` : "";
  }

  function claimFacts(item) {
    return facts([["Заказ", dateText(item.order_at)], ["Выкуп", dateText(item.buyout_at)], ["Создана", dateText(item.created_at)],
      ["Обновлена в WB", dateText(item.updated_at)], [item.amount_source === "linked_order" ? "Стоимость заказа" : item.amount_source === "seller_claim" ? "Стоимость в заявке WB" : "Стоимость", price(item.amount, item.currency)],
      ["Решение", item.decision_label], ["Подробности решения", item.status_detail_label]]);
  }

  function preview(item) {
    return `<article class="card review-card return-card" data-return-id="${esc(item.request_number)}">${heading(item)}${texts(item)}${claimFacts(item)}
      <div class="review-row-actions"><a class="review-open" href="${esc(claimUrl(item))}" data-open-return="${esc(item.request_number)}">Открыть заявку</a>${deadline(item)}</div></article>`;
  }

  function links(item) {
    const entries = [];
    if (item.chat_id) entries.push(["Открыть связанный чат", "/?" + new URLSearchParams({
      account_id: item.account_id, chat_id: item.chat_id, request_number: item.request_number,
    })]);
    for (const review of item.reviews || []) {
      if (!review.feedback_id || review.account_id !== item.account_id) continue;
      entries.push([`Открыть отзыв ${review.feedback_id}`, "/workspace?" + new URLSearchParams({section: "reviews", account_id: item.account_id, feedback_id: review.feedback_id})]);
    }
    for (const report of item.reports || []) {
      if (!report.id || !report.chat_id || report.account_id !== item.account_id) continue;
      entries.push([`Открыть отчёт № ${report.id}${report.report_date ? " · " + dateText(report.report_date) : ""}`,
        "/?" + new URLSearchParams({account_id: item.account_id, chat_id: report.chat_id, report_id: report.id})]);
    }
    return entries.length ? `<nav class="return-links" aria-label="Связанные записи">${entries.map(([label, url]) =>
      `<a class="button-link" href="${esc(url)}">${esc(label)}</a>`).join("")}</nav>` : "";
  }

  function historyRows(history) {
    return history.map((row) => `<article class="return-history-line"><strong>Операция WB ${esc(row.sale_id)}</strong>
      ${facts([["Дата операции", WbReviewWorkspace.reviewDate(row.event_date)], ["Артикул WB", row.nm_id], ["Сумма по отчёту WB", price(row.amount, row.currency)]])}
      ${row.chat_id && row.account_id ? chatLink(row.account_id, row.chat_id) : ""}</article>`).join("");
  }

  function media(item) {
    const files = WbCustomerMedia.entries(item, "return");
    if (!files.length) return "";
    const labels = {photo: "Фото", video: "Видео", file: "Вложение"};
    const rows = files.map((file, index) => {
      const label = labels[file.kind] + " " + (index + 1);
      if (file.stream || !file.href || file.kind === "file") {
        return '<div class="return-attachment">' + WbCustomerMedia.links(file, label) + '</div>';
      }
      const url = esc(file.href);
      if (file.kind === "photo") return `<div class="return-attachment">
        <a class="return-photo" target="_blank" rel="noopener noreferrer" href="${url}">
          <img loading="lazy" referrerpolicy="no-referrer" src="${url}" alt=""><span>${label}</span></a>
        ${WbCustomerMedia.fallback(file)}</div>`;
      return `<div class="return-video"><video controls preload="none" src="${url}" aria-label="${label}"></video>
        ${WbCustomerMedia.links(file, "Открыть видео " + (index + 1))}</div>`;
    });
    return '<section class="return-section"><h3>Фото и видео покупателя</h3><div class="return-media">' + rows.join("") + '</div></section>';
  }

  document.addEventListener("error", event => {
    if (event.target.matches?.("img.return-cover")) {
      event.target.remove();
      return;
    }
    if (!event.target.matches?.(".return-media img, .return-media video")) return;
    const note = document.createElement("small");
    note.textContent = "Предпросмотр недоступен";
    event.target.replaceWith(note);
  }, true);

  function details(item) {
    const order = item.order;
    const history = item.related_history || [];
    return `${heading(item)}${texts(item)}${claimFacts(item)}${deadline(item)}
      ${facts([["Размер", item.size_name], ["Дата доставки", dateText(item.delivery_at)], ["Номер заказа WB", item.marketplace_order_id],
        ["Причина решения WB", /^\d+$/.test(item.wb_reason || "") ? "" : item.wb_reason], ["Комментарий WB", item.wb_comment]])}
      ${media(item)}${links(item)}
      ${order ? `<details class="return-more return-section" data-return-order ${state.returnOrderOpen ? "open" : ""}><summary>Открыть связанный заказ</summary>
        ${facts([["Заказ WB", order.order_id || order.rid], ["Статус заказа", order.status], ["Дата заказа", dateText(order.order_date)], ["Стоимость", price(order.order_price, order.currency)]])}</details>` : ""}
      ${history.length ? `<section class="return-section"><h3>Операции по этому заказу из отчёта WB</h3>${historyRows(history)}</section>` : ""}`;
  }

  function pages(page, total, history = false) {
    if (total <= 1) return "";
    const attr = history ? "data-return-history-page" : "data-return-page";
    const title = history ? "истории операций" : "заявок";
    return `<nav class="list-pages review-pages" aria-label="Страницы ${title}">
      <button type="button" ${attr}="${page - 1}" ${page <= 1 ? "disabled" : ""} aria-label="Предыдущая страница ${title}"><i class="ws-glyph ws-back" aria-hidden="true"></i></button>
      <span>${esc(page)} / ${esc(total)}</span><button type="button" ${attr}="${page + 1}" ${page >= total ? "disabled" : ""} aria-label="Следующая страница ${title}"><i class="ws-glyph ws-next" aria-hidden="true"></i></button></nav>`;
  }

  function toolbar() {
    const target = $("#toolbar");
    if (target.firstElementChild?.dataset.returnToolbar === state.account) return;
    target.innerHTML = `<div class="review-toolbar" data-return-toolbar="${esc(state.account)}"><label class="return-search">Номер заявки
      <input id="workspaceSearch" class="search" type="search" maxlength="180" placeholder="Номер или UUID заявки" value="${esc(state.search)}"></label>
      <div class="return-warning-settings" data-deadline-settings>${document.documentElement.dataset.ownerThemes === "yes"
        ? '<details data-deadline-pending inert aria-hidden="true"><summary><span>Предупреждение о сроке</span><span class="deadline-value">00 мин</span></summary></details>'
        : ""}</div></div>`;
    const input = $("#workspaceSearch");
    input.addEventListener("input", () => {
      state.search = input.value;
      state.returnPage = 1;
      state.request++;
      clearTimeout(filterTimer);
      saveWorkspaceSection();
      filterTimer = setTimeout(() => { if (input.isConnected) render(); }, 220);
    });
  }

  function protectInteraction() {
    return state.section === "returns" && Boolean(document.activeElement?.closest("#toolbar, #content, #cabinetTabs, #cabinetMenu")
      || document.querySelector("dialog[open], [data-return-decision] form") || window.getSelection()?.isCollapsed === false
      || [...document.querySelectorAll(".return-media video")].some((video) => !video.paused && !video.ended));
  }

  function requestChanged({accountId, requestNumber}) {
    if (state.section !== "returns" || state.account !== accountId || (state.returnId && state.returnId !== requestNumber)) return;
    render();
  }

  function journalQuery() {
    const query = new URLSearchParams({account_id: state.account});
    if (state.returnId) query.set("request_number", state.returnId);
    else {
      query.set("q", state.search.trim());
      query.set("page", state.returnPage);
      query.set("page_size", 50);
      query.set("history_page", state.returnHistoryPage);
      query.set("history_page_size", 25);
    }
    return "/api/workspace/returns?" + query;
  }

  async function refreshProtectedDeadlines() {
    // Keep editors and focus intact while withdrawing or updating a time that WB changed.
    if (state.section !== "returns") return;
    const note = $("#sourceNote");
    if (!note.classList.contains("error") && (!note.hasChildNodes() || note.querySelector("[data-return-updates]"))) {
      showUpdateStatus();
    }
    const request = state.request;
    const slots = [...document.querySelectorAll("#content [data-claim-clock]")];
    if (!slots.length) return;
    const payload = await getJson(journalQuery());
    if (request !== state.request || state.section !== "returns") return;
    WbReturnDeadlines.showSettings($("[data-deadline-settings]"), payload.deadline_warning);
    const rows = new Map(payload.items.filter(item => item.account_id === state.account).map(item => [item.request_number, item]));
    for (const slot of slots) {
      if (!slot.isConnected) continue;
      const number = state.returnId || slot.closest("[data-return-id]")?.dataset.returnId;
      const item = rows.get(number);
      const stamp = item?.auto_approve_at || "";
      const status = slot.closest(".return-card")?.querySelector("[data-return-status]");
      if (item && status) {
        status.className = item.status_label ? "tag" : "review-meta";
        status.textContent = item.status_label || "Статус не определён";
      }
      if (slot.dataset.clock !== stamp) {
        WbReturnDeadlines.mount(slot, stamp);
        const summary = slot.closest("[data-return-summary]");
        if (summary) summaries.delete(summary);
      }
    }
  }

  async function display(request, background) {
    clearTimeout(filterTimer);
    const active = () => state.request === request && !(background && protectInteraction());
    const content = $("#content");
    if (!watching && window.WbReturnDecision) {
      WbReturnDecision.watch(requestChanged);
      watching = true;
    }
    if (state.returnId) {
      if (!$("#toolbar [data-return-list]")) {
        $("#toolbar").innerHTML = '<button type="button" class="button-link review-back" data-return-list><i class="ws-glyph ws-back" aria-hidden="true"></i>К списку заявок</button>';
        $("[data-return-list]").addEventListener("click", async () => {
          if (history.state?.returnFromAccount === state.account) { history.back(); return; }
          const previous = state.returnId;
          state.returnId = "";
          state.returnOrderOpen = false;
          await render(state.returnListScroll);
          focusClaim(previous);
        });
      }
      const payload = await getJson(journalQuery());
      if (!active()) return;
      WbReturnDeadlines.configure(payload.deadline_warning);
      showUpdateStatus();
      const item = payload.items.find((row) => row.account_id === state.account && row.request_number === state.returnId);
      if (!item) {
        content.innerHTML = `<section class="card empty"><h2>Заявка не найдена в этом кабинете</h2><p>${esc(state.returnId)}</p></section>`;
        WbReturnDeadlines.update();
        return;
      }
      const previousDecision = content.querySelector("[data-return-decision]");
      if (!previousDecision) {
        content.innerHTML = '<article class="card review-card return-card return-detail"><div data-return-summary></div><div data-return-decision></div></article>';
      }
      const summary = content.querySelector("[data-return-summary]");
      const markup = details(item);
      if (summaries.get(summary) !== markup) {
        summaries.set(summary, markup);
        summary.innerHTML = markup;
        summary.querySelector("[data-return-order]")?.addEventListener("toggle", (event) => {
          if (!event.currentTarget.isConnected) return;
          state.returnOrderOpen = event.currentTarget.open;
          syncUrl();
          saveWorkspaceSection();
        });
      }
      WbReturnDeadlines.update();
      if (window.WbReturnDecision) await WbReturnDecision.mount(content.querySelector("[data-return-decision]"), {
        accountId: item.account_id, requestNumber: item.request_number,
        onChanged: () => requestChanged({accountId: item.account_id, requestNumber: item.request_number}),
      });
      if (previousDecision && background && !protectInteraction()) window.WbReturnDecision?.reload(previousDecision);
      return;
    }
    toolbar();
    const settings = $("[data-deadline-settings]");
    let payload;
    try {
      payload = await getJson(journalQuery());
    } finally {
      if (active()) settings?.querySelector("[data-deadline-pending]")?.remove();
    }
    if (!active()) return;
    WbReturnDeadlines.showSettings(settings, payload.deadline_warning);
    if (state.returnPage > payload.pages) { state.returnPage = Math.max(1, payload.pages); return render(); }
    if (!state.search.trim() && state.returnHistoryPage > payload.history_pages) { state.returnHistoryPage = Math.max(1, payload.history_pages); return render(); }
    showUpdateStatus();
    const rows = payload.items.map(preview).join("") || `<section class="card empty"><h2>${state.search.trim() ? "Заявка с таким номером не найдена" : "Сохранённых заявок нет"}</h2></section>`;
    const ledger = !state.search.trim() && payload.history_total ? `<details class="card return-ledger" ${state.returnHistoryOpen ? "open" : ""}>
      <summary>Операции по отчёту WB <small>${esc(payload.history_total)}</small></summary>${historyRows(payload.history)}
      ${pages(payload.history_page, payload.history_pages, true)}</details>` : "";
    content.innerHTML = `<section class="review-results" aria-label="Список заявок"><p class="review-list-title">Найдено заявок <strong>${esc(payload.total)}</strong></p>
      ${rows}${pages(payload.page, payload.pages)}</section>${ledger}`;
    content.querySelector(".return-ledger")?.addEventListener("toggle", (event) => {
      if (event.currentTarget.isConnected) { state.returnHistoryOpen = event.currentTarget.open; saveWorkspaceSection(); }
    });
    WbReturnDeadlines.update();
  }

  function focusClaim(id) {
    if (state.section === "returns") $(`[data-open-return="${CSS.escape(id)}"]`)?.focus({preventScroll: true});
  }

  document.getElementById("content").addEventListener("click", async (event) => {
    if (state.section !== "returns") return;
    const link = event.target.closest("[data-open-return]");
    if (link) {
      if (event.button !== 0 || event.ctrlKey || event.shiftKey || event.altKey || event.metaKey) return;
      event.preventDefault();
      state.returnListScroll = window.scrollY;
      saveWorkspaceSection();
      state.returnId = link.dataset.openReturn;
      state.returnOrderOpen = false;
      history.pushState({returnFromAccount: state.account}, "", link.href);
      await render(0);
      $("[data-return-list]")?.focus({preventScroll: true});
      return;
    }
    const button = event.target.closest("[data-return-page], [data-return-history-page]");
    if (!button) return;
    const historyPage = button.dataset.returnHistoryPage;
    if (historyPage) state.returnHistoryPage = Number(historyPage);
    else state.returnPage = Number(button.dataset.returnPage);
    await render(historyPage ? null : 0);
    const next = historyPage ? $(".return-ledger summary") : $("[data-open-return]");
    next?.focus({preventScroll: true});
  });

  window.addEventListener("popstate", async () => {
    const params = new URLSearchParams(location.search);
    if (params.get("section") !== "returns" || !state.meta) return;
    const account = params.get("account_id");
    if (!state.meta.accounts.some((entry) => entry.id === account)) return;
    const previous = state.returnId;
    state.activeCabinet = account;
    state.section = "returns";
    if (!state.openCabinets.includes(account)) state.openCabinets.push(account);
    restoreWorkspaceSection(account, "returns");
    state.returnId = params.get("request_number") || "";
    state.returnOrderOpen = params.get("panel") === "order";
    renderCabinetTabs();
    await render(state.returnId ? 0 : state.returnListScroll);
    if (!state.returnId && previous) focusClaim(previous);
  });

  return Object.freeze({display, protectInteraction, refreshProtectedDeadlines});
})();
