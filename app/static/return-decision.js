"use strict";

window.WbReturnDecision = (() => {
  const views = new WeakMap();
  const channel = "BroadcastChannel" in window ? new BroadcastChannel("wbcrm-return-decisions") : null;
  const outcome = {
    pending: "Решение передаётся в WB.",
    verified: "WB подтвердил решение.",
    success: "CRM зафиксировала отправку решения.",
    accepted_unverified: "WB принял запрос. Итоговый статус заявки ещё не подтверждён.",
    indeterminate: "Исход отправки пока неизвестен. Повторная отправка заблокирована.",
    error: "Предыдущая попытка требует проверки.",
    refused: "WB отклонил запрос. Проверьте выбранное действие и комментарий.",
  };

  function node(tag, text, className) {
    const el = document.createElement(tag);
    if (text) el.textContent = text;
    if (className) el.className = className;
    return el;
  }

  function button(text, fn, className) {
    const b = node("button", text, className);
    b.type = "button";
    if (fn) b.addEventListener("click", fn);
    return b;
  }

  async function request(url, options) {
    const response = await fetch(url, {cache: "no-store", ...options});
    const data = await response.json().catch(() => null);
    if (!response.ok || !data) {
      throw new Error(typeof data?.detail === "string" ? data.detail : "Не удалось получить ответ CRM.");
    }
    return data;
  }

  function notifyChanged(view) {
    const event = {accountId: view.accountId, requestNumber: view.requestNumber};
    channel?.postMessage(event);
    if (views.get(view.root) === view) Promise.resolve(view.onChanged?.(event)).catch(() => {});
  }

  function show(view) {
    const {root, data} = view;
    if (!root.isConnected || views.get(root) !== view) return;
    const box = node("section", "", "rd-panel");
    box.dataset.returnEditor = "";
    box.dataset.accountId = view.accountId;
    box.append(node("h3", "Решение по заявке"));
    const status = node("p", "", "rd-status");
    status.setAttribute("role", "status");
    box.append(status);
    root.replaceChildren(box);
    if (!data) {
      status.textContent = view.error || "Загружаем доступные действия…";
      if (view.error) box.append(button("Обновить", () => { view.error = ""; refresh(view); }, "rd-secondary"));
      return;
    }
    if (data.stage === "reconsider") box.querySelector("h3").textContent = "Пересмотр отказа";
    const previous = data.result;
    status.textContent = view.error || outcome[previous?.status] || data.disabled_reason || "";
    if (previous?.status === "indeterminate" && [1, 2].includes(previous.observed_wb_status)) {
      box.append(node("p", previous.observed_wb_status === 2 ? "Сейчас в WB заявка одобрена." : "Сейчас в WB заявка отклонена.", "rd-selected"));
    }
    if (!data.enabled) {
      if (previous?.action) {
        const label = previous.label || data.actions.find((action) => action.code === previous.action)?.label;
        if (label) box.append(node("p", label, "rd-selected"));
      }
      return;
    }
    const choices = node("div", "", "rd-options");
    const reject = data.actions.filter((action) => action.decision === "reject");
    function choose(action) {
      view.selected = action?.code || "";
      view.error = "";
      show(view);
      const next = !action ? ".rd-reject select" : action.comment_required ? "[data-return-comment]" : "[data-confirm-decision]";
      root.querySelector(next)?.focus();
    }
    for (const action of data.actions.filter((item) => item.decision === "approve")) {
      const approve = button(action.label, () => choose(action), "rd-approve");
      approve.dataset.action = action.code;
      approve.disabled = view.sending;
      approve.setAttribute("aria-pressed", String(action.code === view.selected));
      choices.append(approve);
    }
    if (reject.length) {
      const label = node("label", "Причина отклонения", "rd-reject");
      const select = node("select");
      select.disabled = view.sending;
      select.add(new Option("Выбрать причину", ""));
      for (const action of reject) select.add(new Option(action.label, action.code));
      select.value = reject.some((item) => item.code === view.selected) ? view.selected : "";
      select.addEventListener("change", () => {
        choose(reject.find(item => item.code === select.value));
      });
      label.append(select);
      choices.append(label);
    }
    box.append(choices);
    const action = data.actions.find((item) => item.code === view.selected);
    if (!action) return;
    const form = node("form", "", "rd-confirm");
    form.append(node("strong", action.label));
    form.append(node("span", "Заявка " + view.requestNumber, "rd-number"));
    let comment;
    if (action.comment_allowed || action.comment_required) {
      const label = node("label", action.comment_required ? "Комментарий покупателю" : "Комментарий покупателю (по желанию)");
      comment = node("textarea");
      comment.rows = 3;
      comment.maxLength = 1000;
      comment.minLength = 10;
      comment.required = action.comment_required;
      comment.value = view.comments.get(action.code) || "";
      comment.disabled = view.sending;
      comment.dataset.returnComment = "";
      comment.addEventListener("input", () => {
        comment.setCustomValidity("");
        view.comments.set(action.code, comment.value);
      });
      label.append(comment);
      form.append(label);
      const templates = button("Шаблоны кабинета", null, "rd-secondary");
      templates.dataset.returnTemplates = "";
      templates.disabled = view.sending;
      form.append(templates);
    }
    const buttons = node("div", "", "rd-options");
    const submit = node("button", view.sending ? "Отправляем…" : (action.decision === "approve" ? "Подтвердить одобрение" : "Подтвердить отклонение"), "rd-submit");
    submit.type = "submit";
    submit.disabled = view.sending;
    submit.dataset.confirmDecision = "";
    const cancel = button("Отмена", () => {
      view.selected = "";
      view.error = "";
      show(view);
      const choice = action.decision === "reject" ? ".rd-reject select" : `.rd-approve[data-action="${CSS.escape(action.code)}"]`;
      root.querySelector(choice)?.focus();
    }, "rd-secondary");
    cancel.disabled = view.sending;
    buttons.append(submit, cancel);
    form.append(buttons);
    box.append(form);
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (view.sending || views.get(root) !== view || !root.isConnected) return;
      const text = comment?.value.trim() || "";
      if ((text || action.comment_required) && [...text].length < 10) {
        comment.setCustomValidity("Введите не менее 10 символов.");
        comment.reportValidity();
        return;
      }
      view.sending = true;
      view.error = "";
      show(view);
      try {
        const result = await request(view.path, {method: "POST", headers: {"Content-Type": "application/json"},
          body: JSON.stringify({decision: action.decision, action_code: action.code,
            comment: text, confirmation: view.requestNumber,
            ...(view.data.restore_epoch ? {restore_epoch: view.data.restore_epoch} : {})})});
        view.selected = "";
        view.data = {...view.data, enabled: false, result: {action: action.code, status: result.status}};
      } catch (error) {
        view.error = error.message || "Не удалось подтвердить отправку.";
      } finally {
        view.sending = false;
        await refresh(view);
        notifyChanged(view);
      }
    });
  }

  async function refresh(view) {
    const revision = ++view.revision;
    try {
      const data = await request(view.path);
      if (view.revision !== revision) return;
      view.data = data;
      if (!data.enabled || !data.actions.some((item) => item.code === view.selected)) view.selected = "";
    } catch (error) {
      if (view.revision !== revision) return;
      view.data = null;
      view.error = error.message;
    }
    show(view);
  }

  function mount(root, options) {
    const {accountId, requestNumber} = options;
    const old = views.get(root);
    if (old && old.accountId === accountId && old.requestNumber === requestNumber) {
      old.onChanged = options.onChanged;
      return;
    }
    const view = {root, accountId, requestNumber, onChanged: options.onChanged, comments: new Map(),
      revision: 0, selected: "", error: "", sending: false, data: null,
      path: "/api/workspace/returns/" + encodeURIComponent(accountId) + "/" + encodeURIComponent(requestNumber) + "/decision"};
    views.set(root, view);
    root.dataset.returnMounted = "";
    show(view);
    refresh(view);
  }

  function unmount(root) {
    views.delete(root);
    delete root.dataset.returnMounted;
    root.replaceChildren();
  }

  function watch(callback) {
    if (!channel) return;
    channel.addEventListener("message", ({data}) => {
      if (typeof data?.accountId === "string" && typeof data.requestNumber === "string") callback(data);
    });
  }
  watch(({accountId, requestNumber}) => {
    for (const root of document.querySelectorAll("[data-return-mounted]")) {
      const view = views.get(root);
      if (view?.accountId === accountId && view.requestNumber === requestNumber && !view.sending) refresh(view);
    }
  });
  function reload(root) {
    const view = views.get(root);
    if (view && !view.sending) return refresh(view);
  }
  return {mount, unmount, watch, reload};
})();
