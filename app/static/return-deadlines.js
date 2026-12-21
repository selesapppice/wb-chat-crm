"use strict";

window.WbReturnDeadlines = (() => {
  const endpoint = "/api/workspace/return-deadline-settings";
  const changeKey = "wbcrm.return-deadline.changed";
  let policy = {minutes: null, revision: -1}, timer, nextRead = 0;
  const absolute = /^\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)$/;

  function clock(stamp) {
    if (typeof stamp !== "string" || !absolute.test(stamp) || !Number.isFinite(Date.parse(stamp))) return null;
    const box = document.createElement("span");
    box.className = "return-deadline";
    const label = document.createElement("span");
    const time = document.createElement("time");
    time.dateTime = stamp;
    time.dataset.returnDeadline = "";
    time.title = new Intl.DateTimeFormat("ru-RU", {timeZone: "Europe/Moscow", dateStyle: "long", timeStyle: "short"})
      .format(new Date(stamp)) + " МСК";
    box.append(label, time);
    return box;
  }

  function update() {
    const clocks = document.querySelectorAll("[data-return-deadline]");
    const nearCards = new Set();
    const now = Date.now();
    if (clocks.length && !document.hidden && policy.revision >= 0 && now >= nextRead) {
      nextRead = now + 60_000;
      reload().catch(() => {});
    }
    for (const time of clocks) {
      const remaining = Date.parse(time.dateTime) - now;
      const seconds = Math.max(0, Math.ceil(remaining / 1000));
      const near = remaining > 0 && policy.minutes != null && remaining <= policy.minutes * 60_000;
      const card = time.closest(".return-card, [data-return-deadline-card]");
      if (near && card) nearCards.add(card);
      const days = Math.floor(seconds / 86400);
      const hms = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60]
        .map(part => String(part).padStart(2, "0")).join(":");
      time.parentElement.classList.toggle("elapsed", seconds === 0);
      time.parentElement.classList.toggle("near", near);
      time.previousElementSibling.textContent = near ? "Срок близко · до автоодобрения" : "До автоодобрения";
      time.textContent = seconds ? (days ? `${days} д. ${hms}` : hms) : "срок WB истёк";
    }
    for (const card of document.querySelectorAll(".return-deadline-soon")) {
      if (!nearCards.has(card)) card.classList.remove("return-deadline-soon");
    }
    for (const card of nearCards) card.classList.add("return-deadline-soon");
    if (!clocks.length) { clearInterval(timer); timer = null; }
    else if (!timer) timer = setInterval(update, 1000);
  }

  function configure(value) {
    if (!Number.isSafeInteger(value?.revision) || value.revision < policy.revision) return;
    if (value.minutes !== null && !(Number.isSafeInteger(value.minutes) && value.minutes > 0)) return;
    policy = {...value};
    nextRead = Date.now() + 60_000;
    update();
  }

  function mount(root, stamp) {
    if (root.dataset.clock !== (stamp || "")) {
      const node = clock(stamp);
      root.replaceChildren(...(node ? [node] : []));
      root.dataset.clock = stamp || "";
    }
    update();
  }

  function showSettings(root, value) {
    configure(value);
    if (!root || !value || value.revision < policy.revision) return;
    const key = `${value.revision}/${value.editable}`;
    if (root.dataset.rendered === key || root.querySelector("details[open]")) return;
    root.dataset.rendered = key;
    root.replaceChildren();
    const status = document.createElement("span");
    const description = minutes => minutes == null ? "Выкл." : minutes + " мин";
    status.className = "deadline-value";
    status.textContent = description(value.minutes);
    if (!value.editable) {
      if (value.minutes != null) {
        const info = document.createElement("span");
        info.className = "deadline-info";
        info.textContent = "Подсветка за " + value.minutes + " мин до автоодобрения";
        root.append(info);
      }
      return;
    }
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    const title = document.createElement("span");
    title.textContent = "Предупреждение о сроке";
    summary.append(title, status);
    const form = document.createElement("form");
    const label = document.createElement("label");
    label.textContent = "За сколько минут до автоодобрения подсвечивать заявку";
    const input = document.createElement("input");
    Object.assign(input, {type: "number", min: "1", max: "2147483647", step: "1", placeholder: "Минуты",
                          value: value.minutes ?? ""});
    const save = document.createElement("button");
    save.type = "submit";
    save.textContent = "Сохранить";
    const hint = document.createElement("small");
    hint.textContent = "Чтобы выключить подсветку, сохраните пустое поле.";
    const note = document.createElement("span");
    note.setAttribute("role", "status");
    label.htmlFor = input.id = "returnWarningMinutes";
    form.append(label, input, save, hint, note);
    details.append(summary, form);
    input.addEventListener("input", () => { note.textContent = ""; });
    root.append(details);
    let revision = value.revision;
    form.addEventListener("submit", async event => {
      event.preventDefault();
      const minutes = input.value === "" ? null : Number(input.value);
      save.disabled = true;
      try {
        const response = await fetch(endpoint, {method: "PUT", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({minutes, revision})});
        if (response.status === 409) {
          const current = await reload();
          revision = current.revision;
          status.textContent = description(current.minutes);
          note.textContent = "Другой руководитель изменил порог. Проверьте значение и сохраните ещё раз.";
          return;
        }
        if (!response.ok) throw new Error();
        const saved = await response.json();
        configure(saved);
        revision = saved.revision;
        root.dataset.rendered = `${revision}/true`;
        status.textContent = description(saved.minutes);
        note.textContent = "Сохранено.";
        try { localStorage.setItem(changeKey, String(saved.revision)); } catch { /* Cross-tab sync is optional. */ }
      } catch {
        note.textContent = "Не удалось сохранить порог. Проверьте доступ и повторите.";
      } finally { save.disabled = false; }
    });
  }

  async function reload() {
    const response = await fetch(endpoint, {cache: "no-store"});
    if (!response.ok) throw new Error();
    const current = await response.json();
    configure(current);
    const root = document.querySelector("[data-deadline-settings]");
    if (root) showSettings(root, current);
    return current;
  }

  window.addEventListener("storage", event => {
    if (event.key !== changeKey) return;
    reload().catch(() => {});
  });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) update(); });
  return {clock, mount, update, configure, showSettings};
})();
