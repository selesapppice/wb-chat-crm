"use strict";

window.WbCabinetPicker = {
  windowIcon: '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><g stroke-width="1.6"><path d="M7.25 3.75h-2.5a2 2 0 0 0-2 2v7.5a2 2 0 0 0 2 2h7.5a2 2 0 0 0 2-2v-2.5"/><path d="M10.75 2.75h4.5v4.5M15 3 8.5 9.5"/></g></svg>',
  storagePrefix() {
    // Unscoped drafts from older installs must never be shown to a different user.
    const scope = document.documentElement.dataset.crmUserScope;
    if (!/^user-\d+$/.test(scope) && scope !== "pre-setup") {
      throw new Error("Не удалось определить учётную запись CRM для черновиков");
    }
    return `wbcrm.scope.${scope}.`;
  },
  storage() {
    const prefix = this.storagePrefix();
    const shared = window.localStorage, tab = window.sessionStorage;
    const flag = prefix + "dedicated";
    if (new URLSearchParams(location.search).get("crm_window") === "1") tab.setItem(flag, "1");
    const separate = tab.getItem(flag) === "1";
    const personal = document.documentElement.dataset.cabinetDefaults;
    const key = "wbcrm.visibleAccounts";
    const active = "wbcrm.account";
    const isolated = k => separate && [key, "appliedDefaults", "wbcrm.settings.openTab", "wbcrm.analyticsAccount"].includes(k);
    const tabs = separate ? tab : shared;
    if (personal && (personal !== tabs.getItem(prefix + "appliedDefaults") || !tab.getItem(prefix + "initialized"))) {
      tabs.setItem(prefix + "appliedDefaults", personal);
      tabs.setItem(prefix + key, personal);
    }
    if (personal) tab.setItem(prefix + "initialized", "1");
    this.separate = separate;
    return Object.freeze({
      getItem(k) {
        if (k === active) return tab.getItem(prefix + k) ?? shared.getItem(prefix + k);
        if (isolated(k)) return tab.getItem(prefix + k) ?? (k === key ? shared.getItem(prefix + k) : null);
        return shared.getItem(prefix + k);
      },
      setItem(k,v) {
        if (k === active) tab.setItem(prefix + k, v);
        if (k === active && separate) return;
        (isolated(k) ? tab : shared).setItem(prefix + k,v);
      },
      removeItem(k) {
        if (k === active) tab.removeItem(prefix + k);
        if (k === active && separate) return;
        (isolated(k) ? tab : shared).removeItem(prefix + k);
      }
    });
  },
  openWindow(id) {
    const url = new URL(location.pathname === "/workspace" ? "/workspace" : "/", location.origin);
    if (url.pathname === "/workspace") {
      const source = new URLSearchParams(location.search);
      url.searchParams.set("section", source.get("section") || "reviews");
    }
    url.searchParams.set("account_id", id);
    url.searchParams.set("crm_window", "1");
    const created = window.open("about:blank", "_blank", "popup,width=1340,height=850,resizable=yes,scrollbars=yes");
    if (!created) {
      window.alert("Разрешите всплывающие окна для CRM, чтобы открыть ИП отдельно.");
      return;
    }
    created.opener = null;
    created.location.replace(url.href);
  },
  saveOpen(store, ids, accounts) {
    const key = "wbcrm.visibleAccounts", raw = store.getItem(key);
    let previous;
    try { previous = JSON.parse(raw); } catch (_) { /* Replace an invalid preference. */ }
    const available = new Set(accounts.map(account => account.id));
    const selected = new Set(ids);
    // Some cabinets are available in chats only. A workspace change must preserve their tabs.
    const next = new Set((Array.isArray(previous) ? previous : []).filter(id => !available.has(id) || selected.has(id)));
    for (const id of ids) next.add(id);
    const encoded = JSON.stringify([...next]);
    if (raw !== encoded) store.setItem(key, encoded);
  },
  bindStrip(tabs, label) {
    // Native horizontal scrolling remains available for touch, trackpads and keyboard.
    // Outside the scroll area so the controls cannot cover the first or last cabinet.
    const controls = document.createElement("div");
    controls.className = "cabinet-scroll-controls";
    controls.hidden = true;
    const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");
    const arrows = [-1, 1].map(direction => {
      const button = document.createElement("button");
      button.type = "button";
      button.title = direction < 0 ? "Прокрутить " + label + " влево" : "Прокрутить " + label + " вправо";
      button.setAttribute("aria-label", button.title);
      button.setAttribute("aria-controls", tabs.id);
      button.addEventListener("click", () => {
        if (button.getAttribute("aria-disabled") === "true") return;
        const frame = tabs.getBoundingClientRect();
        const boxes = Array.from(tabs.children, tab => tab.getBoundingClientRect());
        const target = direction > 0
          ? boxes.find(box => box.right > frame.right + 1)
          : boxes.reverse().find(box => box.left < frame.left - 1);
        if (!target) return;
        const left = direction > 0 ? target.left - frame.left : target.right - frame.right;
        tabs.scrollBy({left, behavior: reduceMotion.matches ? "instant" : "smooth"});
      });
      controls.append(button);
      return button;
    });
    tabs.after(controls);
    function updateArrows() {
      arrows[0].setAttribute("aria-disabled", tabs.scrollLeft <= 1);
      arrows[1].setAttribute("aria-disabled", tabs.scrollLeft + tabs.clientWidth >= tabs.scrollWidth - 1);
    }
    function fitTabs() {
      if (!tabs.clientWidth || !tabs.firstElementChild) {
        controls.hidden = true;
        return;
      }
      const occupied = tabs.lastElementChild.getBoundingClientRect().right -
        tabs.firstElementChild.getBoundingClientRect().left;
      const gap = parseFloat(getComputedStyle(tabs.parentElement).columnGap) || 0;
      const available = tabs.clientWidth + (controls.offsetWidth ? controls.offsetWidth + gap : 0);
      controls.hidden = occupied <= available + 1;
      updateArrows();
    }
    tabs.addEventListener("scroll", updateArrows, {passive: true});
    tabs.addEventListener("wheel", event => {
      if (!event.cancelable || event.ctrlKey || event.shiftKey || event.deltaX || !event.deltaY) return;
      const max = tabs.scrollWidth - tabs.clientWidth;
      if (event.deltaY > 0 ? tabs.scrollLeft >= max - 1 : tabs.scrollLeft <= 1) return;
      event.preventDefault();
      const scale = event.deltaMode === 1 ? 18 : event.deltaMode === 2 ? tabs.clientWidth : 1;
      tabs.scrollLeft += event.deltaY * scale;
    }, {passive: false});
    return fitTabs;
  },
  // Both panels keep their own draft and commit it only on Apply or Save.
  bindBulk(toolbar, list, changed) {
    if (!toolbar) return () => {};
    toolbar.hidden = false;
    const buttons = toolbar.querySelectorAll("button[data-select]");
    for (const button of buttons) {
      button.addEventListener("click", () => {
        const boxes = list.querySelectorAll("label:not([hidden]) input[type=checkbox]:enabled");
        if (!boxes.length) return;
        for (const box of boxes) box.checked = button.dataset.select === "all";
        changed();
      });
    }
    return shown => {
      for (const button of buttons) button.disabled = !shown;
    };
  },
  bind({accounts, selected, apply}) {
    const root = document.getElementById("cabinetPicker");
    const tabs = document.getElementById("cabinetTabs");
    const trigger = root.querySelector(".cabinet-picker-trigger"), form = root.querySelector("form");
    const search = form.querySelector("input[type=search]"), list = form.querySelector(".cabinet-picker-list");
    const status = form.querySelector("[role=status]"), submit = form.querySelector("[type=submit]");
    const header = root.closest("[data-fit-cabinet-panels]");
    function fitPanels() {
      if (!header) return;
      const viewport = window.visualViewport;
      const bottom = viewport ? viewport.offsetTop + viewport.height : window.innerHeight;
      if (form.hidden) return;
      const height = Math.max(0, Math.floor(bottom - form.getBoundingClientRect().top - 8));
      form.style.setProperty("--cabinet-room", height + "px");
    }
    if (header) {
      window.addEventListener("resize", fitPanels);
      window.addEventListener("scroll", fitPanels, {passive: true});
      window.visualViewport?.addEventListener("resize", fitPanels);
      new ResizeObserver(fitPanels).observe(header);
    }
    let original = new Set(), draft = new Set();
    let previousTabs, previousActive;

    // Reveal the active cabinet after a switch or resize, preserving manual scroll on refresh.
    function revealActiveTab() {
      const current = tabs.querySelector(".cabinet-tab.active");
      if (!current || !tabs.clientWidth) return;
      const frame = tabs.getBoundingClientRect(), tab = current.getBoundingClientRect();
      if (tab.left < frame.left || tab.width > frame.width) tabs.scrollLeft += tab.left - frame.left;
      else if (tab.right > frame.right) tabs.scrollLeft += tab.right - frame.right;
    }
    const fitTabs = WbCabinetPicker.bindStrip(tabs, "кабинеты");
    if (typeof ResizeObserver === "function") new ResizeObserver(() => requestAnimationFrame(() => {
      fitTabs();
      revealActiveTab();
    })).observe(tabs);
    const normalize = value => String(value).toLocaleLowerCase("ru").replace(/ё/g, "е").trim();
    const staleMinutes = account => {
      const age = Number(account.sync_age_seconds);
      return account.configured !== false && Number.isFinite(age) && age > 300 ? Math.floor(age / 60) : 0;
    };

    function renderTabs(open, active) {
      const signature = JSON.stringify(open.map(a => [a.id, a.name]));
      const reveal = signature !== previousTabs || previousActive !== active;
      previousActive = active;
      if (signature !== previousTabs) {
        previousTabs = signature;
        const focus = tabs.contains(document.activeElement) ? document.activeElement : null;
        tabs.innerHTML = open.map(account => {
          const current = account.id === active, id = escapeHtml(account.id), name = escapeHtml(account.name);
          return `<div class="cabinet-tab${current ? " active" : ""}" role="presentation">
            <button type="button" class="cabinet-tab-button" role="tab" data-account-tab="${id}" aria-selected="${current}" title="${name}"><span>${name}</span><em class="cabinet-tab-count"></em></button>
            <button type="button" class="cabinet-new-window" data-cabinet-window="${id}" title="Открыть в новом окне" aria-label="Открыть в новом окне · ${name}">${window.WbCabinetPicker.windowIcon}</button>
            <button type="button" class="cabinet-tab-close" data-close-cabinet="${id}" aria-label="Закрыть вкладку ${name}" ${open.length === 1 ? 'disabled title="Последняя открытая вкладка"' : 'title="Закрыть вкладку"'}>×</button></div>`;
        }).join("");
        if (focus) {
          const attr = focus.hasAttribute("data-cabinet-window") ? "data-cabinet-window" : focus.hasAttribute("data-close-cabinet") ? "data-close-cabinet" : "data-account-tab";
          const button = tabs.querySelector(`[${attr}="${CSS.escape(focus.getAttribute(attr) || "")}"]:not(:disabled)`);
          (button || tabs.querySelector('[aria-selected="true"]'))?.focus({preventScroll: true});
        }
      }
      for (const account of open) {
        const button = tabs.querySelector(`[data-account-tab="${CSS.escape(account.id)}"]`);
        if (!button) continue;
        const current = account.id === active;
        button.setAttribute("aria-selected", String(current));
        const tab = button.closest(".cabinet-tab");
        tab.classList.toggle("active", current);
        const stale = staleMinutes(account);
        tab.classList.toggle("stale", stale > 0);
        button.title = `${account.name}${stale ? ` · данные обновлялись ${stale} мин назад` : ""}`;
        let staleIndicator = button.querySelector(".cabinet-tab-stale");
        if (stale && !staleIndicator) {
          staleIndicator = document.createElement("i");
          staleIndicator.className = "cabinet-tab-stale";
          staleIndicator.setAttribute("aria-label", "Данные устарели");
          staleIndicator.setAttribute("role", "img");
          staleIndicator.innerHTML = '<svg class="time-mark" viewBox="0 0 24 24" aria-hidden="true"><path d="M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2"/></svg>';
          button.querySelector("span").after(staleIndicator);
        } else if (!stale) {
          staleIndicator?.remove();
        }
        const unread = Number(account.unread_count) || 0;
        const counter = button.querySelector(".cabinet-tab-count");
        if (counter.textContent !== String(unread)) counter.textContent = String(unread);
        const label = `Непрочитанных: ${unread}`;
        if (counter.getAttribute("aria-label") !== label) counter.setAttribute("aria-label", label);
      }
      fitTabs();
      if (reveal) revealActiveTab();
    }

    for (const target of [tabs, list]) target.addEventListener("click", event => {
      const button = event.target.closest("[data-cabinet-window]");
      if (button && accounts().some(a => a.id === button.dataset.cabinetWindow)) {
        if (target === list) dismiss(true);
        this.openWindow(button.dataset.cabinetWindow);
      }
    });
    tabs.addEventListener("keydown", event => {
      if (!event.target.matches("[data-account-tab]")) return;
      const options = [...tabs.querySelectorAll("[data-account-tab]")], index = options.indexOf(event.target);
      const destination = {Home: 0, End: options.length - 1, ArrowLeft: (index + options.length - 1) % options.length,
                           ArrowRight: (index + 1) % options.length}[event.key];
      if (destination === undefined) return;
      event.preventDefault();
      options[destination].click();
      tabs.querySelector('[aria-selected="true"]')?.focus();
    });

    function dismiss(focus) {
      if (form.hidden) return;
      form.hidden = true;
      trigger.setAttribute("aria-expanded", "false");
      if (focus && !root.hidden) trigger.focus({preventScroll: true});
    }

    const scope = form.querySelector("legend");
    const updateBulk = this.bindBulk(form.querySelector(".cabinet-bulk"), list, () => {
      draft = new Set(Array.from(list.querySelectorAll("input:checked"), box => box.value));
      filter();
    });

    function filter() {
      const query = normalize(search.value);
      let shown = 0;
      for (const row of list.children) {
        row.hidden = !row.dataset.search.includes(query);
        const label = row.querySelector("label");
        if (label) label.hidden = row.hidden;
        if (!row.hidden) shown++;
      }
      updateBulk(shown);
      scope.textContent = query ? "Только найденные · " + shown : "Открытые вкладки";
      const count = draft.size;
      status.textContent = (!shown && query ? "Совпадений нет. " : "") + (count ? "Выбрано кабинетов: " + count : "Выберите хотя бы один кабинет.");
      submit.disabled = !count;
    }

    function open() {
      const options = accounts();
      const available = new Set(options.map(a => a.id));
      original = new Set(selected().filter(id => available.has(id)));
      draft = new Set(original);
      list.replaceChildren();
      for (const option of options) {
        const row = document.createElement("label"), box = document.createElement("input");
        row.dataset.search = normalize(option.name + " " + option.id);
        box.type = "checkbox"; box.value = option.id; box.checked = draft.has(option.id);
        row.append(box, document.createTextNode(option.name));
        if (original.has(option.id)) {
          list.append(row);
          continue;
        }
        // Closed cabinets can still be opened in an isolated window without changing the selection.
        const entry = document.createElement("div"), popup = document.createElement("button");
        entry.className = "cabinet-option";
        entry.dataset.search = row.dataset.search;
        popup.type = "button";
        popup.dataset.cabinetWindow = option.id;
        popup.className = "cabinet-new-window";
        popup.title = "Открыть в новом окне";
        popup.setAttribute("aria-label", popup.title + " · " + option.name);
        popup.innerHTML = window.WbCabinetPicker.windowIcon;
        entry.append(row, popup);
        list.append(entry);
      }
      search.value = "";
      filter();
      form.hidden = false;
      fitPanels();
      trigger.setAttribute("aria-expanded", "true");
      search.focus({preventScroll: true});
    }

    trigger.addEventListener("click", () => form.hidden ? open() : dismiss(true));
    search.addEventListener("input", () => { filter(); list.scrollTop = 0; });
    search.addEventListener("keydown", event => {
      if (event.key === "Enter") event.preventDefault();
    });
    list.addEventListener("change", event => {
      if (event.target.checked) draft.add(event.target.value);
      else draft.delete(event.target.value);
      filter();
    });
    form.addEventListener("submit", event => {
      event.preventDefault();
      if (submit.disabled) return;
      const available = accounts().map(a => a.id);
      // Preserve changes from another window to cabinets the operator did not toggle.
      const newest = new Set(selected());
      for (const id of original) if (!draft.has(id)) newest.delete(id);
      for (const id of draft) if (!original.has(id)) newest.add(id);
      const ids = [...newest].filter(id => available.includes(id));
      if (!ids.length) { open(); return; }
      dismiss(true);
      apply(ids);
    });
    form.querySelector("[data-cabinet-cancel]").addEventListener("click", () => dismiss(true));
    root.addEventListener("keydown", event => {
      if (event.key === "Escape" && !form.hidden) {
        event.preventDefault(); event.stopPropagation(); dismiss(true);
      }
    });
    document.addEventListener("pointerdown", event => { if (!root.contains(event.target)) dismiss(false); });
    root.addEventListener("focusout", event => {
      if (event.relatedTarget && !root.contains(event.relatedTarget)) dismiss(false);
    });
    const prefix = this.storagePrefix();
    window.addEventListener("storage", event => {
      if (this.separate || event.key !== prefix + "wbcrm.visibleAccounts" || !event.newValue) return;
      try {
        const value = JSON.parse(event.newValue), available = new Set(accounts().map(a => a.id));
        if (!Array.isArray(value)) return;
        const ids = [...new Set(value)].filter(id => available.has(id));
        if (ids.length && JSON.stringify(ids) !== JSON.stringify(selected())) apply(ids, true);
      } catch (_) { /* Ignore malformed browser preferences. */ }
    });
    return {renderTabs, setVisible(show) { if (!show) dismiss(false); root.hidden = !show; }};
  },
};
