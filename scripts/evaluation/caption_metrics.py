"""Pure scoring core for the caption benchmark: normalisation, WER alignment, timing matching.

No media, model or product imports. ``caption_benchmark.py`` owns all I/O.
"""
from __future__ import annotations

import random
import re

# Fillers that published captions routinely drop; removed from both sides.
FILLERS = frozenset({'uh', 'um', 'uhh', 'umm', 'uhm', 'erm', 'er', 'hmm', 'hm', 'mm', 'mhm', 'mmhmm'})

# Spoken-form spellings mapped to one written form on both sides.
EQUIVALENTS = {
    'gonna': ('going', 'to'), 'wanna': ('want', 'to'), 'gotta': ('got', 'to'),
    'kinda': ('kind', 'of'), 'em': ('them',), 'ok': ('okay',), 'alright': ('all', 'right'),
    'cuz': ('because',), 'cos': ('because',), 'yea': ('yeah',), 'yep': ('yeah',), 'yup': ('yeah',),
    'til': ('until',), 'till': ('until',),
}

_ONES = ('zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen '
         'fifteen sixteen seventeen eighteen nineteen').split()
_TENS = 'twenty thirty forty fifty sixty seventy eighty ninety'.split()
_ORDINALS = {'one': 'first', 'two': 'second', 'three': 'third', 'five': 'fifth', 'eight': 'eighth',
             'nine': 'ninth', 'twelve': 'twelfth'}


