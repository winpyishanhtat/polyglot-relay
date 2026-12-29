"""Syntactic analysis of what the speaker said: tokens, parts of speech, lemmas, a dependency parse, noun-phrase
chunks, named entities and stop words - and from them one decision the live pipeline needs: *has the speaker
finished the clause?*

Why it exists. The live microphone is cut at pauses, and people pause in the middle of clauses ("we will meet at
the ... station tomorrow"). Each slice is transcribed and translated on its own, and a clause cut in two
translates badly in all eight target languages. `completeness()` says whether a transcript stops mid-clause, so
the dashboard can hold the fragment and join it to the next slice (web_ui.py, POLYGLOT_SYNTAX).

The decision, cheapest evidence first:

1. Sentence-final punctuation (. ! ?) means the speaker finished. A trailing ellipsis, dash or colon means not.
2. A closed list of words that cannot end a clause (the, of, and, will, yang, của, ang ...), per language.
3. The dependency parse (English, when the spaCy model is installed): a preposition left without its object, a
   subordinate clause ("because ...") with no main clause, a long stretch with no verb - cases the word lists
   cannot see. (A rule for "an adjective waiting for its noun" was tried and dropped: the small model tags too
   many nouns as adjectives, and it raised the false-alarm rate.)

What each method is for in this project (see README, "Syntactic analysis"):

* tokenization - every other step; and `tokenize()` is language-aware (Thai, Burmese, Khmer and Lao are written
  without spaces between words, so it returns space-separated phrases there, not words);
* POS tagging, dependency parse - the completeness decision above;
* morphological analysis (lemma, features) - normalises words so "mosques" and "mosque" are one key term;
* chunking, named entities - the names and noun phrases of a session, offered as glossary candidates;
* stop-word removal - only for key-term extraction. It is never applied to the text sent for translation:
  removing "not" or "the" changes the meaning and the grammar the translators work from.

Backends: spaCy for English (`en_core_web_sm`, POLYGLOT_SPACY_MODELS to change), and a built-in rule layer with
no dependencies for English, Indonesian, Malay, Vietnamese and Tagalog (tokenization, stop words, closed-class
POS, the function-word test). Burmese has a rule of its own (a list of postpositions and linking particles that
cannot end a clause, see _MY_UNFINISHED); Khmer, Lao and Thai have no parser or word list here and are never held.
Everything degrades quietly: no spaCy, no model or POLYGLOT_SYNTAX=0 just means fewer signals.
"""
from __future__ import annotations

import functools
import logging
import os
import re
import threading
import unicodedata
from dataclasses import asdict, dataclass, field
from typing import Any

LOG = logging.getLogger("polyglot.linguistics")

# Written with spaces between words (the rule layer can read them); the others are not.
SPACED = ("en", "id", "ms", "vi", "tl")
UNSPACED = ("th", "my", "km", "lo")
DEFAULT_MODELS = "en=en_core_web_sm"
CONTENT_POS = ("NOUN", "PROPN", "VERB", "ADJ")
NAME_LABELS = ("PERSON", "ORG", "GPE", "LOC", "FAC", "NORP", "PRODUCT", "EVENT", "WORK_OF_ART", "LAW", "LANGUAGE")


def enabled() -> bool:
    """POLYGLOT_SYNTAX=0 turns the whole feature off."""
    return (os.getenv("POLYGLOT_SYNTAX") or "1") != "0"


# --- word lists ----------------------------------------------------------------------------------------------
# Words that cannot end a clause, by part of speech. A false "unfinished" costs only a short wait, but a word
# that often ends sentences (that, this, so, more, did, na, itu, ...) is left out on purpose.

def _words(text: str) -> list[str]:
    return text.split()


