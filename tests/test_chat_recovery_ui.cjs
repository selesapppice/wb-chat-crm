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
const script = fs.readFileSync(path.join(assets, "app.js"), "utf8")
  .replace(/\nstart\(\);\s*$/, "\n");
vm.runInContext(script, context);
vm.runInContext(`
  state.accounts = [{id:"test-cabinet",can_send_messages:true}];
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
})().catch(err => { console.error(err); process.exitCode = 1; });
