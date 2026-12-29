"""What was said and when: words, sentences, and phrases that often mark a clip, in English and German."""
from __future__ import annotations

from dataclasses import dataclass, replace
import bisect
import re

SURPRISE = (
    r'(?:oh|o) my (?:god|gosh|lord)', r'omg', r'no way', r'no+ no+ no+', r'what the (?:fuck|hell|heck|f)', r'wtf',
    r'holy (?:shit|crap|moly|fuck|cow)', r'jesus(?: christ)?', r'are you (?:kidding|serious|joking)', r'are you fucking',
    r"let'?s go+", r'did you see that', r'you saw that', r'i can(?:no|\W)?t believe', r"i'?m (?:dead|dying|crying|screaming)",
    r'what (?:is|was) (?:that|happening|going on)', r'how (?:is|did) that', r'that(?: i|\W)?s (?:insane|crazy|wild|hilarious|cursed)',
    r'(?:calm|slow) down', r'oh (?:shit|fuck|no)', r'(?:he|she|it|they)(?: i|\W)?s (?:right )?behind', r'run+ run+', r'stop it',
    r'gott', r'oh gott', r'mein gott', r'ach du (?:schei(?:ß|ss)e|heilige[rs]?|gr(?:ü|ue)ne neune)', r'heilige schei(?:ß|ss)e',
    r'was zum (?:teufel|geier|henker|fick)', r'was (?:ist|war) das', r'alter (?:schwede|was|nein|ey)', r'digg(?:a|er) (?:was|nein|alter)',
    r'auf keinen fall', r'das gibt(?:\W?s| es) (?:doch )?nicht', r'nein nein nein', r'nicht dein ernst', r'ich glaub(?:e|\W)? (?:es )?nicht',
    r'krass', r'boah', r'wie geil', r'leck mich', r'los geht\W?s', r'verdammt',
)
STORY = (
    r'(?:story time|true story|funny story|long story|tell you (?:a|the|this) story)', r'guess what', r'turns out', r'no joke',
    r'i swear', r'you won\W?t believe', r'the (?:craziest|worst|funniest|weirdest|best) (?:thing|part)', r'plot twist',
    r'[$€£]\s?\d[\d.,]*', r'\d[\d.,]* (?:dollars|euros?|bucks|thousand|million)',
    r'stell(?:t)? (?:dir|euch) (?:mal )?vor', r'rate(?:t)? mal', r'kein witz', r'ich schw(?:ö|oe)r', r'wei(?:ß|ss)t du was',
    r'das (?:krasseste|schlimmste|lustigste|beste)',
)
CLIP = (
    r'clip (?:that|it|this)', r'(?:that|this)(?: i|\W)?s a clip', r'(?:someone|somebody|chat) clip', r'klipp(?:t|e)? das', r'clipp(?:t|e)? das',
    r'mach(?:t)? (?:\w+ )?(?:einen|nen) clip',
)
# A gap this long ends a sentence where the transcript has no full stops. Elsewhere it is a pause.
SENTENCE_GAP, PAUSE = 0.7, 0.35
BEFORE_SPEECH, AFTER_SPEECH = 0.2, 0.35
_CHAT = r'kekw|lul|lulw|omegalul|icant|lmao+|rofl|lol+|(?:a?ha){2,}h?|x+d+|pog(?:gers|champ|u)?|wtf|omg|no way|\?{2,}|!{3,}|😂|🤣|💀'


def _any(phrases) -> re.Pattern:
    return re.compile(r'(?<!\w)(?:' + '|'.join(phrases).replace(' ', r'\s+') + r')(?!\w)', re.IGNORECASE)


_SURPRISE, _STORY, _CLIP = _any(SURPRISE), _any(STORY), _any(CLIP)
_REACTION = re.compile(rf'(?<!\w)(?:{_CHAT})(?!\w)', re.IGNORECASE)
_FILLER = re.compile(
    r"^(?:(?:okay|ok|oh|um+|uh+|so|and|but|yeah|well|like|also|anyway|all right|alright|und|aber|also|ja|äh+|ähm+|genau|naja)[\s,.!…-]+)+",
    re.IGNORECASE)


@dataclass(frozen=True)
class Word:
    start: float
    end: float
    text: str
    # False when only the start and end of a longer line are known.
    exact: bool


@dataclass(frozen=True)
class Sentence:
    start: float
    end: float
    text: str
    exact: bool


@dataclass(frozen=True)
class Phrase:
    kind: str
    at: float
    until: float
    said: str
    quote: str
    exact: bool


def is_chat_reaction(text: str) -> bool:
    return bool(_REACTION.search(text) or _CLIP.search(text))


def asks_for_clip(text: str) -> bool:
    return bool(_CLIP.search(text) or re.search(r'(?<!\w)clip+(?!\w)', text, re.IGNORECASE))


def _timed(line: dict) -> list[Word]:
    """The words of a line that has word times. A word without a time gets the gap between its neighbours."""
    words = [w for w in line.get('words') or [] if str(w.get('text') or w.get('word') or '').strip()]
    if not any(w.get('start') is not None and w.get('end') is not None for w in words):
        return []
    found, until = [], float(line.get('start') or 0)
    for place, word in enumerate(words):
        start, end = word.get('start'), word.get('end')
        if start is None or end is None:
            following = next((w['start'] for w in words[place + 1:] if w.get('start') is not None), line.get('end'))
            start, end = until, until if following is None else max(until, float(following))
        until = max(float(start), float(end))
        found.append(Word(float(start), until, str(word.get('text') or word.get('word')).strip(), True))
    return found


