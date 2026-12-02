"""The browser extension's files: the folder Chrome loads stays put and follows the installed version's files."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import types

import pytest

from interlatch.runtime import browser_extension

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(not NODE, reason="Node is needed to run the extension's scripts")

# a tab of claude.ai as overlay.js and capture.js see it: `store` is chrome.storage.local, `shown()` the page message
TAB = r'''
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const el = () => {
  const e = { style: { setProperty() {} }, kids: [], classList: { add() {}, remove() {} }, on: {},
    set textContent(v) { this.text = v; }, append(...k) { this.kids.push(...k); }, addEventListener(n, f) { this.on[n] = f; },
    remove() { page.kids = page.kids.filter((x) => x !== e); }, attachShadow: () => e };
  return e;
};
const page = el(), timers = [], store = { consented: true }, sent = [], listeners = [], win = {};
const STATE = { signedIn: true, dashboard: true };
const doc = { visibilityState: 'visible', cookie: '', createElement: el, documentElement: page, seen: [],
  addEventListener(n, f) { this.seen.push(f); }, removeEventListener() {} };
const text = (e) => [e.text, ...e.kids.map(text)].filter(Boolean).join(' | ');
const find = (e, label) => e.text === label ? e : e.kids.map((k) => find(k, label)).find(Boolean);
const chrome = {
  i18n: { getMessage: (k) => k },
  storage: { local: {
    get: async (k) => Object.fromEntries([k].flat().filter((n) => n in store).map((n) => [n, store[n]])),
    set: async (v) => { Object.assign(store, v); },
    remove: async (k) => { delete store[k]; },
  }, onChanged: { addListener: (f) => listeners.push(f) } },
  runtime: { sendMessage: async (m) => {
    if (m.type === 'reachable') return STATE.dashboard;
    if (m.type !== 'capture') return undefined;
    sent.push(m.conversation.uuid);
    if (sent.length === STATE.pauseAfter) store.paused = true;
    if (sent.length === STATE.leaveAfter) { STATE.lockBefore = 'lock:claude-ai' in store; win.pagehide(); STATE.lockAfter = 'lock:claude-ai' in store; }
    return { ok: true, result: 'new' };
  } },
};
const updated = new Date().toISOString();
const fetch = async (path) => {
  if (STATE.offline && path.includes('chat_conversations?')) {  // no answer
    STATE.offline--;
    if (STATE.leaveOnFetch) win.pagehide();
    throw new TypeError('Failed to fetch');
  }
  const json = path === '/api/organizations' ? [{ uuid: 'o' }]
    : path.includes('chat_conversations?') ? (path.includes('offset=0') ? [1, 2, 3, 4, 5].map((i) => ({ uuid: 'c' + i, updated_at: updated })) : [])
    : { uuid: path.split('?')[0].split('/').pop() };
  return { ok: path !== '/api/organizations' || STATE.signedIn, status: 403, json: async () => json };
};
const context = vm.createContext({ chrome, fetch, Date, Promise, console, Object, Number, String, Set, isNaN, Error,
  encodeURIComponent, decodeURIComponent, location: { hostname: 'claude.ai', pathname: '/' }, window: { addEventListener(n, f) { win[n] = f; } },
  CSSStyleSheet: class { replaceSync() {} }, matchMedia: () => ({ matches: true }), document: doc,
  setTimeout: (f, ms) => { timers.push([f, ms]); return timers.length; }, clearTimeout() {}, setInterval() {} });
const load = (name) => vm.runInContext(fs.readFileSync(process.argv[1] + '/' + name, 'utf8'), context);
const settle = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r)); };
const shown = async () => { await settle(); return text(page); };
const syncNow = async () => { // the sync a tab starts when it loads, with the short waits between chats run at once
  timers.find(([, ms]) => ms === 3000)[0]();
  for (let i = 0; i < 200 && store['sync:claude-ai']?.running !== null; i++) {
    for (const [f, ms] of timers.splice(0)) if (ms < 1000) f();
    await new Promise((r) => setImmediate(r));
  }
};
load('overlay.js');
'''


def in_a_tab(script):
    result = subprocess.run([NODE, "-e", TAB + f"(async () => {{ {script} }})().catch((e) => {{ console.error(e); process.exit(1); }});",
                             str(browser_extension.BUNDLED)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_folder_follows_the_bundled_files(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "manifest.json").write_text('{"version": "1.0.0"}')
    (bundled / "capture.js").write_text("one")
    monkeypatch.setattr(browser_extension, "BUNDLED", bundled)
    cfg = types.SimpleNamespace(home=tmp_path / "home")

    dst = browser_extension.folder(cfg)
    assert dst == cfg.home / "browser-extension" and (dst / "capture.js").read_text() == "one"
    (bundled / "capture.js").write_text("two")  # a newer Interlatch
    (bundled / "capture.js.map").write_text("")
    (dst / "old.js").write_text("gone in this version")
    browser_extension.folder(cfg)
    assert (dst / "capture.js").read_text() == "two" and (dst / "capture.js.map").exists() and not (dst / "old.js").exists()


def test_no_folder_without_an_extension(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_extension, "BUNDLED", tmp_path / "missing")
    assert browser_extension.folder(types.SimpleNamespace(home=tmp_path)) is None


def test_the_shipped_manifest():
    manifest = json.loads((browser_extension.BUNDLED / "manifest.json").read_text())
    assert manifest["manifest_version"] == 3
    # it reads only the four sites, and sends only to this computer's dashboard
    assert manifest["host_permissions"] == ["http://127.0.0.1/*"] and manifest["permissions"] == ["storage"]
    assert manifest["content_scripts"][0]["matches"] == ["https://claude.ai/*", "https://chatgpt.com/*", "https://hark.com/*", "https://muse.ai/*"]
    assert manifest["content_scripts"][0]["js"] == ["overlay.js", "capture.js"]  # capture.js calls the overlay
    assert manifest["content_scripts"][1] == {"matches": ["https://muse.ai/*"], "js": ["ask.js"], "run_at": "document_idle"}
    # the toolbar icon: a pause sign by default, and background.js puts the colour one on a tab of one of the sites
    assert set(manifest["action"]["default_icon"].values()).isdisjoint(manifest["icons"].values())
    background = (browser_extension.BUNDLED / "background.js").read_text(encoding="utf-8")
    icons = set(re.findall(r'"(icon[\w-]*\.png)"', background))
    assert icons == {*manifest["action"]["default_icon"].values(), "icon-16.png", "icon-32.png"}
    assert all((browser_extension.BUNDLED / f).is_file() for f in icons)
    for f in ("background.js", "overlay.js", "capture.js", "ask.js", "popup.html", "popup.js", "popup.css", "welcome.html", "welcome.js",
              "welcome.css", "plex-sans-400.woff2",
              "plex-sans-600.woff2", "plex-mono-400.woff2", f"_locales/{manifest['default_locale']}/messages.json",
              *manifest["icons"].values(), *manifest["action"]["default_icon"].values()):
        assert (browser_extension.BUNDLED / f).is_file(), f


def _messages(lang):
    return json.loads((browser_extension.BUNDLED / "_locales" / lang / "messages.json").read_text(encoding="utf-8"))


def test_both_languages_say_the_same_things():
    en, ja = _messages("en"), _messages("ja")
    assert en.keys() == ja.keys()
    subs = lambda m: sorted(re.findall(r"\$\d", m["message"]))  # noqa: E731
    assert not [k for k in en if subs(en[k]) != subs(ja[k])]
    for messages in (en, ja):  # the Chrome Web Store's limits
        assert len(messages["name"]["message"]) <= 75 and len(messages["description"]["message"]) <= 132


def test_every_word_the_extension_uses_has_a_message():
    root = browser_extension.BUNDLED
    used = set()
    for page in ("popup.html", "welcome.html"):
        used |= set(re.findall(r'data-i18n(?:-title|-label)?="(\w+)"', (root / page).read_text(encoding="utf-8")))
    for script in ("popup.js", "welcome.js", "background.js", "capture.js", "ask.js"):
        source = (root / script).read_text(encoding="utf-8")
        used |= set(re.findall(r'\bt\(\s*"(\w+)"', source))
        for pair in re.findall(r'\bt\([^"]*\?\s*"(\w+)"\s*:\s*"(\w+)"', source):
            used |= set(pair)
    popup = (root / "popup.js").read_text(encoding="utf-8")
    for table in re.findall(r"const (?:TITLES|DETAILS) = \{(.*?)\};", popup, re.S):
        used |= set(re.findall(r':\s*"(\w+)"', table))
    assert used >= {"stInstall", "stStopped", "stSaving", "siteSlowed", "siteNotYetOff", "errNotRunning", "ovSavedMany", "wlStart", "ovNoticePaused", "askHeader", "askLabel"}  # the search found them
    assert not used - _messages("en").keys()


@needs_node
def test_nothing_is_read_or_said_before_start_saving():
    in_a_tab("""
    delete store.consented;
    load('capture.js');
    await syncNow();
    assert.deepEqual(sent, []);
    assert.equal(await shown(), '');
    store.consented = true;
    listeners.forEach((f) => f({ consented: { newValue: true } }));
    assert.match(await shown(), /ovNoticeSaving/);
    assert.deepEqual(sent, ['c1']);  // that choice starts it, without a reload
