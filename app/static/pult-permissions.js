(() => {
  const dialog = document.getElementById("pultPermissions");
  const form = dialog.querySelector("form");
  const fields = form.querySelector("fieldset");
  const boxes = Array.from(fields.querySelectorAll("input"));
  const view = fields.querySelector('[value="analytics.view"]');
  const excel = fields.querySelector('[value="analytics.export"]');
  const save = form.querySelector('[type="submit"]');
  const note = form.querySelector("[data-grant-status]");
  let current = null;

  async function permissions(session, update) {
    const url = "/api/auth/users/" + encodeURIComponent(session.id) + "/pult-permissions";
    const options = {cache: "no-store", credentials: "same-origin"};
    if (update) Object.assign(options, {
      method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify(update)
    });
    const response = await fetch(url, options);
    if (!response.ok) {
      const error = new Error({
        401: "Сеанс завершён. Войдите заново.", 403: "Менять права может администратор.",
        409: "Учётная запись или права изменились. Закройте окно и откройте его заново."
      }[response.status] || "Не удалось изменить или загрузить права. Попробуйте ещё раз.");
      error.status = response.status;
      throw error;
    }
    return response.json();
  }
  function displayError(error) {
    note.textContent = error.status ? error.message : "Нет связи с CRM. Откройте настройки заново.";
  }
  document.getElementById("usersList").addEventListener("click", async event => {
    const opener = event.target.closest("[data-pult-employee]");
    if (!opener) return;
    const session = {id: opener.dataset.pultEmployee, opener};
    current = session;
    form.reset();
    fields.disabled = save.disabled = true;
    note.textContent = "Загружаем права…";
    form.querySelector("[data-grant-employee]").textContent = opener.dataset.employeeName;
    dialog.showModal();
    try {
      const data = await permissions(session);
      if (current !== session || !dialog.open) return;
      session.expected = data.granted;
      boxes.forEach(box => { box.checked = data.granted.includes(box.value); });
      fields.disabled = save.disabled = false;
      excel.disabled = !view.checked;
      note.textContent = "";
    } catch (error) {
      if (current === session && dialog.open) displayError(error);
    }
  });
  view.addEventListener("change", () => {
    excel.disabled = !view.checked;
    if (!view.checked) excel.checked = false;
  });
  form.querySelector("[data-grant-close]").addEventListener("click", () => dialog.close());
  dialog.addEventListener("close", () => {
    if (!dialog.open) {
      current?.opener.focus();
      current = null;
    }
  });
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (!current || !current.expected || save.disabled) return;
    const session = current;
    fields.disabled = save.disabled = true;
    note.textContent = "Сохраняем…";
    try {
      const granted = boxes.filter(box => box.checked).map(box => box.value);
      const data = await permissions(session, {granted, expected: session.expected});
      if (current !== session || !dialog.open) return;
      session.expected = data.granted;
      note.textContent = "Права сохранены.";
    } catch (error) {
      if (current !== session || !dialog.open) return;
      displayError(error);
      if ([401, 403, 409].includes(error.status)) return;
    }
    fields.disabled = save.disabled = false;
    save.focus();
  });
})();