def read_words(transcript: list[dict] | None, duration: float) -> list[Word]:
    """Every word in time order. Without word times, a line's words are spread over it by their length."""
    found = []
    for line in transcript or []:
        words = _timed(line)
        if words:
            found += words
            continue
        parts = str(line.get('text') or '').split()
        start, end = float(line.get('start') or 0), float(line.get('end') or 0)
        if not parts or end <= start:
            continue
        step = (end - start) / sum(len(part) + 1 for part in parts)
        at = start
        for part in parts:
            length = (len(part) + 1) * step
            found.append(Word(at, at + length, part, False))
            at += length
    return sorted((w for w in found if 0 <= w.start < duration), key=lambda w: w.start)


def ends_sentence(word: Word) -> bool:
    return word.text.rstrip('"”’»)')[-1:] in tuple('.!?…')


def read_sentences(words: list[Word]) -> list[Sentence]:
    found, held = [], []

    def finish():
        if held:
            found.append(Sentence(held[0].start, held[-1].end, ' '.join(w.text for w in held), all(w.exact for w in held)))
            held.clear()
    for word in words:
        if held and (word.start - held[-1].end > SENTENCE_GAP or len(held) >= 28):
            finish()
        held.append(word)
        if ends_sentence(word):
            finish()
    finish()
    return found


def find_phrases(words: list[Word]) -> list[Phrase]:
    if not words:
        return []
    text, places = [], []
    length = 0
    for word in words:
        places.append(length)
        text.append(word.text)
        length += len(word.text) + 1
    whole = ' '.join(text)
    # A pause or a full stop does not end a phrase ("no. no way"), so commas and stops become spaces.
    plain = re.sub(r'[,.!?…"“”„;:]', ' ', whole)
    found = []
    latest = {}
    for kind, pattern, source in (('clip', _CLIP, plain), ('surprise', _SURPRISE, plain), ('story', _STORY, whole)):
        for match in pattern.finditer(source):
            first = bisect.bisect_right(places, match.start()) - 1
            last = bisect.bisect_right(places, max(match.start(), match.end() - 1)) - 1
            if words[last].end - words[first].start > 6:
                continue
            before = latest.get(kind)
            if before is not None and words[first].start - found[before].at < 4:
                found[before] = replace(found[before], until=max(found[before].until, words[last].end))
                continue
            latest[kind] = len(found)
            around = words[max(0, first - 3):last + 5]
            near = [w.text for w in around if words[first].start - 3 < w.end and w.start < words[last].end + 3]
            found.append(Phrase(kind, words[first].start, words[last].end,
                                ' '.join(whole[match.start():match.end()].split()), ' '.join(near), words[first].exact))
    return sorted(found, key=lambda phrase: phrase.at)


def is_repeating(text: str) -> bool:
    """Speech recognition that got stuck writes the same words again and again."""
    parts = re.findall(r'\w+', text.casefold())
    return len(parts) >= 8 and len(set(parts)) <= len(parts) * 0.4


def shorten(text: str, limit: int) -> str:
    """The words as said, without a filler at the start, ending at a clause or a whole word."""
    text = _FILLER.sub('', text.strip()) or text.strip()
    if len(text) > limit:
        cut = text[:limit + 1]
        clause = max(cut.rfind(mark) for mark in (', ', '. ', '? ', '! ', '; '))
        text = cut[:clause] if clause >= limit * 0.4 else cut[:cut.rfind(' ')] if ' ' in cut else cut[:limit]
    if text.count('"') % 2:
        text = text.replace('"', '')
    text = text.strip(' ,;:-')
    return text[:1].upper() + text[1:]


def _kind(words: list[Word], place: int) -> str | None:
    """What lies between the word before ``place`` and the word at ``place``."""
    if place == 0 or ends_sentence(words[place - 1]):
        return 'sentence'
    gap = words[place].start - words[place - 1].end if place < len(words) else float('inf')
    if gap > SENTENCE_GAP and not any(map(ends_sentence, words[max(0, place - 40):place + 40])):
        return 'sentence'
    return 'pause' if gap >= PAUSE else None


def boundaries(words: list[Word], low: float, high: float, *, opening: bool) -> list[tuple[float, str]]:
    """Every place from ``low`` to ``high`` where speech can start (or end), as (time, 'sentence' or 'pause')."""
    found = []
    first = bisect.bisect_left(words, low - 1, key=lambda word: word.start)
    for place in range(max(0, first - 1), len(words)):
        word = words[place]
        if word.start > high + 1:
            break
        before, after = (words[place - 1] if place else None, word) if opening else (
            word, words[place + 1] if place + 1 < len(words) else None)
        kind = _kind(words, place if opening else place + 1)
        if kind is None:
            continue
        if opening:
            at = max(0.0, word.start - BEFORE_SPEECH) if before is None else max(min(before.end, word.start), word.start - BEFORE_SPEECH)
        else:
            at = word.end + AFTER_SPEECH if after is None else min(max(after.start, word.end), word.end + AFTER_SPEECH)
        if low <= at <= high:
            found.append((at, kind))
    return found


def edge_kind(words: list[Word], at: float) -> str:
    """Where a cut falls: 'sentence', 'pause', 'inside a sentence', or 'no words' without a transcript."""
    if not words:
        return 'no words'
    # Times are rounded to hundredths on the way here.
    next_place = bisect.bisect_left(words, at - 0.03, key=lambda word: word.start)
    if next_place and words[next_place - 1].end > at + 0.03:
        return 'inside a sentence'
    return _kind(words, next_place) or 'inside a sentence'


def cut_is_inside_word(words: list[Word], at: float) -> bool:
    return any(w.exact and w.start < at < w.end for w in words)
