/* Interlatch: Ask Interlatch, on muse.ai. A small button at the bottom right opens a panel: you search your Interlatch
archive (lessons and sessions, through the service worker, which asks the dashboard on this computer), tick what Muse
should know, and Insert puts it into the chat box as text, where you can still change or delete it before sending.
Nothing reaches the page until you click Insert, and only what you ticked; the page's own scripts can't ask. Off until
you turn it on in the popup. The panel lives in a closed shadow root, like overlay.js. */
"use strict";

globalThis.interlatchAsk = (() => {
  const t = (key, ...subs) => chrome.i18n.getMessage(key, subs.map(String));
  const MAX = 12000; // characters Insert puts in at most: a chat box, not a document
  const CSS = `
    :host { all: initial; }
    .root { --panel: #0d2a4d; --bg: #081a31; --rule: #1d4575; --rule2: #5d86b6; --ink: #e8f2ff; --dim: #8eb1d8; --faint: #7a9cc4;
      --gold: #ffb45e; --bad: #ff9b9b;
      font: 13px/1.45 system-ui, -apple-system, "Hiragino Sans", "Yu Gothic UI", sans-serif; color: var(--ink); }
    .root.light { --panel: #ffffff; --bg: #f4f7fb; --rule: #cfdbea; --rule2: #8ba6c8; --ink: #0b1f38; --dim: #3d5878; --faint: #566f8c;
      --gold: #975708; --bad: #b42323; }
    [hidden] { display: none !important; }
    button { font: inherit; color: var(--ink); background: var(--panel); border: 1px solid var(--rule2); border-radius: 6px;
      padding: 4px 10px; cursor: pointer; }
    button:hover:not(:disabled) { border-color: var(--ink); }
    button:disabled { opacity: .55; cursor: default; }
    button.primary { font-weight: 600; color: #0b1f38; background: #ffb45e; border-color: #ffb45e; }
    :is(button, input, label):focus-visible { outline: 2px solid var(--gold); outline-offset: 1px; }
    .open { display: flex; align-items: center; gap: 6px; padding: 6px 12px; border-radius: 999px; background: var(--panel);
      box-shadow: 0 6px 20px rgba(0, 0, 0, .28); }
    .open::before { content: ""; width: 8px; height: 8px; border-radius: 50%; background: var(--gold); }
    .panel { display: flex; flex-direction: column; gap: 8px; width: min(400px, calc(100vw - 32px)); max-height: min(560px, calc(100vh - 32px));
      padding: 12px; background: var(--panel); border: 1px solid var(--rule2); border-radius: 10px;
      box-shadow: 0 10px 30px rgba(0, 0, 0, .35); box-sizing: border-box; }
    .head { display: flex; align-items: center; gap: 8px; }
    .head b { flex: 1; font-size: 14px; font-weight: 600; }
    .head button { padding: 0 6px; color: var(--dim); background: none; border: 0; font-size: 16px; }
    form { display: flex; gap: 6px; }
    input[type=search] { flex: 1; min-width: 0; font: inherit; color: var(--ink); background: var(--bg); border: 1px solid var(--rule2);
      border-radius: 6px; padding: 4px 8px; }
    .line { margin: 0; color: var(--faint); font-size: 12px; }
    .line.bad { color: var(--bad); }
    ul { list-style: none; margin: 0; padding: 0; overflow-y: auto; display: grid; gap: 6px; }
    li label { display: grid; grid-template-columns: auto 1fr; gap: 2px 8px; padding: 7px 8px; background: var(--bg);
      border: 1px solid var(--rule); border-radius: 6px; cursor: pointer; }
    li input { grid-row: span 3; margin: 2px 0 0; accent-color: var(--gold); }
    .title { font-weight: 600; overflow-wrap: anywhere; }
    .meta { color: var(--faint); font-size: 11.5px; }
    .text { color: var(--dim); font-size: 12px; overflow-wrap: anywhere; white-space: pre-wrap;
      display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }
    .foot { display: flex; align-items: center; justify-content: flex-end; gap: 6px; }
    .foot .line { flex: 1; }`;

  let host = null, root = null, ui = null, items = [], composer = null, busy = false;

  /* Where the chat's text goes: the box you last typed in, or else the page's last visible one. */
  const editable = (node) => node instanceof Element && !host?.contains(node) && (node.matches("textarea, input[type=text], input:not([type])")
    || node.isContentEditable);
  const visible = (node) => node.isConnected && node.getClientRects().length > 0;
  document.addEventListener("focusin", (e) => {
    const node = e.composedPath?.()[0] || e.target;
    if (editable(node)) composer = node.closest("[contenteditable=''], [contenteditable='true']") || node;
  }, true);
  // where the caret was in a rich box: focusing it again puts the caret at its start, and the panel took the selection
  let caret = null;
  document.addEventListener("selectionchange", () => {
    const sel = getSelection();
    if (sel.rangeCount && composer?.isContentEditable && composer.contains(sel.anchorNode)) caret = sel.getRangeAt(0).cloneRange();
  });
  function chatBox() {
    if (composer && visible(composer)) return composer;
    const boxes = [...document.querySelectorAll("textarea, [contenteditable=''], [contenteditable='true']")].filter((n) => editable(n) && visible(n));
    return boxes.at(-1) || null;
  }

  /* What Insert puts in: one block, so Muse sees where it came from and you can see what it is. */
  function compose(picked) {
    const parts = picked.map((it) => {
      const where = [it.project, it.kind === "session" ? `${t("askSession")}${it.date ? ` ${it.date}` : ""}` : it.kind].filter(Boolean).join(" · ");
      return [`— ${it.title}${where ? ` (${where})` : ""}`, it.text].filter(Boolean).join("\n");
    });
    let text = `${t("askHeader")}\n\n${parts.join("\n\n")}`;
    if (text.length > MAX) text = `${text.slice(0, MAX).trimEnd()}…`;
    return `${text}\n\n`;
  }

  /* Rich chat boxes (Lexical, ProseMirror) keep their own model of the text: a paste they handle themselves goes in whole,
  with its lines. A plain text box, or one that ignores the paste, takes it as typing. */
  function insert(box, text) {
    const before = box.value ?? box.textContent;
    box.focus();
    if (box.isContentEditable) {
      const sel = getSelection();
      let range = caret && box.contains(caret.startContainer) ? caret : null;
      if (!range) { // never typed in: at its end
        range = document.createRange();
        range.selectNodeContents(box);
        range.collapse(false);
      }
      sel.removeAllRanges();
      sel.addRange(range);
      const data = new DataTransfer();
      data.setData("text/plain", text);
      const paste = new ClipboardEvent("paste", { clipboardData: data, bubbles: true, cancelable: true });
      if (!box.dispatchEvent(paste)) return true; // the editor took it (it may draw the text a moment later)
    }
    document.execCommand("insertText", false, text);
    if ((box.value ?? box.textContent) !== before) return true;
    if ("value" in box) { // execCommand didn't take: put it in, and tell the page the way typing does
      box.setRangeText(text, box.selectionStart ?? box.value.length, box.selectionEnd ?? box.value.length, "end");
      box.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: "insertText", data: text }));
      return box.value !== before;
    }
    return false;
  }

  function el(tag, attrs = {}, text = "") {
    const node = Object.assign(document.createElement(tag), attrs);
    if (text) node.textContent = text;
    return node;
  }

  function say(text, bad = false) {
    ui.line.textContent = text;
    ui.line.classList.toggle("bad", bad);
    ui.line.hidden = !text;
  }

  function picked() {
    return [...ui.list.querySelectorAll("input:checked")].map((box) => items[Number(box.value)]);
  }

  function update() {
    const n = picked().length;
    ui.insert.disabled = ui.copy.disabled = !n;
    ui.count.textContent = n ? t("askPicked", n) : "";
  }

  function show(found) {
    items = found;
    ui.list.replaceChildren(...found.map((it, i) => {
      const box = el("input", { type: "checkbox", value: String(i) });
      const meta = [it.kind === "session" ? t("askSession") : it.kind, it.project, it.date].filter(Boolean).join(" · ");
      const label = el("label");
      label.append(box, el("span", { className: "title" }, it.title || "—"), el("span", { className: "meta" }, meta),
        el("span", { className: "text" }, it.text));
      const li = el("li");
      li.append(label);
      return li;
    }));
    update();
  }

  async function search(q) {
    if (busy || !q.trim()) return;
    busy = true;
    ui.go.disabled = true;
    say(t("askSearching"));
    const res = await chrome.runtime.sendMessage({ type: "ask", q }).catch(() => null);
    busy = false;
    if (!ui) return; // turned off while it searched
    ui.go.disabled = false;
    if (!res?.ok) {
      show([]);
      return say(res?.off ? t("askOff") : res?.error || t("askFailed"), true);
    }
    show(res.items);
    say(res.items.length ? t("askFound", res.items.length) : t("askNothing"));
  }

  async function copy() {
    await navigator.clipboard.writeText(compose(picked())).then(() => say(t("askCopied")), () => say(t("askFailed"), true));
  }

  function put() {
    const box = chatBox();
    const text = compose(picked());
    if (box && insert(box, text)) {
      close();
      return;
    }
    navigator.clipboard.writeText(text).then(() => say(t("askNoBox")), () => say(t("askFailed"), true));
  }

  function build() {
    const panel = el("div", { className: "panel", role: "dialog", ariaLabel: t("askTitle") });
    const head = el("div", { className: "head" });
    const x = el("button", { type: "button", title: t("askClose"), ariaLabel: t("askClose") }, "×");
    head.append(el("b", {}, t("askTitle")), x);
    const form = el("form");
    const q = el("input", { type: "search", placeholder: t("askPlaceholder"), ariaLabel: t("askPlaceholder") });
    const go = el("button", { type: "submit" }, t("askSearch"));
    form.append(q, go);
    const line = el("p", { className: "line", role: "status", hidden: true });
    const list = el("ul");
    const foot = el("div", { className: "foot" });
    const count = el("span", { className: "line" });
    const copyBtn = el("button", { type: "button", disabled: true }, t("askCopy"));
    const insertBtn = el("button", { type: "button", className: "primary", disabled: true, title: t("askInsertTitle") }, t("askInsert"));
    foot.append(count, copyBtn, insertBtn);
    const note = el("p", { className: "line" }, t("askNote"));
    panel.append(head, form, line, list, foot, note);
    const open = el("button", { type: "button", className: "open", title: t("askOpenTitle") }, t("askTitle"));

    x.addEventListener("click", close);
    form.addEventListener("submit", (e) => { e.preventDefault(); search(q.value); });
    list.addEventListener("change", update);
    copyBtn.addEventListener("click", copy);
    insertBtn.addEventListener("click", put);
    open.addEventListener("click", () => toggle(true));
    // the site's shortcuts would take keys typed here (and Escape would close its own dialogs)
    for (const kind of ["keydown", "keyup", "keypress"]) panel.addEventListener(kind, (e) => e.stopPropagation());
    panel.addEventListener("keydown", (e) => { if (e.key === "Escape") close(); });
    return { panel, open, q, go, line, list, count, copy: copyBtn, insert: insertBtn };
  }

  function toggle(opened) {
    ui.panel.hidden = !opened;
    ui.open.hidden = opened;
    if (opened) ui.q.focus();
  }

  function close() {
    toggle(false);
    chatBox()?.focus();
  }

  async function mount() {
    if (host) return;
    host = document.createElement("div"); // before the wait below, so a second change of the setting doesn't add another
    for (const [k, v] of [["all", "initial"], ["position", "fixed"], ["right", "16px"], ["bottom", "72px"], ["z-index", "2147483646"]]) {
      host.style.setProperty(k, v, "important");
    }
    root = host.attachShadow({ mode: "closed" });
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(CSS);
    root.adoptedStyleSheets = [sheet];
    ui = build();
    const shown = host;
    const { theme } = await chrome.storage.local.get("theme");
    if (host !== shown) return; // turned off meanwhile
    const light = theme ? theme === "light" : matchMedia("(prefers-color-scheme: light)").matches;
    const wrap = el("div", { className: `root ${light ? "light" : ""}` });
    wrap.append(ui.open, ui.panel);
    root.append(wrap);
    toggle(false);
    document.documentElement.append(host);
  }

  function unmount() {
    host?.remove();
    host = root = ui = null;
    items = [];
  }

  async function follow() {
    const { ask } = await chrome.storage.local.get("ask");
    if (ask) await mount();
    else unmount();
  }

  chrome.storage.onChanged.addListener((changes) => { if ("ask" in changes) follow(); });
  follow();

  return { compose, insert };
})();
