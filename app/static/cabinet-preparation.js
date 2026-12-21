(() => {
  const panel = document.getElementById("cabinetPreparation");
  if (!panel) return;
  const registration = panel.closest("details");
  const form = document.getElementById("cabinetRegistrationForm");
  const select = panel.querySelector("[data-catalog-select]");
  const refresh = panel.querySelector("[data-catalog-refresh]");
  const source = document.getElementById("cabinetCatalogSource");
  const state = panel.querySelector("[data-catalog-state]");
  const message = panel.querySelector("[data-catalog-message]");
  const snapshot = panel.querySelector("template").content.querySelector("select").options;
  let catalog = Array.from(snapshot, option => ({code: option.value, name: option.text}));
  let accounts = null;
  let selectedCode = "";
  let registryRead = 0;
  const normalized = name => String(name || "").toLocaleLowerCase("ru").replace(/[^а-яёa-z0-9]/g, "");

  function existing(item) {
    if (!accounts) return null;
    // This historical CRM account was identified in the inventory. No SID is inferred.
    if (item.code === "darashina") {
      const historical = accounts.find(row => row.legacy === true && row.id === "darashina");
      if (historical) return historical;
    }
    return accounts.find(row => normalized(row.name) === normalized(item.name));
  }
  function describe() {
    const item = catalog.find(row => row.code === selectedCode);
    state.textContent = "";
    form.hidden = false;
    if (!item) return;
    const match = existing(item);
    if (match) {
      form.hidden = true;
      state.textContent = "В CRM уже есть кабинет «" + match.name +
        "». Проверить SID и токен можно в разделе «Проверить подключение существующего ИП».";
    } else {
      state.textContent = (accounts ? "Для регистрации введите SID продавца. Токен можно добавить позже." :
        "Список зарегистрированных кабинетов пока недоступен. Проверьте его перед регистрацией.") +
        " Код в пульте — " + item.code + ".";
    }
  }
  function render() {
    select.replaceChildren(new Option("Ввести название вручную", ""));
    const available = document.createElement("optgroup"), known = document.createElement("optgroup");
    available.label = accounts ? "К подготовке" : "Справочник пульта";
    known.label = "Уже есть в CRM";
    for (const item of catalog) (existing(item) ? known : available).append(new Option(item.name, item.code));
    if (available.children.length) select.append(available);
    if (known.children.length) select.append(known);
    if (!catalog.some(row => row.code === selectedCode)) selectedCode = "";
    select.value = selectedCode;
    describe();
  }
  select.addEventListener("change", () => {
    const next = catalog.find(row => row.code === select.value);
    message.textContent = "";
    if (next && form.elements.supplier_id.value.trim() && normalized(form.elements.name.value) !== normalized(next.name)) {
      select.value = selectedCode;
      message.textContent = "Сначала очистите SID в форме, чтобы он не попал в другой кабинет.";
      form.elements.supplier_id.focus();
      return;
    }
    selectedCode = next?.code || "";
    if (next && !existing(next)) form.elements.name.value = next.name;
    describe();
  });
  form.elements.name.addEventListener("input", () => {
    if (selectedCode) {selectedCode = ""; select.value = ""; describe();}
  });
  form.addEventListener("reset", () => {selectedCode = ""; render();});
  async function localJson(url) {
    const response = await fetch(url, {cache: "no-store"});
    if (!response.ok) throw new Error(String(response.status));
    return response.json();
  }
  registration.addEventListener("toggle", async () => {
    if (!registration.open) return;
    const run = ++registryRead;
    select.disabled = true;
    try {
      const registry = await localJson("/api/local-settings/api-tokens");
      if (run !== registryRead) return;
      if (registry.can_register !== true) {registration.hidden = true; return;}
      accounts = Array.isArray(registry.accounts) ? registry.accounts : null;
    } catch {if (run === registryRead) accounts = null;}
    finally {if (run === registryRead) {render(); select.disabled = false;}}
  });
  refresh.addEventListener("click", async () => {
    if (refresh.disabled) return;
    refresh.disabled = true;
    message.textContent = "Проверяем доступ к справочнику…";
    try {
      const status = await localJson("/api/analytics/pult/status");
      if (!status.configured || !status.permissions?.view || !status.capabilities?.summary) throw new Error();
      const payload = await localJson("/api/analytics/pult?period=today&group=day&articles=main&cabinet_ids=all");
      const seen = new Set();
      const rows = (Array.isArray(payload.catalog) ? payload.catalog : []).filter(row => {
        if (typeof row?.name !== "string" || !row.name.trim() || typeof row.code !== "string" ||
            !row.code.trim() || seen.has(row.code)) return false;
        seen.add(row.code);
        return true;
      });
      if (!payload.configured || !rows.length) throw new Error();
      catalog = rows;
      source.textContent = "Справочник из пульта" + (payload.cached ? " · из кэша" : "");
      render();
      message.textContent = "Кабинетов в справочнике: " + rows.length + ".";
    } catch {message.textContent = "Обновление недоступно. Можно использовать текущий справочник или ввести название вручную.";}
    finally {refresh.disabled = false;}
  });
  render();
})();