_EN_CLOSED = {
    "ADP": _words("of in on at to for from with by about into onto over under between among through during before after "
                  "without within against toward towards upon via per beyond near until"),   # not up/down/off/out/along/
    # around/over/behind: those end clauses as verb particles ("growing up", "came out", "gunned down")
    "DET": _words("the a an my your his her our their its whose which every each no"),
    "CCONJ": _words("and or but nor"),
    "SCONJ": _words("because although though while whereas if unless whether than as when where whom who"),
    "AUX": _words("am are was were is be been being will would can could shall should may might must"),
    # Discourse words that open a sentence and are never the whole of one ("However," ...).
    "ADV": _words("however therefore moreover furthermore meanwhile otherwise nevertheless consequently thus hence"),
}
_ID_CLOSED = {
    "ADP": _words("di ke dari pada untuk dengan dalam oleh kepada terhadap antara tentang bagi demi tanpa melalui menurut "
                  "sejak selama setelah sebelum hingga sampai seperti sebagai atas"),
    "DET": _words("sebuah seorang suatu para sang"),
    "CCONJ": _words("dan atau serta tetapi tapi namun"),
    "SCONJ": _words("yang karena sebab jika kalau bila apabila agar supaya sehingga ketika saat sambil sementara bahwa yaitu yakni"),
    "AUX": _words("akan sudah telah sedang harus dapat bisa adalah ialah merupakan"),
}
_MS_CLOSED = {
    "ADP": _words("di ke dari pada untuk dengan dalam oleh kepada daripada terhadap antara tentang bagi demi tanpa melalui "
                  "menurut sejak selama setelah selepas sebelum hingga sampai seperti sebagai atas"),
    "DET": _words("sebuah seorang suatu para"),
    "CCONJ": _words("dan atau serta tetapi tapi namun"),
    "SCONJ": _words("yang kerana sebab jika kalau apabila supaya agar sehingga ketika semasa sambil manakala sementara bahawa"),
    "AUX": _words("akan telah sudah sedang boleh perlu mesti harus adalah ialah"),
}
# Vietnamese is read syllable by syllable; these are single syllables.
_VI_CLOSED = {
    "ADP": _words("của ở tại trong trên dưới với từ theo bằng giữa"),
    "DET": _words("các những một mỗi mọi từng"),
    "CCONJ": _words("và hoặc nhưng"),
    "SCONJ": _words("vì bởi nếu rằng để mà"),
    "AUX": _words("sẽ đã đang"),
}
_TL_CLOSED = {
    "ADP": _words("sa ng kay mula hanggang tungkol para upang bago matapos"),
    "DET": _words("ang mga si ni sina nina kina"),
    "CCONJ": _words("at o ngunit pero"),
    "SCONJ": _words("dahil sapagkat kung kapag habang nang kahit samantala"),
    "AUX": _words("ay"),
}
CLOSED_CLASS: dict[str, dict[str, str]] = {
    lang: {word: pos for pos, words in table.items() for word in words}
    for lang, table in (("en", _EN_CLOSED), ("id", _ID_CLOSED), ("ms", _MS_CLOSED), ("vi", _VI_CLOSED), ("tl", _TL_CLOSED))
}
# Function words that may end a clause, so they are stop words but never mean "unfinished".
_STOP_EXTRA = {
    "en": _words("i you he she it we they me him them us this that these those what there here very just also not so too only "
                 "do does did have has had some any more most other such both either neither yes no then now how why "
                 "again once out over own same few all"),
    "id": _words("saya aku kamu anda dia ia kami kita mereka ini itu juga tidak bukan sangat lebih sudah belum masih "
                 "hanya saja lagi pun lah kah nya"),
    "ms": _words("saya aku kamu anda dia ia kami kita mereka ini itu juga tidak bukan sangat lebih belum masih hanya "
                 "sahaja lagi pun lah kah nya"),
    "vi": _words("tôi bạn anh chị em ông bà nó chúng họ này đó kia không chưa rất cũng vẫn còn thì là được bị cho về đến ra vào "
                 "lại nên"),
    "tl": _words("ako ikaw siya kami tayo kayo sila ito iyon iyan hindi wala may mayroon din rin lamang lang pa na nga naman "
                 "po opo"),
}
# Words that open a subordinate clause, which needs a main clause before it is a sentence.
_SUBORDINATORS = frozenset(_words("if because although though while whereas unless when whenever before after since until as once"))
_TERMINAL = re.compile(r"[.!?。！？][\"'”’)\]]*$")
_TRAILING_OPEN = re.compile(r"(?:[:\-–—]|\.{3}|…)[\"'”’)\]]*$")

