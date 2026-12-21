"use strict";
(() => {
  const link = document.getElementById("operationsNav");
  if (!link) return;
  const badge = link.querySelector("[data-ops-badge]");
  const key = "wbcrm.ops.notice." + document.documentElement.dataset.crmUserScope;
  let busy = false;
  async function check() {
    if (busy || document.hidden) return;
    busy = true;
    try {
      const response = await fetch("/api/infrastructure/notice", {cache:"no-store"});
      if (!response.ok) return;
      const data = await response.json();
      const count = data.active_count;
      badge.hidden = !count;
      badge.dataset.compact = count > 99 ? "99+" : "";
      badge.textContent = count ? String(count) : "";
      link.title = count ? "Технический пульт · " + count + " активных уведомлений" : "Технический пульт";
      link.setAttribute("aria-label", link.title);
      if (count && data.latest_key && data.latest_key !== sessionStorage.getItem(key)) {
        sessionStorage.setItem(key, data.latest_key);
        const notice = document.createElement("a");
        notice.className = "ops-new-notice"; notice.setAttribute("role","status"); notice.href = "/operations";
        notice.textContent = data.title || "Новое уведомление в техническом пульте";
        document.querySelector(".ops-new-notice")?.remove();
        document.body.append(notice);
        setTimeout(() => notice.remove(), 10000);
      }
    } catch { /* The operations page shows live status when the connection returns. */ }
    finally { busy = false; }
  }
  check();
  setInterval(check, 60000);
  document.addEventListener("visibilitychange", check);
})();
