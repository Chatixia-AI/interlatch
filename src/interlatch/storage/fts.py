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


# ---------------------------------------------------------------- the word index (events_words_fts)
# Words, where the trigram index above has 3-character pieces: FTS5's porter + unicode61 tokenizer splits and stems
# Latin-script text itself, and a run of the scripts written without spaces is written out first as its overlapping
# 2-character pieces ("用户登录" -> "用户 户登 登录"), so a 2-character Chinese word is a term of its own. The index is
# contentless: its triggers (storage/schema.py) delete with this same function, so changing what it writes needs an
# upgrade step that rebuilds the index (storage/migrations.index_event_words).
_CJK_RUN = re.compile(f"[{_CJK}]+")
_LATIN = re.compile(f"[^\\W_{_CJK}]+")
WORD_TERMS = 64  # the most terms a word query is sent with


def _bigrams(run: str) -> list[str]:
    return [run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)]


def words_text(text: str | None) -> str:
    """`text` as the word index takes it: runs of CJK characters as their overlapping 2-character pieces."""
    if not text:
        return ""
    return _CJK_RUN.sub(lambda m: " " + " ".join(_bigrams(m.group(0))) + " ", text)


# Words that make a question a question, left out of a word query (they'd match nearly every message): English,
# Portuguese and Spanish function words, and Chinese question words as the 2-character pieces they become.
STOPWORDS = frozenset("""
a about after again all also am an and any are as at be been before being both but by can could did do does doing
done for from had has have having he her here hers him his how i if in into is it its itself just let lets may me
might more most much must my no nor not now of off on once only or other our ours out over own same shall she should
so some such than that the their theirs them then there these they this those through to too under until up us very
was we were what when where which while who whom whose why will with would yes yet you your yours
ao aos as com como da das de do dos e ela ele em entao essa esse esta este eu foi isso isto mais mas na nas no nos
nós o os ou para pela pelo por porque qual quais quando que se sem ser seu sua são tem um uma voce você
al como con cual cuando del el en es esta la las los lo para pero por que se su un una y
什么 怎么 为什 么样 我们 你们 他们 是否 哪个 哪些 如何 是不 一下 的 了 吗 呢 吧
""".split())


def _fold(word: str) -> str:
    import unicodedata

    return "".join(c for c in unicodedata.normalize("NFKD", word.lower()) if not unicodedata.combining(c))


_FOLDED_STOPWORDS = frozenset(_fold(w) for w in STOPWORDS)


def word_terms(text: str, *, stopwords: bool = True) -> list[str]:
    """The word index's terms in a typed word or phrase: its words (question filler and single letters left out), an
    identifier with joiners (src/auth.py, foo_bar) also as one phrase, and CJK runs as 2-character pieces."""
    out: list[str] = []
    for w in _WORD.findall(text):
        if _CJK_RUN.fullmatch(w):
            out += [b for b in _bigrams(w) if not stopwords or b not in STOPWORDS]
            continue
        parts = [p for p in _LATIN.findall(w) if len(p) > 1 or p.isdigit()]
        if len(parts) > 1:
            out.append(" ".join(parts))  # a phrase: the parts in this order
        out += [p for p in parts if not stopwords or _fold(p) not in _FOLDED_STOPWORDS]
    return out


def words_terms_of(groups: list[dict]) -> list[str]:
    """The word index's terms of a query, each once (word_terms; a glossary name as one phrase), as the index reads
    them. A query of nothing but question filler keeps it."""
    names: list[str] = []
    for stopwords in (True, False):
        seen: dict[str, str] = {}
        for g in groups:
            for n in (g["names"] if g.get("term") else word_terms(g["text"], stopwords=stopwords)):
                n = " ".join(words_text(n).split())
                if n:
                    seen.setdefault(_fold(n), n)
        names = list(seen.values())[:WORD_TERMS]
        if names:
            break
    return names


def words_query(groups: list[dict], *, every: bool = False) -> str | None:
    """A safe FTS5 query on the word index: any of the query's terms (words_terms_of), or with `every` all of them.
    Every term is quoted, so FTS5 syntax in a query is just text; None when nothing is left."""
    names = words_terms_of(groups)
    return (" AND " if every else " OR ").join(_quote(n) for n in names) if names else None
