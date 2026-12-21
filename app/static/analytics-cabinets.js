"use strict";

window.WbAnalyticsCabinets = (() => {
  const available = () => {
    const allowed = state.meta?.analytics_allowed_ids;
    const accounts = state.meta?.accounts || [];
    return Array.isArray(allowed) ? accounts.filter(a => allowed.includes(a.id)) : accounts;
  };
  const personal = () => {
    const opened = new Set(state.openCabinets);
    return available().filter(a => opened.has(a.id));
  };
  const split = value => String(value || "").split(",");
  const isMultiple = scope => scope === "all" || split(scope).length > 1;
  const includes = (scope, id) => available().some(a => a.id === id) &&
    (scope === "all" || split(scope).includes(id));
  function label(scope) {
    if (scope === "all") return "Мои кабинеты";
    const ids = split(scope);
    if (ids.length > 1) return "Кабинетов · " + ids.length;
    return available().find(a => a.id === scope)?.name || "Выберите кабинеты";
  }

  // Never send "all" for a personal subset. Unknown IDs block the query
  // instead of silently turning an expired deep link into a wider scope.
  function normalize(value) {
    const rows = personal();
    if (!rows.length) return "";
    const ids = new Set(value === "all" ? rows.map(a => a.id) : split(value));
    const valid = rows.filter(a => ids.has(a.id));
    if (ids.size !== valid.length) return "";
    // A personal default saved on the server can differ from this window's tabs.
    // Send an explicit list whenever "all" would narrow the selected group.
    const defaults = state.meta?.analytics_default_ids;
    const sameDefault = !Array.isArray(defaults) ||
      (defaults.length === valid.length && valid.every(a => defaults.includes(a.id)));
    if (sameDefault && valid.length === available().length && (value === "all" || valid.length > 1)) return "all";
    return valid.map(a => a.id).join(",");
  }
  function restoreLink(value) {
    if (value !== "all") {
      const ids = split(value);
      if (!ids.every(id => available().some(a => a.id === id))) return "";
      state.openCabinets = [...new Set([...state.openCabinets, ...ids])];
    }
    return normalize(value);
  }
  function followTabs(next) {
    const scope = state.analyticsAccount;
    if (!scope || scope === "all") return scope;
    const ids = split(scope);
    if (personal().every(a => ids.includes(a.id))) return "all";
    return ids.filter(id => next.includes(id)).join(",") || "all";
  }

  function bind(apply) {
    // Replace the single label only once, keeping the native select for old
    // change listeners. The checked boxes are a private draft until Apply.
    const old = document.getElementById("analyticsScopeWrap");
    const select = document.getElementById("accountSelect");
    const wrap = document.createElement("div");
    wrap.id = old.id;
    wrap.hidden = old.hidden;
    wrap.className = "an-cabinets";
    wrap.innerHTML = `
      <label for="anCabinetTrigger" id="anCabinetLabel">Кабинет</label>
      <button id="anCabinetTrigger" type="button" aria-expanded="false" aria-haspopup="dialog"
          aria-labelledby="anCabinetLabel anCabinetValue" aria-controls="anCabinetMenu"><span id="anCabinetValue"></span>
        <svg width="16" height="16" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor"
          stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="m4 6 4 4 4-4"/></svg>
      </button>
      <form class="cabinet-picker-panel" id="anCabinetMenu" role="dialog" aria-label="Кабинеты для аналитики" hidden>
        <input class="search" type="search" placeholder="Поиск кабинета" aria-label="Поиск кабинета" autocomplete="off">
        <div id="anCabinetScope"></div>
        <div class="cabinet-bulk" hidden>
          <button type="button" data-select="all" aria-controls="anCabinetList" aria-describedby="anCabinetScope">Выбрать все</button>
          <button type="button" data-select="none" aria-controls="anCabinetList" aria-describedby="anCabinetScope">Снять выбор</button>
        </div>
        <div id="anCabinetList" class="cabinet-picker-list" role="group" aria-labelledby="anCabinetScope"></div>
        <p class="cabinet-picker-status" role="status"></p>
        <div class="cabinet-picker-actions">
          <button type="button" data-cancel>Отмена</button><button type="submit">Применить</button>
        </div>
      </form>`;
    select.tabIndex = -1;
    select.setAttribute("aria-hidden", "true");
    wrap.append(select);
    old.replaceWith(wrap);
    const get = selector => wrap.querySelector(selector);
    const form = get("form"), trigger = get("#anCabinetTrigger"), text = get("#anCabinetValue");
    const search = get("input[type=search]"), list = get("#anCabinetList"), scope = get("#anCabinetScope");
    const status = get("[role=status]"), submit = get("[type=submit]");
    const draft = () => Array.from(list.querySelectorAll("input:checked"), box => box.value);
    const fold = value => value.trim().toLocaleLowerCase("ru").replace(/ё/g, "е");
    const bulk = WbCabinetPicker.bindBulk(get(".cabinet-bulk"), list, refresh);
    let revision;
    function refresh() {
      const q = fold(search.value);
      let shown = 0;
      for (const row of list.children) {
        row.hidden = !row.dataset.search.includes(q);
        if (!row.hidden) shown++;
      }
      bulk(shown);
      scope.textContent = q ? "Только найденные · " + shown : "Мои кабинеты";
      const count = draft().length;
      status.textContent = (!shown && q ? "Совпадений нет. " : "") +
        (count ? "Выбрано " + count + " из " + list.children.length : "Выберите хотя бы один кабинет");
      submit.disabled = !count;
    }
    function fit() {
      if (form.hidden) return;
      const frame = trigger.getBoundingClientRect();
      const viewport = window.visualViewport;
      const width = viewport?.width ?? innerWidth, height = viewport?.height ?? innerHeight;
      const x = viewport?.offsetLeft || 0, y = viewport?.offsetTop || 0;
      const max = Math.min(445, height - 20);
      const top = Math.max(y + 10, Math.min(frame.bottom + 5, y + height - max - 10));
      form.style.maxHeight = max + "px";
      form.style.top = top + "px";
      form.style.left = Math.max(x + 10, Math.min(frame.left, x + width - form.offsetWidth - 10)) + "px";
    }
    function close(refocus) {
      if (form.hidden) return;
      form.hidden = true;
      trigger.setAttribute("aria-expanded", "false");
      if (refocus) trigger.focus({preventScroll:true});
    }
    function open() {
      list.replaceChildren();
      for (const account of personal()) {
        const row = document.createElement("label"), box = document.createElement("input");
        row.dataset.search = fold(account.name + " " + account.id);
        box.type = "checkbox";
        box.checked = includes(state.analyticsAccount, account.id);
        box.value = account.id;
        row.append(box, document.createTextNode(account.name));
        list.append(row);
      }
      search.value = "";
      refresh();
      form.hidden = false;
      trigger.setAttribute("aria-expanded", "true");
      list.scrollTop = form.scrollTop = 0;
      fit();
      search.focus({preventScroll:true});
    }

    trigger.addEventListener("click", () => form.hidden ? open() : close(true));
    search.addEventListener("input", () => { refresh(); list.scrollTop = 0; });
    search.addEventListener("keydown", event => { if (event.key === "Enter") event.preventDefault(); });
    list.addEventListener("change", refresh);
    form.addEventListener("submit", event => {
      event.preventDefault();
      const next = normalize(draft().join(","));
      if (!next || submit.disabled) return;
      close(true);
      apply(next);
    });
    get("[data-cancel]").addEventListener("click", () => close(true));
    wrap.addEventListener("keydown", event => {
      if (event.key === "Escape" && !form.hidden) {
        event.preventDefault();
        event.stopPropagation();
        close(true);
      }
    });
    document.addEventListener("pointerdown", event => { if (!wrap.contains(event.target)) close(false); });
    wrap.addEventListener("focusout", event => { if (event.relatedTarget && !wrap.contains(event.relatedTarget)) close(false); });
    window.addEventListener("resize", fit);
    window.visualViewport?.addEventListener("resize", fit);
    window.addEventListener("scroll", fit, {passive:true});
    select.addEventListener("change", () => {
      const next = normalize(select.value);
      if (next) apply(next);
    });
    return function update() {
      const value = state.analyticsAccount;
      const rows = personal();
      const key = JSON.stringify([value, rows.map(a => [a.id, a.name])]);
      if (wrap.hidden || revision !== key) close(false);
      if (revision === key) return;
      revision = key;
      const names = rows.filter(a => includes(value, a.id)).map(a => a.name);
      text.textContent = names.length > 1 && names.length === rows.length ? "Мои кабинеты" : label(value);
      trigger.title = names.join(", ") || "Выберите кабинеты";
      trigger.disabled = !rows.length;
      const options = [new Option("Мои кабинеты", "all"), ...rows.map(a => new Option(a.name, a.id))];
      if (value.includes(",")) options.push(new Option(text.textContent, value));
      select.replaceChildren(...options);
      select.value = value;
    };
  }
  return {bind, normalize, restoreLink, followTabs, isMultiple, includes, label};
})();
