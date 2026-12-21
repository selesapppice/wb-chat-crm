(() => {
  const uid = document.currentScript.dataset.uid;
  const fetchLocal = window.fetch.bind(window);
  let leaving = false;
  function end() {
    if (leaving) return;
    leaving = true;
    document.documentElement.style.visibility = "hidden";
    location.replace(location.pathname === "/users" ? "/login?next=users" : location.pathname === "/operations" ? "/login?next=operations" : "/login");
  }
  window.fetch = async (input, options = {}) => {
    const url = new URL(input instanceof Request ? input.url : input, location.href);
    if (url.origin !== location.origin || !url.pathname.startsWith("/api/")) return fetchLocal(input, options);
    const headers = new Headers(options.headers || (input instanceof Request ? input.headers : undefined));
    headers.set("X-CRM-User", uid);
    const response = await fetchLocal(input, {...options, headers});
    if (response.status === 401 && response.headers.get("content-type")?.includes("application/json")) {
      const error = await response.clone().json().catch(() => null);
      if (error?.detail === "login_required") end();
    }
    return response;
  };
  const check = async () => {
    if (document.hidden) return;
    try {
      const r = await fetch("/api/auth/me", {cache:"no-store"});
      if (r.status === 401 || (r.ok && String((await r.json()).user?.id) !== uid)) end();
    } catch { /* A connection interruption is not a logout. */ }
  };
  document.addEventListener("visibilitychange", check);
  setInterval(check, 30000);
  window.addEventListener("pageshow", e => {if (e.persisted) location.reload();});
  window.addEventListener("pagehide", e => {if (e.persisted) document.documentElement.style.visibility = "hidden";});
  document.addEventListener("DOMContentLoaded", () => {
    const button = document.querySelector("#crmLogout");
    if (!button) return;
    button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        const r = await fetch("/api/auth/logout", {method:"POST"});
        if (r.ok || r.status === 401) return end();
      } catch {}
      button.disabled = false;
      window.alert("Не удалось выйти из CRM. Проверьте подключение и повторите попытку.");
    });
  });
})();
