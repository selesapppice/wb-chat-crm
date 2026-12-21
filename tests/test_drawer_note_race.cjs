/* Exercise the actual quick and drawer note editors without a browser or network. */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const fields = Object.fromEntries(["internalNoteText", "quickNoteText", "saveQuickNote",
  "saveInternalNote", "quickNoteState", "internalNoteState"].map(id => ["#" + id, {value: ""}]));
const pending = [];
const storage = () => {
  const values = new Map();
  return {getItem: k => values.get(k) ?? null, setItem: (k, v) => values.set(k, String(v)),
          removeItem: k => values.delete(k)};
};
const context = vm.createContext({
  document: {documentElement: {dataset: {crmUserScope: "user-1"}},
             querySelector: s => fields[s], querySelectorAll: () => []},
  window: {localStorage: storage(), sessionStorage: storage()},
  URLSearchParams, setTimeout, clearTimeout,
  mockApi: (url, options) => new Promise((resolve, reject) => pending.push({url, options, resolve, reject})),
});
context.location = context.window.location = {search: ""};
const run = code => vm.runInContext(code, context);
const assets = path.join(__dirname, "..", "app", "static");
run(fs.readFileSync(path.join(assets, "cabinet-picker.js"), "utf8"));
context.WbCabinetPicker = context.window.WbCabinetPicker;
run(fs.readFileSync(path.join(assets, "app.js"), "utf8").replace(/\nstart\(\);\s*$/, "\n"));
run("api = mockApi; chatFactsChanged = () => {}; toast = () => {}; formatTime = () => 'now';");
const open = (account, id = 1) => {
  context.chat = {id, account_id: account, wb_chat_id: String(id)};
  return run("state.activeChat = chat; loadInternalNote(chat)");
};
const get = (account, text, id = 1) => {
  const read = pending.shift();
  assert.equal(read.url, "/api/chats/" + id + "/note?account_id=" + account);
  read.resolve({chat_id: id, account_id: account, text});
};
const check = (text, disabled, saving = false) => {
  for (const selector of ["#quickNoteText", "#internalNoteText"]) {
    assert.equal(fields[selector].value, text);
    assert.equal(fields[selector].disabled, disabled);
  }
  for (const selector of ["#saveQuickNote", "#saveInternalNote"]) {
    assert.equal(fields[selector].disabled, disabled || saving);
  }
};
const edit = (text, field = "#quickNoteText") => {
  fields[field].value = text;
  run('editInternalNote($(' + JSON.stringify(field) + '))');
};
(async () => {
  let a = open("a");
  get("a", "private A");
  await a;
  check("private A", false);
  let b = open("b");
  check("", true);
  await run("saveInternalNote(true)");
  assert.equal(pending.length, 1);
  pending.shift().reject(new Error("offline"));
  await b;
  check("", true);
  b = open("b");
  const old = pending.shift();
  a = open("a", 2);
  const late = pending.shift();
  let current = open("b");
  get("b", "current B");
  await current;
  old.resolve({account_id: "b", chat_id: 1, text: "stale B"});
  late.reject(new Error("A failure"));
  await Promise.all([a, b]);
  check("current B", false);
  assert(!fields["#quickNoteState"].textContent.includes("A failure"));

  edit("version one");
  const saving = run("saveInternalNote(false)");
  check("version one", false, true);
  edit("version two", "#internalNoteText");
  await run("saveInternalNote(true)");
  assert.equal(pending.length, 1);
  const put = pending.shift();
  assert.equal(put.url, "/api/chats/1/note");
  assert.equal(put.options.method, "PUT");
  assert.deepEqual(JSON.parse(put.options.body), {account_id: "b", text: "version one"});
  put.resolve({ok: true, account_id: "b", chat_id: 1});
  await saving;
  check("version two", false);
  assert.equal(run("state.noteDrafts.get('b:1')"), "version two");

  const retry = run("saveInternalNote(true)");
  const duringSwitch = pending.shift();
  a = open("a");
  get("a", "private A");
  await a;
  check("private A", false);
  await open("b");
  check("version two", true);
  assert.equal(pending.length, 0);
  duringSwitch.resolve({ok: true, account_id: "b", chat_id: 1});
  await retry;
  check("version two", false);
  assert(!run("state.noteDrafts.has('b:1')"));

  edit("");
  const clearing = run("saveInternalNote()");
  const failedSave = pending.shift();
  a = open("a");
  get("a", "private A");
  await a;
  failedSave.reject(new Error("B failure"));
  await clearing;
  check("private A", false);
  assert(!fields["#internalNoteState"].textContent.includes("B failure"));
  b = open("b");
  get("b", "version two");
  await b;
  check("", false);
  assert.equal(run("state.noteDrafts.get('b:1')"), "");
  run("resetInternalNote()");
  check("", true);
  assert.equal(pending.length, 0);
  console.log("Drawer note isolation and concurrent edits: passed");
})().catch(error => { console.error(error); process.exitCode = 1; });
