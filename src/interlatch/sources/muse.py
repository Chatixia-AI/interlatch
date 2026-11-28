"""Parse the Muse chats the browser extension reads on muse.ai (browser_extension/capture.js).

Muse (Meta's agent) runs on a VM of your own and the muse.ai page talks to it over an encrypted WebSocket, so there is
no endpoint to ask for chats and no data export. What the page shows it keeps in a cache in the browser
(IndexedDB `hatch-chat-cache`): the main chat's latest 40 messages, and each side chat you opened (a thread, or a
channel such as WhatsApp). The extension reads that cache, which holds the messages as plain text.

Like Hark's, a chat is sent one day at a time (local time): an `id` of muse-<chat>_<YYYY-MM-DD>, where <chat> is
`main` or the side chat's session id. The cache holds only a window of recent messages, so a day arrives in parts:
`merge` adds what came before to what comes now, by message id, and the stored day keeps every message seen.

A message is user or assistant, with `content` (text) and `createdAt` (ISO). Work Muse did shows as widgets on a
message: a `browser_task` (status, steps, why it ended), a `space_build_completed` (a space it built); `option` and
`navigation` widgets are buttons, not work, and are left out.
"""

from __future__ import annotations

from .builder import SessionBuilder, finish_session
from ..core.sessions import ParsedSession
from ..core.util import parse_ts, safe_text, to_iso

MUSE_PARSER_VERSION = 1
AGENT = "muse"
SOURCE = "muse-capture"
SITE = "muse.ai"
_BUTTONS = {"option", "navigation"}
_FAILED = {"failed", "error", "errored", "cancelled", "canceled", "timed_out"}


def is_muse(conversations: list[dict]) -> bool:
    return any(isinstance(c, dict) and c.get("muse") == 1 for c in conversations[:5])


def conversation_id(conv: dict) -> str | None:
    sid = conv.get("id")
    return sid if isinstance(sid, str) and sid.startswith("muse-") else None


def conversation_signature(conv: dict) -> str:
    return f"{conv.get('updated')}|{len(conv.get('messages') or [])}|v{MUSE_PARSER_VERSION}"


def _ts(m: dict) -> str:
    return to_iso(parse_ts(m.get("createdAt"))) or ""


def merge(old: dict | None, new: dict) -> dict:
    """`new` with the messages of `old` (the same day, saved before) that the cache no longer holds; a message in both
    is taken from `new`, the later copy."""
    if not isinstance(old, dict) or old.get("id") != new.get("id"):
        return new
    byid = {m["id"]: m for m in old.get("messages") or [] if isinstance(m, dict) and m.get("id")}
    byid.update({m["id"]: m for m in new.get("messages") or [] if isinstance(m, dict) and m.get("id")})
    messages = sorted(byid.values(), key=_ts)
    updated = max((v for v in (old.get("updated"), new.get("updated")) if isinstance(v, (int, float))), default=None)
    return {**new, "messages": messages, "updated": updated}


def _widget(b: SessionBuilder, ts, w: dict) -> None:
    kind = w.get("kind") or "widget"
    if kind in _BUTTONS:
        return
    data = w.get("data") if isinstance(w.get("data"), dict) else {}
    if kind == "browser_task":
        task = data.get("browserTask") if isinstance(data.get("browserTask"), dict) else {}
        status = str(task.get("display_status") or task.get("status") or "")
        lines = [status, task.get("terminal_reason") or "", f"{task['step_count']} steps" if task.get("step_count") else ""]
        b.tool(ts, w.get("widgetId"), "browser", {"description": task.get("activity_title") or w.get("displayText") or ""},
               result="\n".join(safe_text(x) for x in lines if x), is_error=status.lower() in _FAILED)
        return
    if kind == "space_build_completed":
        built = data.get("spaceBuildCompleted") if isinstance(data.get("spaceBuildCompleted"), dict) else {}
        status = str(built.get("construction_status") or "")
        b.tool(ts, w.get("widgetId"), "build_space", {"description": built.get("display_name") or w.get("title") or ""},
               result=status or None, is_error=status.lower() in _FAILED)
        return
    b.tool(ts, w.get("widgetId"), kind, {"description": w.get("displayText") or w.get("title") or ""})


def parse_conversation(conv: dict, projects: dict | None = None) -> ParsedSession | None:
    messages = [m for m in conv.get("messages") or [] if isinstance(m, dict) and m.get("role") in ("user", "assistant")]
    if not messages:
        return None
    chat = conv.get("chat") if isinstance(conv.get("chat"), dict) else {}
    ps = ParsedSession(id=conversation_id(conv))
    ps.project_path = SITE
    ps.entrypoint = "muse"
    title = safe_text(chat.get("title") or "").strip()
    ps.custom_title = f"{title} · {conv.get('day')}" if chat.get("kind") == "side" and title and conv.get("day") else None
    b = SessionBuilder(ps)
    for m in sorted(messages, key=_ts):
        ts = _ts(m) or None
        text = safe_text(m.get("content") if isinstance(m.get("content"), str) else "").strip()
        if m["role"] == "user":
            notes = [f"[{n} {kind}{'s' if n > 1 else ''}]" for kind, n in (("image", m.get("images") or 0), ("file", m.get("files") or 0))
                     if isinstance(n, int) and n]
            ps.n_images += m.get("images") if isinstance(m.get("images"), int) else 0
            b.prompt(ts, "\n\n".join([text, *notes]).strip())
            continue
        if text:
            b.event(ts, "assistant", "text", text)
        for w in m.get("widgets") or []:
            if isinstance(w, dict):
                _widget(b, ts, w)
    if not ps.n_prompts and not ps.events:
        return None
    return finish_session(ps, b.stamps)