""")


@needs_node
def test_the_notice_says_where_chats_go_and_can_pause():
    in_a_tab("""
    load('capture.js');
    assert.match(await shown(), /ovNoticeSaving \\| ovPause/);
    assert.ok(store['notice:claude-ai'] > 0);
    find(page, 'ovPause').on.click();
    const said = await shown();
    assert.equal(store.paused, true);
    assert.match(said, /ovNoticePaused \\| ovResume/);
    assert.doesNotMatch(said, /ovNoticeSaving/);
    find(page, 'ovResume').on.click();
    await settle();
    assert.equal(store.paused, false);
""")


@needs_node
@pytest.mark.parametrize("setup", [
    "store.paused = true;",
    "store.noOverlay = true;",
    "store['notice:claude-ai'] = Date.now() - 59 * 60e3;",  # shown within the hour
    "STATE.signedIn = false;",  # nothing is being saved, so it doesn't say so
    "STATE.dashboard = false;",
])
def test_the_notice_stays_away(setup):
    in_a_tab(f"""
    {setup}
    const before = store['notice:claude-ai'];
    load('capture.js');
    assert.equal(await shown(), '');
    assert.equal(store['notice:claude-ai'], before);  // an hour isn't used up saying nothing
""")


@needs_node
def test_the_notice_comes_back_after_an_hour():
    in_a_tab("""
    store['notice:claude-ai'] = Date.now() - 61 * 60e3;
    load('capture.js');
    assert.match(await shown(), /ovNoticeSaving/);
