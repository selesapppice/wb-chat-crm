"use strict";

(() => {
  const operations = {review:"Ответ на отзыв",question:"Ответ на вопрос",chat:"Ответ в чат",complaint:"Черновик жалобы"};
  const pending = new Map();
  const states = {
    checking: ["Проверяем доступность", "M20 12a8 8 0 1 1-8-8"],
    refreshing: ["Проверяем состояние", "M20 12a8 8 0 1 1-8-8"],
    blocked: ["Генерация не началась", "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M10 9v6m4-6v6"],
    confirm: ["Ожидает подтверждения", "M9 5H6a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-3M9 3h6v4H9zM8 14l3 3 5-6"],
    starting: ["Отправляем запрос", "M20 12a8 8 0 1 1-8-8"],
    pending: ["Черновик готовится", "M20 12a8 8 0 1 1-8-8"],
    ready: ["Черновик готов", "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M8 12l3 3 5-6"],
    failed: ["Не удалось подготовить черновик", "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M9 9l6 6m0-6-6 6"],
    unknown: ["Статус запуска неизвестен", "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M9 9a3 3 0 1 1 4 3c-1 .4-1 1-1 2m0 3h.01"],
    existing: ["Уже есть задание", "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2"],
    offline: ["Не удалось проверить статус", "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v6m0 4h.01"]
  };
  let current = null;
  const dialog = document.createElement("dialog");
  dialog.className = "pult-draft-dialog";
  dialog.setAttribute("aria-labelledby","pultDraftTitle");
  dialog.setAttribute("aria-describedby","pultDraftPhase pultDraftMessage");
  dialog.innerHTML = `<header>
    <div><h2 id="pultDraftTitle"></h2>
      <div class="draft-meta"><span data-draft-record></span><span data-draft-agent hidden></span></div>
    </div>
    <button type="button" data-close-draft aria-label="Закрыть"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M6 18 18 6"/></svg></button>
    </header>
    <div class="draft-progress" role="status" aria-atomic="true">
      <span class="draft-symbol"><svg viewBox="0 0 24 24" aria-hidden="true"><path/></svg></span>
      <div><h3 id="pultDraftPhase" data-draft-title></h3><p id="pultDraftMessage" data-draft-message></p></div>
    </div>
    <div data-pult-body></div>
    <footer><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="10" width="14" height="11" rx="3"/><path d="M8 10V7a4 4 0 0 1 8 0v3M12 14v3"/></svg>
      <span data-draft-note>Это только черновик. CRM не отправит его в WB.</span>
    </footer>
    <details class="draft-reference"><summary>Данные запроса</summary><div data-draft-id></div></details>`;
  document.body.append(dialog);
  const title = dialog.querySelector("[data-draft-title]");
  const message = dialog.querySelector("[data-draft-message]");
  const symbol = dialog.querySelector(".draft-symbol path");
  const reference = dialog.querySelector(".draft-reference");
  const body = dialog.querySelector("[data-pult-body]");
  const agent = dialog.querySelector("[data-draft-agent]");
  const close = dialog.querySelector("[data-close-draft]");
  close.onclick = () => dialog.close();
  dialog.addEventListener("keydown",event => {
    if (event.key === "Escape") {event.stopPropagation();event.preventDefault();dialog.close();}
  });
  function node(tag,text) {
    const item = document.createElement(tag); item.textContent = text; return item;
  }
  function action(label,fn) {
    const button = node("button",label);
    button.type = "button";
    button.onclick = () => {if (button.isConnected && !button.disabled) fn();};
    return button;
  }
  function showAgent(name) {
    agent.hidden = typeof name !== "string" || !name.trim();
    agent.textContent = agent.hidden ? "" : "Агент «" + name + "»";
  }
  function showText(s,text) {
    const feedback = node("small","");
    feedback.setAttribute("aria-live","polite");
    const copy = action("Скопировать текст",async () => {
      if (!active(s)) return;
      copy.disabled = true;
      try {
        await navigator.clipboard.writeText(text);
        feedback.textContent = "Текст скопирован.";
      } catch {
        feedback.textContent = "Нет доступа к буферу обмена. Выделите текст и скопируйте вручную.";
      } finally {copy.disabled = false;}
    });
    copy.className = "draft-copy";
    body.append(node("blockquote",text),copy,feedback);
  }
  function report(phase, detail) {
    dialog.dataset.phase = phase;
    title.textContent = states[phase][0];
    message.textContent = detail;
    symbol.setAttribute("d",states[phase][1]);
    body.replaceChildren();
    dialog.scrollTop = 0;
  }
  function showReference(s) {
    const kind = {review:"отзыва",complaint:"отзыва",chat:"чата",question:"вопроса"}[s.operation];
    const fields = [node("span","ID " + kind + " · " + s.local_record_id)];
    if (s.jobId) fields.push(node("span","Задание CRM · " + s.jobId));
    reference.querySelector("[data-draft-id]").replaceChildren(...fields);
  }
  function stopPolling(s) {
    if (s) clearTimeout(s.timer);
  }
  function followJob(s) {
    // Only poll a confirmed, pending job. Never POST or repeat an uncertain run.
    stopPolling(s);
    s.timer = setTimeout(() => {
      if (!active(s) || !s.jobId || dialog.dataset.phase !== "pending") return;
      if (document.hidden || s.busy) return followJob(s);
      refresh(s,true);
    }, Math.min(12000, 3000 * (1 + Math.floor(s.polls / 4))));
  }
  function active(s) {
    return current === s && dialog.open && s.user === document.documentElement.dataset.crmUserScope && s.isActive();
  }
  function matches(s, data) {
    return data && data.operation === s.operation && data.account_id === s.account_id && String(data.local_record_id) === s.local_record_id;
  }
  const publicErrors = {401:"Войдите в CRM повторно.",403:"Нет доступа к этому черновику.",404:"Связь с записью не подтверждена.",
    409:"Состояние записи изменилось. Проверьте состояние ещё раз.",422:"Не удалось подтвердить параметры запуска.",
    423:"Запуск заблокирован после восстановления CRM.",429:"Слишком много запросов. Повторите проверку позже.",
    501:"Подготовка для этой записи пока не подключена."};
  async function api(url, options = {}) {
    const response = await fetch(url,{cache:"no-store",redirect:"error",signal:AbortSignal.timeout(60000),...options});
    if (!response.ok) throw Object.assign(new Error(publicErrors[response.status] || "Не удалось связаться с пультом."),{status:response.status});
    return response.json();
  }
  function marker(s,value) {
    // Keep the unresolved request in this tab even when session storage is disabled.
    if (value === null) pending.delete(s.key);
    else if (value) pending.set(s.key,value);
    try {
      if (value === undefined) return pending.get(s.key) || JSON.parse(sessionStorage.getItem(s.key));
      if (value === null) sessionStorage.removeItem(s.key);
      else sessionStorage.setItem(s.key,JSON.stringify(value));
    } catch {return pending.get(s.key);}
  }
  function newRequestId() {
    if (crypto.randomUUID) return crypto.randomUUID();
    // Private HTTP origins expose getRandomValues but not randomUUID.
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes,b => b.toString(16).padStart(2,"0")).join("");
    return [hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20)].join("-");
  }
  function scope(s) {
    return {account_id:s.account_id,operation:s.operation,local_record_id:s.local_record_id};
  }
  function checkButton(s) {
    const check = action("Проверить состояние",() => refresh(s));
    check.className = "draft-check";
    const icon = document.createElementNS("http://www.w3.org/2000/svg","svg");
    icon.setAttribute("aria-hidden","true");
    icon.setAttribute("viewBox","0 0 24 24");
    icon.innerHTML = '<path d="M20 11a8 8 0 1 0-2.2 6.6M20 5v6h-6"/>';
    check.prepend(icon);
    body.append(check);
  }
  function readFailed(s,detail,temporary = false) {
    if (!active(s)) return;
    if (!temporary) s.readyText = null;
    if (s.readyText) detail += " Показан ранее полученный текст.";
    if (s.jobId || marker(s)) detail += " Проверка не запустит подготовку повторно.";
    report(marker(s) ? "unknown" : "offline", detail);
    if (s.readyText) showText(s,s.readyText);
    checkButton(s);
  }
  function showJob(s,job,contextReason) {
    if (!matches(s,job) || typeof job.id !== "string" || !job.id.trim() ||
        (s.jobId && job.id !== s.jobId) || !["pending","ready","failed","unknown"].includes(job.status)) {
      return readFailed(s,"Пульт не подтвердил, что ответ относится к этой записи.");
    }
    s.jobId = job.id;
    showReference(s);
    if (job.agent) showAgent(job.agent);
    marker(s,null);
    if (job.status !== "ready") s.readyText = null;
    if (job.status === "ready" && (typeof job.text !== "string" || !job.text.trim())) {
      return readFailed(s,"Пульт не передал текст черновика. Проверьте состояние позже.");
    }
    const reason = job.reason || contextReason;
    if (job.status === "pending") {
      const detail = reason || "Задание принято. Статус обновится автоматически.";
      if (dialog.dataset.phase !== "pending" || message.textContent !== detail) {
        report("pending",detail);
        checkButton(s);
      }
      if (!reason) followJob(s);
      return;
    }
    if (job.status === "unknown") {
      report("unknown",[reason,"Повторный запуск заблокирован. Проверка статуса бесплатна."].filter(Boolean).join(" "));
    } else if (job.status === "failed") {
      report("failed",reason || "Проверьте состояние задания перед повторной подготовкой.");
    } else {
      report("ready","Перед отправкой проверьте текст и факты вручную.");
      s.readyText = job.text;
      showText(s,s.readyText);
    }
    checkButton(s);
  }
  async function prepare(s,context,box) {
    if (!active(s) || s.busy || s.jobId || !box.checked || !box.isConnected || marker(s)) return;
    s.busy = true;
    const requestId = newRequestId();
    marker(s,{requestId,epoch:context.restore_epoch});
    report("starting","Ждём подтверждения от сервиса. Повторно запускать генерацию не нужно.");
    try {
      const job = await api("/api/pult/ai/prepare",{method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({...scope(s),request_id:requestId,confirm_paid:true,restore_epoch:context.restore_epoch,preparation_key:context.preparation_key})});
      if (active(s)) showJob(s,job);
    } catch (error) {
      const message = publicErrors[error.status];
      if (message && marker(s)?.requestId === requestId) marker(s,null);
      readFailed(s,message || "Запуск не подтверждён. Возможно, он уже оплачен. Проверьте состояние позже.");
    } finally {s.busy = false;}
  }
  function showContext(s,context) {
    if (!matches(s,context)) return readFailed(s,"Пульт не подтвердил связь с этой записью.");
    showAgent(context.agent);
    if (context.job) return showJob(s,context.job,context.reason);
    const stored = marker(s);
    if (stored && stored.epoch === context.restore_epoch) {
      return readFailed(s,"Результат предыдущего запуска неизвестен. Повторный запуск заблокирован.");
    }
    if (stored) marker(s,null);
    const canRun = !context.unconfirmed_job && !context.existing_job && !context.lookup_failed &&
      context.connected === true && context.source_confirmed === true &&
      context.can_prepare === true && context.paid === true && !agent.hidden && !context.reason &&
      typeof context.preparation_key === "string" && /^[a-f0-9]{64}$/.test(context.preparation_key);
    const fallback = !context.source_confirmed ? "Пульт не подтвердил связь с записью этого кабинета."
      : context.connected ? "Запуск недоступен." : "Подготовка черновиков не подключена.";
    if (canRun) {
      report("confirm","Проверка пройдена. Генерация начнётся после вашего подтверждения.");
    } else {
      const phase = context.unconfirmed_job ? "unknown" : context.existing_job ? "existing"
        : context.lookup_failed ? "offline" : "blocked";
      report(phase, context.reason || fallback);
    }
    // The server verifies the saved review and its digest separately from online generation.
    const saved = context.imported_suggestion;
    if (s.operation === "review" && saved?.suggestion_id && typeof saved.text === "string" && saved.text.trim()) {
      body.append(node("h3","Сохранённое предложение"));
      showText(s,saved.text);
    }
    if (canRun) {
      const box = document.createElement("input"), label = document.createElement("label");
      const confirm = action("Подтвердить платный запуск",() => prepare(s,context,box));
      confirm.className = "draft-pay";
      box.type = "checkbox"; box.autocomplete = "off"; box.checked = false; confirm.disabled = true;
      box.setAttribute("aria-describedby","pultDraftPrice");
      box.onchange = () => {confirm.disabled = !box.checked;};
      const price = typeof context.price === "number" ? "Стоимость запуска " + context.price.toLocaleString("ru-RU") + " ₽." : "Точная стоимость неизвестна.";
      const warning = node("p",price + " За один запуск агент может несколько раз обратиться к модели.");
      warning.id = "pultDraftPrice";
      label.append(box,"Подтверждаю один платный запуск");
      body.append(warning,label,confirm);
    }
    checkButton(s);
  }
  async function refresh(s,automatic = false) {
    if (!active(s) || s.busy) return;
    stopPolling(s);
    s.busy = true;
    if (automatic) s.polls++;
    // Once a job is known, even a failed status read must stay on that exact job.
    const url = s.jobId ? "/api/pult/ai/jobs/" + encodeURIComponent(s.jobId) + "?" + new URLSearchParams({account_id:s.account_id})
      : "/api/pult/ai/context?" + new URLSearchParams(scope(s));
    if (!automatic) {
      if (s.jobId || marker(s)) report("refreshing","Сверяем задание без повторной оплаты.");
      else report("checking","Проверяем доступ и актуальность записи.");
    }
    try {
      const result = await api(url);
      if (!active(s)) return;
      if (s.jobId) showJob(s,result);
      else showContext(s,result);
    } catch (error) {
      const message = publicErrors[error.status] || "Не удалось обновить состояние. Проверьте связь и повторите проверку позже.";
      readFailed(s,message,!error.status || error.status >= 500 || error.status === 429);
    } finally {s.busy = false;}
  }
  function open(account,operation,id,isActive) {
    if (!account || !Object.hasOwn(operations,operation) || id == null || !String(id).trim() || !isActive()) return;
    const user = document.documentElement.dataset.crmUserScope;
    const s = {account_id:account,operation,local_record_id:String(id),user,isActive,busy:false,
      key:"wbcrm.pult.pending." + JSON.stringify([user,account,operation,String(id)])};
    stopPolling(current);
    current = s; s.polls = 0;
    dialog.querySelector("h2").textContent=operations[operation];
    reference.open = false;
    showReference(s);
    showAgent(null);
    const accounts = state.meta?.accounts || state.accounts || [];
    const cabinet = accounts.find(row => row.id === account)?.name || account;
    dialog.querySelector("[data-draft-record]").textContent=cabinet;
    if (!dialog.open) dialog.showModal();
    close.focus(); refresh(s);
  }
  let checkScope;
  function activate(...args) {
    open(...args);
    if (dialog.open && !checkScope) checkScope = window.setInterval(() => {
      if (current && !active(current)) dialog.close();
    },300);
  }
  dialog.addEventListener("close",() => {
    if (dialog.open) return;
    stopPolling(current);
    clearInterval(checkScope);checkScope=null;current=null;body.replaceChildren();
  });
  document.addEventListener("click",event => {
    const button = event.target.closest("[data-pult-record],[data-pult-chat]");
    if (!button || dialog.open) return;
    if (button.hasAttribute("data-pult-chat")) {
      if (!state.activeChat) return;
      const {id,account_id,wb_chat_id,message_revision} = state.activeChat;
      const chat = {id,account_id,wb_chat_id};
      const modal = document.getElementById("askProductModal");
      const scoped = () => button.isConnected && !modal.classList.contains("hidden") && modal.dataset.storageKey === workWindowKey(chat) &&
        sameChat(state.activeChat,chat) && state.activeChat.message_revision === message_revision &&
        (state.accountId === "all" || state.accountId === chat.account_id);
      activate(chat.account_id,"chat",chat.id,scoped);
    } else {
      const {pultAccount:account,pultRecord:id,pultOperation:operation} = button.dataset;
      const question = operation === "question";
      const selectedId = () => question ? state.questionId : state.linkedFeedbackId;
      const openedId = selectedId();
      const card = button.closest(question ? "[data-question-id]" : "[data-review-id]");
      const editor = button.closest("[data-draft-editor]");
      const matchesRecord = () => {
        if (openedId !== selectedId() || (openedId && openedId !== id)) return false;
        if (!card || !card.contains(button) || (question ? card.dataset.questionId : card.dataset.reviewId) !== id) return false;
        if (operation === "complaint") return openedId === id;
        return editor && editor.contains(button) && editor.dataset.accountId === account &&
          editor.dataset.sourceId === id && editor.dataset.kind === operation;
      };
      activate(account,operation,id,() => button.isConnected && !button.disabled && state.activeCabinet === account &&
        state.section === (question ? "questions" : "reviews") && matchesRecord() &&
        button.dataset.pultAccount === account && button.dataset.pultRecord === id && button.dataset.pultOperation === operation);
    }
  });
})();