# --- Burmese ---------------------------------------------------------------------------------------------------------
# Burmese has no parser here, but it is verb-final: a finished clause ends in a verb and a final particle (သည်, ပါသည်,
# တယ်, မယ်, ပြီ ...), so a text that stops on a postposition, a linking or relative particle or a quotative is cut off
# mid-clause. As with the other languages these are only endings that essentially never end a clause; everything not
# listed counts as finished. The lists were read off the FLEURS Burmese transcripts (the "dev" third, then a few fixes
# from "test") and checked against the particle lessons of the Myanmar school textbooks, not a dictionary: a bare noun,
# a quantity word ("two", "hours") or a subject-marker သည် after an ordinary noun is not recognised (eval/syntax_eval.py).
_MY_UNFINISHED: dict[str, tuple[str, ...]] = {
    "postposition": ("ကို", "အား", "တွင်", "၌", "မှာ", "မှ", "က", "သို့", "အတွက်", "ဖြင့်", "နှင့်", "၏", "လည်း", "အရ",
                     "ဆိုင်ရာ", "အထိ", "အတွင်း", "ကြား", "ရှိ", "ပေါ်", "မျှ",
                     "နဲ့", "ရဲ့"),                                  # spoken forms of နှင့် and ၏
    "linking or relative particle": ("သော", "သည့်", "မည့်", "ပြီး", "၍", "ကာ", "လျှင်", "ရင်", "ကြောင့်", "သော်လည်း",
                                     "သို့မဟုတ်", "သို့သော်", "အောင်",
                                     "တဲ့", "ပေမယ့်", "ပေမဲ့", "လို့"),   # spoken forms of သော/သည့်, သော်လည်း and ၍
    "quotative, nominaliser, plural or adverb ending": ("ဟု", "ရန်", "ခြင်း", "များ", "တို့", "စွာ", "အခြား",
                                                        "ဖို့"),          # spoken form of ရန်
}
# The spoken forms are written from the grammar, not measured: the FLEURS transcripts are mostly formal writing.
_MY_FINAL_PARTICLE_EXCEPTIONS = ("ပါနှင့်",)     # "please do not ..." is a complete (negative) command
# Before သည် these mean it marks the subject (a noun phrase: "the students  သည်") and the verb is still to come.
_MY_SUBJECT_STEMS = ("များ", "ခြင်း", "တို့", "မှု", "ပုံ", "သူ", "၎င်း")
_MY_DIGITS = "0123456789၀၁၂၃၄၅၆၇၈၉"
_MY_CLOSERS = "\"'”’)]»"
_MY_FINAL_STOPS = "။.!?"


@functools.lru_cache(maxsize=None)
def stopwords(lang: str) -> frozenset[str]:
    """Stop words of a language: the closed-class words above plus the extra list (and spaCy's list when it is
    installed, which knows more languages). Empty for languages without word spaces."""
    words = set(CLOSED_CLASS.get(lang, {})) | set(_STOP_EXTRA.get(lang, ()))
    if lang in SPACED:
        try:
            import importlib
            words |= set(importlib.import_module(f"spacy.lang.{lang}.stop_words").STOP_WORDS)
        except Exception:                       # spaCy missing, or no list for this language
            pass
    return frozenset(words)


# --- tokenization -----------------------------------------------------------------------------------------------
def _is_punct(char: str) -> bool:
    return unicodedata.category(char)[0] in "PS"


