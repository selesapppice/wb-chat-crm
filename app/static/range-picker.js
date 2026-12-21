"use strict";

window.WbRangePicker = (() => {
  const ms = 86400000;
  const months = "янв фев мар апр май июн июл авг сен окт ноя дек".split(" ");
  const headings = "Январь Февраль Март Апрель Май Июнь Июль Август Сентябрь Октябрь Ноябрь Декабрь".split(" ");
  const toISO = d => d.toISOString().slice(0, 10);
  const today = () => new Intl.DateTimeFormat("sv-SE", {timeZone:"Europe/Moscow", year:"numeric", month:"2-digit", day:"2-digit"}).format(new Date());
  const date = str => new Date(str + "T00:00:00Z");
  const valid = str => /^\d{4}-\d{2}-\d{2}$/.test(str) && Number.isFinite(+date(str)) && toISO(date(str)) === str;
  const add = (str,n) => toISO(new Date(+date(str) + ms * n));
  const first = str => str.slice(0,7) + "-01";
  function stepMonth(str, offset) {
    const d = date(first(str));
    d.setUTCMonth(d.getUTCMonth() + offset + 1, 0);
    d.setUTCDate(Math.min(date(str).getUTCDate(), d.getUTCDate()));
    return toISO(d);
  }
  const pretty = str => str.split("-").reverse().join(".");
  const title = (a,b) => a && b ? (a === b ? pretty(a) : pretty(a) + " – " + pretty(b))
    : a ? "С " + pretty(a) : b ? "По " + pretty(b) : "Все даты";
  const length = (a,b) => {
    const n = Math.round((date(b)-date(a))/ms)+1;
    return n + " " + ({one:"день",few:"дня",many:"дней"}[new Intl.PluralRules("ru").select(n)] || "дней");
  };
  function button(label="Период") {
    return '<label class="wb-range-field">' + label + '<button type="button" class="select" data-range-picker aria-haspopup="dialog"></button></label>';
  }
  function show(trigger,a,b) {
    const text = title(a,b);
    trigger.textContent = text;
    trigger.title = text;
    trigger.setAttribute("aria-label", "Выбрать период, " + text);
  }
  function open(trigger, options) {
    if (document.querySelector("dialog.wb-calendar[open]")) return;
    const now = today(), max = options.max || "";
    const allowed = value => valid(value) && (!max || value <= max);
    let from = allowed(options.from) ? options.from : "";
    let to = allowed(options.to) ? options.to : (from && max && options.to > max ? max : "");
    if (from && to && from > to) [from, to] = [to, from];
    let choice = options.partial && Boolean(from) !== Boolean(to) ? (from ? "from" : "to") : "both";
    let cursor = to || from || now, month = first(cursor), anchor = "", preset = "";
    let all = !!options.currentAll && !from && !to;
    const dialog = document.createElement("dialog");
    dialog.className = "wb-calendar";
    dialog.setAttribute("aria-labelledby","wb-cal-heading");
    dialog.innerHTML = `
      <div class="wb-cal-body">
        <h2 id="wb-cal-heading">Выбрать период</h2>
        <div class="wb-presets">${[7,14,30].map(n=>`<button type="button" data-recent="${n}">Последние ${n}</button>`).join("")}
          <button type="button" data-recent="${options.whole ? "all" : "month"}">${options.whole ? "Весь диапазон" : "Этот месяц"}</button>
        </div>
        ${options.partial ? '<div class="wb-limits" role="group" aria-label="Границы периода"><button type="button" data-limit="both">Диапазон</button><button type="button" data-limit="from">С даты</button><button type="button" data-limit="to">По дату</button></div>' : ""}
        <div class="wb-month">
          <button type="button" data-cal-prev aria-label="Предыдущий месяц"></button>
          <strong data-cal-month aria-live="polite"></strong>
          <button type="button" data-cal-next aria-label="Следующий месяц"></button>
        </div>
        <div class="wb-week" aria-hidden="true">${"Пн Вт Ср Чт Пт Сб Вс".split(" ").map(w=>"<span>"+w+"</span>").join("")}</div>
        <div class="wb-days" role="group" aria-label="Дни месяца"></div>
        <output aria-live="polite"></output>
      </div>
      <footer>
        <button type="button" data-clear>Сбросить</button>
        <button type="button" data-close>Отмена</button>
        <button type="button" data-apply>Применить</button>
      </footer>`;
    const q = sel => dialog.querySelector(sel);
    const list = q(".wb-days");
    function selection(preview="") {
      let a = from, b = to;
      if (anchor && preview) [a,b] = [anchor, preview].sort();
      for (const cell of list.children) {
        const d = cell.dataset.day;
        const edge = d === a || d === b;
        const middle = !!(a && b && d > a && d < b);
        cell.classList.toggle("edge",edge);
        cell.classList.toggle("inside",middle);
        cell.setAttribute("aria-pressed", String(edge || middle));
      }
      if (preview) return;
      for (const btn of dialog.querySelectorAll("[data-limit]")) btn.setAttribute("aria-pressed",String(btn.dataset.limit===choice));
      for (const btn of dialog.querySelectorAll("[data-recent]")) btn.setAttribute("aria-pressed", String(all ? btn.dataset.recent==="all" : preset===btn.dataset.recent));
      q("output").textContent = all ? "Весь диапазон" : a && b ? title(a,b) + " · " + length(a,b)
        : a || b ? title(a,b) : "Выберите дату";
      q("[data-apply]").disabled = !(all || (a && b) || (options.partial && (a || b)));
    }
    function draw(focus=false, fitSelection=false) {
      const current = date(month);
      q("[data-cal-month]").textContent = headings[current.getUTCMonth()] + " " + current.getUTCFullYear();
      q("[data-cal-month]").dataset.current = month.slice(0,7);
      q("[data-cal-next]").disabled = !!max && month >= first(max);
      let start = add(month,-((current.getUTCDay()+6)%7));
      // Include the start of short periods spanning two months, without shifting the
      // grid between the first and second clicks of a manual selection.
      if (fitSelection && from && to && from < start) {
        const monday = add(from,-((date(from).getUTCDay()+6)%7));
        if (to <= add(monday,41)) start = monday;
      }
      const cells = [];
      for (let i=0;i<42;i++) {
        const d = add(start,i), dt = date(d);
        const cell = document.createElement("button");
        cell.type = "button";
        cell.dataset.day = d;
        cell.tabIndex = d === cursor ? 0 : -1;
        cell.disabled = !allowed(d);
        if (d === now) cell.setAttribute("aria-current","date");
        cell.classList.toggle("other", first(d) !== month);
        cell.setAttribute("aria-label",dt.toLocaleDateString("ru-RU",{dateStyle:"full",timeZone:"UTC"}));
        cell.innerHTML = d.slice(-2)+"<small>"+months[dt.getUTCMonth()]+"</small>";
        cells.push(cell);
      }
      list.replaceChildren(...cells);
      selection();
      if (focus) q('[tabindex="0"]')?.focus({preventScroll:true});
    }
    function move(next, focus, fitSelection=false) {
      cursor = max && next > max ? max : next;
      month = first(cursor);
      draw(focus,fitSelection);
    }
    function finish(apply=false) {
      dialog.close();
      dialog.remove();
      if (!trigger.isConnected) return;
      trigger.focus({preventScroll:true});
      if (apply) options.apply(from, to, all);
    }
    dialog.addEventListener("cancel", e => { e.preventDefault(); finish(); });
    dialog.addEventListener("keydown", e => {
      e.stopPropagation();
      if (e.key==="Escape") { e.preventDefault(); finish(); return; }
      const d = e.target.dataset.day;
      if (!d) return;
      const col = (date(d).getUTCDay()+6)%7;
      const offset = {ArrowLeft:-1,ArrowRight:1,ArrowUp:-7,ArrowDown:7,Home:-col,End:6-col}[e.key];
      if (offset !== undefined) { e.preventDefault(); move(add(d,offset),true); }
      if (["PageUp","PageDown"].includes(e.key)) {
        e.preventDefault();
        move(stepMonth(d, (e.key==="PageUp"?-1:1)*(e.shiftKey?12:1)),true);
      }
    });
    list.addEventListener("pointerover",e => {
      const day = e.target.closest("[data-day]");
      if (anchor && day && !day.disabled && e.pointerType==="mouse") selection(day.dataset.day);
    });
    list.addEventListener("pointerleave",()=> { if (anchor) selection(); });
    dialog.addEventListener("click", e => {
      e.stopPropagation();
      if (e.target === dialog) {
        const r = dialog.getBoundingClientRect();
        if (e.clientX<r.left || e.clientX>r.right || e.clientY<r.top || e.clientY>r.bottom) finish();
        return;
      }
      const btn = e.target.closest("button");
      if (!btn || btn.disabled) return;
      const {day, recent, limit} = btn.dataset;
      if (btn.hasAttribute("data-close")) { finish(); return; }
      if (btn.hasAttribute("data-apply")) { finish(true); return; }
      if (btn.hasAttribute("data-cal-prev") || btn.hasAttribute("data-cal-next")) {
        move(stepMonth(month,btn.hasAttribute("data-cal-prev") ? -1 : 1),false);
        if (btn.disabled) q('[tabindex="0"]')?.focus({preventScroll:true});
        return;
      }
      if (day) {
        cursor = day;
        preset = "";
        all = false;
        if (choice !== "both") { from = choice==="from" ? day : ""; to = choice==="to" ? day : ""; }
        else if (!anchor) { from = to = anchor = day; }
        else { [from,to] = [anchor,day].sort(); anchor = ""; }
        for (const cell of list.children) cell.tabIndex = cell === btn ? 0 : -1;
        selection();
        return;
      }
      if (limit === choice) return;
      anchor = from = to = "";
      choice = limit || "both";
      all = recent === "all" || (btn.hasAttribute("data-clear") && !!options.whole);
      preset = recent || "";
      if (recent && !all) {
        to = now;
        from = recent === "month" ? first(now) : add(now, 1-Number(recent));
      }
      move(now,false,true);
    });
    document.body.append(dialog);
    draw(false,true);
    dialog.showModal();
    q('[tabindex="0"]')?.focus({preventScroll:true});
  }
  // Existing filters may allow just a lower or upper bound. Commit the pair in one step.
  function bind(root, from, to, commit) {
    const trigger = root.querySelector("[data-range-picker]");
    show(trigger,from,to);
    trigger.onclick = () => open(trigger,{from,to,whole:true,partial:true,currentAll:!from&&!to,
      apply(a,b) {
        from = a; to = b;
        show(trigger,a,b);
        commit(a,b);
      }
    });
  }
  function bindForm(form) {
    const start = form.elements.date_from, end = form.elements.date_to;
    bind(form, start.value, end.value, (a,b) => {
      start.value = a; end.value = b;
      start.dispatchEvent(new Event("input",{bubbles:true}));
    });
  }
  const chat = document.querySelector("#chatFilterPanel");
  if (chat?.querySelector("[data-range-picker]")) {
    const sync = () => bindForm(chat.querySelector("form"));
    chat.addEventListener("toggle",sync);
    sync();
  }
  return {open,button,bind,bindForm,show,today};
})();