""")


@needs_node
def test_a_tab_loaded_in_the_background_says_it_when_you_look_at_it():
    in_a_tab("""
    doc.visibilityState = 'hidden';
    load('capture.js');
    assert.equal(await shown(), '');
    assert.equal(store['notice:claude-ai'], undefined);  // an hour isn't used up on a message nobody saw
    doc.visibilityState = 'visible';
    doc.seen.forEach((f) => f());
    assert.match(await shown(), /ovNoticeSaving/);
""")


@needs_node
def test_saved_chats_wait_behind_the_notice_but_a_failure_does_not():
    in_a_tab("""
    load('capture.js');
    await shown();
    const o = context.interlatchOverlay;
    o.say({ text: 'saved' });
    assert.doesNotMatch(await shown(), /saved/);
    find(page, '×').on.click();  // the notice is done
    assert.match(await shown(), /saved/);
    o.show({ text: 'notice', kind: 'notice', dismiss: 'x' });
    await settle();
    o.say({ text: 'broken', kind: 'bad', dismiss: 'x' });
    assert.match(await shown(), /broken/);
""")


# a sync from load to end, with every short wait run at once: the pauses between chats and a request's retries
SYNC = r"""
const waits = [];
const sync = async (start) => {
  start();
  let began = false;
  for (let i = 0; i < 400 && !(began && store['sync:claude-ai'].running === null); i++) {
    began ||= !!store['sync:claude-ai']?.running;
    for (const [f, ms] of timers.splice(0)) { if (ms < 10e3) { waits.push(ms); f(); } else later.push([f, ms]); }
    await new Promise((r) => setImmediate(r));
  }
  assert.equal(store['sync:claude-ai'].running, null, 'the sync ended');
  await settle();
  later.push(...timers.splice(0));  // set as it ended: the next sync
};
const later = [];
"""


@needs_node
def test_a_moment_without_a_connection_goes_unnoticed():
    in_a_tab(SYNC + """
    STATE.offline = 2;  // the list gets no answer twice, then answers
    load('capture.js');
    await sync(() => timers.splice(timers.findIndex(([, ms]) => ms === 3000), 1)[0][0]());
    assert.deepEqual(sent, ['c1', 'c2', 'c3', 'c4', 'c5']);
    assert.equal(store['sync:claude-ai'].error, null);
    const retries = waits.filter((ms) => !Number.isInteger(ms));  // the overlay waits whole seconds; a retry, with jitter
    assert.equal(retries.length, 2);
    assert.ok(retries[0] >= 1500 && retries[0] <= 2500 && retries[1] >= 4500 && retries[1] <= 7500, String(retries));
