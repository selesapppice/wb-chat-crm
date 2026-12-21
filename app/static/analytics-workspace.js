"use strict";

window.WbAnalyticsWorkspace = (() => {
  const tabs = {overview: "Обзор", reviews: "Отзывы", negative: "Негатив", returns: "Возвраты", finance: "Финансы",
    products: "Товары", staff: "Сотрудники",
    ...(document.documentElement.dataset.analyticsSources === "yes" ? {sources: "Источники"} : {}), pult: "ИИ"};
  const periods = {all: "Всё время", day: "День", week: "Неделя", month: "Месяц", custom: "Свой период"};
  const rolling = {today:"Сегодня","7":"Последние 7 дней","30":"Последние 30 дней","3months":"Последние 3 месяца"};
  const key = "wbcrm.analytics.period";
  const iso = date => date.toISOString().slice(0, 10);
  const today = () => new Intl.DateTimeFormat("sv-SE", {timeZone: "Europe/Moscow", year: "numeric", month: "2-digit", day: "2-digit"}).format(new Date());
  const asDate = value => new Date(value + "T12:00:00Z");
  function valid(value) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(value || "")) return false;
    const date = asDate(value);
    return !Number.isNaN(date.valueOf()) && iso(date) === value;
  }
  function dates(period, anchor, from, to) {
    if (period === "all") return ["", ""];
    if (period === "custom") return [from, to];
    const start = asDate(anchor), end = asDate(anchor);
    if (period === "week") {
      start.setUTCDate(start.getUTCDate() - (start.getUTCDay() + 6) % 7);
      end.setTime(start.getTime());
      end.setUTCDate(end.getUTCDate() + 6);
    } else if (period === "month") {
      start.setUTCDate(1);
      end.setUTCMonth(end.getUTCMonth() + 1, 0);
    }
    return [iso(start), iso(end)];
  }
  function filters(request) {
    const tab = state.analyticsTab;
    const stored = tab === "pult" ? readJson(key+".pult",readJson(key,{})) : readJson(key,{});
    const previousCustom = valid(state.dateFrom) && valid(state.dateTo);
    const period = Object.hasOwn(periods,stored.period) || (tab === "pult" && Object.hasOwn(rolling,stored.period))
      ? stored.period : previousCustom ? "custom" : "all";
    const anchor = valid(stored.anchor) ? stored.anchor : today();
    const [dateFrom, dateTo] = dates(period, anchor, valid(stored.from) ? stored.from : previousCustom ? state.dateFrom : anchor,
      valid(stored.to) ? stored.to : previousCustom ? state.dateTo : anchor);
    const accountId = state.analyticsAccount;
    const query = new URLSearchParams({account_id: accountId, period, anchor});
    if (dateFrom && dateTo) { query.set("date_from", dateFrom); query.set("date_to", dateTo); }
    const shift = readJson(key + ".shift", {});
    if (tab === "staff" && shift.enabled) {
      const start = shift.from || "", end = shift.to || "";
      query.set("period","shift");
      query.delete("date_from"); query.delete("date_to");
      if (start && end) { query.set("shift_from",start); query.set("shift_to",end); }
      return {accountId,period:"shift",anchor,dateFrom:"",dateTo:"",shiftFrom:start,shiftTo:end,query,request,
        isCurrent: () => state.section === "analytics" && state.analyticsTab === tab && state.request === request &&
        (tab === "pult" || state.analyticsAccount === accountId)};
    }
    return {accountId, period, anchor, dateFrom, dateTo, query, request,
      isCurrent: () => state.section === "analytics" && state.analyticsTab === tab && state.request === request &&
        (tab === "pult" || state.analyticsAccount === accountId)};
  }
  function periodToolbar(ctx) {
    const form = document.createElement("form");
    const isPult = state.analyticsTab === "pult";
    const periodKey = isPult ? key+".pult" : key;
    const choices = isPult ? {...periods,...rolling} : state.analyticsTab === "staff" ? {...periods,shift:"Смена"} : periods;
    const isRolling = isPult && Object.hasOwn(rolling,ctx.period);
    const fmt = date => asDate(date).toLocaleDateString("ru-RU", {timeZone: "UTC"});
    const range = ctx.dateFrom === ctx.dateTo ? fmt(ctx.dateFrom || ctx.anchor)
      : fmt(ctx.dateFrom) + " — " + fmt(ctx.dateTo);
    form.className = isPult ? "pult-period" : "an-period";
    form.dataset.anPeriod = "";
    form.innerHTML = `
      <label>Период<select class="select" name="period" aria-label="Период">${Object.entries(choices).map(([id,label]) => `<option value="${id}" ${ctx.period === id ? "selected" : ""}>${label}</option>`).join("")}</select></label>
      ${ctx.period === "shift" ? `<label>Начало смены<input name="from" class="select" type="datetime-local" required value="${escapeHtml(ctx.shiftFrom)}"></label>
        <label>Конец смены<input name="to" class="select" type="datetime-local" required value="${escapeHtml(ctx.shiftTo)}"></label><button class="button-link" type="submit">Применить</button>`
        : ctx.period === "custom" ? WbRangePicker.button("Даты")
        : ctx.period === "all" || isRolling ? "" : `<label>${ctx.period === "day" ? "Дата" : "Дата в периоде"}<input name="anchor" class="select" type="date" required value="${ctx.anchor}"></label>`}
      `;
    if (isPult) {
      for (const label of form.querySelectorAll("label")) {
        label.classList.add("ov-picker");
        const caption = document.createElement("span");
        caption.textContent = label.firstChild.textContent;
        label.firstChild.replaceWith(caption);
      }
    } else {
      const note = document.createElement("small");
      note.textContent = (ctx.period === "all" ? "Все сохранённые даты" : ctx.period === "shift" ? "До конца смены, не включая время окончания" : ctx.period === "custom" ? "Даты включительно" : range) + " · МСК";
      form.append(note);
    }
    function refreshFilters(control) {
      render();
      document.querySelector("[data-an-period] " + control)?.focus({preventScroll:true});
    }
    function save(fields, control) {
      localStorage.setItem(periodKey, JSON.stringify({...readJson(periodKey, {}), anchor: ctx.anchor, ...fields}));
      window.WbAnalyticsDimensions.resetPages();
      refreshFilters(control);
    }
    function chooseRange(trigger) {
      WbRangePicker.open(trigger, {
        from: isRolling ? "" : ctx.dateFrom, to: isRolling ? "" : ctx.dateTo,
        whole: true, max: isPult ? today() : "",
        apply(from, to, all) {
          if (!isPult) localStorage.setItem(key + ".shift", JSON.stringify({...readJson(key + ".shift",{}), enabled:false}));
          save({period:all ? "all" : "custom", from, to}, all ? '[name="period"]' : '[data-range-picker]');
        }
      });
    }
    const picker = form.querySelector("[data-range-picker]");
    if (picker) {
      WbRangePicker.show(picker,ctx.dateFrom,ctx.dateTo);
      picker.onclick = () => chooseRange(picker);
    }
    form.elements.period.onchange = event => {
      const period = event.target.value;
      if (period === "custom") {
        event.target.value = ctx.period;
        chooseRange(event.target);
        return;
      }
      const shift = readJson(key + ".shift",{});
      if (!isPult) localStorage.setItem(key + ".shift",JSON.stringify({...shift,enabled: period === "shift"}));
      if (period === "shift") { WbAnalyticsDimensions.resetPages(); refreshFilters('[name="period"]'); return; }
      const kept = readJson(periodKey, {});
      save({period, from: kept.from || ctx.dateFrom || ctx.anchor, to: kept.to || ctx.dateTo || ctx.anchor}, '[name="period"]');
    };
    if (form.elements.anchor) form.elements.anchor.onchange = event => { if (valid(event.target.value)) save({anchor: event.target.value}, '[name="anchor"]'); };
    form.onsubmit = event => {
      event.preventDefault();
      if (ctx.period !== "shift") return;
      const from = form.elements.from, to = form.elements.to;
      to.setCustomValidity(from.value >= to.value ? "Конец смены должен быть позже начала." : "");
      if (form.reportValidity()) {
        localStorage.setItem(key + ".shift",JSON.stringify({enabled:true,from:from.value,to:to.value}));
        WbAnalyticsDimensions.resetPages(); refreshFilters('[type="submit"]');
      }
    };
    form.oninput = () => form.elements.to?.setCustomValidity("");
    return form;
  }
  function showCurrent(navigation) {
    const current = navigation.querySelector('[aria-current="page"]');
    if (!current) return;
    const rect = current.getBoundingClientRect();
    const box = navigation.getBoundingClientRect();
    if (rect.right > box.right) navigation.scrollLeft += rect.right - box.right + 5;
    if (rect.left < box.left) navigation.scrollLeft += rect.left - box.left - 5;
  }
  let fitTabs;
  const resize = new ResizeObserver(entries => {
    for (const {target} of entries) if (target.isConnected) {
      fitTabs?.();
      showCurrent(target);
    }
  });
  function mount(request) {
    const ctx = filters(request);
    const form = periodToolbar(ctx);
    if (state.analyticsTab === "pult") {
      $("#toolbar").replaceChildren();
      ctx.periodForm = form;
    } else $("#toolbar").replaceChildren(form);
    const content = $("#content");
    const host = $("#analyticsNavigation");
    if (!host.querySelector(".an-tabs")) host.innerHTML = `<nav class="analytics-tabs an-tabs" aria-label="Разделы аналитики">${Object.entries(tabs).map(([id,label]) =>
      `<button type="button" data-analytics-tab="${id}" class="${id === state.analyticsTab ? "active" : ""}" aria-current="${id === state.analyticsTab ? "page" : "false"}">${label}</button>`).join("")}</nav>`;
    content.innerHTML = `<div class="an-view" data-an-main></div><div class="an-view" data-an-legacy></div>`;
    const navigation = host.querySelector(".an-tabs");
    for (const button of navigation.querySelectorAll("[data-analytics-tab]")) {
      const active = button.dataset.analyticsTab === state.analyticsTab;
      button.classList.toggle("active", active);
      button.setAttribute("aria-current", active ? "page" : "false");
    }
    if (!navigation.id) {
      resize.disconnect();
      navigation.id = "analyticsTabs";
      fitTabs = WbCabinetPicker.bindStrip(navigation, "разделы аналитики");
      resize.observe(navigation);
    }
    fitTabs();
    showCurrent(navigation);
    navigation.onkeydown = event => {
      if (event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      const buttons = [...navigation.querySelectorAll("button")];
      const i = buttons.indexOf(event.target);
      const n = buttons.length;
      const next = {Home: 0, End: n-1, ArrowLeft: (i+n-1)%n, ArrowRight: (i+1)%n};
      if (i < 0 || !Object.hasOwn(next, event.key)) return;
      event.preventDefault();
      buttons[next[event.key]].focus();
    };
    navigation.onclick = event => {
      const id = event.target.closest("[data-analytics-tab]")?.dataset.analyticsTab;
      if (!Object.hasOwn(tabs,id) || id === state.analyticsTab) return;
      state.analyticsTab = id;
      saveWorkspaceSection();
      render(0);
      host.querySelector('[data-analytics-tab="' + id + '"]')?.focus({preventScroll:true});
    };
    const main = content.querySelector("[data-an-main]"), legacy = content.querySelector("[data-an-legacy]");
    const committed = [ctx.dateFrom, ctx.dateTo].filter((v,i,a) => v && (!i || v !== a[0]))
      .map(date => date.split("-").reverse().join(".")).join(" — ");
    $("#sourceNote").textContent = !ctx.periodForm && ctx.period === "custom" && committed ? "Данные за " + committed : "";
    return {ctx, main, legacy};
  }
  function error(container, ex) {
    container.innerHTML = `<section class="card an-empty" role="status"><h2>Данные не открылись</h2><p>${escapeHtml(ex.message || "Не удалось получить данные раздела.")}</p><button class="button-link" type="button">Повторить</button></section>`;
    container.querySelector("button").onclick = () => {
      render();
      document.querySelector('.an-tabs [aria-current="page"]')?.focus();
    };
  }
  function pendingEdits(focus = false) {
    for (const form of document.querySelectorAll("[data-threshold-form]")) {
      const field = form.elements.threshold;
      if (field.disabled) continue;
      const saving = form.querySelector("button[type=submit]").disabled;
      if (!saving && field.selectedOptions[0]?.defaultSelected) continue;
      if (focus) {
        if (!saving) form.querySelector("[data-threshold-status]").textContent =
          "Сохраните порог или верните прежнюю оценку перед обновлением.";
        field.focus();
      }
      return true;
    }
    const pending = [...document.querySelectorAll("[data-fin-article], [data-an-period] input")]
      .find(el => el.value !== el.defaultValue);
    if (pending && focus) {
      $("#sourceNote").textContent = "Сначала примените изменения фильтра.";
      pending.focus();
    }
    return Boolean(pending);
  }
  function protectInteraction() {
    if (state.section !== "analytics") return false;
    return pendingEdits() || Boolean(document.activeElement?.closest("#analyticsScopeWrap, #toolbar, .an-view, .an-tabs") ||
      document.querySelector("#anCabinetMenu:not([hidden])") ||
      document.querySelector("[data-an-main] details[open], [data-an-legacy] details[open]"));
  }
  return {mount, error, protectInteraction, pendingEdits, tabs};
})();
