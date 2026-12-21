/* Exercise the browser pagination state without opening a real WB cabinet. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const storage = new Map();
const searchInput = {value: ""};
const messagesNode = {scrollTop: 42, scrollHeight: 1000, querySelector: () => null};
const context = vm.createContext({
  document: {
    documentElement: {dataset: {crmUserScope: "pre-setup"}},
    querySelector: (selector) => selector === "#searchInput" ? searchInput
      : selector === "#messages" ? messagesNode : null,
    querySelectorAll: () => [],
  },
  window: {localStorage: {
    getItem: (key) => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, String(value)),
    removeItem: (key) => storage.delete(key),
  }},
  URLSearchParams,
  setTimeout,
  clearTimeout,
});
// Load the same user-scoped storage adapter as the chat page, with its own tab store.
const tab = new Map();
context.window.sessionStorage = {
  getItem: key => tab.get(key) ?? null,
  setItem: (key, value) => tab.set(key, String(value)),
  removeItem: key => tab.delete(key),
};
context.location = context.window.location = {search: ""};
const assets = path.join(__dirname, "..", "app", "static");
vm.runInContext(fs.readFileSync(path.join(assets, "cabinet-picker.js"), "utf8"), context);
context.WbCabinetPicker = context.window.WbCabinetPicker;
const source = fs.readFileSync(path.join(assets, "app.js"), "utf8")
  .replace(/\nstart\(\);\s*$/, "\n");
vm.runInContext(source, context);
const realApi = vm.runInContext("api", context);
vm.runInContext(`
  state.accounts = [{id: "zhelezoglo"}, {id: "darashina"}];
  preferences.visibleAccounts = ["zhelezoglo", "darashina"];
  state.accountId = "zhelezoglo";
  state.filter = "all";
  state.renderedChatListKey = chatListCacheKey("");
  state.chats = [{id: 1, account_id: "zhelezoglo"}, {id: 2, account_id: "zhelezoglo"}];
  state.chatNextCursor = "page2";
  state.chatListSnapshot = "first-snapshot";
  state.chatsTruncated = true;
  renderChats = () => {};
  renderMessageHistory = (chat, anchor) => {globalThis.lastAnchor = anchor;};
`, context);

let calls = 0;
context.mockApi = async () => {
  calls++;
  return {
    chats: [
      {id: 2, account_id: "zhelezoglo"},
      {id: 3, account_id: "zhelezoglo"},
      {id: 4, account_id: "darashina"},
    ],
    counts: {all: 4, unread: 0}, shown_total: 4,
    has_more: true, next_cursor: "page3", list_snapshot: "first-snapshot",
  };
};
vm.runInContext("api = mockApi", context);

(async () => {
  await vm.runInContext("loadMoreChats()", context);
  assert.equal(calls, 1);
  assert.equal(vm.runInContext("state.chats.map(chat => chat.id).join(',')", context), "1,2,3");
  assert.equal(vm.runInContext("state.chatNextCursor", context), "page3");
  assert.equal(vm.runInContext("state.chatListSnapshot", context), "first-snapshot");
  vm.runInContext("state.filter = 'unread'", context);
  await vm.runInContext("loadMoreChats()", context);
  assert.equal(calls, 1, "A cursor must not follow a changed filter");

  vm.runInContext(`
    state.activeChat = {id: 1, account_id: "zhelezoglo",
      messages: [{id: 3}, {id: 4}], messages_has_more: true,
      messages_next_cursor: "older"};
    state.chatRequestId = 7;
  `, context);
  context.mockApi = async () => ({
    messages: [{id: 1}, {id: 2}, {id: 3}], has_more: false, next_cursor: null,
  });
  vm.runInContext("api = mockApi", context);
  await vm.runInContext("loadOlderMessages()", context);
  assert.equal(vm.runInContext("state.activeChat.messages.map(message => message.id).join(',')", context), "1,2,3,4");
  assert.equal(vm.runInContext("state.activeChat.messages_has_more", context), false);
  assert.equal(vm.runInContext("lastAnchor.top", context), 42);
  assert.equal(vm.runInContext("lastAnchor.height", context), 1000);

  // A return may link to a chat outside the current page. Refresh must keep that chat open.
  await vm.runInContext(`
    state.activeChat = {id: 918, account_id: "zhelezoglo", messages: []};
    state.linkedChat = {id: 918, accountId: "zhelezoglo", listKey: chatListCacheKey("")};
    restoreListSelection(false);
  `, context);
  assert.equal(vm.runInContext("state.activeChat.id", context), 918);

  // A background refresh of the same query must replace the visible depth
  // atomically with fresh pages. A changed filter starts at page one.
  context.appliedDepths = [];
  context.paths = [];
  vm.runInContext(`
    state.filter = "all";
    state.chats = Array.from({length: 450}, (_, index) => ({id: index + 1, account_id: "zhelezoglo"}));
    state.renderedChatListKey = chatListCacheKey("");
    state.chatLists.clear();
    applyChatListPayload = (payload) => {
      globalThis.appliedDepths.push(payload.chats.length);
      state.chats = payload.chats;
      state.renderedChatListKey = chatListCacheKey(document.querySelector("#searchInput").value.trim());
    };
    restoreListSelection = async () => {};
  `, context);
  context.mockApi = async (url) => {
    context.paths.push(url);
    const params = new URLSearchParams(url.split("?")[1]);
    const second = params.get("cursor") === "next-300";
    const begin = second ? 301 : 1;
    const end = second ? 450 : 300;
    return {chats: Array.from({length: end - begin + 1}, (_, index) => ({
      id: begin + index, account_id: "zhelezoglo",
    })), counts: {all: 500, unread: 10}, shown_total: 500,
      has_more: true, next_cursor: second ? "next-450" : "next-300", list_snapshot: "refresh-snapshot"};
  };
  vm.runInContext("api = mockApi", context);
  await vm.runInContext("loadChats({refreshActive:true,allowCache:false,silent:true})", context);
  assert.deepEqual(context.appliedDepths, [450]);
  assert.equal(context.paths.length, 2);
  assert.equal(new URLSearchParams(context.paths[1].split("?")[1]).get("limit"), "150");

  context.appliedDepths.length = 0;
  context.paths.length = 0;
  vm.runInContext("state.filter = 'unread'", context);
  await vm.runInContext("loadChats({refreshActive:true,allowCache:false,silent:true})", context);
  assert.deepEqual(context.appliedDepths, [300]);
  assert.equal(context.paths.length, 1, "A changed filter starts from page one");

  context.appliedDepths.length = 0;
  searchInput.value = "";
  vm.runInContext(`state.filter = "all"; state.chats = Array.from({length:450}, (_, i) => ({id:i+1,account_id:"zhelezoglo"})); state.renderedChatListKey = chatListCacheKey(""); state.chatLists.clear();`, context);
  let releaseLatePage;
  let announceLatePage;
  const latePageStarted = new Promise((resolve) => { announceLatePage = resolve; });
  context.mockApi = async (url) => {
    const params = new URLSearchParams(url.split("?")[1]);
    if (params.get("q") === "new") return {chats: [{id: 900, account_id: "zhelezoglo"}], counts: {all:1,unread:0}, shown_total:1, has_more:false, next_cursor:null};
    if (params.has("cursor")) {
      announceLatePage();
      return new Promise((resolve) => { releaseLatePage = resolve; });
    }
    return {chats: Array.from({length:300}, (_, i) => ({id:i+1,account_id:"zhelezoglo"})), counts:{all:500,unread:0}, shown_total:500, has_more:true, next_cursor:"late-300", list_snapshot:"late-snapshot"};
  };
  vm.runInContext("api = mockApi", context);
  const oldRefresh = vm.runInContext("loadChats({refreshActive:true,allowCache:false,silent:true})", context);
  await latePageStarted;
  searchInput.value = "new";
  await vm.runInContext("loadChats({refreshActive:true,allowCache:false,silent:true})", context);
  releaseLatePage({chats: Array.from({length:150}, (_, i) => ({id:i+301,account_id:"zhelezoglo"})), has_more:true, next_cursor:"late-450", list_snapshot:"late-snapshot"});
  await oldRefresh;
  assert.deepEqual(context.appliedDepths, [1], "A late old page must not replace the new query");

  // WB may deliver an older event after the operator has reached the beginning of history.
  const history = Array.from({length: 300}, (_, i) => ({id: i + 1, occurred_at: new Date(i * 1000).toISOString()}));
  const delayed = {id: 301, occurred_at: new Date(20500).toISOString()};
  const chat = {id: 900, account_id: "zhelezoglo", wb_chat_id: "history", media_revision: 0};
  const state = vm.runInContext("state", context);
  state.chats = [chat];
  state.chatDetails.set(chat.id, {...chat, message_revision: 300, messages: history,
    messages_has_more: false, messages_next_cursor: null});
  let revision = 300;
  context.mockApi = async (url) => {
    if (url.includes("/messages?")) {
      assert.equal(new URLSearchParams(url.split("?")[1]).get("cursor"), "before-51");
      return {messages: [...history.slice(0, 21), delayed, ...history.slice(21, 50)], has_more: false, next_cursor: null};
    }
    return {...chat, message_revision: revision, messages: history.slice(-250),
      messages_has_more: true, messages_next_cursor: "before-51"};
  };
  vm.runInContext(`
    api = mockApi;
    activateChat = detail => { state.activeChat = detail; state.chatDetails.set(detail.id, detail); };
  `, context);
  await vm.runInContext("openChat(900, false, {force:true})", context);
  assert.equal(state.activeChat.messages.length, 300, "An unchanged revision keeps all pages");
  assert.equal(state.activeChat.messages_has_more, false);
  revision = 301;
  await vm.runInContext("openChat(900, false, {force:true})", context);
  assert.equal(state.activeChat.messages_next_cursor, "before-51");
  assert.equal(state.activeChat.messages_has_more, true);
  await vm.runInContext("loadOlderMessages()", context);
  assert.equal(state.activeChat.messages.length, 301);
  assert.equal(new Set(state.activeChat.messages.map(message => message.id)).size, 301);
  assert.equal(state.activeChat.messages[21].id, delayed.id);
  assert.equal(state.activeChat.messages_has_more, false);

  // A stale acknowledgement should refresh the conversation, never mark a newer revision as read.
  const reads = [], refreshes = [], notifications = [];
  context.fetch = async (url, opts) => {
    reads.push({url, method: opts.method, revision: JSON.parse(opts.body).message_revision});
    return reads.length === 1
      ? {ok: false, status: 409, json: async () => ({detail: "Чат обновился"})}
      : {ok: true, status: 200, json: async () => ({ok:true, account_id: "zhelezoglo", unread_count: 0})};
  };
  context.realApi = realApi;
  context.refresh = async (opts) => { refreshes.push(opts); };
  context.notify = message => notifications.push(message);
  vm.runInContext("api = realApi; loadChats = refresh; toast = notify; buildAccountSelect = () => {};", context);
  state.activeChat.unread = 1;
  await vm.runInContext("markOpenedChatRead(state.activeChat)", context);
  assert.deepEqual(reads, [{url: "/api/chats/900/read", method: "POST", revision: 301}]);
  assert.equal(state.activeChat.unread, 1);
  assert.equal(state.chatDetails.has(900), false);
  assert.equal(refreshes[0].allowCache, false);
  assert.equal(refreshes[0].refreshActive, true);
  assert.deepEqual(notifications, ["Чат обновился"]);
  state.activeChat = {...state.activeChat, message_revision: 302, unread: 2};
  await vm.runInContext("markOpenedChatRead(state.activeChat)", context);
  assert.equal(reads[1].revision, 302);
  assert.equal(state.activeChat.unread, 0);
  assert.equal(state.accounts[0].unread_count, 0);
  console.log("Frontend pagination state: passed");
})().catch((error) => { console.error(error); process.exitCode = 1; });
