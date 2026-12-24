(() => {
  "use strict";

  const box = document.querySelector(".composer-box");
  if (!box) return;
  const input = box.querySelector("#messageInput");
  const button = box.querySelector("#attachButton");
  const menu = box.querySelector("#attachmentMenu");
  const tray = box.querySelector("#attachmentTray");
  const list = box.querySelector("#attachmentList");
  const summary = box.querySelector("#attachmentSummary");
  const clearButton = box.querySelector("#clearAttachments");
  const notice = box.querySelector("#attachmentError");
  const MB = 1024 * 1024;
  const formats = { "image/jpeg": /\.jpe?g$/i, "image/png": /\.png$/i, "application/pdf": /\.pdf$/i };
  const items = [];
  const busy = new Set();
  let owner = null;
  let writable = false;
  let generation = 0;
  let discarded = false;

  function key(chat) {
    if (!chat?.account_id || chat.id == null || !chat.wb_chat_id) return null;
    return JSON.stringify([chat.account_id, chat.id, chat.wb_chat_id]);
  }

  function size(bytes) {
    if (bytes < MB) return Math.ceil(bytes / 1024) + " КБ";
    return (bytes / MB).toLocaleString("ru-RU", {maximumFractionDigits: 2}) + " МБ";
  }

  function total() {
    return items.reduce((sum, item) => sum + item.file.size, 0);
  }

  function toggleMenu(open) {
    menu.hidden = !open;
    button.setAttribute("aria-expanded", String(open));
    if (open) menu.querySelector("button").focus();
  }

  function updateControls() {
    const disabled = !writable || busy.has(owner);
    button.hidden = !writable;
    button.disabled = disabled;
    clearButton.disabled = disabled;
    for (const remove of list.querySelectorAll("button")) remove.disabled = disabled;
    if (disabled) {
      toggleMenu(false);
      box.classList.remove("attachment-drop");
    }
  }

  function changed() {
    tray.hidden = !items.length;
    summary.textContent = items.length ? `Вложения · ${items.length} · ${size(total())} из 30 МБ` : "";
    document.dispatchEvent(new Event("chat-attachments-change"));
  }

  function removeItems(index, count) {
    notice.textContent = "";
    for (const item of items.splice(index, count)) {
      item.node.remove();
      if (item.url) URL.revokeObjectURL(item.url);
    }
    changed();
  }

  function append(file, pdf) {
    const node = document.createElement("li");
    const item = { file, node, url: null };
    if (pdf) {
      const badge = document.createElement("b");
      badge.textContent = "PDF";
      node.append(badge);
    } else {
      const image = new Image();
      image.alt = "";
      image.draggable = false;
      item.url = URL.createObjectURL(file);
      image.src = item.url;
      node.append(image);
    }
    const name = document.createElement("bdi");
    name.textContent = name.title = file.name;
    const details = document.createElement("small");
    details.textContent = size(file.size);
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "attachment-remove";
    remove.setAttribute("aria-label", "Убрать " + file.name);
    remove.textContent = "×";
    remove.addEventListener("click", () => {
      const index = items.indexOf(item);
      if (index < 0 || button.disabled) return;
      removeItems(index, 1);
      const next = items[index] || items[index - 1];
      (next ? next.node.querySelector("button") : button).focus();
    });
    node.append(name, details, remove);
    list.append(node);
    items.push(item);
  }

  function add(files) {
    if (button.disabled || !files.length) return;
    toggleMenu(false);
    const before = items.length;
    let error = "";
    for (const file of files) {
      const mime = file.type || Object.keys(formats).find(type => formats[type].test(file.name));
      if (items.length >= 100) {
        error = "Можно прикрепить до 100 файлов.";
        break;
      }
      if (!Object.hasOwn(formats, mime) || !formats[mime].test(file.name)) {
        error ||= "Поддерживаются только JPEG, PNG и PDF.";
      } else if (!file.size) {
        error ||= "Нельзя прикрепить пустой файл.";
      } else if (file.size > 5 * MB) {
        error ||= "Размер одного файла не должен превышать 5 МБ.";
      } else if (total() + file.size > 30 * MB) {
        error ||= "Общий размер файлов не должен превышать 30 МБ.";
      } else {
        append(file, mime === "application/pdf");
      }
    }
    const added = items.length - before;
    notice.textContent = error ? `Не добавлено файлов — ${files.length - added}. ${error}` : "";
    if (added) {
      changed();
      list.scrollLeft = list.scrollWidth;
      input.focus();
    }
  }

  button.addEventListener("click", () => toggleMenu(menu.hidden));
  function dismiss(event) {
    if (!menu.hidden && !menu.contains(event.target) && !button.contains(event.target)) toggleMenu(false);
  }
  document.addEventListener("pointerdown", dismiss);
  document.addEventListener("focusin", dismiss);
  box.addEventListener("keydown", event => {
    if (event.key === "Escape" && !menu.hidden) {
      event.stopPropagation();
      toggleMenu(false);
      button.focus();
    }
  });

  function bindPicker(action, selector) {
    const picker = box.querySelector(selector);
    let opened = null;
    menu.querySelector(action).addEventListener("click", () => {
      if (button.disabled) return;
      toggleMenu(false);
      button.focus();
      opened = generation;
      picker.click();
    });
    picker.addEventListener("cancel", () => { opened = null; });
    picker.addEventListener("change", () => {
      // The active chat may have changed while the system picker was open.
      if (opened === null || opened === generation) add(picker.files);
      opened = null;
      picker.value = "";
    });
  }
  bindPicker("#attachPhoto", "#attachmentPhotos");
  bindPicker("#attachDocument", "#attachmentDocuments");
  clearButton.addEventListener("click", () => {
    removeItems(0, items.length);
    button.focus();
  });
  input.addEventListener("paste", event => {
    const files = event.clipboardData?.files;
    if (!files?.length) return;
    event.preventDefault();
    add(files);
  });
  box.addEventListener("dragover", event => {
    if (!event.dataTransfer.types.includes("Files")) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = button.disabled ? "none" : "copy";
    box.classList.toggle("attachment-drop", !button.disabled);
  });
  box.addEventListener("dragleave", event => {
    if (!box.contains(event.relatedTarget)) box.classList.remove("attachment-drop");
  });
  box.addEventListener("drop", event => {
    box.classList.remove("attachment-drop");
    if (!event.dataTransfer.files.length) return;
    event.preventDefault();
    add(event.dataTransfer.files);
  });

  window.WbChatAttachments = {
    setChat(chat, canSend) {
      const next = key(chat);
      const switched = owner !== next;
      writable = Boolean(next && canSend);
      if (switched) {
        generation++;
        box.classList.remove("attachment-drop");
        toggleMenu(false);
        notice.textContent = "";
        discarded ||= items.length > 0 && !busy.has(owner);
        owner = next;
        if (items.length) removeItems(0, items.length);
        if (discarded && writable) {
          notice.textContent = "Вложения из предыдущего чата убраны.";
          discarded = false;
        }
      }
      updateControls();
    },
    files(chat) {
      return writable && owner === key(chat) ? items.map(item => item.file) : [];
    },
    setBusy(chat, isBusy) {
      const id = key(chat);
      if (!id) return;
      if (isBusy) busy.add(id);
      else busy.delete(id);
      if (id === owner) updateControls();
    },
    clear(chat) {
      if (owner && owner === key(chat)) removeItems(0, items.length);
    }
  };
})();
