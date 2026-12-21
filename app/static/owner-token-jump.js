// Navigate the owner's existing forms without copying secrets or changing how they are saved.
(() => {
  const panel = document.getElementById("ownerTokenJump");
  const list = document.getElementById("apiTokenCards");
  if (!panel || !list || list.hidden) return;
  const select = panel.querySelector("select");
  const jump = panel.querySelector("button");
  const cards = () => [...list.querySelectorAll("[data-token-account]")]
    .filter(card => card.querySelector(".api-token-input"));
  function update() {
    const current = select.value;
    const accounts = cards();
    select.replaceChildren(new Option("Выберите кабинет", ""));
    for (const card of accounts) {
      const name = card.querySelector(".api-token-card-head strong").textContent;
      select.add(new Option(name, card.dataset.tokenAccount));
    }
    select.value = accounts.some(card => card.dataset.tokenAccount === current) ? current : "";
    jump.disabled = !select.value;
    panel.hidden = !accounts.length;
  }
  select.addEventListener("change", () => { jump.disabled = !select.value; });
  jump.addEventListener("click", () => {
    const card = cards().find(el => el.dataset.tokenAccount === select.value);
    const field = card?.querySelector(".api-token-input");
    if (!field) return update();
    field.focus({preventScroll: true});
    field.scrollIntoView({block: "center", behavior: "instant"});
  });
  // Only watch the cabinet that the owner just saved. The existing background
  // workers check seller identity, concurrency, cooldowns and app mode.
  const pending = new Map();
  const labels = {
    ready: "Запланировано обновление", syncing: "Загружаем чаты",
    waiting: "Ждём следующего запроса", backoff: "Пауза перед повтором",
    partial: "История загружена частично", connected: "Чаты подключены",
    success: "Чаты подключены", error: "Ошибка загрузки чатов",
    unavailable: "Проверьте доступ", disabled: "Загрузка отключена"
  };
  const phases = {success: "Готово", partial: "Частично", error: "Ошибка", pending: "Ожидает",
    running: "Обновляется", waiting: "Ожидает", idle: "Ожидает", backoff: "Пауза"};
  function progress() {
    if (typeof state === "undefined" || !state.accounts) return;
    for (const card of cards()) {
      const id = card.dataset.tokenAccount;
      const item = state.accounts.find(row => row.id === id);
      if (!item || item.mode !== "live") continue;
      const line = card.querySelector(".api-sync-row span");
      if (!line) continue;
      const previous = pending.get(id);
      const queued = previous && item.last_sync_at === previous.last && Date.now() < previous.until
        && !["syncing", "error", "unavailable"].includes(item.status);
      if (!queued && previous) pending.delete(id);
      if (!queued && !item.configured) continue;
      const count = item.chat_count ? " · Чатов " + item.chat_count.toLocaleString("ru-RU") : "";
      const since = item.last_sync_at ? " · " + formatTime(item.last_sync_at, true) : "";
      const text = queued ? "Токен сохранён · Обновление по расписанию" :
        (labels[item.status] || "Обновление по расписанию") + count + since;
      if (line.textContent !== text) line.textContent = text;
      for (const source of item.case_sources || []) {
        const name = source.label || source.source;
        const row = Array.from(card.querySelectorAll(".api-source-list dt")).find(dt => dt.textContent === name);
        const value = row?.nextElementSibling;
        if (!value || value.hasAttribute("data-profile-state") || value.hasAttribute("data-profile-session")) continue;
        const message = (phases[source.status] || "Ожидает") +
          (source.last_sync_at ? " · " + formatTime(source.last_sync_at, true) : "");
        if (value.textContent !== message) value.textContent = message;
      }
    }
  }
  window.addEventListener("wbcrm-token-saved", event => {
    const id = event.detail;
    if (typeof id !== "string" || !cards().some(card => card.dataset.tokenAccount === id)) return;
    const item = state.accounts.find(row => row.id === id);
    if (!item || item.mode !== "live") return;
    pending.set(id, {last: item.last_sync_at, until: Date.now() + 60000});
    // A single CRM-only priority hint. No second save, sync POST, or reading a chat.
    const params = new URLSearchParams({include_read_marks: "false", watch: id});
    fetch("/api/accounts?" + params, {cache: "no-store"}).catch(() => {
      // The server also picks up every enabled registration after the page closes.
      pending.delete(id);
    });
  });
  const accounts = document.getElementById("accountCards");
  if (accounts) new MutationObserver(() => {
    if (!panel.closest(".hidden")) progress();
  }).observe(accounts, {childList: true});
  new MutationObserver(() => { update(); progress(); }).observe(list, {childList: true});
  update();
  progress();
})();
