window.WbNavigationCounts = {
  render(account) {
    this.account = account;
    for (const badge of document.querySelectorAll("[data-saved-unread]")) {
      const kind = badge.dataset.savedUnread;
      const stats = account?.saved_read_counts?.[kind];
      const count = kind === "chats" ? account?.unread_count : stats?.unread;
      const unknown = stats ? stats.total - stats.known : 0;
      const link = badge.parentElement;
      const title = link.dataset.navLabel;
      let detail = "Нет сохранённых данных о прочтении";
      if (Number.isInteger(count) && (kind === "chats" || stats?.known > 0)) {
        detail = `Непрочитанных: ${count}`;
      }
      if (unknown > 0) detail += `. Без отметки WB: ${unknown}`;
      badge.hidden = !(count > 0);
      badge.dataset.compact = count > 99 ? "99+" : "";
      badge.textContent = (count ?? "").toLocaleString("ru-RU");
      link.title = `${title}. ${detail}`;
      link.setAttribute("aria-label", link.title);
    }
  },
};

window.matchMedia("(max-width: 1050px)").addEventListener("change", () => {
  window.WbNavigationCounts.render(window.WbNavigationCounts.account);
});