""")


@needs_node
def test_no_connection_for_longer_tries_again_in_a_minute_without_a_red_badge():
    in_a_tab(SYNC + """
    STATE.offline = 3;  // no answer to any of the three tries
    load('capture.js');
    await sync(() => timers.splice(timers.findIndex(([, ms]) => ms === 3000), 1)[0][0]());
    const st = store['sync:claude-ai'];
    assert.equal(st.error, 'errOffline');  // what happened, not the browser's "Failed to fetch"
    assert.ok(st.quiet);  // no red ! on every tab, and no message over the page
    assert.doesNotMatch(await shown(), /errOffline/);
    assert.deepEqual(sent, []);
    const again = later.find(([, ms]) => ms === 60e3);
    assert.ok(again, 'a sync a minute later');
    await sync(again[0]);
    assert.deepEqual(sent, ['c1', 'c2', 'c3', 'c4', 'c5']);
    assert.equal(store['sync:claude-ai'].error, null);
""")


@needs_node
def test_a_sync_cut_off_by_the_page_leaving_is_not_a_failure():
    in_a_tab(SYNC + """
    STATE.offline = 1;
    STATE.leaveOnFetch = true;  // the page is reloaded while the list is being read
    load('capture.js');
    await sync(() => timers.splice(timers.findIndex(([, ms]) => ms === 3000), 1)[0][0]());
    const st = store['sync:claude-ai'];
    assert.equal(st.error, null);
    assert.equal(st.since, undefined);  // the next page's sync still looks for everything
    assert.ok(!('lock:claude-ai' in store));
    assert.ok(waits.every(Number.isInteger), 'no retry from a page that is going');
    assert.ok(!later.some(([, ms]) => ms === 60e3));
""")


@needs_node
@pytest.mark.parametrize("age_min, syncs", [(1, False), (4, True)])
def test_a_lock_left_behind_holds_up_other_tabs_for_minutes_not_a_quarter_hour(age_min, syncs):
    in_a_tab(f"""
    store['lock:claude-ai'] = Date.now() - {age_min} * 60e3;
    load('capture.js');
    timers.find(([, ms]) => ms === 3000)[0]();
    for (let i = 0; i < 200; i++) {{
      for (const [f, ms] of timers.splice(0)) if (ms < 1000) f();
      await new Promise((r) => setImmediate(r));
    }}
    assert.equal(sent.length, {5 if syncs else 0});
