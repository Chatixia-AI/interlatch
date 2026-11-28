"""Muse: the chats the browser extension saves from muse.ai's own cache (sources/muse.py, capture.js)."""

from __future__ import annotations

import copy
import gzip
import json
import subprocess

import pytest

from interlatch.ingestion.chat_import import ExportError, capture, import_status
from interlatch.runtime import browser_extension
from interlatch.sources.muse import merge, parse_conversation
from interlatch.storage.sqlite import connect as db_connect

from test_browser_extension import NODE, needs_node

DAY_ID = "muse-main_2026-11-28"


def _msg(i, role, content, minute, **kw):
    return {"id": f"m{i}", "role": role, "content": content, "createdAt": f"2026-11-28T01:{minute:02d}:00.000Z",
            "source": "runtime", "replyToMessageId": None, "images": 0, "files": 0, "widgets": [], **kw}


BROWSER = {"widgetId": "w1", "kind": "browser_task", "title": "Browser", "displayText": "Checking the order",
           "data": {"browserTask": {"activity_title": "Checking the Amazon order", "display_status": "Failed", "status": "Failed",
                                    "terminal_reason": "The page asked for a sign-in", "step_count": 7, "updated_at_ms": 1795830000000}}}
BUILT = {"widgetId": "w2", "kind": "space_build_completed", "title": "Chatixia icon", "displayText": "Built Chatixia icon",
         "data": {"spaceBuildCompleted": {"construction_status": "succeeded", "display_name": "Chatixia icon", "name": "chatixia-icon"}}}
BUTTONS = {"widgetId": "w3", "kind": "option", "displayText": "Send it as-is?", "data": {"options": ["Yes", "No"]}}

DAY = {
    "muse": 1, "id": DAY_ID, "day": "2026-11-28", "updated": 1795830000000,
    "chat": {"id": "main", "kind": "main", "title": None, "channel": None},
    "messages": [
        _msg(1, "user", "Where is my Amazon package?", 0, images=1),
        _msg(2, "assistant", "Let me look.", 1, widgets=[BROWSER]),
        _msg(3, "assistant", "I made you an icon.", 2, widgets=[BUILT, BUTTONS]),
    ],
}


def test_a_day_of_the_main_chat():
    ps = parse_conversation(copy.deepcopy(DAY))
    assert ps.id == DAY_ID and ps.project_path == "muse.ai" and ps.entrypoint == "muse" and ps.custom_title is None
    assert ps.n_prompts == 1 and ps.first_prompt == "Where is my Amazon package?\n\n[1 image]" and ps.n_images == 1
    calls = {c.tool_use_id: c for c in ps.tool_calls}
    assert set(calls) == {"w1", "w2"}  # the option buttons are no work
    assert calls["w1"].name == "browser" and calls["w1"].is_error and calls["w2"].name == "build_space" and not calls["w2"].is_error
    result = next(e.text for e in ps.events if e.kind == "tool_result" and e.tool_use_id == "w1")
    assert result == "Failed\nThe page asked for a sign-in\n7 steps"
    assert ps.started_at == "2026-11-28T01:00:00.000Z"


def test_a_side_chat_is_titled():
    day = {**copy.deepcopy(DAY), "id": "muse-7fe157eb_2026-11-28",
           "chat": {"id": "7fe157eb", "kind": "side", "title": "Check Amazon package status", "channel": None}}
    ps = parse_conversation(day)
    assert ps.custom_title == "Check Amazon package status · 2026-11-28" and ps.project_path == "muse.ai"


def test_merge_keeps_what_the_cache_dropped():
    old = copy.deepcopy(DAY)
    new = {**copy.deepcopy(DAY), "updated": 1795830900000,
           "messages": [{**_msg(3, "assistant", "I made you an icon (edited).", 2)}, _msg(4, "user", "Thanks", 5)]}
    got = merge(old, new)
    assert [m["id"] for m in got["messages"]] == ["m1", "m2", "m3", "m4"]
    assert got["messages"][2]["content"] == "I made you an icon (edited)." and got["updated"] == 1795830900000
    assert merge(None, new) is new and merge({**old, "id": "muse-main_2026-11-27"}, new) is new


