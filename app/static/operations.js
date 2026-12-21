"use strict";
(() => {
  const el = id => document.getElementById(id);
  const dt = new Intl.DateTimeFormat("ru-RU", {timeZone:"Europe/Moscow", day:"2-digit", month:"2-digit", year:"numeric", hour:"2-digit", minute:"2-digit"});
  const labels = {
    ok:"Работает", healthy:"Работает", ready:"Готово", available:"Доступно", connected:"Подключено",
    error:"Ошибка", failed:"Ошибка", unavailable:"Недоступно", disabled:"Отключено", missing:"Нет данных",
    never:"Ещё не запускалось", never_run:"Ещё не запускалось", unconfigured:"Не настроено", not_configured:"Не настроено",
    degraded:"Требует внимания", warning:"Требует внимания", critical:"Сбой", partial:"Частичные данные",
    stale:"Данные устарели", unknown:"Нет подтверждения", active:"Действует", resolved:"Устранено",
    running:"В работе", idle:"Ожидает", pending:"Ожидает результата", managed_start:"Под наблюдением", readable:"Доступна",
    checkpoint:"Сохранена позиция", untracked:"Нет истории попыток", clear:"Нет незавершённых",
    success:"Успешно", off:"Отключено", not_connected:"Нет подключения", verified:"Проверено", current:"Актуальна",
    indeterminate:"Исход неизвестен", accepted_unverified:"Принято, исход не подтверждён", sending:"Отправляется",
  };
  const formatDate = value => {
    if (!value) return "—";
    const date = new Date(value);
    return Number.isNaN(date.valueOf()) ? "—" : dt.format(date);
  };
  const text = (tag, value, cls) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (value != null) node.textContent = value;
    return node;
  };
  const stamp = (prefix, value) => value ? prefix + " " + formatDate(value) : "";
  const stateLabel = obj => obj?.status_label || obj?.label || labels[obj?.status] || obj?.status || "Нет данных";
  function pill(value, kind) {
    const span = text("span", value, "pill");
    const tone = {healthy:"ok",ok:"ok",success:"ok",online:"ok",resolved:"ok",error:"bad",failed:"bad",critical:"bad",
      unavailable:"bad",urgent:"bad",degraded:"warn",warning:"warn",partial:"warn",stale:"warn"};
    span.dataset.tone = tone[kind] || "muted";
    return span;
  }
  function line(title, detail, status) {
    const row = text("div", null, "line"), left = text("div");
    left.append(text("strong",title));
    if (detail) left.append(text("small",detail));
    row.append(left);
    if (status) row.append(status);
    return row;
  }
  function table(headers, rows, empty) {
    if (!rows.length) return text("p",empty,"muted");
    const wrap = text("div",null,"scroll"), grid = text("table");
    const tr = grid.createTHead().insertRow();
    for (const header of headers) { const th = text("th",header); th.scope="col"; tr.append(th); }
    const body = grid.createTBody();
    rows.forEach(values => {
      const row = body.insertRow();
      values.forEach(value => { const td=row.insertCell(); if (value instanceof Node) td.append(value); else td.textContent=value ?? "—"; });
    });
    wrap.append(grid);
    return wrap;
  }
  let page = 1, revision = 0, selectedTab = "", lastStatus = null;
  let initialJournal = true, loadedStatus = false;
  const accountNames = new Map();
  function applyOptions(select, options, initialLabel) {
    if (!options) return;
    const current = select.value;
    const items = [new Option(initialLabel, "all")];
    options.filter(x => x.value !== "all").forEach(x => items.push(new Option(x.label, x.value)));
    select.replaceChildren(...items);
    if (items.some(x=>x.value===current)) select.value=current;
  }
  function component(title, value, extra) {
    const card = text("section",null,"component");
    card.append(text("h3",title), text("strong",value));
    extra.filter(Boolean).forEach(item=>card.append(text("small",item)));
    return card;
  }
  function dashboard(data) {
    lastStatus = data;
    const backup=data.backup || {}, db=data.sqlite || {}, runner=data.supervisor || {}, ai=data.ai || {};
    for (const cabinet of data.accounts || []) accountNames.set(cabinet.id,cabinet.name);
    applyOptions(el("account"), [{value:"global",label:"Общие действия CRM"}, ...[...accountNames].map(([value,label])=>({value,label}))], "Все кабинеты");
    const unavailable = data.sqlite?.status === "error" || data.status === "unavailable";
    const cards = [
      component("Локальная база",db.low_space ? "Мало места на диске" : stateLabel(db),[
        Number.isFinite(db.size_bytes) ? "Размер базы · "+Math.round(db.size_bytes/1048576).toLocaleString("ru-RU")+" МБ" : null,
        Number.isFinite(db.free_bytes) ? "Свободно · "+Math.floor(db.free_bytes/1048576).toLocaleString("ru-RU")+" МБ" : "Свободное место неизвестно",
        db.low_space ? "Порог · "+Math.round(db.warning_bytes/1048576).toLocaleString("ru-RU")+" МБ" : null]),
      component("Резервная копия",stateLabel(backup),[stamp("Последняя копия",backup.last_success_at),stamp("Последний сбой",backup.last_failure_at)]),
      component("Перезапуск CRM",stateLabel(runner),[stamp("Запуск",runner.started_at),Number.isInteger(runner.restart_count) ? "Перезапусков за сеанс · "+runner.restart_count : null]),
    ];
    if (data.ai) cards.push(component("AI-контур",stateLabel(ai),[ai.requested_count ? "Включённых назначений · "+ai.requested_count : null]));
    if (backup.restore_held) cards.push(component("После восстановления","Отправки приостановлены",["Требуется сверка квитанций"]));
    el("components").replaceChildren(...cards);
    function issueRow(item) {
      const context = [accountNames.get(item.account_id),stamp("Обнаружено", item.first_seen_at),stamp("Устранено",item.resolved_at)].filter(Boolean);
      return line(item.title, context.join(" · "),pill(item.status==="resolved"?"Устранено":"Открыто",item.status==="resolved"?"resolved":item.severity));
    }
    const issues=data.notifications || [], active=issues.filter(x=>x.status==="active"), old=issues.filter(x=>x.status==="resolved");
    const notes=el("notifications"), keepOpen=Boolean(notes.querySelector("details[open]"));
    notes.replaceChildren(...(active.length ? active.map(issueRow) : [text("p","Активных уведомлений нет.","muted")]));
    if (old.length) {
      const history=text("details"); history.open=keepOpen;
      history.append(text("summary","Устранённые · "+old.length),...old.map(issueRow)); notes.append(history);
    }
    const box=el("cabinets"), open=new Set([...box.querySelectorAll("details[open]")].map(d=>d.dataset.id));
    const cabinets=(data.accounts || []).map((a,i)=>{
      const details=text("details");details.dataset.id=a.id;details.open=open.has(a.id) || !loadedStatus && i===0;
      const summary=text("summary",a.name);
      summary.append(text("span","Источников · "+a.sources.length,"muted"));
      details.append(summary);
      const capture = a.sources.find(s => s.id === "adspower_f12");
      if (capture) {
        const dates = [
          capture.last_heartbeat_at ? stamp("Последний сигнал", capture.last_heartbeat_at) + " МСК" : "Сигнал ещё не получен",
          capture.last_ingest_at ? stamp("Последний приём ответа WB", capture.last_ingest_at) + " МСК" : "Нет отметки приёма ответа WB",
          capture.last_data_at ? stamp("Последний новый ответ WB", capture.last_data_at) + " МСК" : "Сохранённых ответов WB пока нет"
        ];
        details.append(line(capture.label, dates.join(" · "),
          pill(capture.heartbeat_label || "Связь со сборщиком ещё не подтверждена", capture.heartbeat_status)));
      }
      const official = a.sources.filter(s => s.id !== "adspower_f12");
      if (official.length || !capture) details.append(table(["Источник","Состояние","Последняя попытка","Последний успех","Последний сбой"],
        official.map(s=>[s.label,pill(s.status_label || labels[s.status] || s.status,s.status),formatDate(s.last_attempt_at),formatDate(s.last_success_at),formatDate(s.last_failure_at)]),"Сохранённых источников пока нет."));
      return details;
    });
    box.replaceChildren(...(cabinets.length ? cabinets : [text("p",unavailable ? "Состояние источников не получено." : "Подключённых кабинетов нет.","muted")]));
    const queues = data.queues || [];
    el("queues").replaceChildren(table(["Кабинет","Действие","Состояние","Записей","Последнее событие"],
      queues.filter(q=>q.count>0 && q.status!=="checkpoint").map(q=>[accountNames.get(q.account_id) || "CRM",q.label,
        labels[q.status] || q.status,q.count,formatDate(q.latest_at)]),unavailable ? "Состояние отправок не получено." : "Незавершённых отправок в локальных журналах нет."));
    const unknown=queues.filter(q=>q.status==="not_observed" && (data.accounts || []).some(a=>a.enabled && a.id===q.account_id));
    if (unknown.length) {
      el("queues").append(text("p","История квитанций отправки сообщений пока отсутствует · "+unknown.map(q=>accountNames.get(q.account_id)).join(", "),"muted"));
    }
    const progress = queues.filter(q=>q.status==="checkpoint");
    if (progress.length) {
      const details=text("details");
      details.append(text("summary","Сохранённые позиции загрузки · "+progress.length),
        table(["Кабинет","Источник","Обновлено"],progress.map(q=>[accountNames.get(q.account_id),q.label,formatDate(q.latest_at)]),""));
      el("queues").append(details);
    }
    loadedStatus=true;
    el("freshness").textContent="Состояние на "+formatDate(data.checked_at)+" МСК";
  }
  function journal(data) {
    applyOptions(el("module"),data.modules,"Все разделы"); applyOptions(el("actor"),data.actors,"Все авторы");
    const rows=data.items.map(row=>{
      let action=row.action;
      if (row.href && row.href.startsWith("/") && !row.href.startsWith("//")) {
        const link=text("a",action);link.href=row.href;action=link;
      }
      return [formatDate(row.at),accountNames.get(row.account_id) || row.account_id || "CRM",row.module_label,
        row.actor_label,action,row.result];
    });
    el("events").replaceChildren(table(["Время, МСК","Кабинет","Раздел","Автор","Действие","Результат"], rows, "Событий по выбранным условиям нет."));
    el("eventCount").textContent="Найдено · "+data.total.toLocaleString("ru-RU");
    const prev=text("button","Назад"), next=text("button","Далее");
    page=data.page;
    prev.disabled=page<=1;next.disabled=!data.has_more;
    prev.onclick=()=>{page--;refresh()};next.onclick=()=>{page++;refresh()};
    el("pages").replaceChildren(...(data.pages>1 ? [prev,text("span",page+" / "+data.pages,"muted"),next] : []));
    el("freshness").textContent="Журнал обновлён "+formatDate(new Date())+" МСК";
    initialJournal=false;
  }
  async function get(url) {
    let r;
    try { r=await fetch(url,{cache:"no-store"}); }
    catch { throw Error("Нет связи с CRM. Попробуйте обновить данные."); }
    if (r.status===401) {location.replace("/login?next=operations");throw Error("Требуется вход");}
    if (r.status===403) throw Error("Доступ к техническому пульту закрыт для этой учётной записи");
    if (r.status===503) {
      const error = await r.json().catch(() => null);
      if (error?.code === "local_database_unavailable") throw Error(error.detail);
    }
    if (!r.ok) throw Error("Не удалось получить данные. Попробуйте обновить страницу.");
    return r.json();
  }
  async function refresh() {
    const seq=++revision, tab=selectedTab;
    el("refresh").disabled=true;
    el("error").hidden=true;
    el("freshness").textContent=tab==="activity" ? "Обновляем журнал…" : "Обновляем состояние…";
    try {
      if (tab==="status") {
        const data=await get("/api/infrastructure/status");
        if (seq!==revision) return;
        dashboard(data);
      } else {
        const q=new URLSearchParams({page,page_size:30});
        for (const key of ["account","module","actor"]) q.set(key==="account"?"account_id":key,el(key).value);
        const [events, info]=await Promise.all([get("/api/operations/activity?"+q),
          !lastStatus && initialJournal ? get("/api/infrastructure/status").catch(()=>null) : null]);
        if (seq!==revision) return;
        if (info) dashboard(info);
        journal(events);
      }
      el("error").hidden=true;
    } catch (e) {
      if (seq===revision) {el("error").textContent=e.message;el("error").hidden=false;el("freshness").textContent="Обновление не удалось";}
    } finally { if (seq===revision) el("refresh").disabled=false; }
  }
  function show() {
    selectedTab=location.hash==="#activity"?"activity":"status";
    for (const tab of ["activity","status"]) {
      el(tab).hidden=tab!==selectedTab;
      const link=document.querySelector('.tabs a[href="#'+tab+'"]');
      if (tab===selectedTab) link.setAttribute("aria-current","page"); else link.removeAttribute("aria-current");
    }
    refresh();
  }
  for (const key of ["account","module","actor"]) el(key).onchange=()=>{page=1;refresh()};
  el("refresh").onclick=refresh;
  el("logout").onclick=async()=>{
    try {
      const r=await fetch("/api/auth/logout",{method:"POST"});
      if (!r.ok) throw Error();
      location.replace("/login");
    } catch {el("error").textContent="Не удалось выйти из CRM. Повторите попытку.";el("error").hidden=false;}
  };
  window.addEventListener("hashchange",show);
  setInterval(()=>{ if (!document.hidden && selectedTab==="status" && !el("refresh").disabled) refresh(); },60000);
  show();
})();