""")


@needs_node
def test_a_tab_that_goes_away_during_a_sync_lets_go_of_the_lock():
    in_a_tab("""
    STATE.leaveAfter = 2;
    load('capture.js');
    await syncNow();
    assert.equal(STATE.lockBefore, true);
    assert.equal(STATE.lockAfter, false);
""")


@needs_node
def test_pausing_during_a_sync_stops_it_and_keeps_the_rest_for_later():
    in_a_tab("""
    STATE.pauseAfter = 2;
    load('capture.js');
    await syncNow();
    assert.deepEqual(sent, ['c1', 'c2']);
    assert.ok(store['sync:claude-ai'].lastRun);
    assert.equal(store['sync:claude-ai'].since, undefined);  // the next sync still looks for the chats not read
""")


@needs_node
@pytest.mark.parametrize("reason, before, opened, consented", [
    ("install", "{}", 1, "undefined"),  # asks first
    ("update", "{'sync:claude-ai': { captured: 3 }}", 0, "true"),  # someone already saving keeps going
    ("update", "{}", 0, "undefined"),  # loaded but never started: still asks
    ("update", "{consented: false}", 0, "false"),
])
def test_installing_asks_first_and_an_update_keeps_going(reason, before, opened, consented):
    script = f"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const store = {before}, tabs = [], installed = [];
const on = {{ addListener() {{}} }};
const chrome = {{
  i18n: {{ getMessage: (k) => k }},
  tabs: {{ create: async (t) => {{ tabs.push(t.url); }} }},
  storage: {{ onChanged: on, local: {{
    get: async (k) => Object.fromEntries([k].flat().filter((n) => n in store).map((n) => [n, store[n]])),
    set: async (v) => {{ Object.assign(store, v); }},
  }} }},
  action: {{ setBadgeBackgroundColor: async () => {{}}, setBadgeTextColor: async () => {{}}, setBadgeText: async () => {{}} }},
  runtime: {{ onStartup: on, onMessage: on, onInstalled: {{ addListener: (f) => installed.push(f) }} }},
}};
vm.runInNewContext(fs.readFileSync(process.argv[1] + '/background.js', 'utf8'), {{ chrome, Object, Number, String, Promise }});
(async () => {{
  await Promise.all(installed.map((f) => f({{ reason: '{reason}' }})));
  assert.equal(tabs.length, {opened});
  if (tabs.length) assert.equal(tabs[0], 'welcome.html');
  assert.equal(store.consented, {consented});
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    result = subprocess.run([NODE, "-e", script, str(browser_extension.BUNDLED)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


@needs_node
def test_a_prerendered_page_asks_for_its_icon_when_it_is_shown():
    in_a_tab("""
    let lit = 0, shownNow;
    const send = chrome.runtime.sendMessage, listen = doc.addEventListener;
    chrome.runtime.sendMessage = async (m) => { if (m.type === 'site') lit++; return send(m); };
    doc.addEventListener = function (n, f) { if (n === 'prerenderingchange') shownNow = f; return listen.call(this, n, f); };
    doc.prerendering = true;
    load('capture.js');
    await settle();
    listeners.forEach((f) => f({ 'sync:claude-ai': { newValue: {} } }));
    assert.equal(lit, 0);  // the tab is still showing another page: its icon isn't this page's to set
    doc.prerendering = false;
    shownNow();  // showing the page cleared the tab's icon, and this script doesn't run again
    assert.equal(lit, 1);
