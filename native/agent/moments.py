"""Suggest the parts of a recording that are worth cutting into clips.

Every suggestion rests on measured events: loud reactions, laughter, sudden quiet, dense speech, picture
change, chat bursts and phrases that were really said. The score says how strong that evidence is. It does
not say how good the clip is; the caller decides that.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right, insort
from collections import deque
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path

from native.agent import words as speech
from native.agent.media import AnalysisError
from native.agent.signals import FRAMES_PER_SECOND, Signals, media_key, read_json, read_signals, write_json

VERSION = 5
HOP = 0.2
_FRAMES_PER_HOP = round(FRAMES_PER_SECOND * HOP)
_MEMORY_SECONDS = 180
_QUIET_DB = -65.0
# How much one event of a kind can prove on its own.
_WEIGHTS = {'clip': 0.5, 'chat': 0.38, 'laughter': 0.34, 'loud': 0.32, 'surprise': 0.26, 'story': 0.16,
            'silence': 0.1, 'talk': 0.12, 'picture': 0.08}
_REACTIONS = ('clip', 'chat', 'laughter', 'loud', 'surprise', 'silence')
_LOWEST_SCORE = 0.12
# Below this a clip rests on one modest reaction, or on none.
WEAK_SCORE = 0.35
_CHAT_WINDOW = 10.0
_CHAT_DELAY = 6.0


@dataclass
class Event:
    kind: str
    start: float
    end: float
    strength: float
    reason: str
    raw: dict = field(default_factory=dict)

    @property
    def weight(self) -> float:
        return _WEIGHTS[self.kind] * self.strength


def clock(seconds: float) -> str:
    minutes, rest = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours}:{minutes:02d}:{rest:02d}' if hours else f'{minutes}:{rest:02d}'


def _ramp(value: float, low: float, high: float) -> float:
    return min(1.0, max(0.0, (value - low) / (high - low)))


def _power_levels(track) -> list[float]:
    """Level in dB for every hop, measured over 0.4 s."""
    power = [10 ** (value / 100) for value in track]
    half = _FRAMES_PER_HOP
    found = []
    for at in range(0, len(power), _FRAMES_PER_HOP):
        part = power[max(0, at - half // 2):at + half + half // 2]
        found.append(10 * math.log10(max(1e-9, sum(part) / len(part))))
    return found


class _Usual:
    """Median and upper level of the last minutes, without the silent parts."""

    def __init__(self, values: list[float], lowest: float):
        span = round(_MEMORY_SECONDS / HOP)
        window, order = deque(), []
        self.median, self.upper = [], []
        first = sorted(v for v in values[:span // 3] if v > lowest)
        for value in values:
            # The first minute is compared with itself, because nothing came before it.
            known = order if len(order) >= span // 6 else first
            if known:
                self.median.append(known[len(known) // 2])
                self.upper.append(known[int(len(known) * (0.9 if known is order else 0.75))])
            else:
                self.median.append(value)
                self.upper.append(value)
            window.append(value)
            if value > lowest:
                insort(order, value)
            if len(window) > span:
                old = window.popleft()
                if old > lowest:
                    order.pop(bisect_left(order, old))


def _runs(flags, longest_gap: int = 0):
    start = last = None
    for at, flag in enumerate(flags):
        if flag:
            if start is None:
                start = at
            elif at - last > longest_gap + 1:
                yield start, last + 1
                start = at
            last = at
    if start is not None:
        yield start, last + 1


def _loud_events(levels, usual, name) -> list[Event]:
    found = []
    heard = sorted(level for level in levels if level > _QUIET_DB)
    # After a quiet opening, plain speech is far above the minutes before. It also has to be loud for this recording.
    loud_here = heard[int(len(heard) * 0.9)] - 4 if heard else 0.0
    over = [value - max(middle + 7, upper + 2) for value, middle, upper in zip(levels, usual.median, usual.upper)]
    for start, end in _runs([value > 0 and level > -45 for value, level in zip(over, levels)], 3):
        peak = max(range(start, end), key=lambda at: levels[at])
        if end - start < 2:
            continue
        jump, above_upper = levels[peak] - usual.median[peak], levels[peak] - usual.upper[peak]
        strength = _ramp(min(above_upper, levels[peak] - loud_here), 1, 9) * (0.6 + 0.4 * _ramp((end - start) * HOP, 0.4, 2))
        found.append(Event('loud', start * HOP, end * HOP, strength,
                           f'at {clock(peak * HOP)} {name} jumps {jump:.0f} dB above the usual level of the minutes before'
                           f' ({(end - start) * HOP:.1f} s)',
                           {'at': round(peak * HOP, 1), 'seconds': round((end - start) * HOP, 1),
                            'level_db': round(levels[peak], 1), 'usual_db': round(usual.median[peak], 1),
                            'jump_db': round(jump, 1), 'above_loud_speech_db': round(above_upper, 1)}))
    return found


def _silence_events(levels, usual) -> list[Event]:
    found = []
    before = round(2 / HOP)
    quiet = [level < max(_QUIET_DB, middle - 16) for level, middle in zip(levels, usual.median)]
    for start, end in _runs(quiet):
        seconds = (end - start) * HOP
        if start < before or not 1.0 <= seconds <= 5 or end >= len(levels):
            continue
        loudest = max(levels[start - before:start])
        # A level this low is a gap in the recording, not a person who stops talking.
        if loudest < usual.upper[start] + 3 or min(levels[start:end]) < -80:
            continue
        drop = loudest - sum(levels[start:end]) / (end - start)
        found.append(Event('silence', start * HOP, end * HOP, _ramp(drop, 22, 40),
                           f'sudden quiet for {seconds:.1f} s at {clock(start * HOP)}, {drop:.0f} dB below the sound before it',
                           {'at': round(start * HOP, 1), 'seconds': round(seconds, 1), 'drop_db': round(drop, 1)}))
    return found


def _laughter_events(track) -> list[Event]:
    """Laughter repeats short bursts at a steady 3.5 to 7 per second. Speech has no such steady rhythm."""
    width, step, shortest, longest = 75, 12, 6, 16
    smooth = [track[0]] if len(track) else []
    smooth += [(track[at - 1] + 2 * track[at] + track[at + 1]) / 40 for at in range(1, len(track) - 1)]
    beats = []
    for at in range(0, len(smooth) - width, step):
        part = smooth[at:at + width]
        middle = sum(part) / width
        best = (0.0, 0)
        if middle > -62:
            part = [value - middle for value in part]
            energy = sum(value * value for value in part)
            if energy / width > 16:
                scores = [sum(a * b for a, b in zip(part, part[lag:])) / energy * width / (width - lag)
                          for lag in range(shortest, longest + 1)]
                top = max(range(len(scores)), key=scores.__getitem__)
                if 0 < top < len(scores) - 2:
                    best = (scores[top], top + shortest)
        beats.append(best)
    found = []
    steady = [score >= 0.6 for score, _ in beats]
    for start, end in _runs(steady):
        at = start
        while at < end:
            stop = at + 1
            while stop < end and abs(beats[stop][1] - beats[stop - 1][1]) <= 1:
                stop += 1
            if stop - at >= 4:
                begin, finish = at * step / FRAMES_PER_SECOND + 0.3, ((stop - 1) * step + width) / FRAMES_PER_SECOND - 0.3
                regular = sum(score for score, _ in beats[at:stop]) / (stop - at)
                lag = sum(length for _, length in beats[at:stop]) / (stop - at)
                found.append(Event('laughter', begin, finish,
                                   _ramp(regular, 0.55, 0.8) * (0.5 + 0.5 * _ramp(finish - begin, 1.2, 3)),
                                   f'{finish - begin:.1f} s that sound like laughter at {clock(begin)}'
                                   f' ({FRAMES_PER_SECOND / lag:.1f} even bursts per second)',
                                   {'at': round(begin, 1), 'seconds': round(finish - begin, 1),
                                    'bursts_per_second': round(FRAMES_PER_SECOND / lag, 1), 'evenness': round(regular, 2)}))
            at = stop
    return found


def _syllables(track, levels, usual) -> list[int]:
    """Bursts of the voice band per second: a measure of speech density that needs no transcript."""
    found = [0] * (len(track) // FRAMES_PER_SECOND + 1)
    low, high, peak, rising = 0, -1000, 0, True
    for at, value in enumerate(track):
        if rising:
            if value > high:
                high, peak = value, at
            elif high - value > 60:
                hop = min(peak // _FRAMES_PER_HOP, len(levels) - 1)
                if high / 10 > max(_QUIET_DB + 10, usual.median[hop] - 10):
                    found[peak // FRAMES_PER_SECOND] += 1
                rising, low = False, value
        elif value < low:
            low = value
        elif value - low > 60:
            rising, high, peak = True, value, at
    return found


def _talk_events(density: list[float], unit: str, floor: float, full: float) -> list[Event]:
    """Stretches of at least 20 s where somebody keeps talking."""
    span = 10
    total = [0.0]
    for value in density:
        total.append(total[-1] + value)
    average = [(total[min(len(density), at + span)] - total[at]) / span for at in range(len(density))]
    found = []
    for start, end in _runs([value >= floor for value in average], 1):
        end = min(end + span - 1, len(density))
        if end - start < 20:
            continue
        for begin in range(start, end, 60):
            stop = min(end, begin + 60)
            if stop - begin < 20:
                continue
            rate = (total[stop] - total[begin]) / (stop - begin)
            found.append(Event('talk', begin, stop, _ramp(rate, floor * 0.85, full),
                               f'dense speech from {clock(begin)} to {clock(stop)} ({rate:.1f} {unit} per second)',
                               {'at': begin, 'seconds': stop - begin, f'{unit}_per_second': round(rate, 1), 'keeps_on': [start, end]}))
    return found


def _picture_events(pictures) -> list[Event]:
    found, recent = [], deque(maxlen=90)
    for (seconds, _, change), following in zip(pictures[1:], pictures[2:] + [(None, 0, 0)]):
        usual = sorted(recent)[len(recent) // 2] if len(recent) >= 8 else None
        if usual is not None and change > max(20.0, usual * 2.2):
            found.append(Event('picture', seconds, following[0] or seconds + 1, _ramp(change / max(usual, 4), 2, 6),
                               f'the picture changes {change / max(usual, 0.5):.0f} times more than usual at {clock(seconds)}',
                               {'at': seconds, 'change': change, 'usual_change': round(usual, 1)}))
        recent.append(change)
    return found


def _chat_events(chat, duration: float) -> tuple[list[Event], list]:
    lines = sorted(((float(c['time']), max(1, int(c.get('user_count') or 1)), str(c.get('text') or ''))
                    for c in chat or [] if c.get('time') is not None and 0 <= float(c['time']) <= duration + 60),
                   key=lambda line: line[0])
    if not lines:
        return [], []
    times = [line[0] for line in lines]
    totals = [0]
    for _, people, _ in lines:
        totals.append(totals[-1] + people)

    def count(start, end):
        return totals[bisect_left(times, end)] - totals[bisect_left(times, start)]
    found, flags, facts = [], [], []
    for at in range(0, int(times[-1]) + 1):
        now = count(at, at + _CHAT_WINDOW)
        past = min(300.0, max(at - times[0], 0.0))
        if past < 60:
            whole = max(times[-1] - times[0], _CHAT_WINDOW)
            expected = (totals[-1] - now) / whole * _CHAT_WINDOW
        else:
            expected = count(at - past, at) / past * _CHAT_WINDOW
        surprise = (now - expected) / math.sqrt(expected + 1)
        facts.append((now, expected, surprise))
        flags.append(now >= 4 and surprise >= 3)
    for start, end in _runs(flags, 2):
        best = max(range(start, end), key=lambda at: facts[at][2])
        now, expected, surprise = facts[best]
        said = [text for _, _, text in lines[bisect_left(times, best):bisect_left(times, best + _CHAT_WINDOW)]]
        reactions = sum(map(speech.is_chat_reaction, said))
        strength = _ramp(surprise, 2, 9) * (0.75 + 0.25 * min(1.0, 2 * reactions / max(1, len(said))))
        begin = max(0.0, best - _CHAT_DELAY)
        found.append(Event('chat', begin, min(duration, begin + 4), strength,
                           f'chat writes {now} messages in 10 s at {clock(best)}, usual are {expected:.1f}'
                           + (f'; {reactions} are laughter or surprise' if reactions else ''),
                           {'at': best, 'messages': now, 'usual_messages': round(expected, 1), 'reactions': reactions,
                            'examples': [text[:80] for text in said[:5]]}))
    for seconds, _, text in lines:
        if speech.asks_for_clip(text):
            begin = max(0.0, seconds - 2 * _CHAT_DELAY)
            found.append(Event('clip', begin, min(duration, begin + 6), 0.8, f'chat asks for a clip at {clock(seconds)}: "{text[:80]}"',
                               {'at': round(seconds, 1), 'said': text[:80], 'by': 'chat'}))
    return [event for event in found if event.start < duration], lines


def _phrase_events(words) -> list[Event]:
    found = []
    for phrase in speech.find_phrases(words):
        about = '' if phrase.exact else 'about '
        if phrase.kind == 'clip':
            text, strength, start = f'somebody asks for a clip at {about}{clock(phrase.at)}: "{phrase.quote}"', 1.0, phrase.at - 8
        elif phrase.kind == 'surprise':
            text, strength, start = f'surprise at {about}{clock(phrase.at)}: "{phrase.quote}"', 0.9, phrase.at
        else:
            text, strength, start = f'sounds like the point of a story at {about}{clock(phrase.at)}: "{phrase.quote}"', 0.9, phrase.at
        found.append(Event(phrase.kind, max(0.0, start), phrase.until, strength, text,
                           {'at': round(phrase.at, 1), 'said': phrase.said, 'quote': phrase.quote,
                            'time_is_exact': phrase.exact, **({'by': 'speaker'} if phrase.kind == 'clip' else {})}))
    return found


@dataclass
class _Track:
    """Everything the choice of the edges needs."""
    duration: float
    levels: list
    usual: _Usual | None
    words: list
    word_starts: list

    def pauses(self, low: float, high: float) -> list[tuple[float, float, str]]:
        """Pauses as (start, end, kind). Known word times decide; the sound level decides elsewhere."""
        found = []
        exact = [w for w in self.words[max(0, bisect_left(self.word_starts, low) - 1):bisect_right(self.word_starts, high) + 1]
                 if w.exact]
        if exact:
            until = low
            for word in exact:
                if word.start - until >= 0.12:
                    found.append((until, word.start, 'between words'))
                until = max(until, word.end)
            if high - until >= 0.12:
                found.append((until, high, 'between words'))
            return found
        if self.usual is None:
            return found
        first, last = max(0, int(low / HOP)), min(len(self.levels), int(high / HOP) + 1)
        quiet = [self.levels[at] < max(_QUIET_DB, self.usual.median[at] - 9) for at in range(first, last)]
        return [((first + start) * HOP, (first + end) * HOP, 'pause in the sound') for start, end in _runs(quiet) if end - start >= 2]

    def sentence_begins(self, at: float) -> bool:
        after = bisect_left(self.word_starts, at - 0.05)
        return (after == 0 or self.words[after - 1].text[-1:] in '.!?…') if self.words else False

    def edge(self, low: float, wanted: float, high: float, *, opening: bool) -> tuple[float, str]:
        low, high = max(0.0, low), min(self.duration, high)
        wanted = min(high, max(low, wanted))
        best = None
        for start, end, kind in self.pauses(low, high):
            length = end - start
            at = max(start, end - 0.2, low) if opening else min(end, start + 0.35, high)
            if not low <= at <= high:
                continue
            cost = abs(at - wanted) / 10 - _ramp(length, 0.1, 1.2)
            if self.sentence_begins(end if opening else start + 0.05):
                cost -= 0.5
            if best is None or cost < best[0]:
                best = (cost, at, kind)
        if opening and low == 0 and (best is None or wanted / 10 < best[0]):
            return 0.0, 'start of the recording'
        if not opening and high == self.duration and best is None:
            return self.duration, 'end of the recording'
        if best:
            return best[1], best[2]
        if self.levels and high - low >= 2 * HOP:
            first, last = max(0, int(low / HOP)), min(len(self.levels), int(high / HOP) + 1)
            at = min(range(first, last), key=lambda hop: self.levels[hop] + abs(hop * HOP - wanted))
            at = min(high, max(low, (at + 0.5) * HOP))
            if not speech.cut_is_inside_word(self.words, at):
                return at, 'quietest point, no pause'
        for word in self.words[max(0, bisect_left(self.word_starts, wanted) - 1):][:3]:
            if word.exact and word.start < wanted < word.end:
                nearer = word.start if opening else word.end
                return min(self.duration, max(0.0, nearer)), 'edge of a word'
        return wanted, 'no pause found'


def _interest(events: list[Event], hops: int) -> list[float]:
    curve = [0.0] * hops
    for event in events:
        if event.kind == 'talk':
            continue
        middle, spread = (event.start + event.end) / 2, 4 + (event.end - event.start) / 2
        for at in range(max(0, int((middle - 2.5 * spread) / HOP)), min(hops, int((middle + 2.5 * spread) / HOP) + 1)):
            curve[at] += event.weight * math.exp(-((at * HOP - middle) / spread) ** 2)
    for event in events:
        if event.kind == 'talk':
            for at in range(int(event.start / HOP), min(hops, int(event.end / HOP))):
                curve[at] += event.weight * 0.5
    return curve


def _score(events: list[Event]) -> float:
    """Independent evidence adds up; a second event of the same kind counts a third."""
    doubt = 1.0
    for kind in _WEIGHTS:
        strongest = sorted((e.weight for e in events if e.kind == kind), reverse=True)[:3]
        for place, weight in enumerate(strongest):
            doubt *= 1 - weight / 3 ** place
    return 1 - doubt


def _same_talk(track: _Track, events: list[Event], one: Event, other: Event) -> bool:
    """Nobody stops talking for long between the two events."""
    first, last = min(one.end, other.end), max(one.start, other.start)
    if track.words:
        between = track.words[max(0, bisect_right(track.word_starts, first) - 1):bisect_right(track.word_starts, last) + 1]
        return all(after.start - before.end < 4 for before, after in zip(between, between[1:]))
    return any(e.kind == 'talk' and e.raw['keeps_on'][0] - 5 <= first and last <= e.raw['keeps_on'][1] + 5 for e in events)


def _core(track: _Track, events: list[Event], peak: float, longest: float) -> tuple[float, float] | None:
    """The reaction itself: the event at the peak and what follows or leads to it without a long gap."""
    near = [e for e in events if e.kind != 'talk' and e.start - 6 <= peak <= e.end + 6]
    if not near:
        near = [e for e in events if e.kind == 'talk' and e.start <= peak <= e.end]
        if not near:
            return None
        talk = max(near, key=lambda e: e.weight)
        if talk.end - talk.start <= longest:
            return talk.start, talk.end
        start = min(max(talk.start, peak - longest / 2), talk.end - longest)
        return start, start + longest
    first = max(near, key=lambda e: e.weight)
    start, end = first.start, min(first.end, first.start + longest)
    grown = True
    while grown:
        grown = False
        for event in events:
            if event.kind in ('talk', 'picture') or event.weight < 0.04:
                continue
            reach = 30 if 'story' in (event.kind, first.kind) and _same_talk(track, events, first, event) else 5
            if event.start < end + reach and event.end > start - reach and (event.start < start or event.end > end):
                wider = min(start, event.start), max(end, event.end)
                if wider[1] - wider[0] <= longest:
                    start, end = wider
                    grown = True
    return start, end


def _window(track: _Track, core, shortest: float, longest: float) -> tuple[float, float, str, str]:
    start, start_kind = track.edge(core[0] - 22, core[0] - 9, core[0] - 1.5, opening=True)
    end, end_kind = track.edge(core[1] + 0.6, core[1] + 2.5, core[1] + 9, opening=False)
    if end - start < shortest:
        need = shortest - (end - start)
        end, end_kind = track.edge(end + need * 0.4, end + need * 0.5, end + need * 0.5 + 4, opening=False)
        if end - start < shortest:
            start, start_kind = track.edge(end - shortest - 6, end - shortest, end - shortest, opening=True)
        if end - start < shortest:
            end, end_kind = track.edge(start + shortest, start + shortest, start + shortest + 6, opening=False)
    if end - start > longest:
        start, start_kind = track.edge(min(core[0] - 0.5, end - longest), end - longest, core[0], opening=True)
    if end - start > longest:
        end, end_kind = track.edge(start + longest - 8, start + longest, start + longest, opening=False)
    return start, end, start_kind, end_kind


def _cost(kind: str) -> float:
    """Seconds that a clip may grow or shrink to get from this kind of edge to a better one."""
    return {'sentence': 0.0, 'pause': 6.0}.get(kind, 15.0)


def _to_sentences(track: _Track, core, start: float, end: float, shortest: float, longest: float) -> tuple[float, float]:
    """Move the edges to the start and the end of a sentence, or to a pause, where the length limits allow it."""
    openings, closings = ([(at, abs(at - wanted) + _cost(kind)) for at, kind in [
        (wanted, speech.edge_kind(track.words, wanted)),
        *speech.boundaries(track.words, low, high, opening=opening)] if at <= track.duration]
        for wanted, low, high, opening in ((start, start - 20, core[1], True), (end, core[0], end + 20, False)))
    best, cost = (start, end), math.inf
    for opened, first in openings:
        for closed, last in closings:
            if not shortest - 0.05 <= closed - opened <= longest + 0.05:
                continue
            lost = max(0.0, opened - core[0]) + max(0.0, core[1] - closed)
            if first + last + 3 * lost < cost:
                best, cost = (opened, closed), first + last + 3 * lost
    return best


_EDGE_REASONS = {'inside a sentence': 'inside a sentence, because no sentence or pause fits the length limits there',
                 'pause': 'at a pause and not at a sentence, because no sentence fits the length limits there'}


def _still_share(pictures, start: float, end: float) -> float | None:
    inside = [change for seconds, _, change in pictures if start <= seconds <= end]
    return sum(change < 1.0 for change in inside) / len(inside) if len(inside) >= 3 else None


def _texts(sentences, start, end, core) -> tuple[str, str]:
    """Title and hook from sentences said inside the clip. Empty when nothing fitting was said."""
    margin = 0.2
    inside = [s for s in sentences if s.start >= start - margin and s.end <= end + margin
              and not speech.is_repeating(s.text)]
    ranked = []
    for sentence in inside:
        count = len(sentence.text.split())
        if count < 3:
            continue
        phrases = speech.find_phrases([speech.Word(sentence.start, sentence.start, w, False) for w in sentence.text.split()])
        value = sum({'surprise': 1.0, 'story': 1.2, 'clip': -1.0}[p.kind] for p in phrases[:2])
        value += 0.5 if '?' in sentence.text else 0
        value += 0.6 if 4 <= count <= 12 else 0
        value += 0.6 if core[0] - 3 <= sentence.start <= core[1] + 1 else 0
        value += 0.3 if _has_a_name(sentence.text) else 0
        ranked.append((value, sentence))
    if not ranked:
        return '', ''
    title = max(ranked, key=lambda r: (r[0], -r[1].start))[1]
    early = [(value - 1.5 * (s.start - start) / max(1.0, end - start), s) for value, s in ranked]
    hook = max(early, key=lambda r: (r[0], -r[1].start))[1]
    return speech.shorten(title.text, 60), speech.shorten(hook.text, 90)


def _has_a_name(text: str) -> bool:
    return any(part[:1].isupper() and part.lower() != 'i' and not part.startswith("I'") for part in text.split()[1:])


def _describe(events, start, end) -> tuple[list[str], dict]:
    order = sorted(events, key=lambda e: -e.weight)
    shown, used = [], {}
    for event in order:
        if event.weight < 0.015 or used.get(event.kind, 0) >= 2 or len(shown) == 6:
            continue
        used[event.kind] = used.get(event.kind, 0) + 1
        shown.append(event)
    signals = {}
    for event in order:
        signals.setdefault(event.kind, [])
        if len(signals[event.kind]) < 5:
            signals[event.kind].append({**event.raw, 'strength': round(event.strength, 2)})
    return [e.reason for e in sorted(shown, key=lambda e: e.start)], signals


def _choose(track, events, sentences, pictures, *, limit, shortest, longest) -> list[dict]:
    hops = max(1, math.ceil(track.duration / HOP))
    curve = _interest(events, hops)
    peaks = [at for at in range(hops) if curve[at] > 0.03 and curve[at] >= max(curve[max(0, at - 15):at + 16])]
    peaks = [at for place, at in enumerate(peaks) if place == 0 or at - peaks[place - 1] > 5]
    peaks.sort(key=lambda at: -curve[at])
    candidates = []
    for peak in peaks[:max(200, limit * 20)]:
        core = _core(track, events, peak * HOP, longest * 0.6)
        if core is None:
            continue
        start, end, *edges = _window(track, core, shortest, longest)
        if track.words:
            start, end = _to_sentences(track, core, start, end, shortest, longest)
            edges = [speech.edge_kind(track.words, at) for at in (start, end)]
        inside = [e for e in events if e.start < end and e.end > start
                  and (e.kind == 'talk' or start <= (e.start + e.end) / 2 <= end)]
        score = _score(inside)
        still = _still_share(pictures, start, end)
        if still is not None and still > 0.8:
            score *= 0.6
        candidates.append({'start': start, 'end': end, 'edges': edges, 'core': core, 'score': score,
                           'events': inside, 'still': still})
    candidates.sort(key=lambda c: -c['score'])
    picked = []
    # A neighbour of a picked clip has to be clearly better than a clip from an untouched part.
    reach = min(300.0, track.duration / max(1, limit) / 2)
    while candidates and len(picked) < limit:
        def worth(candidate):
            gap = min((max(p['start'] - candidate['end'], candidate['start'] - p['end'], 0) for p in picked), default=math.inf)
            return candidate['score'] * (1 - 0.4 * math.exp(-(gap / max(reach, 1)) ** 2))
        best = max(candidates, key=worth)
        if best['score'] < _LOWEST_SCORE:
            candidates.remove(best)
            continue
        picked.append(best)
        candidates = [c for c in candidates if c is not best and min(c['end'], best['end']) - max(c['start'], best['start']) < 1.0]
    found = []
    for pick in sorted(picked, key=lambda p: -p['score']):
        reasons, signals = _describe(pick['events'], pick['start'], pick['end'])
        title, hook = _texts(sentences, pick['start'], pick['end'], pick['core'])
        if pick['still'] is not None:
            signals['still_picture_share'] = round(pick['still'], 2)
            if pick['still'] > 0.8:
                reasons.append(f'less certain: the picture hardly moves in {pick["still"]:.0%} of the clip')
        for name, kind in zip(('starts', 'ends'), pick['edges']):
            if kind in _EDGE_REASONS:
                reasons.append(f'less certain: the clip {name} {_EDGE_REASONS[kind]}')
        said = [w for w in track.words if pick['start'] <= w.start < pick['end']]
        signals['reaction'] = {'start': round(pick['core'][0], 1), 'end': round(pick['core'][1], 1)}
        signals['edges'] = {'start': pick['edges'][0], 'end': pick['edges'][1]}
        signals['words_per_second'] = round(len(said) / (pick['end'] - pick['start']), 1) if track.words else None
        signals['word_times'] = None if not said else 'exact' if all(w.exact for w in said) else 'estimated'
        found.append({'start': round(pick['start'], 2), 'end': round(pick['end'], 2), 'score': round(pick['score'], 3),
                      'title': title, 'hook': hook, 'reasons': reasons, 'signals': signals})
    return found


def _find(found: Signals, transcript, chat, limit, shortest, longest) -> list[dict]:
    duration = found.duration
    words = speech.read_words(transcript, duration)
    word_starts = [w.start for w in words]
    levels, usual, events = [], None, []
    if found.has_sound:
        levels = _power_levels(found.voice)
        usual = _Usual(levels, _QUIET_DB)
        # In a mixed track a loud alert or the game can be the source, even while somebody speaks.
        name = 'the voice' if found.microphone else 'the sound'
        events += _loud_events(levels, usual, name) + _silence_events(levels, usual) + _laughter_events(found.voice)
    if words:
        density = [0.0] * (int(duration) + 1)
        for word in words:
            density[int(word.start)] += 1
        events += _talk_events(density, 'words', 2.6, 4.0) + _phrase_events(words)
    elif found.has_sound:
        events += _talk_events(_syllables(found.voice, levels, usual), 'syllables', 3.0, 5.0)
    events += _picture_events(found.pictures)
    events += _chat_events(chat, duration)[0]
    track = _Track(duration, levels, usual, words, word_starts)
    return _choose(track, events, speech.read_sentences(words), found.pictures, limit=limit, shortest=shortest, longest=longest)


def find_moments(media: Path, *, transcript: list[dict] | None = None, chat: list[dict] | None = None, limit: int = 10,
                 min_seconds: float = 12, max_seconds: float = 90, ffmpeg: Path, workdir: Path) -> list[dict]:
    """Return up to ``limit`` clip suggestions, best evidence first. Times are seconds from the start of ``media``.

    ``transcript`` holds {start, end, text, words?} with words as {start, end, text}; ``chat`` holds
    {time, user_count?, text}, where ``user_count`` is the number of people one entry stands for. A quiet
    recording gives fewer suggestions than ``limit``, or none.
    """
    if limit < 1 or not 0 < min_seconds <= max_seconds:
        raise AnalysisError('Choose at least one clip, and a shortest length that is not above the longest.', code='RANGE')
    media, workdir = Path(media), Path(workdir)
    key = hashlib.sha256(json.dumps([VERSION, media_key(media), transcript, chat, limit, min_seconds, max_seconds],
                                    sort_keys=True, default=str).encode()).hexdigest()[:24]
    kept = workdir / f'moments-{key}.json'
    known = read_json(kept)
    if known is not None:
        return known['moments']
    signals = read_signals(media, ffmpeg=ffmpeg, workdir=workdir)
    if signals.duration < min_seconds:
        min_seconds = signals.duration
    found = _find(signals, transcript, chat, limit, min_seconds, max_seconds)
    write_json(kept, {'moments': found})
    return found
