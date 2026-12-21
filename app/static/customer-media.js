"use strict";

window.WbCustomerMedia = (() => {
  const localPath = /^\/api\/media\/([a-zA-Z0-9_-]+)\/(chat|review|return)\/[1-9]\d*\/[a-f0-9]{64}$/;
  const wbHost = /^(?:(?:(?:chat|claim)-basket-\d+|videofeedback\d+|feedback(?:photos)?\d*)\.wbbasket\.ru|mow-feedback-uuid-\d+-cdn-\d+\.geobasket\.ru)$/;
  const archived = /^https:\/\/st\.aestatic\.net\/chat-public\/[a-f0-9]{2}\/[a-f0-9]{2}\/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;

  function external(raw, legacy = false) {
    if (typeof raw !== "string" || /[\x00-\x20\x7f\\]/.test(raw)) return "";
    if (legacy && raw.startsWith("//")) raw = "https:" + raw;
    try {
      const url = new URL(raw);
      if (url.protocol !== "https:" || url.username || url.password || url.port) return "";
      if (legacy) return url.href;
      if (!raw.startsWith("https://" + url.hostname + "/") || !url.pathname.replaceAll("/", "")) return "";
      if (raw.length > 4000 || /[^\x21-\x7e]|[?#]/.test(raw) || raw.split("/").includes("..")) return "";
      return wbHost.test(url.hostname) || archived.test(raw) ? url.href : "";
    } catch { return ""; }
  }

  function legacyFile(kind, value) {
    const keys = ["fullSizeUrl", "fullSize", "photoUrl", "videoUrl", "link", "url", "src", "path", "thumbUrl", "previewImage"];
    const candidates = typeof value === "string" ? [value] : keys.map(key => value?.[key]);
    const href = candidates.map(url => external(url, true)).find(Boolean) || "";
    return {kind, href, stream: /\.m3u8(?:[?#]|$)/i.test(href)};
  }

  function entries(row, source, accountId = row.account_id) {
    const readOnly = document.documentElement.dataset.readOnly === "yes";
    const files = row.media_files ?? row.return_media_files;
    if (!Array.isArray(files)) {
      if (source === "chat") return row.attachment_url
        ? [readOnly ? {kind: "file", href: ""} : legacyFile("file", row.attachment_url)] : [];
      const photos = row.media?.photos ?? row.photos ?? row.return_photos;
      const videos = row.media?.video ?? row.videos ?? row.return_videos;
      const asList = value => Array.isArray(value) ? value : value ? [value] : [];
      return [...asList(photos).map(value => readOnly ? {kind: "photo", href: ""} : legacyFile("photo", value)),
        ...asList(videos).map(value => readOnly ? {kind: "video", href: ""} : legacyFile("video", value))];
    }
    return files.map(file => {
      const match = typeof file?.url === "string" && localPath.exec(file.url);
      const cached = match && match[1] === accountId && match[2] === source ? match[0] : "";
      const original = external(file?.original_url);
      const stream = file?.stream === true || /\.m3u8(?:[?#]|$)/i.test(original);
      const kind = ["photo", "video"].includes(file?.kind) ? file.kind : "file";
      const name = typeof file?.name === "string" ? file.name.trim() : "";
      return {kind, name, stream: readOnly ? false : stream, href: readOnly ? cached : stream ? original : cached || original,
        backup: !readOnly && !stream && cached && original};
    });
  }

  function fallback(file) {
    return file.backup ? '<a class="media-original" target="_blank" rel="noopener noreferrer" href="' + escapeHtml(file.backup) + '">Оригинал WB</a>' : "";
  }

  function links(file, label, style = "") {
    const title = escapeHtml(file.name || label);
    if (!file.href) return '<span class="media-unavailable">' + title + (document.documentElement.dataset.readOnly === "yes"
      ? ' · недоступно в режиме просмотра: нет сохранённой копии</span>'
      : ' · ссылка недоступна (WB не вернул источник файла)</span>');
    const text = file.stream ? title + " · открыть в WB (HLS)" : title;
    const viewer = file.kind === "photo" && !file.stream && style === "button-link"
      ? ' data-customer-photo aria-haspopup="dialog"' : "";
    return '<a class="' + style + '"' + viewer + ' href="' + escapeHtml(file.href) + '" target="_blank" rel="noopener noreferrer">' + text + '</a>' + fallback(file);
  }

  // Only preview authenticated CRM attachments in the open conversation.
  function chatAlbum(photos) {
    if (!photos.length) return "";
    const items = photos.map((file, i) => {
      const label = "Фото " + (i + 1);
      return '<a class="chat-photo" data-customer-photo aria-haspopup="dialog" aria-label="Открыть ' + label.toLowerCase() +
        '" href="' + escapeHtml(file.href) + '" target="_blank" rel="noopener noreferrer"' +
        (file.backup ? ' data-original="' + escapeHtml(file.backup) + '"' : '') + '>' +
        '<span aria-hidden="true">Загрузка…</span><img alt="' + label + '" decoding="async" referrerpolicy="no-referrer"></a>';
    });
    return '<div class="chat-album">' + items.join("") + '</div>';
  }

  // Limit parallel downloads and discard queued work when the user changes chats.
  const waiting = new Set();
  let active = 0;
  let observer;
  function loadVisible() {
    for (const link of waiting) {
      if (active >= 2) break;
      waiting.delete(link);
      if (!link.isConnected) continue;
      observer?.unobserve(link);
      const img = link.querySelector("img");
      active++;
      img.onload = img.onerror = () => {
        img.onload = img.onerror = null;
        if (img.naturalWidth) link.classList.add("loaded");
        else link.querySelector("span").textContent = "Открыть фото";
        active--;
        loadVisible();
      };
      img.src = link.href;
    }
  }

  function showChatPhotos(node, previous) {
    observer?.disconnect();
    waiting.clear();
    if (!observer && window.IntersectionObserver) {
      observer = new IntersectionObserver(entries => {
        for (const item of entries) {
          if (item.isIntersecting) waiting.add(item.target);
          else waiting.delete(item.target);
        }
        loadVisible();
      }, {root: node, rootMargin: "160px 0px"});
    }
    for (const link of node.querySelectorAll(".chat-photo")) {
      const existing = previous.get(link.href);
      if (existing && existing.dataset.original === link.dataset.original) {
        link.replaceWith(existing);
        previous.delete(link.href);
      } else if (observer) observer.observe(link);
      else waiting.add(link);
    }
    loadVisible();
  }

  function chatLinks(files, tile = false) {
    const labels = {photo: "Фото", video: "Видео", file: "Вложение"};
    const previews = tile ? [] : files.filter(file => file.kind === "photo" && !file.stream && localPath.exec(file.href)?.[2] === "chat");
    return chatAlbum(previews) + files.filter(file => !previews.includes(file)).map((file, index) => {
      const label = labels[file.kind] + (files.length > 1 ? " " + (index + 1) : "");
      return '<div class="' + (tile ? "photo-tile" : "attachment-pill") + ' customer-file">' + links(file, label) + '</div>';
    }).join("");
  }

  // Use only the links already admitted by entries() for this single card.
  // Never look up other media or switch to the WB original on a cache failure.
  function photoFrom(link, source) {
    const href = link.getAttribute("href");
    const local = localPath.exec(href);
    const readOnly = document.documentElement.dataset.readOnly === "yes";
    const src = local?.[2] === source ? href : !readOnly && external(href);
    if (!src) return null;
    const backup = link.parentElement.querySelector("a.media-original");
    const original = !readOnly && (local ? external(link.dataset.original || backup?.getAttribute("href")) : src);
    return {link, src, original};
  }

  function viewPhotos(photos, start) {
    const trigger = photos[start].link;
    const left = window.scrollX, top = window.scrollY;
    const dialog = document.createElement("dialog");
    dialog.className = "customer-photo-viewer";
    const title = trigger.matches(".chat-photo") ? "Фото из чата" : "Фото покупателя";
    dialog.setAttribute("aria-label", title);
    const icon = path => '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="' + path + '"/></svg>';
    dialog.innerHTML = `
      <div class="cpv-head">
        <strong>${title}</strong><span class="cpv-count" aria-live="polite" aria-atomic="true"></span>
        <button type="button" class="cpv-close" aria-label="Закрыть" title="Закрыть (Esc)" autofocus>${icon('M5 5l14 14M5 19L19 5')}</button>
      </div>
      <div class="cpv-stage">
        <div class="cpv-canvas" tabindex="0" role="region" aria-label="Просмотр фотографии"></div>
        <div class="cpv-notice"><span role="status"></span>
          <button type="button" class="cpv-retry" hidden>Повторить</button>
        </div>
        <button type="button" class="cpv-prev" aria-label="Предыдущее фото" aria-keyshortcuts="ArrowLeft">${icon('M15 5l-7 7 7 7')}</button>
        <button type="button" class="cpv-next" aria-label="Следующее фото" aria-keyshortcuts="ArrowRight">${icon('M9 5l7 7-7 7')}</button>
      </div>
      <div class="cpv-bar">
        <a target="_blank" rel="noopener noreferrer" hidden>Оригинал WB ${icon('M7 17L18 6M8 6h10v10')}</a>
        <div class="cpv-tools" role="group" aria-label="Масштаб">
          <button type="button" class="cpv-less" aria-label="Уменьшить">${icon('M5 12h14')}</button>
          <button type="button" class="cpv-reset" aria-label="Сбросить масштаб" title="Сбросить масштаб">100%</button>
          <button type="button" class="cpv-more" aria-label="Увеличить">${icon('M5 12h14M12 5v14')}</button>
        </div>
      </div>`;
    const get = selector => dialog.querySelector(selector);
    const stage = get(".cpv-stage"), canvas = get(".cpv-canvas");
    const close = get(".cpv-close"), original = get(".cpv-bar a");
    const prev = get(".cpv-prev"), next = get(".cpv-next"), retry = get(".cpv-retry");
    const notice = get(".cpv-notice"), message = get('[role="status"]');
    const less = get(".cpv-less"), reset = get(".cpv-reset"), more = get(".cpv-more");
    let index = start, image = null, scale = 1;

    function zoom(value, point) {
      const loaded = Boolean(image?.naturalWidth);
      const focused = document.activeElement;
      scale = loaded ? Math.min(3, Math.max(1, value)) : 1;
      less.disabled = reset.disabled = scale === 1;
      more.disabled = !loaded || scale === 3;
      reset.textContent = Math.round(scale * 100) + "%";
      if (dialog.contains(focused) && (focused.disabled || focused.hidden)) canvas.focus({preventScroll: true});
      if (!loaded) return;
      const rect = image.getBoundingClientRect();
      const x = point ? (point.clientX - rect.left) / rect.width : 0.5;
      const y = point ? (point.clientY - rect.top) / rect.height : 0.5;
      const fit = Math.min(stage.clientWidth / image.naturalWidth, stage.clientHeight / image.naturalHeight);
      image.width = Math.round(image.naturalWidth * fit * scale);
      image.height = Math.round(image.naturalHeight * fit * scale);
      canvas.classList.toggle("cpv-zoomed", scale > 1);
      canvas.scrollLeft = image.width * x - canvas.clientWidth / 2;
      canvas.scrollTop = image.height * y - canvas.clientHeight / 2;
    }

    function show(position) {
      index = (position + photos.length) % photos.length;
      const photo = photos[index];
      get(".cpv-count").textContent = (index + 1) + " из " + photos.length;
      if (photo.original) original.href = photo.original;
      else original.removeAttribute("href");
      original.hidden = !photo.original;
      canvas.replaceChildren();
      notice.hidden = false;
      retry.hidden = true;
      message.textContent = "Загружаем фото…";
      const img = new Image();
      image = img;
      zoom(1);
      img.alt = title + " " + (index + 1);
      img.referrerPolicy = "no-referrer";
      img.onload = () => {
        if (image !== img) return;
        notice.hidden = true;
        canvas.append(img);
        zoom(1);
      };
      img.onerror = () => {
        if (image !== img) return;
        message.textContent = "Не удалось открыть фото";
        retry.hidden = false;
      };
      img.src = photo.src;
    }

    prev.hidden = next.hidden = photos.length < 2;
    prev.onclick = () => show(index - 1);
    next.onclick = () => show(index + 1);
    retry.onclick = () => { close.focus(); show(index); };
    close.onclick = () => dialog.close();
    more.onclick = () => zoom(scale + 0.5);
    less.onclick = () => zoom(scale - 0.5);
    reset.onclick = () => zoom(1);
    canvas.onclick = event => {
      if (event.target === image) zoom(scale > 1 ? 1 : 2, event);
    };
    dialog.addEventListener("keydown", event => {
      if (event.altKey || event.ctrlKey || event.metaKey) return;
      if (event.key === "Escape") { event.stopPropagation(); return; }
      if (event.key === "ArrowLeft" && photos.length > 1) show(index - 1);
      else if (event.key === "ArrowRight" && photos.length > 1) show(index + 1);
      else if (event.key === "+" || event.key === "=") zoom(scale + 0.5);
      else if (event.key === "-") zoom(scale - 0.5);
      else if (event.key === "0") zoom(1);
      else return;
      event.preventDefault();
      event.stopPropagation();
    });
    dialog.addEventListener("click", event => {
      if (event.target !== dialog) return;
      const box = dialog.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right ||
          event.clientY < box.top || event.clientY > box.bottom) dialog.close();
    });
    const resize = new ResizeObserver(() => zoom(scale));
    dialog.addEventListener("close", () => {
      resize.disconnect();
      image = null;
      dialog.remove();
      if (trigger.isConnected) {
        trigger.focus({preventScroll: true});
        window.scrollTo({left, top, behavior: "instant"});
      }
    }, {once: true});
    // Keeping focus in #content also protects the current record from auto-refresh.
    (trigger.closest("#content") || document.body).append(dialog);
    dialog.showModal();
    resize.observe(stage);
    show(start);
  }

  document.addEventListener("click", event => {
    if (event.defaultPrevented || event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey
        || !window.HTMLDialogElement?.prototype.showModal || !window.ResizeObserver) return;
    const trigger = event.target.closest?.(".return-media a.return-photo, .review-attachment a[data-customer-photo], .chat-album a.chat-photo");
    if (!trigger) return;
    const returns = trigger.classList.contains("return-photo");
    const chat = trigger.classList.contains("chat-photo");
    const group = trigger.closest(chat ? ".chat-album" : returns ? ".return-media" : ".tag-row");
    if (!group) return;
    const photos = Array.from(group.querySelectorAll(returns ? "a.return-photo" : "a[data-customer-photo]"),
      link => photoFrom(link, chat ? "chat" : returns ? "return" : "review")).filter(Boolean);
    const start = photos.findIndex(photo => photo.link === trigger);
    if (start < 0) return;
    event.preventDefault();
    viewPhotos(photos, start);
  });

  return {entries, links, fallback, chatLinks, showChatPhotos};
})();