def test_capture_adds_each_window_to_the_saved_day(env):
    cfg = env["cfg"]
    conn = db_connect(cfg.db_path)
    first = copy.deepcopy(DAY)
    assert capture(cfg, conn, "muse", first) == {"id": DAY_ID, "result": "new"}
    row = conn.execute("SELECT agent, source, n_prompts, analysis_status FROM sessions WHERE id = ?", (DAY_ID,)).fetchone()
    assert tuple(row) == ("muse", "muse-capture", 1, "skipped")
    # the page's cache moved on: the first message has dropped out of its window, a new one came in
    later = {**copy.deepcopy(DAY), "updated": 1795830900000, "messages": [*copy.deepcopy(DAY["messages"][1:]), _msg(4, "user", "Thanks", 5)]}
    assert capture(cfg, conn, "muse", later)["result"] == "updated"
    assert conn.execute("SELECT n_prompts FROM sessions WHERE id = ?", (DAY_ID,)).fetchone()[0] == 2  # m1 kept, m4 added
    archived = cfg.archive_dir / "muse" / "captured" / DAY_ID / "conversations.json.gz"
    assert [m["id"] for m in json.loads(gzip.decompress(archived.read_bytes()))[0]["messages"]] == ["m1", "m2", "m3", "m4"]
    assert capture(cfg, conn, "muse", copy.deepcopy(later))["result"] == "unchanged"
    status = import_status(conn)["muse"]
    assert status["sessions"] == 1 and status["exportable"] is False


def test_capture_refuses_what_is_not_a_muse_day(env):
    cfg = env["cfg"]
    conn = db_connect(cfg.db_path)
    for key, conv in (("muse", {**DAY, "id": "../escape"}), ("muse", {**DAY, "id": "main_2026-11-28"}),
                      ("muse", {**DAY, "muse": None}), ("hark", DAY)):
        with pytest.raises(ExportError):
            capture(cfg, conn, key, copy.deepcopy(conv))
    assert not (cfg.archive_dir / "muse").exists()


