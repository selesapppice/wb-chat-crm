(() => {
  'use strict';
  const byId = id => document.getElementById(id);
  const managerId = Number(document.body.dataset.managerId);
  const isOwner = document.body.dataset.owner === 'yes';
  const errors = {
    login_already_exists: 'Такой логин уже занят. Выберите другой.',
    user_not_found: 'Учётная запись не найдена. Обновите список.',
    owner_second_factor_required: 'Сначала подключите второй шаг входа владельца.',
    invalid_second_factor: 'Код не подошёл, устарел или уже использован. Запросите новый или введите резервный код.',
    current_factor_required: 'Введите код действующего второго шага: из Telegram, приложения или резервный.'
  };

  function notice(message, error = false) {
    const box = byId('notice');
    if (!box) return;
    box.textContent = message;
    box.classList.toggle('error', error);
  }
  function node(tag, className, text) {
    const el = document.createElement(tag);
    el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
  }
  function message(status, detail) {
    if (detail && typeof detail === 'object' && typeof detail.message === 'string') return detail.message;
    if (typeof detail === 'string' && errors[detail]) return errors[detail];
    if (typeof detail === 'string' && /[а-яё]/i.test(detail)) return detail;
    if (status === 403) return 'Это действие доступно только владельцу CRM.';
    if (status === 422) return 'Проверьте введённые данные.';
    if (status === 429) return 'Слишком много попыток. Попробуйте позже.';
    return 'Не удалось выполнить действие. Попробуйте ещё раз.';
  }
  async function api(url, method = 'GET', body) {
    let response;
    try {
      response = await fetch(url, {
        method, credentials: 'same-origin', cache: 'no-store',
        headers: body ? {'Content-Type': 'application/json'} : {},
        body: body ? JSON.stringify(body) : undefined
      });
    } catch {
      throw new Error('Нет связи с CRM. Проверьте подключение и попробуйте ещё раз.');
    }
    const data = await response.json().catch(() => ({}));
    if (response.status === 401 && data.detail === 'login_required') {
      location.replace('/login?next=users');
      throw new Error('Войдите ещё раз.');
    }
    if (!response.ok) {
      const failure = new Error(message(response.status, data.detail));
      failure.data = data;
      throw failure;
    }
    return data;
  }
  async function busy(modal, errorBox, action) {
    if (modal.hasAttribute('aria-busy')) return;
    const previousFocus = document.activeElement;
    const controls = [...modal.querySelectorAll('button,input,select')].filter(el => !el.disabled);
    controls.forEach(el => { el.disabled = true; });
    modal.setAttribute('aria-busy', 'true');
    errorBox.textContent = '';
    try {
      await action();
    } catch (error) {
      errorBox.textContent = error.message;
    } finally {
      controls.forEach(el => { if (el.isConnected) el.disabled = false; });
      modal.removeAttribute('aria-busy');
      if (errorBox.textContent && controls.includes(previousFocus) &&
          (document.activeElement === document.body || document.activeElement === modal)) previousFocus.focus();
    }
  }
  byId('logout').addEventListener('click', async () => {
    try {
      await api('/api/auth/logout', 'POST');
      location.replace('/login');
    } catch (error) { notice(error.message, true); }
  });
  window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });

  if (!isOwner) {
    const claim = byId('claimForm');
    claim.addEventListener('submit', event => {
      event.preventDefault();
      busy(claim, byId('claimError'), async () => {
        await api('/api/owner/claim', 'POST', {claim_code: byId('claimCode').value.trim(), password: byId('claimPassword').value});
        byId('claimPassword').value = '';
        location.replace('/users');
      });
    });
    return;
  }

  const list = byId('usersList'), search = byId('userSearch'), filter = byId('statusFilter');
  const dialog = byId('userDialog'), form = byId('createForm'), access = byId('accessDialog');
  const role = byId('role'), password = byId('password'), login = byId('login'), name = byId('displayName');
  const roleHints = {
    employee: 'Работа с обращениями, отзывами, возвратами, отчётами и аналитикой.',
    manager: 'Все рабочие разделы и действия, включая отчёты всех сотрудников и выгрузки.',
    developer: 'Только технический пульт и журнал работы системы.'
  };
  let users = [], catalog = null, editing = null, changingAccess = null, listReady = false;
  let security = null;

  function presetOf(key) {
    return new Set((catalog?.presets.find(item => item.key === key) || {permissions: []}).permissions);
  }
  function labelOf(key) {
    const item = [...(catalog?.sections || []), ...(catalog?.operations || [])].find(row => row.key === key);
    return item ? item.label : key;
  }
  function summary(user) {
    if (user.is_owner) return ['Владелец CRM · все права', 'Все разделы, действия и администрирование'];
    const sections = (catalog?.sections || []).filter(item => user.permissions.includes(item.key)).map(item => item.label);
    const actions = (catalog?.operations || []).filter(item => user.permissions.includes(item.key)).length;
    if (!sections.length) return ['Нет доступа к разделам', 'Нет открытых разделов'];
    const head = sections.slice(0, 2).join(', ') + (sections.length > 2 ? ' +' + (sections.length - 2) : '');
    return [head + (actions ? ' · действий: ' + actions : ''), user.permissions.map(labelOf).join(', ')];
  }
  function paint() {
    if (!listReady) return;
    const term = search.value.trim().toLocaleLowerCase('ru');
    const shown = users.filter(user =>
      (filter.value === 'all' || user.active === (filter.value === 'active')) &&
      [user.display_name, user.login].some(value => value.toLocaleLowerCase('ru').includes(term))
    );
    byId('count').textContent = 'Показано ' + shown.length + ' из ' + users.length;
    list.replaceChildren();
    if (!shown.length) {
      list.append(node('p', 'empty', 'Сотрудники не найдены. Измените запрос или фильтр.'));
      return;
    }
    for (const user of shown) {
      const row = node('article', 'user');
      row.dataset.userId = user.id;
      const person = node('div', 'person');
      const initials = user.display_name.trim().split(/\s+/).slice(0, 2)
        .map(part => Array.from(part)[0]).join('').toLocaleUpperCase('ru');
      const avatar = node('span', 'avatar', initials);
      avatar.setAttribute('aria-hidden', 'true');
      const details = node('div', 'details');
      details.append(node('strong', '', user.display_name),
        node('span', 'login', user.login + (user.id === managerId ? ' · Вы' : '')));
      person.append(avatar, details);
      const actions = node('div', 'actions');
      const edit = node('button', 'secondary edit-user', 'Изменить');
      edit.addEventListener('click', () => openEditor(user));
      actions.append(edit);
      if (!user.is_owner) {
        const toggle = node('button', 'quiet toggle-user', user.active ? 'Отключить' : 'Включить');
        toggle.addEventListener('click', () => openAccess(user));
        actions.append(toggle);
      }
      if (user.active && user.role === 'employee') {
        const permissions = node('button', 'quiet', 'Права пульта');
        permissions.type = 'button';
        permissions.dataset.pultEmployee = user.id;
        permissions.dataset.employeeName = user.display_name;
        actions.append(permissions);
      }
      const [text, title] = summary(user);
      const rights = node('span', 'role', text);
      rights.title = title;
      row.append(person, rights,
        node('span', user.active ? 'badge' : 'badge off', user.active ? 'Активен' : 'Отключён'), actions);
      list.append(row);
    }
  }
  async function refresh() {
    listReady = false;
    byId('addUser').disabled = true;
    byId('count').textContent = '';
    list.setAttribute('aria-busy', 'true');
    list.replaceChildren(node('p', 'empty', 'Загружаем список…'));
    try {
      const data = await api('/api/auth/users');
      users = data.users;
      catalog = data.catalog;
      listReady = true;
      paint();
      byId('addUser').disabled = false;
    } catch (error) {
      users = [];
      const failure = node('div', 'empty', error.message);
      failure.setAttribute('role', 'alert');
      if (!(error.data && error.data.detail === 'owner_second_factor_required')) {
        const retry = node('button', 'secondary', 'Повторить');
        retry.addEventListener('click', refresh);
        failure.append(retry);
      }
      list.replaceChildren(failure);
    } finally {
      list.removeAttribute('aria-busy');
    }
  }

  function grantBoxes() {
    return [...form.querySelectorAll('input[data-grant]')];
  }
  function syncOperations() {
    const sections = new Set(grantBoxes().filter(box => box.checked && box.dataset.kind === 'section').map(box => box.value));
    for (const box of grantBoxes().filter(item => item.dataset.kind === 'operation')) {
      const possible = JSON.parse(box.dataset.requires).some(key => sections.has(key));
      box.disabled = !possible;
      if (!possible) box.checked = false;
    }
  }
  function buildGrants(selected) {
    for (const [holder, items, kind] of [[byId('sectionGrants'), catalog.sections, 'section'],
                                         [byId('operationGrants'), catalog.operations, 'operation']]) {
      holder.querySelectorAll('label').forEach(el => el.remove());
      for (const item of items) {
        const label = node('label', '');
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.value = item.key;
        box.dataset.grant = '';
        box.dataset.kind = kind;
        if (kind === 'operation') box.dataset.requires = JSON.stringify(item.requires_any);
        box.checked = selected.has(item.key);
        box.addEventListener('change', syncOperations);
        const text = node('span', '', item.label);
        text.append(node('small', '', item.hint));
        label.append(box, text);
        holder.append(label);
      }
    }
    syncOperations();
  }
  function chosen() {
    return grantBoxes().filter(box => box.checked && !box.disabled).map(box => box.value).sort();
  }
  function roleHint() {
    const end = editing && editing.role !== role.value ? ' Набор заменит отмеченные права.' : '';
    byId('roleHelp').textContent = roleHints[role.value] + end;
  }
  function showPassword(open) {
    password.value = '';
    byId('currentPassword').value = '';
    password.disabled = !open;
    password.required = open;
    byId('passwordBlock').hidden = !open;
    const self = Boolean(editing && editing.id === managerId);
    byId('currentPasswordBlock').hidden = !(open && self);
    byId('currentPassword').required = open && self;
    byId('changePassword').hidden = !editing;
    byId('changePassword').textContent = open ? 'Отменить смену пароля' : 'Сменить пароль';
    byId('passwordLabel').textContent = editing ? 'Новый пароль' : 'Пароль';
    byId('passwordHelp').textContent = editing
      ? 'Не менее 12 символов. Прежние сеансы будут завершены.' : 'Не менее 12 символов.';
  }
  function openEditor(user) {
    if (!catalog) return;
    editing = user;
    form.reset();
    notice('');
    byId('formError').textContent = '';
    byId('dialogTitle').textContent = user ? 'Изменить учётную запись' : 'Добавить сотрудника';
    byId('saveUser').textContent = user ? 'Сохранить' : 'Создать учётную запись';
    name.value = user?.display_name || '';
    login.value = user?.login || '';
    login.readOnly = Boolean(user);
    role.value = user?.role || 'employee';
    const owner = Boolean(user?.is_owner);
    byId('accessBlock').hidden = owner;
    byId('ownerHelp').hidden = !owner;
    buildGrants(user ? new Set(user.permissions) : presetOf(role.value));
    roleHint();
    showPassword(!user);
    dialog.showModal();
    name.focus();
  }
  function openAccess(user) {
    changingAccess = user;
    notice('');
    byId('accessError').textContent = '';
    byId('accessTitle').textContent = user.active ? 'Отключить доступ?' : 'Включить доступ?';
    byId('accessText').textContent = user.display_name + ' (' + user.login + ')' +
      (user.active ? ' потеряет доступ к CRM. Все сеансы завершатся, история работы сохранится.'
                   : ' сможет снова войти в CRM со своим паролем.');
    byId('confirmAccess').textContent = user.active ? 'Отключить' : 'Включить';
    byId('confirmAccess').classList.toggle('danger', user.active);
    access.showModal();
  }
  function closeAfterRefresh(modal, userId, action) {
    modal.close();
    const row = list.querySelector('[data-user-id="' + CSS.escape(String(userId)) + '"]');
    const next = row?.querySelector(action + ':enabled') || list.querySelector('.empty button') || search;
    next.focus();
  }
  dialog.addEventListener('close', () => { password.value = ''; byId('currentPassword').value = ''; });
  role.addEventListener('change', () => { buildGrants(presetOf(role.value)); roleHint(); });
  byId('viewerPreset').addEventListener('click', () => {
    role.value = 'employee';
    buildGrants(presetOf('viewer'));
    byId('roleHelp').textContent = 'Просмотр чатов, отчётов и аналитики без изменений и загрузки отсутствующих вложений.';
  });
  byId('changePassword').addEventListener('click', () => {
    showPassword(password.disabled);
    if (!password.disabled) (byId('currentPasswordBlock').hidden ? password : byId('currentPassword')).focus();
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    const errorBox = byId('formError');
    if (!name.value.trim()) { errorBox.textContent = 'Укажите имя сотрудника.'; name.focus(); return; }
    const fields = {};
    if (!editing || editing.display_name !== name.value.trim()) fields.display_name = name.value.trim();
    if (!editing?.is_owner) {
      if (!editing || editing.role !== role.value) fields.role = role.value;
      const permissions = chosen();
      if (!editing || permissions.join() !== [...editing.permissions].sort().join()) {
        fields.permissions = permissions;
        if (editing) fields.profile_version = editing.profile_version;
      }
    }
    if (!editing) {
      fields.login = login.value.trim();
      if (!/^[\p{L}\p{N}_][\p{L}\p{N}_.-]{2,47}$/u.test(fields.login)) {
        errorBox.textContent = 'Логин должен содержать от 3 до 48 букв или цифр. Допустимы также точка, дефис и подчёркивание.';
        login.focus();
        return;
      }
    }
    if (!password.disabled) {
      fields.password = password.value;
      if (editing && editing.id === managerId) fields.current_password = byId('currentPassword').value;
    }
    if (!Object.keys(fields).length) { dialog.close(); return; }
    const current = editing;
    busy(dialog, errorBox, async () => {
      const user = current
        ? await api('/api/auth/users/' + current.id, 'PATCH', fields)
        : await api('/api/auth/users', 'POST', fields);
      password.value = '';
      if (user.id === managerId) byId('managerName').textContent = user.display_name;
      if (!current) { search.value = ''; filter.value = 'all'; }
      notice(current ? 'Изменения сохранены. Новые права действуют сразу.' : 'Учётная запись создана.');
      await refresh();
      closeAfterRefresh(dialog, user.id, '.edit-user');
    });
  });
  byId('confirmAccess').addEventListener('click', () => {
    const current = changingAccess;
    busy(access, byId('accessError'), async () => {
      const user = await api('/api/auth/users/' + current.id, 'PATCH', {active: !current.active});
      notice(user.active ? 'Доступ включён.' : 'Доступ отключён. Сеансы сотрудника завершены.');
      await refresh();
      closeAfterRefresh(access, user.id, '.toggle-user');
    });
  });
  byId('addUser').addEventListener('click', () => openEditor(null));
  search.addEventListener('input', paint);
  filter.addEventListener('change', paint);

  // Owner sign-in protection
  const tg = byId('telegramDialog'), tgForm = byId('telegramForm'), tgError = byId('telegramError');
  const secretInputs = ['tgToken', 'tgPassword', 'tgCurrentCode', 'tgBindCode'].map(byId);
  let mode = 'bind', stage = 'input', reauthId = null, bindId = null;

  function describe(status) {
    const parts = [];
    if (status.configured) {
      parts.push('Коды входа приходят в Telegram (' + (status.recipient_kind === 'channel' ? 'канал ' : 'личный чат ') +
        status.recipient_hint + '). Резервных кодов осталось: ' + status.recovery_remaining + '.');
    }
    if (status.totp_enabled) parts.push('Приложение-аутентификатор включено.');
    if (!parts.length) parts.push('Второй шаг входа не подключён.');
    return parts.join(' ');
  }
  async function loadSecurity() {
    try {
      security = await api('/api/owner/telegram');
    } catch (error) {
      byId('factorStatus').textContent = error.message;
      return;
    }
    byId('factorStatus').textContent = describe(security);
    byId('bindTelegram').textContent = security.configured ? 'Сменить получателя' : 'Подключить Telegram';
    byId('bindTelegram').disabled = false;
    byId('newRecovery').hidden = byId('disableTelegram').hidden = !security.configured;
    byId('factorRequired').hidden = security.second_factor;
    if (security.second_factor && !listReady) refresh();
    if (!security.second_factor) {
      list.replaceChildren(node('p', 'empty', errors.owner_second_factor_required));
      byId('addUser').disabled = true;
    }
  }
  function show(id, visible) { byId(id).hidden = !visible; }
  function delivery(challenge, fallback) {
    if (challenge.delivery === 'sent') return fallback;
    return (challenge.message || 'Telegram не подтвердил доставку.') + ' Если код не пришёл, повторите позже или используйте резервный код.';
  }
  function updateWarning() {
    const channel = byId('tgChannel').checked;
    show('tgChannelAckRow', channel);
    if (!channel) byId('tgChannelAck').checked = false;
    byId('tgWarning').textContent = security ? (channel ? security.channel_warning : security.warning) : '';
    byId('tgChat').placeholder = channel ? '-100…' : 'Например, 123456789';
  }
  function openTelegram(next) {
    if (!security) return;
    mode = next;
    stage = 'input';
    reauthId = bindId = null;
    tgForm.reset();
    tgError.textContent = '';
    const current = mode !== 'bind' || security.requires_current_factor;
    show('tgCurrent', current);
    show('tgReauth', security.configured);
    show('tgTarget', mode === 'bind');
    show('tgPasswordRow', true);
    show('tgConfirm', false);
    show('tgRecovery', false);
    show('tgCancel', true);
    byId('telegramTitle').textContent = {bind: security.configured ? 'Новый получатель кодов' : 'Коды входа в Telegram',
      disable: 'Отключить коды Telegram', recovery: 'Новые резервные коды'}[mode];
    byId('tgSubmit').textContent = {bind: 'Отправить код в Telegram', disable: 'Отключить', recovery: 'Выпустить новые коды'}[mode];
    byId('tgSubmit').classList.toggle('danger', mode === 'disable');
    updateWarning();
    tg.showModal();
    (mode === 'bind' ? byId('tgToken') : byId('tgPassword')).focus();
  }
  function showCodes(codes) {
    stage = 'codes';
    for (const id of ['tgCurrent', 'tgTarget', 'tgPasswordRow', 'tgConfirm', 'tgCancel']) show(id, false);
    const holder = byId('tgRecoveryCodes');
    holder.replaceChildren(...codes.map(code => node('li', '', code)));
    show('tgRecovery', true);
    byId('tgSubmit').textContent = 'Я сохранил(а) коды';
    byId('tgSubmit').classList.remove('danger');
    byId('tgSubmit').focus();
  }
  function factorFields() {
    const code = byId('tgCurrentCode').value.trim();
    return code ? {code, challenge_id: reauthId || undefined} : {};
  }
  byId('tgChannel').addEventListener('change', updateWarning);
  byId('tgReauth').addEventListener('click', () => {
    if (!byId('tgPassword').value) { tgError.textContent = 'Сначала введите пароль владельца.'; byId('tgPassword').focus(); return; }
    busy(tg, tgError, async () => {
      const data = await api('/api/owner/telegram/reauth', 'POST', {password: byId('tgPassword').value});
      reauthId = data.challenge.id;
      tgError.textContent = delivery(data.challenge, '');
      byId('tgCurrentCode').focus();
    });
  });
  tgForm.addEventListener('submit', event => {
    event.preventDefault();
    if (stage === 'codes') { tg.close(); return; }
    busy(tg, tgError, async () => {
      if (stage === 'confirm') {
        const data = await api('/api/owner/telegram/confirm', 'POST',
          {challenge_id: bindId, code: byId('tgBindCode').value.trim()});
        await loadSecurity();
        if (data.recovery_codes) { showCodes(data.recovery_codes); return; }
        tg.close();
        notice('Получатель кодов изменён. Другие сеансы владельца завершены.');
        return;
      }
      if (mode === 'bind') {
        const channel = byId('tgChannel').checked;
        const data = await api('/api/owner/telegram/bind', 'POST', {
          password: byId('tgPassword').value, bot_token: byId('tgToken').value.trim(),
          chat_id: byId('tgChat').value.trim(), recipient: channel ? 'channel' : 'private',
          channel_ack: byId('tgChannelAck').checked, ...factorFields()
        });
        bindId = data.challenge.id;
        stage = 'confirm';
        byId('tgToken').value = byId('tgPassword').value = byId('tgCurrentCode').value = '';
        for (const id of ['tgCurrent', 'tgTarget', 'tgPasswordRow']) show(id, false);
        show('tgConfirm', true);
        byId('tgConfirmText').textContent = delivery(data.challenge, 'Код из 8 цифр отправлен в указанный чат. Введите его, чтобы подтвердить, что чат ваш.');
        byId('tgSubmit').textContent = 'Подтвердить';
        byId('tgBindCode').focus();
        return;
      }
      const body = {password: byId('tgPassword').value, ...factorFields()};
      if (!body.code) throw new Error(errors.current_factor_required);
      const data = await api('/api/owner/telegram/' + mode, 'POST', body);
      await loadSecurity();
      if (mode === 'recovery') { showCodes(data.recovery_codes); return; }
      tg.close();
      notice('Коды Telegram отключены.');
    });
  });
  tg.addEventListener('cancel', event => { if (tg.hasAttribute('aria-busy') || stage === 'codes') event.preventDefault(); });
  tg.addEventListener('close', () => {
    secretInputs.forEach(input => { input.value = ''; });
    byId('tgRecoveryCodes').replaceChildren();
  });
  for (const modal of [dialog, access, tg]) {
    if (modal !== tg) modal.addEventListener('cancel', event => { if (modal.hasAttribute('aria-busy')) event.preventDefault(); });
    modal.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => {
      if (modal === tg && stage === 'codes') return;
      modal.close();
    }));
  }
  byId('bindTelegram').addEventListener('click', () => openTelegram('bind'));
  byId('newRecovery').addEventListener('click', () => openTelegram('recovery'));
  byId('disableTelegram').addEventListener('click', () => openTelegram('disable'));
  loadSecurity();
})();