def tokenize(text: str, lang: str | None = None) -> list[str]:
    """Words and punctuation marks, in order. Splits on spaces and peels punctuation off the edges of each piece, so
    "don't" and "e-mail" stay whole. For Thai, Burmese, Khmer and Lao (no spaces between words) the pieces are
    the space-separated phrases: real word segmentation needs a dictionary segmenter this project does not ship."""
    tokens: list[str] = []
    for piece in text.split():
        start, end = 0, len(piece)
        lead: list[str] = []
        while start < end and _is_punct(piece[start]):
            lead.append(piece[start])
            start += 1
        trail: list[str] = []
        while end > start and _is_punct(piece[end - 1]):
            trail.append(piece[end - 1])
            end -= 1
        tokens.extend(lead)
        if end > start:
            tokens.append(piece[start:end])
        tokens.extend(reversed(trail))
    return tokens


def _norm(word: str) -> str:
    return word.lower().replace("’", "'")


# --- results -----------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Token:
    text: str
    lemma: str
    pos: str            # universal POS tag; "X" when the rule layer cannot tell
    morph: str          # e.g. "Number=Plur|Tense=Past" (spaCy only)
    dep: str            # dependency relation to the head ("" without a parser)
    head: int           # index of the head token (itself for the root, -1 without a parser)
    stop: bool
    start: int
    end: int


@dataclass(frozen=True)
class Chunk:
    text: str
    label: str
    start: int
    end: int


@dataclass(frozen=True)
class Entity:
    text: str
    label: str
    start: int
    end: int


@dataclass
class Analysis:
    lang: str
    backend: str                    # "spacy" or "rules"
    tokens: list[Token] = field(default_factory=list)
    chunks: list[Chunk] = field(default_factory=list)
    entities: list[Entity] = field(default_factory=list)
    complete: bool = True
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# --- the parser (spaCy, English) ----------------------------------------------------------------------------------
_PIPELINE_LOCK = threading.Lock()       # a spaCy pipeline is not safe to call from several threads at once
_MISSING: set[str] = set()


def _model_names() -> dict[str, str]:
    spec = os.getenv("POLYGLOT_SPACY_MODELS") or DEFAULT_MODELS
    pairs = (item.split("=", 1) for item in spec.split(",") if "=" in item)
    return {lang.strip(): name.strip() for lang, name in pairs if lang.strip() and name.strip()}


@functools.lru_cache(maxsize=None)
def _load(lang: str, model: str) -> Any:
    try:
        import spacy
        nlp = spacy.load(model)
        LOG.info("Loaded the %s parser for %s", model, lang)
        return nlp
    except Exception as exc:            # not installed, model missing, incompatible version ...
        if lang not in _MISSING:
            _MISSING.add(lang)
            LOG.info("No %s parser (%s: %s); using the rule layer", lang, type(exc).__name__, exc)
        return None


def pipeline(lang: str) -> Any:
    """The spaCy pipeline for a language, or None."""
    model = _model_names().get(lang)
    return _load(lang, model) if model else None


def preload() -> None:
    """Load every configured model now, not during the first live slice."""
    for lang in _model_names():
        pipeline(lang)


def backend(lang: str) -> str:
    return "spacy" if pipeline(lang) is not None else ("rules" if lang in SPACED else "none")


def describe() -> dict[str, Any]:
    """What is available, for /api/syntax."""
    models = _model_names()
    return {"enabled": enabled(), "languages": {
        lang: {"backend": backend(lang), "model": models.get(lang) if backend(lang) == "spacy" else None,
               "parse": backend(lang) == "spacy", "holds_unfinished_clauses": lang in SPACED or lang == "my"}
        for lang in SPACED + UNSPACED}}


