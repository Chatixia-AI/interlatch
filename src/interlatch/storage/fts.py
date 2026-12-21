"""Search text as the archive's full-text index takes it: quoted trigram phrases, and the terms too short for it.

A query arrives as groups (application.search.query_groups): every group must match, any one of its names will do.
With `any_word`, any one group will do instead (a natural-language question rarely has every word in one message)."""

from __future__ import annotations

import re

# Scripts written without spaces between words: a run of them is one "word" to str.split, so with `any_word` it is
# cut into the 3-character windows the trigram index can look up.
_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
# Characters a Latin/digit word stops at: those scripts, CJK punctuation and marks (、。「」々〇), and fullwidth and
# halfwidth forms (３, ｱ). Python's \\w matches all of them, so without this "md2pdfで変換" or "3月に" was one word.
_NOT_LATIN = _CJK + "\u3000-\u303f\uff00-\uffef"
# A word: a run of those scripts, letters and digits with the joiners identifiers use inside (foo.py, a/b, x-y, C#),
# or a run of the other word characters left over (fullwidth ３ or ＡＢＣ, halfwidth ｶﾅ, 々), on their own.
_WORD = re.compile(f"[{_CJK}]+|[^\\W_{_NOT_LATIN}](?:[^\\W{_NOT_LATIN}]|[\\-.#/])*[^\\W{_NOT_LATIN}]"
                   f"|[^\\W_{_NOT_LATIN}]|[^\\W_{_CJK}]+")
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
# contentless and kept by Interlatch itself (index_pending, from the queue the archive's triggers fill), which deletes
# with this same function, so changing what it writes needs an upgrade step that rebuilds the index
# (storage/migrations.index_event_words).
_CJK_RUN = re.compile(f"[{_CJK}]+")
_LATIN = re.compile(f"[^\\W_{_CJK}]+")
WORD_TERMS = 64  # the most terms a word query is sent with


def _bigrams(run: str) -> list[str]:
    return [run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)]


# Portuguese: porter only knows English, so a text that reads as Portuguese (is_portuguese) has its words written out
# as light stems first (stem_pt: "mostrava", "mostrando" -> "mostr"); a question that reads as Portuguese looks up
# each word both as typed and as that stem, so it still finds English messages. Spanish and other languages are left
# to porter (and, for every language, to the trigram fallback).
_PT_MARKERS = frozenset("""
nao que para com uma um os da dos das em na nas isso isto esta este essa esse foi mais como por pelo pela voce tambem
mas ou ao aos ser tem sao seu sua quando onde porque entao agora aqui ja so ainda muito pode fazer vou vai e
""".split())
_EN_MARKERS = frozenset("""
the and is are was were this that with for you to of it in on be have has not but what which will can would should
""".split())
_WORDS = re.compile(r"[^\W\d_]+")
# longest first; each needs a stem of 3+ letters left
_PT_SUFFIXES = tuple(sorted("""
amente mente acoes acao icoes icao ando endo indo ondo avamos avam aram eram iram ariam eriam iriam aria eria iria
ava ada ado adas ados ida ido idas idos aste este iste ou ei am em ia iam ar er ir as es is os us
""".split(), key=len, reverse=True))


def is_portuguese(text: str) -> bool:
    """Whether `text` reads as Portuguese: more of its first words are Portuguese function words than English ones."""
    pt = en = 0
    for w in _WORDS.findall(_fold(text[:4000])):
        pt += w in _PT_MARKERS
        en += w in _EN_MARKERS
    return pt > en and pt > 0


def stem_pt(word: str) -> str:
    """A light Portuguese stem of an (accent-folded, lower-case) word: plural, verb and adverb endings, final vowel."""
    w = word
    if len(w) <= 3 or not w.isalpha():
        return w
    for a, b in (("coes", "cao"), ("oes", "ao"), ("aes", "ao"), ("ais", "al"), ("eis", "el"), ("ns", "m")):
        if w.endswith(a) and len(w) - len(a) >= 3:
            w = w[: -len(a)] + b
            break
    else:
        if w.endswith("s") and not w.endswith(("ss", "us", "is")) and len(w) > 4:
            w = w[:-1]
    for suf in _PT_SUFFIXES:
        if w.endswith(suf) and len(w) - len(suf) >= 3:
            w = w[: -len(suf)]
            break
    if len(w) > 3 and w[-1] in "aeo":
        w = w[:-1]
    return w


def _stem_words(text: str) -> str:
    return _WORDS.sub(lambda m: stem_pt(_fold(m.group(0))), text)