def number_words(value):
    """Cardinal words for 0..999,999."""
    if value < 20:
        return [_ONES[value]]
    if value < 100:
        return [_TENS[value // 10 - 2]] + ([_ONES[value % 10]] if value % 10 else [])
    if value < 1000:
        return [_ONES[value // 100], 'hundred'] + (number_words(value % 100) if value % 100 else [])
    return number_words(value // 1000) + ['thousand'] + (number_words(value % 1000) if value % 1000 else [])


def _ordinal(words):
    last = words[-1]
    if last in _ORDINALS:
        last = _ORDINALS[last]
    elif last.endswith('y'):
        last = last[:-1] + 'ieth'
    else:
        last += 'th'
    return words[:-1] + [last]


def normalise_word(text):
    """One written word to zero or more comparison tokens.

    Lower case; apostrophes dropped (``don't`` == ``dont``); other punctuation splits;
    digits become words; ``*`` survives so a censored reference spelling can match.
    """
    text = text.lower().replace('’', "'").replace('‘', "'")
    text = text.replace('%', ' percent ').replace('&', ' and ')
    text = re.sub(r'\$\s*(\d[\d,]*)', r'\1 dollars ', text)
    text = re.sub(r'(?<=\d),(?=\d{3})', '', text).replace("'", '')
    tokens = []
    for piece in re.findall(r'[a-z0-9*]+', text):
        if re.fullmatch(r'\*+', piece):
            continue
        ordinal = re.fullmatch(r'(\d{1,6})(st|nd|rd|th)', piece)
        if ordinal:
            tokens += _ordinal(number_words(int(ordinal.group(1))))
        elif re.fullmatch(r'\d{1,6}', piece):
            tokens += number_words(int(piece))
        elif piece in EQUIVALENTS:
            tokens += EQUIVALENTS[piece]
        elif piece not in FILLERS:
            tokens.append(piece)
    return tokens


def normalise_words(words):
    """Normalise a word list; return (tokens, owner) where owner[i] indexes the source word."""
    tokens, owner = [], []
    for index, word in enumerate(words):
        for token in normalise_word(word):
            tokens.append(token)
            owner.append(index)
    return tokens, owner


def tokens_equal(ref, hyp):
    """Exact match, or a censored reference (``f*ck``) matching any letters at each ``*`` run."""
    if ref == hyp:
        return True
    if '*' in ref:
        pattern = '.+'.join(re.escape(part) for part in re.split(r'\*+', ref))
        return re.fullmatch(pattern, hyp) is not None
    return False


def align(ref, hyp):
    """Minimum edit alignment. Returns [(op, ref_index, hyp_index)], op in equal/sub/del/ins."""
    rows, cols = len(ref) + 1, len(hyp) + 1
    cost = [[0] * cols for _ in range(rows)]
    for i in range(1, rows):
        cost[i][0] = i
    for j in range(1, cols):
        cost[0][j] = j
    for i in range(1, rows):
        for j in range(1, cols):
            same = tokens_equal(ref[i - 1], hyp[j - 1])
            cost[i][j] = min(cost[i - 1][j - 1] + (0 if same else 1), cost[i - 1][j] + 1, cost[i][j - 1] + 1)
    ops, i, j = [], len(ref), len(hyp)
    while i or j:
        if i and j and tokens_equal(ref[i - 1], hyp[j - 1]) and cost[i][j] == cost[i - 1][j - 1]:
            ops.append(('equal', i - 1, j - 1)); i -= 1; j -= 1
        elif i and j and cost[i][j] == cost[i - 1][j - 1] + 1:
            ops.append(('sub', i - 1, j - 1)); i -= 1; j -= 1
        elif i and cost[i][j] == cost[i - 1][j] + 1:
            ops.append(('del', i - 1, None)); i -= 1
        else:
            ops.append(('ins', None, j - 1)); j -= 1
    ops.reverse()
    return ops


def error_counts(ops):
    counts = {'equal': 0, 'sub': 0, 'del': 0, 'ins': 0}
    for op, _, _ in ops:
        counts[op] += 1
    counts['ref_words'] = counts['equal'] + counts['sub'] + counts['del']
    counts['errors'] = counts['sub'] + counts['del'] + counts['ins']
    return counts


def rate(errors, total):
    return errors / total if total else None


def term_results(ref_tokens, ops, terms):
    """Each reference occurrence of a term is correct only if all its tokens matched exactly.

    ``terms`` are written forms; returns [(term, ref_start_index, correct)].
    """
    matched = {i for op, i, _ in ops if op == 'equal'}
    results = []
    for term in terms:
        needle = normalise_words(term.split())[0]
        if not needle:
            continue
        for start in range(len(ref_tokens) - len(needle) + 1):
            if ref_tokens[start:start + len(needle)] == needle:
                results.append((term, start, all(start + k in matched for k in range(len(needle)))))
    return results


def chunk_timing_errors(chunks, ops, hyp_times):
    """Signed errors (hypothesis minus reference, seconds) at chunk onset and chunk end.

    ``chunks``: [(start_s, end_s, first_ref_token, last_ref_token)].
    ``hyp_times``: per hypothesis token (start_s, end_s) or None when unaligned.
    A chunk scores an onset only when its first reference token matched exactly and that
    word has a time; likewise the end needs its last token. Unscored sides are None.
    """
    match = {i: j for op, i, j in ops if op == 'equal'}
    errors = []
    for start, end, first, last in chunks:
        onset = finish = None
        if first in match and hyp_times[match[first]] is not None:
            onset = hyp_times[match[first]][0] - start
        if last in match and hyp_times[match[last]] is not None:
            finish = hyp_times[match[last]][1] - end
        errors.append((onset, finish))
    return errors


def percentile(values, q):
    """Linear-interpolated percentile of a non-empty list, q in [0, 100]."""
    ordered = sorted(values)
    position = (len(ordered) - 1) * q / 100
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def timing_summary(errors, offset=0.0):
    """Absolute-error summary of signed errors after removing ``offset``."""
    if not errors:
        return {'n': 0}
    residual = [abs(e - offset) for e in errors]
    return {'n': len(errors), 'offset_removed_s': offset,
            'median_abs_s': percentile(residual, 50), 'p90_abs_s': percentile(residual, 90),
            'within_100ms': sum(r <= 0.100 for r in residual) / len(residual),
            'within_250ms': sum(r <= 0.250 for r in residual) / len(residual)}


def outside_span_tokens(hyp_times, spans, pad):
    """Indices of timed hypothesis tokens whose midpoint is outside every padded span."""
    outside = []
    for index, times in enumerate(hyp_times):
        if times is None:
            continue
        middle = (times[0] + times[1]) / 2
        if not any(start - pad <= middle <= end + pad for start, end in spans):
            outside.append(index)
    return outside


def bootstrap_rate_ci(pairs, *, samples=10000, seed=20261204, alpha=0.05):
    """Percentile CI of pooled errors/total over clips resampled with replacement.

    ``pairs``: per clip (errors, total). Returns (low, high) or None for fewer than 2 clips.
    """
    pairs = [p for p in pairs if p[1]]
    if len(pairs) < 2:
        return None
    rng = random.Random(seed)
    rates = []
    for _ in range(samples):
        draw = [pairs[rng.randrange(len(pairs))] for _ in pairs]
        rates.append(sum(e for e, _ in draw) / sum(t for _, t in draw))
    return percentile(rates, 100 * alpha / 2), percentile(rates, 100 * (1 - alpha / 2))


def bootstrap_delta_ci(pairs_a, pairs_b, *, samples=10000, seed=20261204, alpha=0.05):
    """Paired CI of pooled rate(b) - rate(a); both lists cover the same clips in the same order."""
    keep = [k for k in range(len(pairs_a)) if pairs_a[k][1] and pairs_b[k][1]]
    if len(keep) < 2:
        return None
    rng = random.Random(seed)
    deltas = []
    for _ in range(samples):
        draw = [keep[rng.randrange(len(keep))] for _ in keep]
        a = sum(pairs_a[k][0] for k in draw) / sum(pairs_a[k][1] for k in draw)
        b = sum(pairs_b[k][0] for k in draw) / sum(pairs_b[k][1] for k in draw)
        deltas.append(b - a)
    return percentile(deltas, 100 * alpha / 2), percentile(deltas, 100 * (1 - alpha / 2))