# --- analysis -----------------------------------------------------------------------------------------------------
def _rule_tokens(text: str, lang: str) -> list[Token]:
    closed, stops = CLOSED_CLASS.get(lang, {}), stopwords(lang)
    tokens, cursor = [], 0
    for word in tokenize(text, lang):
        start = text.find(word, cursor)
        start = cursor if start < 0 else start
        cursor = start + len(word)
        key = _norm(word)
        pos = "PUNCT" if all(_is_punct(c) for c in word) else closed.get(key, "X")
        tokens.append(Token(word, key, pos, "", "", -1, key in stops and pos != "PUNCT", start, cursor))
    return tokens


def analyse(text: str, lang: str | None) -> Analysis:
    """Everything this module knows about `text` in `lang`, including whether the clause is finished."""
    text = " ".join((text or "").split())
    lang = lang if lang in SPACED or lang in UNSPACED else "und"
    nlp = pipeline(lang) if lang != "und" else None
    result = Analysis(lang=lang, backend="rules")
    if nlp is not None and text:
        try:
            with _PIPELINE_LOCK:
                doc = nlp(text[:2000])
            stops = stopwords(lang)
            result.backend = "spacy"
            result.tokens = [Token(t.text, t.lemma_ or t.text.lower(), t.pos_, str(t.morph), t.dep_, t.head.i,
                                   bool(t.is_stop or t.lower_ in stops), t.idx, t.idx + len(t.text))
                             for t in doc if not t.is_space]
            result.chunks = [Chunk(c.text, "NP", c.start_char, c.end_char) for c in doc.noun_chunks]
            result.entities = [Entity(e.text, e.label_, e.start_char, e.end_char) for e in doc.ents]
            result.complete, result.reason = _complete(text, lang, doc)
            return result
        except Exception as exc:        # a parser failure must never stop a caption
            LOG.warning("Parsing failed (%s); using the rule layer", exc)
    result.tokens = _rule_tokens(text, lang) if lang in SPACED or lang in UNSPACED else []
    result.complete, result.reason = _complete(text, lang, None)
    return result


def _complete_burmese(text: str) -> tuple[bool, str]:
    """(finished, why) for Burmese: the endings in _MY_UNFINISHED, a comma, an ellipsis or a bare number mean the
    clause is cut off. Works with or without spaces between phrases."""
    # Text from different sources stores the dot-below and the asat in either order (about 3% of the FLEURS marks).
    text = " ".join(text.replace("\u103a\u1037", "\u1037\u103a").split())
    if not any("\u1000" <= char <= "\u109f" for char in text):      # all Latin text or digits: nothing to judge by
        return True, "no Burmese text to judge"
    if _TRAILING_OPEN.search(text):
        return False, "ends with an ellipsis, dash or colon"
    closed = bool(text) and text[-1] in _MY_CLOSERS      # a quote or bracket: a citation or a year in brackets
    text = text.rstrip(_MY_CLOSERS + " ")
    if not text:
        return True, "no words"
    if text[-1] in _MY_FINAL_STOPS:
        return True, "ends with sentence-final punctuation"
    if text[-1] == "၊":
        return False, "ends with the comma ၊"
    piece = text.rsplit(" ", 1)[-1]
    if piece[-1] in _MY_DIGITS and not closed:
        return False, "ends with a number"
    if piece.endswith(_MY_FINAL_PARTICLE_EXCEPTIONS):
        return True, "no sign of an unfinished clause"
    if piece.endswith("သည်"):
        stem = piece[:-3]
        if not stem or stem.endswith(_MY_SUBJECT_STEMS):
            return False, "ends with the subject marker 'သည်'"
        return True, "no sign of an unfinished clause"        # verb + သည်: the clause is finished
    for kind, endings in _MY_UNFINISHED.items():
        for ending in endings:
            if piece.endswith(ending):
                return False, f"ends with the {kind} '{ending}'"
    return True, "no sign of an unfinished clause"


