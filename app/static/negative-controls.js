"use strict";

// Review classifications and thresholds are local CRM facts, never WB actions.
window.WbNegativeControls = (() => {
  const enc = encodeURIComponent;
  const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[char]));
  let thresholdController = null;
  const dateText = (value) => {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? "дата не указана" : date.toLocaleString("ru-RU");
  };

  async function json(url, options = {}) {
    const response = await fetch(url, {cache: "no-store", credentials: "same-origin", ...options});
    if (!response.ok) {
      let payload = null;
      try { payload = await response.json(); } catch (_) { /* Plain error response. */ }
      const detail = typeof payload?.detail === "string" ? payload.detail : "";
      const known = {
        reason_code_exists: "Такая причина уже есть в справочнике.",
        reason_category_mismatch: "Категория причины не совпадает с категорией товара из WB.",
        mixed_product_categories: "Причины разных товарных категорий нельзя объединить в одном отзыве.",
        primary_reason_required: "Выберите одну основную причину из отмеченных.",
        unknown_reason: "Причина отсутствует в текущем справочнике. Откройте блок заново.",
      };
      const message = response.status === 401 ? "Войдите в CRM повторно."
        : response.status === 403 ? "У вашей учётной записи нет права на это изменение."
        : response.status === 404 ? "Отзыв или кабинет не найден в локальной CRM."
        : known[detail] || detail || `Локальная CRM вернула HTTP ${response.status}.`;
      throw new Error(message);
    }
    return response.json();
  }

  function reviewMarkup(item) {
    const assigned = Array.isArray(item.reason_codes) ? item.reason_codes.length : 0;
    const rating = Number(item.rating);
    const negative = typeof item.current_rating_is_negative === "boolean"
      ? item.current_rating_is_negative : Number.isInteger(rating) && rating >= 1 && rating <= 3;
    if (!negative && !assigned) return "";
    const accountId = String(item.account_id || "");
    const feedbackId = String(item.feedback_id || "");
    if (!accountId || !feedbackId) {
      return '<p class="negative-reasons-note">Причины недоступны: у сохранённого отзыва нет точного ID и кабинета.</p>';
    }
    const threshold = Number(item.current_negative_threshold);
    const note = negative && threshold >= 1 && threshold <= 5
      ? `Оценка входит в негатив по порогу кабинета: до ${threshold} ★.`
      : negative ? "Отзыв входит в негатив по порогу кабинета."
        : "Оценка выросла; ранее отмеченные причины сохранены.";
    return `<details class="negative-reasons" data-negative-review data-account-id="${esc(accountId)}" data-feedback-id="${esc(feedbackId)}" data-category-key="${esc(item.category_key || "")}">
      <summary><span>Причины негатива</span><span class="negative-reason-count" data-reason-count>${assigned ? `${assigned} отмечено` : "Не разобран"}</span></summary>
      <div class="negative-reasons-body" data-negative-body><p class="negative-reasons-note">${esc(note)} Откройте блок, чтобы выбрать причины.</p></div>
    </details>`;
  }

  function reasonOption(reason, selected) {
    return `<label class="negative-reason-option"><input type="checkbox" data-reason-code value="${esc(reason.code)}" ${selected.has(reason.code) ? "checked" : ""}><span>${esc(reason.label)}</span></label>`;
  }

  function reasonEditor(detail, catalog, classification) {
    const body = detail.querySelector("[data-negative-body]");
    const reasons = Array.isArray(catalog.reasons) ? catalog.reasons.filter((row) => row?.code && row?.label) : [];
    const byCode = new Map(reasons.map((row) => [String(row.code), row]));
    const selected = new Set((classification.reason_codes || []).map(String));
    for (const code of selected) {
      if (!byCode.has(code)) {
        const unknown = {code, label: `Сохранённая причина: ${code}`, scope: "common", category_key: null};
        reasons.push(unknown);
        byCode.set(code, unknown);
      }
    }
    const common = reasons.filter((row) => row.scope !== "category");
    const special = reasons.filter((row) => row.scope === "category" && row.category_key);
    const chosenCategory = String(classification.category_key || detail.dataset.categoryKey || "");
    const categories = [...new Set([...(Array.isArray(catalog.categories) ? catalog.categories : []),
      ...special.map((row) => row.category_key), chosenCategory].filter(Boolean).map(String))].sort((a, b) => a.localeCompare(b, "ru"));
    const sourceCategory = classification.category_source === "seller_internal_fetch";
    const history = Array.isArray(classification.history) ? classification.history : [];
    body.innerHTML = `<p class="negative-reasons-note">Выберите все подходящие причины, затем одну основную. Это внутренняя разметка CRM; в WB ничего не отправляется.</p>
      <form data-negative-form>
        <div class="negative-reasons-groups">
          <fieldset><legend>Общие причины</legend><div class="negative-reason-options">${common.length ? common.map((row) => reasonOption(row, selected)).join("") : '<span class="negative-reasons-note">Общие причины пока не настроены.</span>'}</div></fieldset>
          <fieldset><legend>Причины по товарной категории</legend>${categories.length ? `<label class="negative-reason-primary">Категория<select data-reason-category ${sourceCategory ? "disabled" : ""}><option value="">Выберите категорию</option>${categories.map((category) => `<option value="${esc(category)}" ${category === chosenCategory ? "selected" : ""}>${esc(category)}</option>`).join("")}</select></label>${sourceCategory ? '<p class="negative-reasons-note">Категория получена из кабинета WB и не меняется вручную.</p>' : ""}<div class="negative-reason-options" data-special-options></div>` : '<p class="negative-reasons-note">Специализированные причины пока не настроены.</p>'}</fieldset>
          <label class="negative-reason-primary">Основная причина<select data-primary-reason aria-label="Основная причина отзыва"><option value="">Не выбрана</option></select></label>
        </div>
        <div class="negative-reasons-actions"><button type="submit" data-save-reasons>Сохранить причины</button><p class="negative-reasons-status" data-reason-status role="status" aria-live="polite"></p></div>
      </form>
      ${catalog.editable ? `<details class="negative-catalog"><summary>Добавить причину в справочник</summary><p class="negative-reasons-note">Новая причина станет доступна во всех кабинетах CRM. Код создаётся автоматически.</p><form data-reason-create>
        <label>Название причины<input name="label" type="text" minlength="2" maxlength="120" required placeholder="Например, сильный шум"></label>
        <label>Применяется<select name="scope"><option value="common">Для всех товаров</option><option value="category">Для товарной категории</option></select></label>
        <label data-new-category hidden>Товарная категория<input name="category_key" type="text" maxlength="120" list="reason-categories-${esc(detail.dataset.feedbackId)}" placeholder="Например, техника"><datalist id="reason-categories-${esc(detail.dataset.feedbackId)}">${categories.map((name) => `<option value="${esc(name)}"></option>`).join("")}</datalist></label>
        <div class="negative-reasons-actions"><button type="submit">Добавить</button><p class="negative-reasons-status" data-create-status role="status" aria-live="polite"></p></div>
      </form></details>` : ""}
      ${history.length ? `<details class="negative-reason-history"><summary>История классификации · ${history.length}</summary><ol>${history.map((entry) => `<li><strong>${esc(entry.actor_name || "Сотрудник")}</strong> · ${esc(dateText(entry.changed_at))}<span>${esc((entry.after?.reason_codes || []).map((code) => byCode.get(code)?.label || code).join(", ") || "Причины сняты")}</span></li>`).join("")}</ol></details>` : ""}`;
    const form = body.querySelector("[data-negative-form]");
    const primary = form.querySelector("[data-primary-reason]");
    const category = form.querySelector("[data-reason-category]");
    const specialOptions = form.querySelector("[data-special-options]");
    const status = form.querySelector("[data-reason-status]");
    const checkedCodes = () => [...form.querySelectorAll("[data-reason-code]:checked")].map((input) => input.value);
    function syncPrimary(preferred = primary.value || classification.primary_reason_code) {
      const codes = checkedCodes();
      primary.innerHTML = '<option value="">Не выбрана</option>' + codes.map((code) =>
        `<option value="${esc(code)}">${esc(byCode.get(code)?.label || code)}</option>`).join("");
      primary.value = codes.includes(preferred) ? preferred : codes[0] || "";
      primary.required = codes.length > 0;
    }
    function showSpecial(preserve = false) {
      if (!specialOptions) return;
      const active = category.value;
      const options = special.filter((row) => row.category_key === active);
      const keep = preserve ? new Set(checkedCodes()) : selected;
      specialOptions.innerHTML = active
        ? options.length ? options.map((row) => reasonOption(row, keep)).join("")
          : '<span class="negative-reasons-note">Для этой категории причин пока нет.</span>'
        : '<span class="negative-reasons-note">Выберите категорию, чтобы увидеть её причины.</span>';
      syncPrimary();
    }
    showSpecial();
    form.addEventListener("change", (event) => {
      if (event.target === category) {
        showSpecial(true);
        status.textContent = "Причины другой категории сняты. Изменения ещё не сохранены.";
      } else if (event.target.matches("[data-reason-code]")) {
        syncPrimary();
        status.textContent = "Изменения ещё не сохранены.";
      } else if (event.target === primary) {
        status.textContent = "Изменения ещё не сохранены.";
      }
      status.classList.remove("error");
    });
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const reasonCodes = checkedCodes();
      const primaryCode = primary.value || null;
      if (reasonCodes.length > 8) {
        status.textContent = "Можно отметить не более восьми причин.";
        status.classList.add("error");
        return;
      }
      if (reasonCodes.length && !reasonCodes.includes(primaryCode)) {
        status.textContent = "Выберите одну основную причину из отмеченных.";
        status.classList.add("error");
        primary.focus();
        return;
      }
      const button = form.querySelector("[data-save-reasons]");
      button.disabled = true;
      status.classList.remove("error");
      status.textContent = "Сохраняем причины в CRM…";
      try {
        const updated = await json(`/api/negative-feedback/reviews/${enc(detail.dataset.accountId)}/${enc(detail.dataset.feedbackId)}`, {
          method: "PUT", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({reason_codes: reasonCodes, primary_reason_code: primaryCode}),
        });
        if (!detail.isConnected) return;
        const count = Array.isArray(updated.reason_codes) ? updated.reason_codes.length : reasonCodes.length;
        detail.querySelector("[data-reason-count]").textContent = count ? `${count} отмечено` : "Не разобран";
        reasonEditor(detail, catalog, updated);
        detail.querySelector("[data-reason-status]").textContent = `Сохранено в CRM${updated.actor_name ? ` · ${updated.actor_name}` : ""}.`;
      } catch (error) {
        if (!detail.isConnected) return;
        status.textContent = `Не сохранено: ${error.message}`;
        status.classList.add("error");
      } finally { button.disabled = false; }
    });
    const create = body.querySelector("[data-reason-create]");
    if (create) {
      const newCategory = create.querySelector("[data-new-category]");
      const createStatus = create.querySelector("[data-create-status]");
      create.elements.scope.addEventListener("change", () => {
        newCategory.hidden = create.elements.scope.value !== "category";
        create.elements.category_key.required = !newCategory.hidden;
        if (!newCategory.hidden && chosenCategory) create.elements.category_key.value ||= chosenCategory;
      });
      create.addEventListener("submit", async (event) => {
        event.preventDefault();
        const label = create.elements.label.value.trim();
        const scope = create.elements.scope.value;
        const categoryKey = scope === "category" ? create.elements.category_key.value.trim() : null;
        if (scope === "category" && !categoryKey) return;
        const button = create.querySelector("button[type=submit]");
        button.disabled = true;
        createStatus.classList.remove("error");
        createStatus.textContent = "Добавляем в справочник…";
        try {
          const random = globalThis.crypto?.randomUUID?.().replaceAll("-", "").slice(0, 12)
            || Math.random().toString(36).slice(2, 14);
          const updatedCatalog = await json("/api/negative-feedback/reasons", {
            method: "POST", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({account_id: detail.dataset.accountId, code: `reason_${random}`,
              label, scope, category_key: categoryKey}),
          });
          if (!detail.isConnected) return;
          const pending = {reason_codes: checkedCodes(), primary_reason_code: primary.value,
            category_key: category?.value || categoryKey || chosenCategory,
            category_source: classification.category_source, history};
          reasonEditor(detail, updatedCatalog, pending);
          detail.querySelector("[data-create-status]").textContent = "Причина добавлена в общий справочник. Выберите её и сохраните классификацию отзыва.";
          detail.querySelector(".negative-catalog").open = true;
        } catch (error) {
          if (!detail.isConnected) return;
          createStatus.textContent = `Не добавлено: ${error.message}`;
          createStatus.classList.add("error");
        } finally { button.disabled = false; }
      });
    }
  }

  function activateReviewCards(root) {
    root.querySelectorAll("[data-negative-review]").forEach((detail) => {
      let loading = null;
      detail.addEventListener("toggle", async () => {
        if (!detail.open) { loading?.abort(); return; }
        if (detail.querySelector("[data-negative-form]")) return;
        loading?.abort();
        loading = new AbortController();
        const signal = loading.signal;
        const body = detail.querySelector("[data-negative-body]");
        body.innerHTML = '<p class="negative-reasons-note" role="status">Загружаем справочник причин…</p>';
        try {
          const account = enc(detail.dataset.accountId);
          const id = enc(detail.dataset.feedbackId);
          const [catalog, classification] = await Promise.all([
            json(`/api/negative-feedback/reasons?account_id=${account}`, {signal}),
            json(`/api/negative-feedback/reviews/${account}/${id}`, {signal}),
          ]);
          if (!detail.isConnected || !detail.open || signal.aborted) return;
          reasonEditor(detail, catalog, classification);
        } catch (error) {
          if (signal.aborted || !detail.isConnected || !detail.open) return;
          body.innerHTML = `<p class="negative-reasons-status error" role="alert">Не удалось загрузить причины: ${esc(error.message)} <button type="button" data-retry-reasons>Повторить</button></p>`;
          body.querySelector("[data-retry-reasons]").addEventListener("click", () => {
            detail.open = false;
            requestAnimationFrame(() => { if (detail.isConnected) detail.open = true; });
          });
        }
      });
    });
  }

  function thresholdPanel(accountId, accounts) {
    const ids = new Set(accountId.split(","));
    const selected = accountId === "all" ? accounts : accounts.filter(account => ids.has(account.id));
    return `<section class="card negative-threshold" data-analytics-group="negative" data-negative-threshold data-account-ids="${esc(selected.map((item) => item.id).join(","))}">
      <h2>Какие оценки считать негативными</h2><p>Порог меняет расчёт для выбранного кабинета. Сохранённые причины остаются прежними.</p>
      <div class="negative-threshold-list" data-threshold-list role="status" aria-live="polite">${selected.length ? "Загружаем пороги кабинетов…" : "Нет доступных кабинетов."}</div>
    </section>`;
  }

  async function activateThresholdPanel(panel, accounts) {
    thresholdController?.abort();
    thresholdController = new AbortController();
    const signal = thresholdController.signal;
    const ids = (panel.dataset.accountIds || "").split(",").filter(Boolean);
    if (!ids.length) return;
    const list = panel.querySelector("[data-threshold-list]");
    const results = await Promise.allSettled(ids.map((id) =>
      json(`/api/negative-feedback/threshold?account_id=${enc(id)}`, {signal})));
    if (signal.aborted || !panel.isConnected) return;
    list.innerHTML = results.map((result, index) => {
      const id = ids[index];
      const name = accounts.find((account) => account.id === id)?.name || id;
      if (result.status !== "fulfilled") return `<div class="negative-threshold-row"><strong>${esc(name)}</strong><p class="negative-threshold-status error" role="alert">Порог не загрузился: ${esc(result.reason?.message || "ошибка CRM")}</p><button type="button" data-retry-threshold="${esc(id)}">Повторить</button></div>`;
      const value = result.value;
      const threshold = Number(value.threshold);
      return `<form class="negative-threshold-row" data-threshold-form data-account-id="${esc(id)}">
        <label>${esc(name)}<select name="threshold" aria-label="Порог негатива: ${esc(name)}" ${value.editable ? "" : "disabled"}>${[1,2,3,4,5].map((rating) => `<option value="${rating}" ${rating === threshold ? "selected" : ""}>${rating === 1 ? "1" : "1–" + rating} ★</option>`).join("")}</select></label>
        <button type="submit" ${value.editable ? "" : "disabled"}>Сохранить</button>
        <small>${value.editable ? "Изменение применяется только к этому кабинету." : "Изменить порог может руководитель."}${value.effective_at ? ` Действует с ${esc(dateText(value.effective_at))}.` : ""}</small>
        <p class="negative-threshold-status" data-threshold-status role="status" aria-live="polite"></p>
      </form>`;
    }).join("");
    list.querySelectorAll("[data-retry-threshold]").forEach((button) => button.addEventListener("click", () => {
      if (panel.isConnected) activateThresholdPanel(panel, accounts);
    }));
    list.querySelectorAll("[data-threshold-form]").forEach((form) => form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const button = form.querySelector("button[type=submit]");
      const status = form.querySelector("[data-threshold-status]");
      button.disabled = true;
      status.classList.remove("error");
      const submitted = form.elements.threshold.value;
      status.textContent = "Сохраняем порог…";
      try {
        await json(`/api/negative-feedback/threshold?account_id=${enc(form.dataset.accountId)}`, {
          method: "PATCH", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({threshold: Number(submitted)}),
        });
        if (!form.isConnected) return;
        const field = form.elements.threshold;
        const current = field.value;
        for (const option of field.options) option.defaultSelected = option.value === submitted;
        field.value = current;
        status.textContent = "Порог сохранён. Обновите отчёт для пересчёта.";
      } catch (error) {
        if (!form.isConnected) return;
        status.textContent = `Не сохранено: ${error.message}`;
        status.classList.add("error");
      } finally { button.disabled = false; }
    }));
  }

  return Object.freeze({reviewMarkup, activateReviewCards, thresholdPanel, activateThresholdPanel});
})();
