/* Measure only fresh arrivals in an already visible conversation on this laptop. */
(() => {
  const samples = new Map();
  let watch = null;
  function reset() { watch = null; }
  document.addEventListener("visibilitychange", reset);
  window.addEventListener("pagehide", reset);
  function visible(node) {
    if (document.hidden || !node.isConnected || !node.clientHeight || !node.clientWidth) return false;
    const box = node.getBoundingClientRect();
    return node.contains(document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2));
  }
  function rendered(node, chat) {
    if (!visible(node)) return reset();
    const key = JSON.stringify([chat.account_id, chat.id]);
    const ids = new Set(chat.messages.map(m => String(m.id)));
    if (watch?.key !== key) {
      watch = {key, start: Date.now(), ids};
      return;
    }
    const current = watch;
    const incoming = Object.entries(chat.delivery_samples || {}).filter(([id, times]) =>
      ids.has(id) && !current.ids.has(id) && Number.isFinite(times.source_ms)
      && times.source_ms >= current.start && times.saved_ms >= times.source_ms);
    current.ids = ids;
    if (!incoming.length) return;
    requestAnimationFrame(() => {
      if (watch !== current || !visible(node) || node.dataset.historyKey !== key) return;
      const now = Date.now();
      for (const [id, times] of incoming) {
        const row = node.querySelector('[data-message-id="' + CSS.escape(id) + '"]');
        if (!row || now < times.saved_ms) continue;
        const rect = row.getBoundingClientRect(), clip = node.getBoundingClientRect();
        const top = Math.max(clip.top, rect.top), bottom = Math.min(clip.bottom, rect.bottom);
        if (top >= bottom || !row.contains(document.elementFromPoint(rect.left + rect.width / 2, (top + bottom) / 2))) continue;
        const values = samples.get(chat.account_id) || [];
        values.push((now - times.source_ms) / 1000);
        if (values.length > 500) values.shift();
        samples.set(chat.account_id, values);
      }
    });
  }
  function stats(accountId) {
    const values = [...(samples.get(accountId) || [])].sort((a, b) => a - b);
    const count = values.length;
    return {count, median: count ? (values[Math.floor((count - 1) / 2)] + values[Math.floor(count / 2)]) / 2 : null};
  }
  window.ChatTiming = {rendered, reset, stats};
})();
