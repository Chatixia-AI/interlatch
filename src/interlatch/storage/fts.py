"""Search text as the archive's full-text index takes it: quoted trigram phrases, and the terms too short for it.

A query arrives as groups (application.search.query_groups): every group must match, any one of its names will do.
With `any_word`, any one group will do instead (a natural-language question rarely has every word in one message)."""

from __future__ import annotations

import re

# Scripts written without spaces between words: a run of them is one "word" to str.split, so with `any_word` it is
# cut into the 3-character windows the trigram index can look up.
_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
# A word: a run of those scripts, or letters and digits with the joiners identifiers use inside (foo.py, a/b, x-y, C#).
_WORD = re.compile(f"[{_CJK}]+|[^\\W_{_CJK}][\\w\\-.#/]*\\w|[^\\W_{_CJK}]")
ANY_WORD_TERMS = 64  # the most terms an any-word query is sent with, so a pasted page can't make an enormous query


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def any_word_terms(text: str) -> list[str]:
    """The pieces of one typed word or phrase the trigram index can look up on their own: its words of 3+ characters,
    with surrounding punctuation dropped, and a run of 3+ CJK characters as its overlapping 3-character windows."""
    out: list[str] = []
    for w in _WORD.findall(text):
        if re.fullmatch(f"[{_CJK}]+", w):
            out += [w[i:i + 3] for i in range(len(w) - 2)]
        elif len(w) >= 3:
            out.append(w)
    return out


def fts_query(groups: list[dict], *, any_word: bool = False) -> str | None:
    """A safe FTS5 query for the groups long enough for the trigram index (3+ characters): each a quoted phrase, or
    an OR of them, ANDed. With `any_word`, every lookup-able piece of every group ORed instead (a glossary name stays
    one phrase; a plain word is split by any_word_terms), so a message that has any of them matches and bm25 ranks
    the ones with more, and rarer, of them first. Every piece is quoted, so FTS5 syntax in a query is just text."""
    if any_word:
        seen: dict[str, str] = {}  # the trigram index ignores case, so "Login" and "login" are one term
        for g in groups:
            for n in (g["names"] if g.get("term") else any_word_terms(g["text"])):
                if len(n) >= 3:
                    seen.setdefault(n.lower(), n)
        names = list(seen.values())[:ANY_WORD_TERMS]
        return " OR ".join(_quote(n) for n in names) if names else None
    out = []
    for g in groups:
        if len(g["text"]) >= 3:
            phrases = [_quote(n) for n in g["names"]]
            out.append(phrases[0] if len(phrases) == 1 else "(" + " OR ".join(phrases) + ")")
    return " AND ".join(out) if out else None


def short_terms(groups: list[dict]) -> list[str]:
    """Search terms too short for the trigram index (handled with LIKE)."""
    return [g["text"] for g in groups if len(g["text"]) < 3]
