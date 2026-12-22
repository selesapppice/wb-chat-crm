/* Run the real chat composer against local simulated receipt responses. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const storage = new Map();
const elements = {"#messageInput": {value: "Здравствуйте", focus() {}}, "#sendButton": {},
                  "#newSendIntent": {hidden: true}};
let confirmReset = false;
let allowSend = false;
let epoch = null;
let beforeReceipt = () => {};
const requests = [];
const context = vm.createContext({
  document: {documentElement: {dataset: {crmUserScope: "user-1"}},
    querySelector: key => elements[key], querySelectorAll: () => []},
  window: {localStorage: {getItem: key => storage.get(key) ?? null,
    setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key)},
    confirm: () => confirmReset},
  crypto: require("node:crypto").webcrypto, URLSearchParams, setTimeout, clearTimeout,
  mockApi: async (url, opts) => {
    if (!url.endsWith("/messages")) {
      const query = new URL(url, "http://localhost").searchParams;
      assert.equal(query.get("wb_chat_id"), "test-chat");
      assert.equal(query.get("account_id"), "test-cabinet");
      return {wb_chat_id:"test-chat", account_id:"test-cabinet", restore_epoch:epoch,
              status:query.has("request_id") ? "pending" : null};
    }
    const body = JSON.parse(opts.body);
    requests.push(body);
    if (!allowSend || body.restore_epoch !== epoch) throw new Error("Unconfirmed previous attempt");
    beforeReceipt();
    return {simulated:false};
  }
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

function checkUserStorage() {
  const {dataset} = context.document.documentElement;
  const picker = context.WbCabinetPicker;
  const previous = dataset.crmUserScope;
  try {
    const key = "wbcrm.draft.example.1";
    const original = picker.storage();
    original.setItem(key, "private draft");
    for (const scope of ["pre-setup", "user-2"]) {
      dataset.crmUserScope = scope;
      assert.equal(picker.storage().getItem(key), null);
    }
    for (const scope of ["", "guest", "user-1.other"]) {
      dataset.crmUserScope = scope;
      assert.throws(() => picker.storage(), /учётную запись CRM/);
    }
    assert.equal(original.getItem(key), "private draft");
    original.removeItem(key);
  } finally {
    dataset.crmUserScope = previous;
  }
}
checkUserStorage();

const script = fs.readFileSync(path.join(assets, "app.js"), "utf8")
  .replace(/\nstart\(\);\s*$/, "\n");
vm.runInContext(script, context);
vm.runInContext(`
  state.accounts = [{id:"test-cabinet",can_send_messages:true}];
  state.accountId = "test-cabinet";
  state.activeChat = {id:1,account_id:"test-cabinet",wb_chat_id:"test-chat"};
  api = mockApi; loadChats = async () => {}; toast = () => {};
`, context);
const run = name => vm.runInContext(name + "()", context);
(async () => {
  await run("sendMessage");
  const original = requests[0];
  assert.equal(elements["#newSendIntent"].hidden, false);
  epoch = "after-restore";
  allowSend = true;
  await run("sendMessage");
  assert.deepEqual(requests[1], original);
  await run("newSendIntent"); // Operator declines.
  await run("sendMessage");
  assert.deepEqual(requests[2], original);
  confirmReset = true;
  await run("newSendIntent");
  assert.equal(requests.length, 3, "Resetting does not send anything");
  await run("sendMessage");
  assert.notEqual(requests[3].request_id, original.request_id);
  assert.equal(requests[3].text, original.text);
  assert.equal(requests[3].restore_epoch, epoch);
  assert.equal(elements["#messageInput"].value, "");
  assert.equal(elements["#newSendIntent"].hidden, true);

  // The pending request belongs to A. Its receipt must not touch B's editor.
  const draftA = "wbcrm.draft.test-cabinet.1";
  const draftB = "wbcrm.draft.test-cabinet.2";
  const local = vm.runInContext("localStorage", context);
  const chatA = vm.runInContext("state.activeChat", context);
  const input = elements["#messageInput"];
  input.value = "Первый ответ";
  local.setItem(draftA, input.value);
  beforeReceipt = () => {
    vm.runInContext('state.activeChat = {id:2,account_id:"test-cabinet",wb_chat_id:"another"}', context);
    input.value = "Черновик второго чата";
    local.setItem(draftB, input.value);
  };
  await run("sendMessage");
  assert.equal(requests[4].text, "Первый ответ");
  assert.equal(local.getItem(draftA), null, "Returning to A must not restore a confirmed send");
  assert.equal(input.value, "Черновик второго чата");
  assert.equal(local.getItem(draftB), input.value);

  // A newer draft may have been typed during the request, in this window or another.
  vm.runInContext("state", context).activeChat = chatA;
  input.value = "Следующий ответ";
  local.setItem(draftA, input.value);
  beforeReceipt = () => { local.setItem(draftA, "Новый текст из другой вкладки"); };
  await run("sendMessage");
  assert.equal(requests[5].text, "Следующий ответ");
  assert.equal(input.value, "");
  assert.equal(local.getItem(draftA), "Новый текст из другой вкладки");
  console.log("Chat receipts, recovery and draft isolation: passed");
})().catch(err => { console.error(err); process.exitCode = 1; });
