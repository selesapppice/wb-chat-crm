(() => {
  "use strict";
  const byId = id => document.getElementById(id);
  const form = byId("mfaForm");
  if (!form) return;
  const status = byId("mfaStatus"), error = byId("mfaError"), retry = byId("mfaRetry");
  const password = byId("mfaPassword"), code = byId("mfaCode"), submit = byId("mfaSubmit");
  const secret = byId("mfaSecret"), recovery = byId("mfaRecoveryCodes"), copyStatus = byId("mfaCopyStatus");
  const dialog = byId("securityDialog");
  let generation = 0, expiry, ownerConfirm = false, ownerChallenge = null;

  function close() {
    ++generation;
    clearTimeout(expiry);
    ownerConfirm = false;
    ownerChallenge = null;
    byId("mfaOwnerSend").hidden = true;
    form.hidden = byId("mfaRecovery").hidden = retry.hidden = true;
    form.reset();
    password.readOnly = code.readOnly = byId("mfaCancel").disabled = false;
    password.value = code.value = secret.textContent = recovery.textContent = "";
    byId("mfaAccount").textContent = error.textContent = copyStatus.textContent = status.textContent = "";
    delete form.dataset.step;
    delete status.dataset.on;
  }

  function describe(enabled, message) {
    status.dataset.on = String(enabled);
    status.textContent = message;
  }

  function step(name) {
    form.dataset.step = name;
    const pairing = name === "confirm";
    byId("mfaPasswordLabel").hidden = pairing;
    byId("mfaSetup").hidden = byId("mfaCancel").hidden = !pairing;
    code.disabled = byId("mfaCodeLabel").hidden = name === "start";
    byId("mfaSessionHint").hidden = name === "start";
    code.value = "";
    code.inputMode = pairing ? "numeric" : "text";
    byId("mfaCodePrompt").textContent = pairing ? "6 цифр из приложения" : "Код из приложения или резервный код";
    submit.textContent = {start:"Подключить", confirm:"Подтвердить и включить", disable:"Отключить защиту"}[name];
    submit.disabled = form.hidden = false;
  }

  async function request(path = "", body) {
    const response = await fetch("/api/auth/2fa" + path, {
      cache: "no-store", ...(body ? {
        method: "POST", headers: {"Content-Type":"application/json"}, body: JSON.stringify(body)
      } : {})
    });
    const data = await response.json();
    if (response.ok) return data;
    const detail = data.detail;
    if (response.status === 429) return {error:"Слишком много попыток. Попробуйте позднее."};
    if (detail === "current_factor_required") return {ownerConfirm:true,
      error:"Владелец CRM подключает приложение только после подтверждения: введите код из Telegram или резервный код."};
    if (detail === "invalid_second_factor") return {error:"Код не подошёл или уже использован. Введите следующий код."};
    if (typeof detail === "string" && /[а-яё]/i.test(detail)) return {error:detail, refresh:response.status === 409};
    return {error:response.status === 422 ? "Проверьте пароль и формат кода." : "Не удалось проверить данные. Обновите страницу и повторите вход."};
  }

  async function open() {
    const triggeredInPanel = byId("mfaPanel").contains(document.activeElement);
    close();
    const current = generation;
    status.textContent = "Проверяем настройки входа…";
    const result = await request().catch(() => ({error:"Нет связи с CRM. Повторите попытку."}));
    if (current !== generation) return;
    if (result.error) {
      status.textContent = "";
      error.textContent = result.error;
      retry.hidden = false;
      if (triggeredInPanel) retry.focus();
      return;
    }
    if (result.enabled) {
      describe(true, "Защита включена. Осталось резервных кодов — " + result.recovery_remaining +
        ". Для отключения введите пароль и новый код.");
      step("disable");
    } else {
      describe(false, "Защита выключена. Подключите приложение для одноразовых кодов, чтобы при входе подтверждать пароль кодом с телефона.");
      step("start");
    }
    if (triggeredInPanel && document.activeElement === document.body) password.focus();
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (form.hidden || submit.disabled) return;
    const action = form.dataset.step, current = generation;
    const body = {password:password.value};
    if (action !== "start") body.code = code.value.trim();
    if (action === "start" && ownerConfirm) Object.assign(body, {owner_code:code.value.trim(), challenge_id:ownerChallenge || undefined});
    submit.disabled = password.readOnly = code.readOnly = byId("mfaCancel").disabled = true;
    error.textContent = copyStatus.textContent = "";
    const result = await request("/" + action, body).catch(() => ({
      error:"Связь с CRM прервалась. Проверьте состояние защиты, прежде чем повторять действие.", uncertain:true
    }));
    if (current !== generation) return;
    submit.disabled = password.readOnly = code.readOnly = byId("mfaCancel").disabled = false;
    if (result.ownerConfirm) {
      ownerConfirm = true;
      code.disabled = byId("mfaCodeLabel").hidden = false;
      code.value = "";
      byId("mfaCodePrompt").textContent = "Код из Telegram владельца или резервный код";
      byId("mfaOwnerSend").hidden = false;
      error.textContent = result.error;
      code.focus();
      return;
    }
    if (result.error) {
      if (result.uncertain || result.refresh) { close(); retry.hidden = false; }
      else if (action === "start") { password.value = ""; password.focus(); }
      else { code.value = ""; code.focus(); }
      error.textContent = result.error;
      return;
    }
    if (action === "start") {
      describe(false, "Подтвердите подключение приложения.");
      byId("mfaAccount").textContent = result.issuer + " · " + result.login;
      secret.textContent = result.secret;
      step("confirm");
      code.focus();
      expiry = setTimeout(() => {
        if (current !== generation || submit.disabled) return;
        close();
        describe(false, "Срок действия ключа истёк. Начните подключение заново.");
        step("start");
      }, result.expires_in * 1000);
    } else if (action === "confirm") {
      close();
      describe(true, "Защита включена. При входе используйте следующий код из приложения.");
      recovery.textContent = result.recovery_codes.join("\n");
      byId("mfaRecovery").hidden = false;
      byId("mfaCopyCodes").focus({preventScroll:true});
    } else {
      close();
      describe(false, "Защита отключена. Теперь для входа достаточно логина и пароля.");
      step("start");
    }
  });

  for (const [button, source] of [["mfaCopyKey",secret], ["mfaCopyCodes",recovery]]) {
    byId(button).addEventListener("click", async () => {
      if (!source.textContent) return;
      const current = generation;
      try {
        await navigator.clipboard.writeText(source.textContent);
        if (current === generation) copyStatus.textContent = "Скопировано. Очистите буфер обмена после сохранения.";
      } catch {
        if (current === generation) copyStatus.textContent = "Выделите текст и скопируйте его вручную.";
      }
    });
  }
  for (const id of ["mfaCancel","mfaDone","mfaRetry"]) byId(id).addEventListener("click", open);
  byId("mfaOwnerSend").addEventListener("click", async () => {
    if (!password.value) { error.textContent = "Сначала введите пароль от CRM."; password.focus(); return; }
    const current = generation, send = byId("mfaOwnerSend");
    send.disabled = true;
    try {
      const response = await fetch("/api/owner/telegram/reauth", {method:"POST", cache:"no-store",
        headers:{"Content-Type":"application/json"}, body:JSON.stringify({password:password.value})});
      const data = await response.json().catch(() => ({}));
      if (current !== generation) return;
      if (!response.ok) {
        const detail = data.detail;
        error.textContent = detail && typeof detail === "object" && detail.message ? detail.message :
          typeof detail === "string" && /[а-яё]/i.test(detail) ? detail : "Не удалось отправить код. Используйте резервный код.";
        return;
      }
      ownerChallenge = data.challenge.id;
      error.textContent = data.challenge.delivery === "sent" ? "Код отправлен в Telegram." :
        (data.challenge.message || "Telegram не подтвердил доставку.") + " Если код не пришёл, используйте резервный код.";
      code.focus();
    } catch {
      if (current === generation) error.textContent = "Нет связи с CRM. Повторите попытку.";
    } finally {
      send.disabled = false;
    }
  });
  if (dialog) {
    byId("openSecurity").addEventListener("click", () => { dialog.showModal(); open(); });
    byId("closeSecurity").addEventListener("click", () => dialog.close());
    dialog.addEventListener("close", close);
  }
  window.addEventListener("pagehide", close);
  window.WbSecurity = {open,close};
})();