""")


@needs_node
def test_a_slow_dashboard_does_not_hold_up_the_icon():
    script = """
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const store = { consented: true, 'sync:claude-ai': { lastRun: 1 } }, icons = [], badges = [], heard = [];
let answer;
const on = { addListener() {} };
const chrome = {
  i18n: { getMessage: (k) => k },
  storage: { onChanged: on, local: {
    get: async (k) => Object.fromEntries([k].flat().filter((n) => n in store).map((n) => [n, store[n]])),
    set: async (v) => { Object.assign(store, v); },
  } },
  action: { setIcon: async (o) => { icons.push(o); }, setBadgeBackgroundColor: async () => {}, setBadgeTextColor: async () => {},
            setBadgeText: async (o) => { badges.push(o.text); } },
  runtime: { onStartup: on, onInstalled: on, onMessage: { addListener: (f) => heard.push(f) } },
};
const fetch = () => new Promise((r) => { answer = r; });
vm.runInNewContext(fs.readFileSync(process.argv[1] + '/background.js', 'utf8'),
                   { chrome, fetch, AbortSignal: { timeout() {} }, Object, Number, String, Promise });
const settle = async () => { for (let i = 0; i < 30; i++) await new Promise((r) => setImmediate(r)); };
(async () => {
  heard[0]({ type: 'site' }, { tab: { id: 7 } });
  await settle();
  assert.equal(icons.length, 1);  // the dashboard hasn't answered yet
  assert.equal(icons[0].tabId, 7);
  assert.equal(icons[0].path[16], 'icon-16.png');
  assert.deepEqual(badges, []);  // the check mark is what waits for it
  answer({ ok: true, json: async () => ({ viewer: { here: true } }) });
  await settle();
  assert.deepEqual(badges, ['✓']);
})().catch((e) => { console.error(e); process.exit(1); });
"""
    result = subprocess.run([NODE, "-e", script, str(browser_extension.BUNDLED)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


# background.js as a tab's message reaches it, with the dashboard's /api/search answering `found`
ASK = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const store = {}, heard = [], asked = [];
const on = { addListener() {} };
const chrome = {
  i18n: { getMessage: (k, subs) => [k, ...(subs || [])].join(' ') },
  storage: { onChanged: on, local: {
    get: async (k) => Object.fromEntries([k].flat().filter((n) => n in store).map((n) => [n, store[n]])),
    set: async (v) => { Object.assign(store, v); },
  } },
  runtime: { onStartup: on, onInstalled: on, onMessage: { addListener: (f) => heard.push(f) } },
};
const found = { sessions: [{ title: 'Release «0.29.17»', project_name: 'interlatch', started_at: '2026-11-30T10:00:00Z',
                             summary: '…ran the «release» workflow\n and   upgraded…' }],
                knowledge: [{ kind: 'fix', title: 'Retry «uv» upgrade', project_name: 'interlatch', body: 'x'.repeat(2000), source: 'analysis' },
                            { kind: 'fact', title: "A teammate's lesson", body: 'theirs', source: 'team' }] };
const fetch = async (url, opts) => { asked.push([url, opts.headers]); return { ok: true, json: async () => found }; };
vm.runInNewContext(fs.readFileSync(process.argv[1] + '/background.js', 'utf8'),
                   { chrome, fetch, URL, encodeURIComponent, AbortSignal: { timeout() {} }, Object, Number, String, Promise });
const ask = (q, url) => new Promise((reply) => { heard[0]({ type: 'ask', q }, { tab: { id: 1, url }, url }, reply); })
  .then((r) => JSON.parse(JSON.stringify(r)));  // background.js's objects are another realm's: deepEqual needs plain ones
(async () => {
  %s
})().catch((e) => { console.error(e); process.exit(1); });
"""


