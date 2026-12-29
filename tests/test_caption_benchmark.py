import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts' / 'evaluation'))

import caption_metrics as m


def test_normalisation_treats_both_sides_alike():
    assert m.normalise_word("Don't") == m.normalise_word('dont') == ['dont']
    assert m.normalise_word('GTA 6!') == ['gta', 'six']
    assert m.normalise_word('1st') == ['first'] and m.normalise_word('20th') == ['twentieth']
    assert m.normalise_word('1,250') == ['one', 'thousand', 'two', 'hundred', 'fifty']
    assert m.normalise_word('$5') == ['five', 'dollars'] and m.normalise_word('50%') == ['fifty', 'percent']
    assert m.normalise_word('gonna') == ['going', 'to'] and m.normalise_word("'em") == ['them']
    assert m.normalise_word('Mm-hmm,') == [] and m.normalise_word('uh') == []
    assert m.normalise_word('flash-banging') == ['flash', 'banging']


def test_normalised_tokens_remember_their_source_word():
    tokens, owner = m.normalise_words(['Um,', 'day', '25', 'now.'])
    assert tokens == ['day', 'twenty', 'five', 'now']
    assert owner == [1, 2, 2, 3]


def test_censored_reference_matches_the_spoken_word_only():
    assert m.tokens_equal('f*ck', 'fuck')
    assert m.tokens_equal('bi**h', 'bitch')
    assert not m.tokens_equal('f*ck', 'duck')
    assert not m.tokens_equal('fuck', 'f*ck')


def test_alignment_counts_substitution_deletion_and_insertion():
    ref = 'the quick brown fox jumps over'.split()
    hyp = 'the quack brown jumps over it'.split()
    ops = m.align(ref, hyp)
    counts = m.error_counts(ops)
    assert (counts['equal'], counts['sub'], counts['del'], counts['ins']) == (4, 1, 1, 1)
    assert counts['ref_words'] == 6 and counts['errors'] == 3
    assert ('sub', 1, 1) in ops and ('del', 3, None) in ops and ('ins', None, 5) in ops


def test_alignment_handles_empty_sides():
    assert m.error_counts(m.align([], ['a', 'b']))['ins'] == 2
    assert m.error_counts(m.align(['a', 'b'], []))['del'] == 2
    assert m.rate(0, 0) is None


def test_term_is_wrong_when_any_of_its_words_is_wrong():
    ref = m.normalise_words('ask Tim Dillon about Tim'.split())[0]
    hyp = m.normalise_words('ask Tim Dylan about Tim'.split())[0]
    results = m.term_results(ref, m.align(ref, hyp), ['Tim Dillon', 'Speranza'])
    assert results == [('Tim Dillon', 1, False)]
    assert m.term_results(ref, m.align(ref, ref), ['Tim Dillon']) == [('Tim Dillon', 1, True)]


def test_chunk_timing_needs_the_boundary_word_to_match():
    ref = 'hello there general kenobi you are bold'.split()
    hyp = 'hello there general kenobi we are bold'.split()
    chunks = [(1.0, 2.0, 0, 1), (2.0, 3.0, 2, 3), (3.0, 4.0, 4, 6)]
    times = [(1.10, 1.4), (1.5, 1.9), (2.05, 2.5), None, (3.0, 3.2), (3.3, 3.5), (3.6, 3.95)]
    errors = m.chunk_timing_errors(chunks, m.align(ref, hyp), times)
    assert [None if o is None else round(o, 2) for o, _ in errors] == [0.10, 0.05, None]
    assert [None if e is None else round(e, 2) for _, e in errors] == [-0.10, None, -0.05]


def test_timing_summary_reports_offset_separately():
    errors = [0.30, 0.32, 0.28, 0.50]
    raw = m.timing_summary(errors)
    assert raw['within_250ms'] == 0 and raw['n'] == 4
    fixed = m.timing_summary(errors, m.percentile(errors, 50))
    assert fixed['within_100ms'] == 0.75 and fixed['within_250ms'] == 1
    assert round(fixed['median_abs_s'], 3) == 0.02


def test_words_outside_padded_caption_spans_are_found():
    times = [(0.2, 0.4), (1.1, 1.3), None, (2.6, 2.8), (5.0, 5.2)]
    assert m.outside_span_tokens(times, [(1.0, 2.0)], 0.5) == [0, 3, 4]


def test_bootstrap_interval_brackets_the_pooled_rate_and_is_repeatable():
    pairs = [(1, 20), (5, 20), (0, 10), (8, 40), (3, 15)]
    low, high = m.bootstrap_rate_ci(pairs, samples=2000)
    pooled = sum(e for e, _ in pairs) / sum(t for _, t in pairs)
    assert low < pooled < high
    assert (low, high) == m.bootstrap_rate_ci(pairs, samples=2000)
    assert m.bootstrap_rate_ci([(1, 20)]) is None
    better = [(0, 20), (2, 20), (0, 10), (4, 40), (1, 15)]
    d_low, d_high = m.bootstrap_delta_ci(pairs, better, samples=2000)
    assert d_high < 0