# ------------------------------------------------------------------ capture.js on muse.ai
MUSE_TAB = r'''
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const DAY = 86400e3, now = Date.now();
// synced an hour ago: since then the main chat got new messages and a side chat was opened for the first time
const store = { consented: true, 'sync:muse': { since: now - 3600e3, seen: {} } }, sent = [], timers = [];
const iso = (ms) => new Date(ms).toISOString();
const m = (id, role, at, extra = {}) => ({ id, messageId: id, role, content: 'text ' + id, createdAt: iso(at), source: 'runtime',
  isTextStreaming: false, images: [{ url: 'https://img' }], files: [], channelSender: { phone: '+81 90' }, analytics: { secret: 1 }, ...extra });
// the page's cache: the main chat (today and yesterday, one message still streaming) and a side chat, with its title in the list
const CACHE = {
  'main-transcripts': [{ cacheKey: 'uid\u0000wss://vm', messagesById: {
    a: m('a', 'user', now - 60e3), b: m('b', 'assistant', now - 30e3, { widgets: [{ widgetId: 'w1', kind: 'browser_task', title: 'Browser',
      displayText: 'Checking', data: { browserTask: { status: 'Failed', step_count: 3, updated_at_ms: now - 20e3, live_view_url: 'https://live' } } }] }),
    c: m('c', 'assistant', now - 10e3, { isTextStreaming: true }),
    d: m('d', 'user', now - DAY), old: m('old', 'user', now - 40 * DAY) } }],
  'side-transcripts': [{ sessionId: '7fe157eb-f28b', cachedAtMs: now - 5e3, messagesById: { s1: m('s1', 'user', now - 5e3) } },
    { sessionId: '9118e806-7880', cachedAtMs: now - 60e3, messagesById: { w1: m('w1', 'user', now - 2 * DAY) } }, // opened just now, old messages
    { sessionId: 'aaaa1111-2222', cachedAtMs: now - 5 * 3600e3, messagesById: { o1: m('o1', 'user', now - 2 * DAY) } }, // stored before the last sync
    { sessionId: '../bad', messagesById: { x: m('x', 'user', now) } }],
  'side-chat-lists': [{ sessions: [{ session_id: '7fe157eb-f28b', title: 'Check package', channel: null }, { session_id: '9118e806-7880', title: 'WhatsApp', channel: 'whatsapp' }] }],
};
const request = (result) => { const r = {}; setImmediate(() => { r.result = result; r.onsuccess && r.onsuccess(); }); return r; };
const db = { objectStoreNames: { contains: (n) => n in CACHE }, close() {},
  transaction: (n) => ({ objectStore: () => ({ getAll: () => request(CACHE[n]) }) }) };
const indexedDB = { databases: async () => [{ name: 'hatch-chat-cache' }], open: () => request(db) };
const chrome = {
  i18n: { getMessage: (k) => k },
  storage: { local: {
    get: async (k) => Object.fromEntries([k].flat().filter((n) => n in store).map((n) => [n, store[n]])),
    set: async (v) => { Object.assign(store, v); }, remove: async (k) => { delete store[k]; },
  }, onChanged: { addListener() {} } },
  runtime: { sendMessage: async (msg) => {
    if (msg.type === 'reachable') return true;
    if (msg.type !== 'capture') return undefined;
    sent.push(msg);
    return { ok: true, result: 'new' };
  } },
};
const doc = { visibilityState: 'hidden', cookie: '', addEventListener() {}, removeEventListener() {}, documentElement: {} };
const context = vm.createContext({ chrome, indexedDB, fetch: async () => { throw new Error('muse reads no endpoint'); }, Date, Promise,
  console, Object, Number, String, Set, Map, Math, Array, isNaN, Error, encodeURIComponent, decodeURIComponent,
  location: { hostname: 'muse.ai', pathname: '/' }, window: { addEventListener() {} },
  interlatchOverlay: { say() {}, clear() {}, show() {} }, document: doc,
  setTimeout: (f, ms) => { timers.push([f, ms]); return timers.length; }, clearTimeout() {}, setInterval() {} });
vm.runInContext(fs.readFileSync(process.argv[1] + '/capture.js', 'utf8'), context);
(async () => {
  timers.find(([, ms]) => ms === 3000)[0]();
  for (let i = 0; i < 300 && store['sync:muse']?.running !== null; i++) {
    for (const [f, ms] of timers.splice(0)) if (ms < 1000) f();
    await new Promise((r) => setImmediate(r));
  }
  const pad = (n) => String(n).padStart(2, '0');
  const dayOf = (ms) => { const d = new Date(ms); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
  const got = JSON.parse(JSON.stringify(sent));
  assert.equal(store['sync:muse'].error, null);
  const ids = got.map((x) => x.conversation.id);
  // the main chat's yesterday came before the last sync and the main chat wasn't stored again: not sent again; the
  // side chat opened since the last sync is sent, though its messages are older; one stored before it is not
  assert.deepEqual(new Set(ids), new Set([`muse-main_${dayOf(now)}`, `muse-7fe157eb-f28b_${dayOf(now)}`, `muse-9118e806-7880_${dayOf(now - 2 * DAY)}`]));
  assert.equal(got.find((x) => x.conversation.id.startsWith('muse-9118e806')).conversation.chat.channel, 'whatsapp');
  const today = got.find((x) => x.conversation.id === `muse-main_${dayOf(now)}`).conversation;
  assert.deepEqual(today.messages.map((x) => x.id), ['a', 'b']); // not c, still streaming
  assert.equal(today.messages[0].images, 1);
  assert.equal(today.messages[1].widgets[0].data.browserTask.status, 'Failed');
  const side = got.find((x) => x.conversation.chat.kind === 'side').conversation;
  assert.equal(side.chat.title, 'Check package');
  const json = JSON.stringify(sent);
  for (const leak of ['https://img', '+81 90', 'analytics', 'live_view_url', 'https://live', 'cacheKey', 'wss://vm', '../bad']) {
    assert.ok(!json.includes(leak), leak);
  }
})().catch((e) => { console.error(e); process.exit(1); });
'''


@needs_node
def test_capture_js_reads_the_muse_cache_one_day_at_a_time_and_nothing_else():
    result = subprocess.run([NODE, "-e", MUSE_TAB, str(browser_extension.BUNDLED)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