def words_text(text: str | None) -> str:
    """`text` as the word index takes it: runs of CJK characters as their overlapping 2-character pieces, and the words
    of a Portuguese text as their light stems. Deterministic, as the index deletes by writing the same text again."""
    if not text:
        return ""
    out = _CJK_RUN.sub(lambda m: " " + " ".join(_bigrams(m.group(0))) + " ", text)
    if is_portuguese(text):
        out = _stem_words(out)
    return out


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


# A katakana word (a loanword: プレースホルダー, ランディングページ), which Japanese writes as one run of katakana.
_KATAKANA_WORD = re.compile("[\u30a1-\u30fa\u30fc]{3,}")


def word_terms(text: str, *, stopwords: bool = True) -> list[str]:
    """The word index's terms in a typed word or phrase: its words (question filler and single letters left out; an
    identifier with joiners, src/auth.py or reef-coder, as its parts), and CJK runs as 2-character pieces. An
    identifier is not also sent as a phrase: its parts would then count twice in bm25, and a project name in a question
    outranked what the question asked about (picked on the tuning split, see search.EXCHANGE_WEIGHT). A katakana word
    of 3+ characters is, after its pieces: words_terms_of looks it up as the phrase of its pieces, so a message with the
    whole word ranks above one that only shares some of its pieces (it counts KANA_WEIGHT, as its pieces do)."""
    out: list[str] = []
    for w in _WORD.findall(text):
        if _CJK_RUN.fullmatch(w):
            out += [b for b in _bigrams(w) if not stopwords or b not in STOPWORDS]
            out += _KATAKANA_WORD.findall(w)
            continue
        parts = [p for p in _LATIN.findall(w) if len(p) > 1 or p.isdigit()]
        out += [p for p in parts if not stopwords or _fold(p) not in _FOLDED_STOPWORDS]
    return out


def words_terms_of(groups: list[dict]) -> list[tuple[str, ...]]:
    """The word index's terms of a query, each once (word_terms; a glossary name as one phrase), as the index reads
    them, each as its alternative forms. A query of nothing but question filler keeps it."""
    pt = is_portuguese(" ".join(g["text"] for g in groups))
    names: list[tuple[str, ...]] = []
    for stopwords in (True, False):
        seen: dict[str, tuple[str, ...]] = {}
        for g in groups:
            for n in (g["names"] if g.get("term") else word_terms(g["text"], stopwords=stopwords)):
                n = " ".join(words_text(n).split())
                if n:
                    forms = (n,)
                    if pt:
                        st = " ".join(_stem_words(n).split())
                        forms = (n,) if st == n else (n, st)
                    seen.setdefault(_fold(n), forms)
        names = list(seen.values())[:WORD_TERMS]
        if names:
            break
    return names


# A Japanese query cut into 2-character pieces is mostly pieces with kana in them: particles and verb endings ("した",
# "のフ", "ルを") and the many overlapping pieces of one katakana word ("ランディングページ" is eight). They match far
# more loosely than a word or a kanji piece, so in bm25 they count this much as those do (any_word's ranking:
# words_queries). Picked from .3 to .6 (all within a point) on a fixed half of the Japanese questions; Chinese, with
# no kana, and every other language are untouched.
KANA_WEIGHT = 0.5
_KANA = re.compile("[\u3040-\u30ff]")


def term_weight(term: str) -> float:
    """How much a word-index term counts in a query's bm25: KANA_WEIGHT for a piece with kana in it, else 1."""
    return KANA_WEIGHT if _KANA.search(term) else 1.0


def words_queries(groups: list[dict]) -> list[tuple[float, str]]:
    """words_query (any term) split by term_weight: (weight, FTS5 query) per weight. bm25 is a sum over the query's
    terms, so a message's score is the sum of each query's bm25 times its weight. [] when nothing is left."""
    by: dict[float, list[str]] = {}
    for f in words_terms_of(groups):
        for x in f:
            by.setdefault(term_weight(x), []).append(x)
    return [(w, " OR ".join(_quote(x) for x in xs)) for w, xs in sorted(by.items(), reverse=True)]


def words_query(groups: list[dict], *, every: bool = False) -> str | None:
    """A safe FTS5 query on the word index: any of the query's terms (words_terms_of), or with `every` all of them.
    Every term is quoted, so FTS5 syntax in a query is just text; None when nothing is left."""
    names = words_terms_of(groups)
    if not names:
        return None
    if every:
        return " AND ".join(_quote(f[0]) if len(f) == 1 else "(" + " OR ".join(map(_quote, f)) + ")" for f in names)
    return " OR ".join(_quote(x) for f in names for x in f)
