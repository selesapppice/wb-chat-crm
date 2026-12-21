(() => {
  const section = document.getElementById("cabinetReadiness");
  if (!section) return;
  const select = section.querySelector("[data-registry-account]"), info = section.querySelector("[data-registry-info]");
  const form = section.querySelector("[data-link-existing]"), status = section.querySelector("[data-registry-status]");
  const refresh = section.querySelector("[data-registry-refresh]"), submit = form.querySelector("button");
  const toggle = section.querySelector("[data-reading-toggle]");
  const tokens = {test_token:"Тестовый токен", expired:"Срок истёк", mismatch:"Токен другого ИП", invalid:"Некорректный формат",
    unreadable:"Не удалось прочитать токен", missing:"Не задан", unbound:"SID токена не подтверждён"};
  const tokenTypes = {personal:"Персональный", service:"Сервисный", basic:"Базовый", test:"Тестовый", unknown:"Тип не определён"};
  const errors = {supplier_id_in_use:"Этот SID уже привязан к другому ИП.",
    cabinet_name_in_use:"Название кабинета изменилось. Обновите список.",
    account_disabled:"Операция недоступна для отключённого кабинета.",
    wb_token_other_cabinet:"Сохранённый токен принадлежит другому ИП.",
    supplier_id_mismatch:"Для этого кабинета уже указан другой SID.",
    token_ownership_unavailable:"Владельца ранее сохранённого токена сейчас нельзя подтвердить.",
    manager_required:"Право управления кабинетами недоступно."};
  let rows = [], pending = false, revision = 0;
  function show(row) {
    info.replaceChildren(); form.reset(); form.hidden = true;
    toggle.hidden = !row?.can_toggle_reading;
    if (!row) return;
    toggle.textContent = row.read_only_activation ? "Отключить загрузку" : "Подключить только для чтения";
    const list = document.createElement("dl"); list.className = "api-source-list";
    function fact(title,value) {
      const line=document.createElement("div"), key=document.createElement("dt"), data=document.createElement("dd");
      key.textContent=title; data.textContent=value; line.append(key,data); list.append(line);
    }
    fact("Кабинет CRM",row.enabled === true ? "Включён" : row.enabled === false ? "Отключён" : "Нет сведений");
    fact("SID для официального API",row.read_sid_confirmed === true ? "Подтверждён" : row.read_sid_confirmed === false ? "Требуется привязка" : "Нет сведений");
    const label = tokens[row.token_state] || (row.configured ? "Настроен" : "Не настроен");
    fact("API-токен", label + (row.token_managed_by_environment ? " · управляется окружением службы" : ""));
    if (row.token_type) fact("Тип по данным токена", tokenTypes[row.token_type] || "Тип не определён");
    if (row.enabled === false) fact("Официальное чтение","Отключено для этого кабинета");
    else if (row.enabled === true && row.read_sid_confirmed === true && row.token_state === "available")
      fact("Официальное чтение","Реквизиты готовы. Результат опроса проверяйте ниже.");
    const stamp = row.api_last_success_at && new Date(row.api_last_success_at);
    fact("Последний успешный опрос API",stamp && Number.isFinite(stamp.valueOf()) ?
      stamp.toLocaleString("ru-RU",{timeZone:"Europe/Moscow"})+" МСК" : "Пока нет подтверждения");
    fact("Сбор через AdsPower / F12", !row.adspower_profile_configured ? "Профиль не указан" :
      row.adspower_paired ? "Привязка сохранена. Свежесть ответов — в источниках данных." : "Связь профиля с кабинетом не подтверждена");
    info.append(list);
    form.hidden = !row.legacy || row.read_sid_confirmed !== false;
  }
  async function load(preferred = select.value, message = "") {
    if (pending) return;
    const run = ++revision;
    select.disabled = refresh.disabled = true;
    select.replaceChildren(); show(null); rows = []; status.textContent = "Проверяем подключение…";
    try {
      const response = await fetch("/api/local-settings/api-tokens",{cache:"no-store"});
      if (run !== revision) return;
      if (!response.ok) throw new Error(response.status === 401 || response.status === 403 ? "Нет доступа к реестру кабинетов." : "Не удалось получить состояние кабинетов.");
      const data = await response.json();
      if (run !== revision) return;
      if (data.can_register !== true) throw new Error("Нет права на управление кабинетами.");
      rows = data.accounts || [];
      for (const row of rows) select.add(new Option(row.name,row.id));
      if (rows.some(row => row.id === preferred)) select.value = preferred;
      select.disabled = !rows.length;
      show(rows.find(row => row.id === select.value));
      status.textContent = message || (rows.length ? "" : "В реестре пока нет кабинетов.");
    } catch (error) {
      if (run === revision) status.textContent = error.message || "Не удалось прочитать реестр.";
    } finally {if (run === revision) refresh.disabled = false;}
  }
  form.onsubmit = async event => {
    event.preventDefault();
    const row = rows.find(item => item.id === select.value);
    if (pending || form.hidden || !row?.legacy || row.read_sid_confirmed !== false) return;
    const sid = form.elements.sid.value.trim();
    pending = true; select.disabled = refresh.disabled = submit.disabled = true;
    status.textContent = "Подтверждаем привязку…";
    try {
      const response = await fetch("/api/local-settings/cabinets",{method:"POST",cache:"no-store",
        headers:{"Content-Type":"application/json"},body:JSON.stringify({existing_account_id:row.id,name:row.name,supplier_id:sid})});
      const data = await response.json();
      if (!response.ok) {
        if (response.status === 401 || response.status === 403) {rows=[];select.replaceChildren();show(null);}
        throw new Error(errors[data.detail] || (response.status===409 ? "Привязка конфликтует с существующей записью. Проверьте кабинет и SID." : "Привязка SID не подтверждена."));
      }
      if (data.account_id !== row.id) throw new Error("Ответ не подтвердил выбранный кабинет. Обновите состояние.");
      pending=false;
      window.localStorage.setItem("wbcrm.cabinet-registry.changed",String(Date.now()));
      await load(row.id,"SID привязан к кабинету «"+row.name+"».");
      if (typeof loadApiTokenSettings === "function") await loadApiTokenSettings(true);
    } catch (error) {
      status.textContent=error.message || "Не удалось подтвердить привязку. Обновите состояние перед повторной попыткой.";
    } finally {
      pending=false; select.disabled=!rows.length; refresh.disabled=submit.disabled=false;
    }
  };
  toggle.onclick = async () => {
    const row = rows.find(item => item.id === select.value);
    if (pending || !row?.can_toggle_reading || toggle.hidden) return;
    const enabled = !row.read_only_activation;
    pending = true;
    select.disabled = refresh.disabled = toggle.disabled = true;
    status.textContent = "Сохраняем настройку…";
    try {
      const response = await fetch("/api/local-settings/cabinets/" + encodeURIComponent(row.id) + "/reading", {
        method:"PUT", cache:"no-store", headers:{"Content-Type":"application/json"},
        body: JSON.stringify({enabled, expected_enabled: !enabled})
      });
      const data = await response.json();
      pending = false;
      if (!response.ok || data.account_id !== row.id || data.enabled !== enabled) {
        const reasons = {cabinet_credentials_required:"Проверьте SID и токен.",
          cabinet_writes_enabled:"Сначала отключите разрешения на отправку для этого кабинета.",
          cabinet_reading_changed:"Настройки уже изменились. Проверьте текущее состояние."};
        await load(row.id, reasons[data.detail] || "Изменение не подтверждено. Проверьте доступ.");
        return;
      }
      await load(row.id, enabled ? "Чтение включено. Дождитесь первого успешного опроса." : "Загрузка отключена.");
      window.localStorage.setItem("wbcrm.cabinet-registry.changed",String(Date.now()));
      if (typeof loadAccounts === "function") await loadAccounts(true, false);
      if (typeof loadApiTokenSettings === "function") await loadApiTokenSettings();
    } catch {
      status.textContent = "Обновите состояние кабинета перед повторной попыткой.";
    } finally {
      pending = false;
      select.disabled = !rows.length;
      refresh.disabled = toggle.disabled = false;
    }
  };
  window.addEventListener("wbcrm-token-saved", event => {
    if (section.open && event.detail === select.value) load(select.value);
  });
  select.onchange=() => {show(rows.find(row => row.id===select.value));status.textContent="";};
  refresh.onclick=() => load();
  section.addEventListener("toggle",() => {if (section.open) load();});
})();
