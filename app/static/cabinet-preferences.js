(() => {
  'use strict';
  const endpoint = '/api/auth/cabinets';
  let panel;

  async function request(body) {
    let response;
    try {
      response = await fetch(endpoint, {
        method: body ? 'PUT' : 'GET',
        credentials: 'same-origin',
        cache: 'no-store',
        headers: body ? {'Content-Type': 'application/json'} : {},
        body: body ? JSON.stringify(body) : undefined
      });
    } catch {
      throw new Error('Нет связи с CRM. Проверьте подключение и попробуйте ещё раз.');
    }
    if (response.status === 401) {
      location.replace('/login');
      throw new Error('Войдите в CRM ещё раз.');
    }
    if ([400, 409, 422].includes(response.status)) {
      throw new Error('Список ИП изменился. Откройте настройки ещё раз и проверьте выбор.');
    }
    if (!response.ok) throw new Error('Не удалось обновить настройки вкладок. Попробуйте ещё раз.');
    const data = await response.json().catch(() => null);
    if (!Array.isArray(data?.accounts) || !data.accounts.every(a =>
      typeof a?.id === 'string' && typeof a.name === 'string') ||
      !(data.visible_account_ids === null || (Array.isArray(data.visible_account_ids) &&
        data.visible_account_ids.every(id => typeof id === 'string')))) {
      throw new Error('CRM не вернула список ИП. Попробуйте ещё раз.');
    }
    return data;
  }

  function bind(root) {
    const get = id => root.querySelector('#' + id);
    const fields = get('cabinetPreferenceFields'), status = get('cabinetPreferenceStatus');
    const all = get('allAccounts'), selected = get('selectedAccounts'), choice = get('personalCabinetChoice');
    const options = get('accountOptions'), search = get('accountSearch'), count = get('selectedCount');
    const retry = get('retryCabinetPreferences'), save = get('saveCabinetPreferences');
    const reset = get('resetCabinetPreferences');
    let records = null, pending = null;
    const scope = get('personalSelectionScope');
    const updateBulk = document.documentElement.dataset.readOnly === 'yes' ? null :
      window.WbCabinetPicker?.bindBulk?.(choice.querySelector('.cabinet-bulk'), options, update);

    function say(message, error = false) {
      status.textContent = message;
      status.classList.toggle('cp-error', error);
    }
    function selection() {
      return all.checked ? null : Array.from(options.querySelectorAll('input:checked'), box => box.value);
    }
    function isChanged(ids) {
      const original = records.visible_account_ids;
      if (original === null || ids === null) return original !== ids;
      const before = new Set(original);
      return before.size !== ids.length || ids.some(id => !before.has(id));
    }
    function update() {
      say('');
      choice.hidden = all.checked;
      const ids = selection();
      const changed = isChanged(ids);
      const empty = ids?.length === 0;
      reset.hidden = !changed;
      save.disabled = !changed || empty;
      count.classList.toggle('cp-error', empty);
      count.textContent = empty ? 'Выберите хотя бы один ИП.' :
        ids ? 'Выбрано ' + ids.length + ' из ' + records.accounts.length : '';
    }
    function filter() {
      const term = search.value.trim().toLocaleLowerCase('ru');
      let matches = 0;
      for (const label of options.children) {
        label.hidden = !label.textContent.toLocaleLowerCase('ru').includes(term);
        if (!label.hidden) matches++;
      }
      updateBulk?.(matches);
      if (scope) {
        scope.hidden = !term || !updateBulk;
        scope.textContent = term ? 'Только найденные · ' + matches : '';
      }
      options.hidden = !matches;
      get('accountSearchEmpty').hidden = Boolean(matches);
      options.scrollTop = 0;
    }
    function render(data) {
      records = data;
      fields.hidden = false;
      all.checked = data.visible_account_ids === null;
      selected.checked = !all.checked;
      selected.disabled = data.accounts.length === 0;
      const checked = new Set(data.visible_account_ids || []);
      search.value = '';
      search.parentElement.hidden = data.accounts.length <= 6;
      options.replaceChildren();
      for (const account of data.accounts) {
        const label = document.createElement('label');
        const box = document.createElement('input');
        box.type = 'checkbox';
        box.value = account.id;
        box.checked = all.checked || checked.has(account.id);
        label.append(box, document.createTextNode(account.name));
        options.append(label);
      }
      filter();
      update();
      if (!data.accounts.length) say('Пока нет подключённых ИП.');
    }
    // Reopening the settings while a save is in flight must not replace it with an older GET.
    function refresh(body) {
      if (pending) return pending;
      retry.hidden = true;
      fields.disabled = true;
      if (!body) fields.hidden = true;
      say(body ? 'Сохраняем изменения…' : 'Загружаем список ИП…');
      pending = request(body).then(data => {
        render(data);
        if (body) {
          say('Настройки вкладок сохранены.');
          window.dispatchEvent(new CustomEvent('wbcrm-cabinet-preferences', {detail:data}));
        }
      }).catch(error => {
        say(error.message, true);
        retry.hidden = Boolean(body);
      }).finally(() => {
        fields.disabled = false;
        pending = null;
      });
      return pending;
    }
    fields.addEventListener('change', event => {
      if (event.target.type === 'radio' || event.target.type === 'checkbox') update();
    });
    search.addEventListener('input', filter);
    search.addEventListener('keydown', event => {
      if (event.key === 'Enter') event.preventDefault();
    });
    retry.addEventListener('click', () => refresh());
    reset.addEventListener('click', () => render(records));
    save.addEventListener('click', () => {
      const ids = selection();
      if (ids?.length === 0 || !isChanged(ids)) return;
      refresh({visible_account_ids:ids});
    });
    return {open: () => refresh()};
  }

  window.WbCabinetPreferences = {
    open() {
      const root = document.getElementById('cabinetPreferences');
      if (!root) return;
      panel ||= bind(root);
      return panel.open();
    }
  };
})();