def _run_ask(script):
    result = subprocess.run([NODE, "-e", ASK % script, str(browser_extension.BUNDLED)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


@needs_node
def test_ask_answers_nothing_until_it_is_turned_on():
    _run_ask("""
  assert.deepEqual(await ask('release', 'https://muse.ai/chat'), { ok: false, off: true });
  store.ask = false;
  assert.deepEqual(await ask('release', 'https://muse.ai/chat'), { ok: false, off: true });
  assert.equal(asked.length, 0);  // the dashboard was never asked
""")


@needs_node
@pytest.mark.parametrize("url", ["https://claude.ai/new", "https://chatgpt.com/", "https://evil.example/muse.ai", "https://muse.ai.evil.example/",
                                 "not a url", ""])
def test_ask_answers_only_a_muse_tab(url):
    _run_ask(f"""
  store.ask = true;
  assert.deepEqual(await ask('release', {json.dumps(url)}), {{ ok: false, off: true }});
  assert.equal(asked.length, 0);
""")


@needs_node
def test_ask_hands_back_lessons_and_sessions_without_teammates_lessons():
    _run_ask("""
  store.ask = true;
  store.port = 4242;
  const res = await ask('  release steps ', 'https://muse.ai/chat/abc');
  assert.equal(asked.length, 1);
  assert.equal(asked[0][0], 'http://127.0.0.1:4242/api/search?q=release%20steps');
  assert.equal(asked[0][1]['X-Interlatch'], '1');
  assert.ok(res.ok);
  assert.deepEqual(res.items.map((it) => it.title), ['Retry uv upgrade', 'Release 0.29.17']);  // no « », no teammate's lesson
  assert.equal(res.items[0].text.length, 1501);  // cut, with an ellipsis
  assert.ok(res.items[0].text.endsWith('…'));
  assert.deepEqual(res.items[1], { kind: 'session', title: 'Release 0.29.17', project: 'interlatch', date: '2026-11-30',
                                   text: 'ran the release workflow and upgraded' });
""")


@needs_node
def test_ask_says_when_the_dashboard_is_not_running():
    _run_ask("""
  store.ask = true;
  heard.length = 0;
  vm.runInNewContext(fs.readFileSync(process.argv[1] + '/background.js', 'utf8'), { chrome, URL, encodeURIComponent,
    fetch: async () => { throw new TypeError('Failed to fetch'); }, AbortSignal: { timeout() {} }, Object, Number, String, Promise });
  const res = await ask('release', 'https://muse.ai/');
  assert.equal(res.ok, false);
  assert.equal(res.error, 'errNotRunning http://127.0.0.1:11524');
""")


@needs_node
def test_what_insert_puts_in_the_chat():
    script = r"""
const fs = require('node:fs'), vm = require('node:vm'), assert = require('node:assert/strict');
const doc = { addEventListener() {}, querySelectorAll: () => [] };
const chrome = { i18n: { getMessage: (k, subs) => [k, ...(subs || [])].join(' ') },
  storage: { local: { get: async () => ({}) }, onChanged: { addListener() {} } } };
const ctx = vm.createContext({ chrome, document: doc, Element: class {}, Number, String, Promise });
vm.runInContext(fs.readFileSync(process.argv[1] + '/ask.js', 'utf8'), ctx);
const { compose } = ctx.interlatchAsk;
assert.equal(compose([{ kind: 'fix', title: 'Retry uv upgrade', project: 'interlatch', text: 'It can fail once.\nRun it again.' },
                      { kind: 'session', title: 'Release', project: 'interlatch', date: '2026-11-30', text: 'ran the workflow' }]),
  'askHeader\n\n— Retry uv upgrade (interlatch · fix)\nIt can fail once.\nRun it again.\n\n'
  + '— Release (interlatch · askSession 2026-11-30)\nran the workflow\n\n');
const long = compose(Array.from({ length: 20 }, (_, i) => ({ kind: 'fact', title: 'T' + i, text: 'y'.repeat(1500) })));
assert.ok(long.length <= 12003 && long.endsWith('…\n\n'));  // a chat box, not a document
"""
    result = subprocess.run([NODE, "-e", script, str(browser_extension.BUNDLED)], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
