(() => {
  const form = document.querySelector("#authForm"), fields = form.elements;
  const button = form.querySelector("button[type=submit]"), error = document.querySelector("#error");
  const resend = document.querySelector("#resendCode");
  let firstPassword = null, setup = false, challengeId = null, resendTimer = null;
  const hint = document.querySelector("#hint"), step = document.querySelector("#step");
  const initialHint = hint.textContent, initialStep = step.textContent;
  function stopResend() {
    clearInterval(resendTimer);
    resendTimer = null;
    resend.hidden = true;
  }
  function offerResend(seconds) {
    clearInterval(resendTimer);
    resend.hidden = false;
    let left = Math.max(0, Number(seconds) || 0);
    const paint = () => {
      resend.disabled = left > 0;
      resend.textContent = left > 0 ? "Отправить код ещё раз через " + left + " с" : "Отправить код ещё раз";
    };
    paint();
    resendTimer = setInterval(() => { left -= 1; paint(); if (left <= 0) clearInterval(resendTimer); }, 1000);
  }
  function deliveryHint(methods, challenge) {
    const others = (methods.includes("totp") ? "код из приложения или " : "") + "резервный код";
    if (!methods.includes("telegram")) return "Введите 6 цифр из приложения или один из резервных кодов.";
    if (!challenge) return "Введите код из Telegram или " + others + ".";
    if (challenge.delivery === "sent") return "Код из 8 цифр отправлен в Telegram владельца. Также подойдёт " + others + ".";
    if (challenge.delivery === "uncertain") return (challenge.message || "Telegram не подтвердил доставку.") +
      " Если код пришёл — введите его. Иначе запросите новый или введите " + others + ".";
    if (challenge.delivery === "rate_limited") return "Новый код пока нельзя отправить." +
      (challenge.id ? " Введите последний код из Telegram или " : " Введите ") + others + ".";
    return (challenge.message || "Код в Telegram не отправлен.") + " Введите " + others + ".";
  }
  function secondStep(show, methods = [], challenge = null) {
    fields.code.value = "";
    fields.code.hidden = fields.code.disabled = !show;
    fields.code.required = show;
    step.textContent = show ? "Подтверждение входа" : initialStep;
    step.hidden = !show;
    if (challenge && challenge.id) challengeId = challenge.id;
    if (!show) challengeId = null;
    hint.textContent = show ? deliveryHint(methods, challenge) : initialHint;
    if (show && methods.includes("telegram")) offerResend(challenge ? challenge.retry_after : 0);
    else stopResend();
    if (show) fields.code.focus();
  }
  for (const field of [fields.login, fields.password]) field.addEventListener("input", () => {
    if (!fields.code.disabled) { secondStep(false); error.textContent = ""; }
  });
  resend.addEventListener("click", () => {
    if (resend.disabled) return;
    fields.code.value = "";
    fields.code.disabled = true;
    form.requestSubmit();
  });
  function choosePassword() {
    setup = true;
    document.querySelector("h1").textContent = "Первый вход";
    document.querySelector("#intro").hidden = false;
    document.querySelector("#intro").textContent = "Укажите имя и задайте пароль администратора.";
    document.querySelector("#hint").textContent = "Используйте пароль длиной от 12 символов.";
    for (const input of [fields.display_name, fields.confirm]) {
      input.disabled = input.hidden = false;
      input.required = true;
    }
    fields.login.readOnly = firstPassword !== null;
    fields.password.value = "";
    document.querySelector("#passwordLabel").textContent = "Новый пароль";
    fields.password.minLength = 12;
    fields.password.autocomplete = "new-password";
    button.textContent = "Создать и войти";
    fields.display_name.focus();
  }
  if (form.dataset.setup === "demo") choosePassword();
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (button.disabled) return;
    error.textContent = "";
    const password = fields.password.value;
    if (setup && password !== fields.confirm.value) {error.textContent = "Пароли не совпадают"; fields.confirm.focus(); return;}
    if (setup && password === firstPassword) {error.textContent = "Придумайте другой пароль для постоянного входа"; return;}
    const body = {login: fields.login.value.trim(), password};
    if (!setup && !fields.code.disabled) {
      body.code = fields.code.value.trim();
      if (challengeId) body.challenge_id = challengeId;
    }
    if (setup) Object.assign(body, {display_name: fields.display_name.value.trim(), first_password: firstPassword});
    const submittedFromButton = document.activeElement === button;
    button.disabled = true;
    button.textContent = setup ? "Создаём учётную запись…" : "Проверяем данные…";
    try {
      const response = await fetch(setup ? "/api/auth/setup" : "/api/auth/login", {
        method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)
      });
      const data = await response.json();
      if (response.ok && data.set_password) {firstPassword = password; choosePassword(); return;}
      if (response.ok && data.user) {
        firstPassword = null;
        stopResend();
        form.reset();
        const allowed = new Set(data.user.permissions || []);
        const next = form.dataset.next;
        // The server redirects "/" to the first section this account may open.
        location.replace(next === "/operations" && !allowed.has("operations") ? "/" : next);
        return;
      }
      if (setup && [401,409].includes(response.status)) {location.reload(); return;}
      if (!setup && response.status === 401 && data.detail === "second_factor_required") {
        secondStep(true, data.methods || ["totp", "recovery"], data.challenge || null);
        return;
      }
      if (!setup && response.status === 401 && data.detail === "invalid_second_factor") {
        fields.code.value = "";
        fields.code.focus();
        error.textContent = "Код не подошёл, устарел или уже использован. Введите новый код.";
        return;
      }
      error.textContent = response.status === 401 ? "Неверный логин или пароль" :
        response.status === 429 ? "Слишком много попыток. Попробуйте через 15 минут." :
        response.status === 503 ? (typeof data.detail === "string" && /[а-яё]/i.test(data.detail) ? data.detail : "База CRM временно недоступна") : "Проверьте введённые данные";
    } catch {error.textContent = "Не удалось связаться с CRM. Попробуйте снова.";}
    finally {
      button.disabled = false;
      button.textContent = setup ? "Создать и войти" : "Войти";
      if (submittedFromButton && error.textContent && document.activeElement === document.body) button.focus();
    }
  });
  window.addEventListener("pageshow", e => {if (e.persisted) location.reload();});
})();
