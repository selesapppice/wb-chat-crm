/* Local source health. Only an explicit manager click can request one official read-only loader. */
(() => {
  const root = document.querySelector("#syncSourcePanel");
  if (!root) return;
  let payload = null;
  let selectedAccountId = null;
  let loading = false;
  let retrying = false;
  let notice = "";
  const expandedCaptureCabinets = new Set();
  const expandedChecks = new Set();
  const expandedGaps = new Set();
  const gapClock = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow", day: "2-digit", month: "2-digit", year: "numeric",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  });
  function gapTime(value) {
    const date = value && new Date(value);
    return date && Number.isFinite(date.getTime()) ? gapClock.format(date) : "Время неизвестно";
  }
  function gapRow(gap) {
    const counts = [
      ["С ошибкой", gap.failed_attempts], ["Частичных", gap.partial_attempts],
      ["Без отметки о завершении", gap.unfinished_attempts],
    ].filter(([, n]) => Number.isInteger(n) && n > 0)
      .map(([label, n]) => `${label} — ${n.toLocaleString("ru-RU")}`);
    const recovered = gap.ended_at && Number.isInteger(gap.recovered_events) && gap.recovered_events >= 0;
    return `<div class="check-gap" data-check-gap="${gap.ended_at ? "closed" : "open"}">
      <div class="check-gap-head"><strong>${duration(gap.duration_seconds)}</strong>
        <span>${esc(gapTime(gap.started_at))} — ${gap.ended_at ? esc(gapTime(gap.ended_at)) : "сейчас"}</span></div>
      <div class="check-gap-reason">${esc(gap.reason)}</div>
      ${counts.length ? `<small>Проверки · ${counts.join(" · ")}</small>` : ""}
      ${recovered ? `<small data-recovered-events>Событий сохранено при первой успешной проверке после перерыва — ${gap.recovered_events.toLocaleString("ru-RU")}</small>` : ""}
    </div>`;
  }
  function recentGaps(checks, accountId) {
    const rows = Array.isArray(checks.recent_gaps) ? checks.recent_gaps.slice(0, 5) : [];
    if (!rows.length) {
      const gap = checks.last_gap;
      return gap ? `<p class="source-notice">Последний перерыв · ${duration(gap.duration_seconds)}<br>С ${esc(when(gap.started_at))}${gap.ended_at ? " до " + esc(when(gap.ended_at)) : " по настоящее время"}. Причина по одному интервалу неизвестна.</p>` : "";
    }
    return `<section class="check-gaps" aria-label="Перерывы в проверках чатов">
      <strong>Последний перерыв · МСК</strong>
      ${gapRow(rows[0])}
      ${rows.length > 1 ? `<details data-earlier-gaps="${esc(accountId)}" ${expandedGaps.has(accountId) ? "open" : ""}>
        <summary>Предыдущие перерывы · ${rows.length - 1}</summary>
        ${rows.slice(1).map(gapRow).join("")}
      </details>` : ""}
    </section>`;
  }
  function duration(seconds) {
    if (!Number.isFinite(seconds)) return "Нет замеров";
    if (seconds < 60) return seconds.toLocaleString("ru-RU", {maximumFractionDigits: 2}) + " с";
    if (seconds < 3600) return Math.floor(seconds / 60) + " мин " + Math.floor(seconds % 60) + " с";
    return Math.floor(seconds / 3600) + " ч " + Math.floor(seconds % 3600 / 60) + " мин";
  }
  function chatChecks(row, accountId) {
    if (!row.checks) return "";
    const c = row.checks, d = row.delivery;
    const ui = window.ChatTiming?.stats(accountId) || {count: 0, median: null};
    const summary = c.current_gap_seconds > 0 ? "Нет успешной проверки уже " + duration(c.current_gap_seconds)
      : c.interval_count ? "Обычно каждые " + duration(c.median_interval_seconds) : "Пока мало проверок";
    return `
      <details class="capture-kinds chat-checks" data-checks="${esc(accountId)}" ${expandedChecks.has(accountId) ? "open" : ""}>
        <summary>Обновление чатов · ${esc(summary)}</summary>
        <p>За последние 24 часа</p>
        <dl>
          <div><dt>Успешных проверок</dt><dd>${esc(c.success_count)}</dd></div>
          <div><dt>Медиана интервалов</dt><dd>${duration(c.median_interval_seconds)}</dd></div>
          <div><dt>Самый длинный интервал</dt><dd>${duration(c.max_interval_seconds)}</dd></div>
          <div><dt>Перерывов дольше ${esc(c.gap_threshold_seconds)} с</dt><dd>${c.last_success_at ? esc(c.gap_count) : "Нет данных"}</dd></div>
        </dl>
        ${recentGaps(c, accountId)}
        <p>Новые сообщения покупателей · медиана от времени события WB</p>
        <dl>
          <div><dt>До сохранения в CRM</dt><dd>${duration(d?.median_seconds)}<small>Замеров · ${esc(d?.count || 0)}</small></dd></div>
          <div><dt>До показа в открытом чате</dt><dd>${duration(ui.median)}<small>Замеров · ${ui.count}</small></dd></div>
        </dl>
        <p>Сохранение измеряем после первой успешной проверки с запуска CRM. Показ учитываем только для новых сообщений на экране в этой вкладке. У каждого замера своя выборка до 500 сообщений.</p>
      </details>`;
  }
  const captureLabels = {
    reviews: "Отзывы", questions: "Вопросы", returns: "Заявки на возврат",
    return_archive: "Архив возвратов", orders: "Лента заказов",
    discovery: "Данные для проверки структуры", other: "Другие ответы WB",
  };

  const esc = (value) => String(value ?? "").replace(/[&<>"']/g,
    (char) => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[char]);
  const when = (value) => {
    if (!value) return "Нет подтверждённого времени";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "Нет подтверждённого времени"
      : new Intl.DateTimeFormat("ru-RU", {timeZone: "Europe/Moscow", day: "2-digit", month: "short",
        year: "numeric", hour: "2-digit", minute: "2-digit"}).format(date) + " МСК";
  };
  const age = (seconds) => {
    if (seconds === null || seconds === undefined) return "неизвестен";
    if (seconds < 60) return "меньше минуты";
    if (seconds < 3600) return `${Math.floor(seconds / 60)} мин`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)} ч`;
    return `${Math.floor(seconds / 86400)} дн`;
  };
  const displayStatus = (row) => {
    if (row.id === "chat_snapshot" && row.status === "success") {
      if (row.last_error) return ["error", "Ошибка"];
      if (row.freshness === "stale") return ["stale", "Нет свежего подтверждения"];
      if (row.freshness === "unconfirmed") return ["pending", "Успех не подтверждён"];
    }
    return [row.status, row.status_label];
  };
  const processedLabel = (row) => row.id === "feedback_archive" ? "Последняя обработанная страница"
    : row.id === "feedback_links" ? "Последний проход без технической ошибки"
    : row.manual_import ? "Последние данные" : "Последний успех";
  const elapsedLabel = (row) => row.id === "feedback_archive" ? "С момента обработки страницы"
    : row.id === "feedback_links" ? "С момента прохода"
    : row.manual_import ? "Возраст самых ранних данных"
    : row.list_progress?.last_page_at ? "Последняя сохранённая страница" : "Возраст данных";

  function captureCard(row, accountId) {
    const status = row.heartbeat_status || "not_received";
    const label = row.heartbeat_label || "Связь со сборщиком ещё не подтверждена";
    const kinds = (row.capture_kinds || []).filter(item => item.count > 0 && Object.hasOwn(captureLabels, item.kind));
    const breakdown = kinds.length ? `
      <details class="capture-kinds" data-capture-kinds="${esc(accountId)}" ${expandedCaptureCabinets.has(accountId) ? "open" : ""}>
        <summary>Сохранённые ответы по разделам</summary>
        <p>Один ответ WB может содержать несколько записей.</p>
        <dl>${kinds.map(item => `<div><dt>${esc(captureLabels[item.kind])}</dt>
          <dd><strong>${esc(item.count)}</strong><small>${esc(when(item.last_data_at))}</small></dd></div>`).join("")}</dl>
      </details>` : "";
    return `
      <article class="source-card" data-source="adspower_f12">
        <div class="source-card-head"><h4>${esc(row.label)}</h4><span class="source-status" data-status="${esc(status)}">${esc(label)}</span></div>
        <div class="source-facts capture-facts">
          <div><small>Последний сигнал от сборщика</small><strong>${row.last_heartbeat_at ? esc(when(row.last_heartbeat_at)) : "Сигнал ещё не получен"}</strong></div>
          <div><small>Последний приём ответа WB</small><strong>${row.last_ingest_at ? esc(when(row.last_ingest_at)) : "Время пока неизвестно"}</strong></div>
          <div><small>Последний новый ответ WB</small><strong>${row.last_data_at ? esc(when(row.last_data_at)) : "Ответов пока нет"}</strong></div>
          <div><small>Сохранено уникальных ответов</small><strong>${Number.isInteger(row.last_result_count) ? row.last_result_count.toLocaleString("ru-RU") : "—"}</strong></div>
        </div>
        ${breakdown}
      </article>`;
  }

  function render() {
    const earlier = root.querySelector("[data-earlier-gaps]");
    if (earlier) {
      if (earlier.open) expandedGaps.add(earlier.dataset.earlierGaps);
      else expandedGaps.delete(earlier.dataset.earlierGaps);
    }
    const checks = root.querySelector("[data-checks]");
    if (checks) {
      if (checks.open) expandedChecks.add(checks.dataset.checks);
      else expandedChecks.delete(checks.dataset.checks);
    }
    const previous = root.querySelector("[data-capture-kinds]");
    if (previous) {
      if (previous.open) expandedCaptureCabinets.add(previous.dataset.captureKinds);
      else expandedCaptureCabinets.delete(previous.dataset.captureKinds);
    }
    const accounts = payload?.accounts || [];
    if (!accounts.length) {
      root.innerHTML = `<p class="source-empty">Кабинеты пока не добавлены.</p>`;
      return;
    }
    const account = accounts.find((row) => row.id === selectedAccountId) || accounts[0];
    selectedAccountId = account.id;
    root.innerHTML = `
      <div class="source-toolbar">
        <label>Кабинет <select id="sourceAccountSelect">${accounts.map((row) =>
          `<option value="${esc(row.id)}" ${row.id === account.id ? "selected" : ""}>${esc(row.name)}</option>`).join("")}</select></label>
        <button type="button" class="source-refresh" data-source-refresh ${loading || retrying ? "disabled" : ""}>Обновить состояние</button>
      </div>
      <div class="source-account-state"><span>${account.token_configured ? "API-токен сохранён" : "API-токен не задан"}</span><span>${account.sid_confirmed ? "SID кабинета подтверждён" : "SID кабинета не подтверждён"}</span></div>
      ${notice ? `<p class="source-notice" role="status">${esc(notice)}</p>` : ""}
      <div class="source-list">${account.sources.map((row) => row.id === "adspower_f12" ? captureCard(row, account.id) : `
        <article class="source-card">
          <div class="source-card-head"><h4>${esc(row.label)}</h4><span class="source-status" data-status="${esc(displayStatus(row)[0])}">${esc(displayStatus(row)[1])}</span></div>
          <div class="source-facts">
            <div><small>${processedLabel(row)}</small><strong>${esc(when(row.manual_import ? row.last_data_at : row.last_success_at))}</strong></div>
            <div><small>${elapsedLabel(row)}</small><strong>${row.list_progress?.last_page_at ? esc(when(row.list_progress.last_page_at)) : esc(age(row.age_seconds))}</strong></div>
            ${row.scheduled ? `<div><small>Последняя попытка сбора</small><strong>${esc(when(row.collection_attempt_at))}</strong></div><div><small>Последний завершённый сбор</small><strong>${esc(when(row.collection_success_at))}</strong></div>` : ""}
            ${row.manual_import ? "" : `<div><small>Последняя попытка</small><strong>${esc(when(row.last_attempt_at))}</strong></div>`}
            <div><small>Результат</small><strong>${esc(row.result_label || "Пока нет подтверждённого результата")}</strong></div>
            ${row.list_progress?.last_full_at ? `<div><small>Последняя полная сверка списка</small><strong>${esc(when(row.list_progress.last_full_at))}</strong></div>` : ""}
          </div>
          ${row.history_coverage ? `<div class="source-history">
            <div><strong>${esc(row.history_coverage.label)}</strong><span>${esc(row.history_coverage.checked_days)} из ${esc(row.history_coverage.total_days)} дней</span></div>
            <progress aria-label="Пройдено дней истории" max="100" value="${Number(row.history_coverage.percent) || 0}"></progress>
            <small>${esc(row.history_coverage.note)}</small>
          </div>` : ""}
          ${row.id === "chat_snapshot" ? chatChecks(row, account.id) : ""}
          ${row.id === "feedback_archive" ? `<p class="source-notice">Время обработанной страницы не подтверждает полноту архива.</p>` : ""}
          ${row.id === "feedback_links" ? `<p class="source-notice">Время прохода не подтверждает полноту связанных отзывов.</p>` : ""}
          ${row.id === "chat_snapshot" && row.freshness === "stale" ? `<p class="source-notice">Последняя успешная проверка чатов давно не подтверждалась. Это не означает, что новых сообщений не было.</p>` : ""}
          ${row.list_progress?.history_pending ? `<p class="source-notice">${row.list_progress.history_blocked
            ? "Полнота списка пока не подтверждена."
            : "Загрузка списка продолжится с сохранённого места."} Страниц получено за этот проход: ${esc(row.list_progress.pages_read)}.</p>` : ""}
          ${row.last_error ? `<p class="source-error">Ошибка: ${esc(row.last_error)}</p>` : ""}
          <div class="source-card-foot">
            <span>${esc(row.retry_reason || "Повторяет только этот официальный источник")}${row.retry_at ? ` До ${esc(when(row.retry_at))}.` : ""}</span>
            ${row.manual_import ? "" : `<button type="button" data-source-retry="${esc(row.id)}" ${row.can_retry && !retrying ? "" : "disabled"}>Повторить</button>`}
          </div>
        </article>`).join("")}</div>`;
  }

  async function load() {
    if (loading) return;
    loading = true;
    let refreshed = false;
    if (!payload) root.innerHTML = `<p class="source-empty">Загружаем состояние источников…</p>`;
    try {
      const response = await fetch("/api/source-status", {credentials: "same-origin", cache: "no-store"});
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || `Ошибка ${response.status}`);
      payload = data;
      refreshed = true;
      notice = "";
    } catch (error) {
      notice = `Не удалось обновить состояние: ${error.message}. Последний снимок панели сохранён на экране.`;
    } finally {
      loading = false;
      if (payload) render();
      else root.innerHTML = `<p class="source-empty">${esc(notice)}</p>`;
    }
    return refreshed;
  }

  async function retry(source, button) {
    if (retrying || loading || !selectedAccountId) return;
    retrying = true;
    button.disabled = true;
    button.textContent = "Проверяем…";
    const accountId = selectedAccountId;
    try {
      const response = await fetch(`/api/source-status/${encodeURIComponent(accountId)}/${encodeURIComponent(source)}/retry`, {
        method: "POST", credentials: "same-origin", headers: {"Content-Type": "application/json"},
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.detail || `Ошибка ${response.status}`);
      const outcome = data.result?.error ? `Источник сообщил ошибку: ${data.result.error}`
        : data.result?.skipped ? "Запрос не выполнялся: источник ещё не готов к повтору."
        : data.result?.partial ? "Данные сохранены частично. Подробности указаны в карточке источника."
        : "Источник проверен. Сохранённые данные остальных источников не менялись.";
      const refreshed = await load();
      if (selectedAccountId === accountId) notice = refreshed ? outcome : `${outcome} Состояние панели пока не обновилось.`;
    } catch (error) {
      if (selectedAccountId === accountId) notice = `Повтор не выполнен: ${error.message}`;
    } finally {
      retrying = false;
      if (payload) render();
    }
  }

  root.addEventListener("change", (event) => {
    if (event.target.id !== "sourceAccountSelect") return;
    selectedAccountId = event.target.value;
    notice = "";
    render();
  });
  root.addEventListener("click", (event) => {
    if (event.target.closest("[data-source-refresh]")) {load(); return;}
    const button = event.target.closest("[data-source-retry]");
    if (button && !button.disabled) retry(button.dataset.sourceRetry, button);
  });
  setInterval(() => {
    if (!document.hidden && !root.closest("[hidden], .hidden") && !retrying) load();
  }, 30000);
  window.SyncSources = {load(accountId) {
    if (accountId && accountId !== selectedAccountId) notice = "";
    selectedAccountId = accountId || selectedAccountId;
    if (payload?.accounts.some(row => row.id === selectedAccountId)) render();
    else root.textContent = "Загружаем состояние источников…";
    return load();
  }};
})();