def _complete(text: str, lang: str, doc: Any) -> tuple[bool, str]:
    """(finished, why) for a transcript. `doc` is the parse, when there is one."""
    stripped = text.strip()
    if lang == "my" and stripped:
        return _complete_burmese(stripped)
    if not stripped or lang not in SPACED:
        return True, "nothing to wait for" if not stripped else "language without word spaces: never held"
    if _TRAILING_OPEN.search(stripped):
        return False, "ends with an ellipsis, dash or colon"
    if _TERMINAL.search(stripped):
        return True, "ends with sentence-final punctuation"
    words = [w for w in tokenize(stripped, lang) if not all(_is_punct(c) for c in w)]
    if not words:
        return True, "no words"
    last = _norm(words[-1])
    pos = CLOSED_CLASS.get(lang, {}).get(last)
    if pos:
        return False, f"ends with the {pos} '{last}'"
    if doc is not None:
        return _parse_verdict(doc, words)
    return True, "no sign of an unfinished clause"


def _parse_verdict(doc: Any, words: list[str]) -> tuple[bool, str]:
    toks = [t for t in doc if not t.is_space]
    content = [t for t in toks if not t.is_punct]
    if not content:
        return True, "no words"
    last = content[-1]
    # "one another", "each other" are pronouns; "came out", "growing up" end with a particle, not a preposition.
    if last.pos_ == "DET" and last.dep_ in ("det", "poss"):
        return False, f"ends with the determiner '{last.text}'"
    if (last.pos_ == "ADP" and last.dep_ in ("prep", "agent")
            and not any(c.dep_ in ("pobj", "pcomp", "dobj") for c in last.children)):
        return False, f"the preposition '{last.text}' has no object yet"
    if last.pos_ in ("CCONJ", "SCONJ", "PART") and last.dep_ in ("cc", "mark", "aux"):
        return False, f"ends with the {last.pos_} '{last.text}'"
    for root in (t for t in toks if t.dep_ == "ROOT"):
        if any(c.dep_ == "mark" and c.lower_ in _SUBORDINATORS for c in root.children):
            return False, "a subordinate clause with no main clause yet"
    if len(content) >= 6 and not any(t.pos_ in ("VERB", "AUX") for t in content):
        return False, "no verb yet"
    return True, "the parse shows a finished clause"


def completeness(text: str, lang: str | None) -> tuple[bool, str]:
    """(finished, why). Cheap checks first; the parser only runs when they find nothing to decide on."""
    lang = lang or "und"
    stripped = (text or "").strip()
    if lang not in SPACED or not stripped:
        return _complete(stripped, lang, None)
    quick = _complete(stripped, lang, None)
    nlp = pipeline(lang)
    if nlp is None or quick[1] != "no sign of an unfinished clause":
        return quick
    try:
        with _PIPELINE_LOCK:
            doc = nlp(stripped[:2000])
        return _complete(stripped, lang, doc)
    except Exception as exc:
        LOG.warning("Parsing failed (%s); using the rule layer", exc)
        return quick


def is_complete(text: str, lang: str | None) -> bool:
    return completeness(text, lang)[0]


def keywords(analysis: Analysis, limit: int = 8) -> list[str]:
    """Key terms: the lemmas of content words, without stop words, once each, in order of appearance. The rule
    layer has no tags, so it keeps every non-stop word of three letters or more."""
    seen: dict[str, None] = {}
    for token in analysis.tokens:
        if token.stop or len(token.lemma) < 3 or not any(c.isalpha() for c in token.lemma):
            continue
        if token.pos == "PUNCT" or (analysis.backend == "spacy" and token.pos not in CONTENT_POS):
            continue
        seen.setdefault(token.lemma.lower(), None)
    return list(seen)[:limit]


def names(analysis: Analysis) -> list[Entity]:
    """Entities that are names of people, places, organisations, events and the like (not dates or numbers)."""
    return [e for e in analysis.entities if e.label in NAME_LABELS]
