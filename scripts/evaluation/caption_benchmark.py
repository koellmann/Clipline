"""Caption accuracy benchmark for Clipline's local caption profiles.

Four steps, each a subcommand, all working inside one evidence folder (``--root``):

  extract   Find burned-in caption states in a finished clip (needs opencv + rapidocr;
            run it with a private Python that has them). Writes states.json and
            contact sheets for a person to read and correct.
  cpu       Write a CPU profile and runtime manifest that reuse the installed caption venv.
  run       Transcribe every reference clip through the product path
            (CaptionRuntime.verify -> CaptionAudioPreparer.prepare -> CaptionClient.run).
  score     Score the stored hypotheses against the references; writes results.json
            and results.md.

References are ``<root>/references/<clip>.reference.json``. See the README beside them.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid

REPO_ROOT = Path(__file__).resolve().parents[2]
for entry in (str(REPO_ROOT), str(Path(__file__).resolve().parent)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import caption_metrics as metrics  # noqa: E402

NAMESPACE = uuid.UUID('6f0d0f0a-5d0b-4c53-9d2e-0b1f5c1e2026')
LOCAL = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'clipline'
INSTALLED_MANIFESTS = {
    'quick': LOCAL / 'creator' / 'runtime-manifests' / 'caption-02-cuda-small-en.json',
    'large': LOCAL / 'creator' / 'runtime-manifests' / 'caption-01-cuda-large-v3.json',
}
VARIANTS = ('none', 'full', 'heldout')


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf8'))


def write_json(path, value):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n', encoding='utf8')


def load_references(root, only=None):
    references = {}
    for path in sorted((Path(root) / 'references').glob('*.reference.json')):
        value = read_json(path)
        if only and value['clip'] not in only:
            continue
        references[value['clip']] = value
    if not references:
        raise SystemExit('No references found under ' + str(Path(root) / 'references'))
    return references


def pooled(references):
    """Clips that count toward pooled numbers; paired contrasts are scored but kept apart."""
    return [clip for clip, ref in references.items() if ref.get('pooled', True)]


def heldout_halves(references):
    """Deterministic split: pooled clips sorted by name, alternating halves."""
    return {clip: index % 2 for index, clip in enumerate(sorted(pooled(references)))}


def hint_terms(references, variant, clip):
    """Kit vocabulary a clip is transcribed with under a hint variant."""
    if variant == 'none':
        return []
    halves = heldout_halves(references)
    terms = []
    for other in sorted(pooled(references)):
        if variant == 'heldout' and halves[other] == halves.get(clip, 0):
            continue
        for term in references[other].get('terms', []):
            if term not in terms:
                terms.append(term)
    return terms


# --------------------------------------------------------------------------- extract

def _blocks(lines):
    """Merge OCR lines that stack vertically into caption blocks: (box, text, score)."""
    lines = sorted(lines, key=lambda item: item[0][1])
    blocks = []
    for box, text, score in lines:
        height = box[3] - box[1]
        for block in blocks:
            b = block[0]
            overlap = min(b[2], box[2]) - max(b[0], box[0])
            if box[1] - b[3] < 0.6 * height and overlap > 0.3 * min(b[2] - b[0], box[2] - box[0]):
                block[0] = [min(b[0], box[0]), min(b[1], box[1]), max(b[2], box[2]), max(b[3], box[3])]
                block[1] += ' ' + text
                block[2] = min(block[2], score)
                block[3] = max(block[3], height)
                break
        else:
            blocks.append([list(box), text, score, height])
    return blocks


def _iou(a, b):
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    return w * h / ((a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - w * h)


def extract(args):
    import cv2
    import numpy as np
    from rapidocr_onnxruntime import RapidOCR

    out = Path(args.root) / 'references' / (args.clip + '.extract')
    out.mkdir(parents=True, exist_ok=True)
    probe = json.loads(subprocess.run(
        [args.ffprobe, '-v', 'error', '-select_streams', 'v:0', '-show_entries',
         'stream=width,height,r_frame_rate', '-of', 'json', args.video],
        capture_output=True, text=True, check=True).stdout)['streams'][0]
    num, den = (int(x) for x in probe['r_frame_rate'].split('/'))
    fps = num / den
    width = args.width
    height = round(width * probe['height'] / probe['width'] / 2) * 2
    command = [args.ffmpeg, '-v', 'error', '-i', args.video]
    if args.end is not None:
        command += ['-t', str(args.end)]
    command += ['-vf', f'scale={width}:{height}', '-pix_fmt', 'bgr24', '-f', 'rawvideo', '-']
    left, top, right, bottom = (float(x) for x in args.region.split(','))
    process = subprocess.Popen(command, stdout=subprocess.PIPE)
    ocr = RapidOCR()
    grays, tracks, open_tracks = [], [], []
    index = 0
    while True:
        raw = process.stdout.read(width * height * 3)
        if len(raw) < width * height * 3:
            break
        frame = np.frombuffer(raw, np.uint8).reshape(height, width, 3)
        grays.append(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY))
        if index % args.step == 0:
            result, _ = ocr(frame)
            lines = []
            for points, text, score in result or []:
                xs = [p[0] for p in points]
                ys = [p[1] for p in points]
                lines.append(([min(xs), min(ys), max(xs), max(ys)], text.strip(), float(score)))
            for box, text, score, line_height in _blocks(lines):
                centre_x, centre_y = (box[0] + box[2]) / 2 / width, (box[1] + box[3]) / 2 / height
                if (line_height < args.min_height or not text
                        or not (left <= centre_x <= right and top <= centre_y <= bottom)):
                    continue
                for track in open_tracks:
                    same = difflib.SequenceMatcher(None, track['texts'][-1].lower(), text.lower()).ratio()
                    if same >= 0.75 and _iou(track['box'], box) > 0.3:
                        break
                else:
                    track = {'first': index, 'texts': [], 'box': box, 'best': -1.0}
                    open_tracks.append(track)
                    tracks.append(track)
                track['last'] = index
                track['texts'].append(text)
                track['box'] = [min(track['box'][0], box[0]), min(track['box'][1], box[1]),
                                max(track['box'][2], box[2]), max(track['box'][3], box[3])]
                if score > track['best']:
                    track['best'] = score
                    track['best_index'] = index
                    pad = 6
                    x0, y0 = max(0, int(box[0]) - pad), max(0, int(box[1]) - pad)
                    x1, y1 = min(width, int(box[2]) + pad), min(height, int(box[3]) + pad)
                    track['crop'] = frame[y0:y1, x0:x1].copy()
                    track['crop_box'] = [x0, y0, x1, y1]
            # A caption may be misread on a frame or two; keep its track open across that gap.
            open_tracks = [t for t in open_tracks if index - t['last'] <= 2 * args.step]
        index += 1
    process.wait()
    total = len(grays)

    def edges(frame_index, box):
        x0, y0, x1, y1 = box
        return cv2.Canny(grays[frame_index][y0:y1, x0:x1], 80, 200)

    def present(frame_index, reference, box):
        if not 0 <= frame_index < total or not reference.any():
            return False
        seen = cv2.dilate(edges(frame_index, box), np.ones((3, 3), np.uint8))
        return (reference & seen).sum() / reference.sum() >= args.presence

    states = []
    for track in tracks:
        box = track['crop_box']
        reference = edges(track['best_index'], box)
        first, last = track['first'], track['last']
        # Refine each end at native frame rate, but only inside the gap to the next OCR sample.
        for _ in range(args.step - 1):
            if present(first - 1, reference, box):
                first -= 1
            else:
                break
        for _ in range(args.step - 1):
            if present(last + 1, reference, box):
                last += 1
            else:
                break
        texts = track['texts']
        text = max(set(texts), key=texts.count)
        states.append({'first_frame': first, 'last_frame': last,
                       'start_s': round(first / fps, 4), 'end_s': round((last + 1) / fps, 4),
                       'ocr_text': text, 'ocr_readings': len(texts), 'ocr_variants': sorted(set(texts)),
                       'box': [round(v * probe['width'] / width) for v in box],
                       'crop': track['crop']})
    states.sort(key=lambda s: (s['first_frame'], s['box'][1]))
    font = cv2.FONT_HERSHEY_SIMPLEX
    for sheet_index in range(0, len(states), args.per_sheet):
        group = states[sheet_index:sheet_index + args.per_sheet]
        columns = [group[:(len(group) + 1) // 2], group[(len(group) + 1) // 2:]]
        drawn = []
        for column in columns:
            rows = []
            for state in column:
                crop = state['crop']
                scale = min(2.0, width / crop.shape[1])
                crop = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
                label = np.full((24, width, 3), 40, np.uint8)
                number = states.index(state) + 1
                state['id'] = number
                text = f"#{number} {state['start_s']:.2f}-{state['end_s']:.2f} OCR: {state['ocr_text']}"
                cv2.putText(label, text[:72], (4, 17), font, 0.42, (0, 255, 255), 1, cv2.LINE_AA)
                padded = np.full((crop.shape[0] + 8, width, 3), 40, np.uint8)
                padded[:crop.shape[0], :crop.shape[1]] = crop
                rows += [label, padded]
            drawn.append(np.vstack(rows) if rows else np.full((1, width, 3), 40, np.uint8))
        tall = max(column.shape[0] for column in drawn)
        canvas = np.full((tall, 2 * width + 20, 3), 40, np.uint8)
        canvas[:drawn[0].shape[0], :width] = drawn[0]
        canvas[:drawn[1].shape[0], width + 20:] = drawn[1]
        cv2.imwrite(str(out / f'sheet_{sheet_index // args.per_sheet + 1:02d}.jpg'), canvas)
    for state in states:
        del state['crop']
    write_json(out / 'states.json', {'clip': args.clip, 'video': args.video, 'frame_rate': probe['r_frame_rate'],
                                     'frames': total, 'duration_s': round(total / fps, 4),
                                     'ocr_every_n_frames': args.step, 'states': states})
    print(json.dumps({'clip': args.clip, 'frames': total, 'states': len(states), 'out': str(out)}))


# --------------------------------------------------------------------------- cpu profile

def make_cpu_profile(args):
    from native.services.caption_runtime import load_caption_runtime
    from native.services.caption_worker.evidence import hash_file

    quick = read_json(INSTALLED_MANIFESTS['quick'])
    profile = read_json(quick['profile']['path'])
    cuda_roles = {item['role'] for item in profile['cuda_runtime']}
    profile['id'] = 'best-local-cpu-small-en-v1'
    profile['assets'] = [asset for asset in profile['assets'] if asset['role'] not in cuda_roles]
    del profile['cuda_runtime']
    out = Path(args.root) / 'cpu-profile'
    profile_path = out / 'best-local-cpu-small-en-v1.json'
    write_json(profile_path, profile)
    manifest = dict(quick)
    manifest['purpose'] = 'Benchmark-only CPU int8 WhisperX caption runtime reusing the installed venv'
    manifest['display_name'] = 'CPU (Whisper Small.en int8)'
    manifest['profile'] = {'path': str(profile_path.resolve()), 'sha256': hash_file(profile_path)}
    manifest['assets_verified'] = [a for a in quick['assets_verified'] if a['role'] not in cuda_roles]
    manifest['limits'] = ['Benchmark profile; not installed in the product workspace.']
    manifest_path = out / 'caption-cpu-small-en.json'
    write_json(manifest_path, manifest)
    load_caption_runtime(manifest_path).verify()
    print(str(manifest_path))


# --------------------------------------------------------------------------- run

def gpu_sample():
    try:
        line = subprocess.run(
            ['nvidia-smi', '--query-gpu=memory.used,utilization.gpu', '--format=csv,noheader,nounits'],
            capture_output=True, text=True, timeout=10).stdout.strip().splitlines()[0]
        used, utilisation = (int(x) for x in line.split(','))
        return {'memory_used_mib': used, 'utilisation_percent': utilisation}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


class GpuPeak:
    """Whole-GPU memory high-water mark while a run is active (WDDM hides per-process use)."""
    def __init__(self):
        self.peak = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._poll, daemon=True)

    def _poll(self):
        while not self._stop.is_set():
            sample = gpu_sample()
            if sample and (self.peak is None or sample['memory_used_mib'] > self.peak):
                self.peak = sample['memory_used_mib']
            self._stop.wait(0.25)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()


def vocabulary_revision(terms):
    from native.services.caption_worker.evidence import digest
    descriptor = json.dumps({'vocabulary': terms}, sort_keys=True)
    kit_id = str(uuid.uuid5(NAMESPACE, 'kit:' + descriptor))
    return ({'kit_id': kit_id, 'version': 1},
            {'schema': 1, 'kit_id': kit_id, 'version': 1,
             'descriptor_sha256': hashlib.sha256(descriptor.encode('utf8')).hexdigest(),
             'vocabulary_sha256': digest(terms), 'terms': terms})


def run(args):
    from native.services.caption_audio import CaptionAudioPreparer
    from native.services.caption_runtime import load_caption_runtime
    from native.services.caption_worker.client import CaptionClient
    from native.services.caption_worker.evidence import hash_file

    root = Path(args.root)
    references = load_references(root, args.clips)
    manifests = dict(INSTALLED_MANIFESTS, cpu=root / 'cpu-profile' / 'caption-cpu-small-en.json')
    source_hashes = {}
    for profile in args.profiles:
        runtime = load_caption_runtime(manifests[profile])
        runtime.verify()
        for variant in args.variants:
            for clip, reference in references.items():
                target = root / 'runs' / profile / variant / clip
                if (target / 'result.json').exists():
                    continue
                target.mkdir(parents=True, exist_ok=True)
                source = Path(reference['source'])
                if clip not in source_hashes:
                    source_hashes[clip] = hash_file(source)
                start_us, end_us = CaptionAudioPreparer.cover_range(
                    round(reference['range']['start_s'] * 1_000_000),
                    round(reference['range']['end_s'] * 1_000_000),
                    round(reference['audio']['duration_s'] * 1_000_000))
                selection = {
                    'asset_id': str(uuid.uuid5(NAMESPACE, 'asset:' + clip)),
                    'source_path': str(source), 'source_sha256': source_hashes[clip],
                    'stream_index': reference['audio']['stream_index'],
                    'channels': list(range(reference['audio']['channels'])), 'mix': 'mixed',
                    'start_us': start_us, 'end_us': end_us,
                    'profile_path': runtime.profile[0], 'profile_sha256': runtime.profile[1]}
                terms = hint_terms(references, variant, clip)
                if terms:
                    selection['kit_revision'], selection['vocabulary_revision'] = vocabulary_revision(terms)
                gpu_start = gpu_sample()
                wall = time.perf_counter()
                prepared = CaptionAudioPreparer(runtime.ffmpeg[0], runtime.ffprobe[0], python=runtime.python[0]) \
                    .prepare(selection, target / 'prepare')
                result = {'profile': profile, 'display_name': runtime.display_name, 'variant': variant,
                          'clip': clip, 'hint_terms': terms, 'gpu_at_start': gpu_start,
                          'prepare_state': prepared.state, 'prepare_error': prepared.error_code}
                if prepared.state == 'complete':
                    request = prepared.load_request()
                    with GpuPeak() as gpu:
                        outcome = CaptionClient(runtime.python[0], runtime.worker[0]) \
                            .run(request, target / 'caption', timeout=900)
                    result.update(state=outcome.state, error_code=outcome.error_code,
                                  evidence_directory=str(outcome.directory), gpu_peak_memory_mib=gpu.peak)
                    hypothesis = outcome.load('hypothesis')
                    alignment = outcome.load('alignment')
                    if hypothesis is not None:
                        aligned = {w['word_id']: w for w in (alignment or {}).get('words', [])}
                        words = []
                        for word in hypothesis['words']:
                            timing = aligned.get(word['id'], {}).get('timing', {})
                            if timing.get('status') == 'aligned':
                                span, origin = (timing['start_us'], timing['end_us']), 'forced_alignment'
                            elif word['asr_start_us'] is not None:
                                span, origin = (word['asr_start_us'], word['asr_end_us']), 'asr_word_timestamp'
                            else:
                                span, origin = None, 'none'
                            words.append({'text': word['text'], 'timing_source': origin,
                                          'start_s': span[0] / 1_000_000 if span else None,
                                          'end_s': span[1] / 1_000_000 if span else None})
                        runtime_record = (alignment or hypothesis)['runtime']
                        result.update(words=words, text=' '.join(s['text'].strip() for s in hypothesis['segments']),
                                      phase_seconds=runtime_record['phase_seconds'],
                                      device=runtime_record['device'],
                                      compute_type=runtime_record['actual_compute_type'],
                                      asr_hints=runtime_record.get('asr_hints'),
                                      alignment_correspondence=(alignment or {}).get('correspondence'))
                result['wall_seconds'] = time.perf_counter() - wall
                result['audio_seconds'] = (end_us - start_us) / 1_000_000
                write_json(target / 'result.json', result)
                print(profile, variant, clip, result.get('state', prepared.state), result.get('error_code'),
                      round(result['wall_seconds'], 1), flush=True)


# --------------------------------------------------------------------------- score

def reference_tokens(reference):
    """(tokens, chunk rows) for the speech chunks, in on-screen order."""
    tokens, chunks = [], []
    speech = sorted((c for c in reference['chunks'] if c['kind'] == 'speech'), key=lambda c: c['start_s'])
    for chunk in speech:
        chunk_tokens = metrics.normalise_words(chunk['text'].split())[0]
        if not chunk_tokens:
            continue
        chunks.append((chunk['start_s'], chunk['end_s'], len(tokens), len(tokens) + len(chunk_tokens) - 1))
        tokens += chunk_tokens
    return tokens, chunks


def score_clip(reference, result, terms, hinted, pad):
    ref_tokens, chunks = reference_tokens(reference)
    hyp_tokens, owner = metrics.normalise_words([w['text'] for w in result['words']])
    times = []
    for index in owner:
        word = result['words'][index]
        times.append((word['start_s'], word['end_s']) if word['start_s'] is not None else None)
    spans = [(start, end) for start, end, _, _ in chunks]
    outside = set(metrics.outside_span_tokens(times, spans, pad))
    inside = [k for k in range(len(hyp_tokens)) if k not in outside]
    ops_all = metrics.align(ref_tokens, hyp_tokens)
    ops = metrics.align(ref_tokens, [hyp_tokens[k] for k in inside])
    inside_times = [times[k] for k in inside]
    term_rows = metrics.term_results(ref_tokens, ops, terms)
    timing = metrics.chunk_timing_errors(chunks, ops, inside_times)
    hit = {i for op, i, _ in ops if op != 'del'}
    captioned_seconds = sum(end - start for start, end in spans)
    examples = []
    for op, i, j in ops:
        if op == 'sub':
            examples.append(f'{ref_tokens[i]}->{hyp_tokens[inside[j]]}')
        elif op == 'del':
            examples.append(f'-{ref_tokens[i]}')
        elif op == 'ins':
            examples.append(f'+{hyp_tokens[inside[j]]}')
    return {
        'captioned': metrics.error_counts(ops), 'all_words': metrics.error_counts(ops_all),
        'terms': [{'term': t, 'correct': ok, 'hinted': t in hinted} for t, _, ok in term_rows],
        'onset_errors_s': [o for o, _ in timing if o is not None],
        'end_errors_s': [e for _, e in timing if e is not None],
        'chunks': len(chunks),
        'chunks_fully_missed': sum(all(k not in hit for k in range(first, last + 1)) for _, _, first, last in chunks),
        'outside_caption_words': [hyp_tokens[k] for k in sorted(outside)],
        'uncaptioned_seconds': result['audio_seconds'] - captioned_seconds,
        'untimed_hyp_tokens': sum(t is None for t in times),
        'forced_alignment_words': sum(w['timing_source'] == 'forced_alignment' for w in result['words']),
        'hyp_words': len(result['words']), 'errors': examples,
        'phase_seconds': result['phase_seconds'], 'wall_seconds': result['wall_seconds'],
        'audio_seconds': result['audio_seconds'], 'gpu_peak_memory_mib': result.get('gpu_peak_memory_mib'),
        'gpu_at_start': result.get('gpu_at_start'), 'hypothesis_text': result['text']}


def median(values):
    return metrics.percentile(values, 50) if values else None


def summarise(clips):
    """Pooled numbers for one profile and hint variant over the given per-clip scores."""
    names = sorted(clips)
    summary = {'clips': len(names)}
    for key in ('captioned', 'all_words'):
        total = {k: sum(clips[c][key][k] for c in names) for k in ('equal', 'sub', 'del', 'ins', 'ref_words', 'errors')}
        pairs = [(clips[c][key]['errors'], clips[c][key]['ref_words']) for c in names]
        total['wer'] = metrics.rate(total['errors'], total['ref_words'])
        total['wer_ci95'] = metrics.bootstrap_rate_ci(pairs)
        summary[key] = total
    terms = [t for c in names for t in clips[c]['terms']]
    summary['terms'] = {'occurrences': len(terms), 'errors': sum(not t['correct'] for t in terms),
                        'error_rate': metrics.rate(sum(not t['correct'] for t in terms), len(terms)),
                        'hinted_occurrences': sum(t['hinted'] for t in terms),
                        'hinted_errors': sum(t['hinted'] and not t['correct'] for t in terms)}
    onset = [e for c in names for e in clips[c]['onset_errors_s']]
    end = [e for c in names for e in clips[c]['end_errors_s']]
    per_clip_removed = [e - median(clips[c]['onset_errors_s']) for c in names for e in clips[c]['onset_errors_s']]
    summary['timing'] = {
        'chunks': sum(clips[c]['chunks'] for c in names),
        'onset_constant_offset_s': median(onset), 'end_constant_offset_s': median(end),
        'onset_raw': metrics.timing_summary(onset),
        'onset_pooled_offset_removed': metrics.timing_summary(onset, median(onset) or 0.0),
        'onset_per_clip_offset_removed': metrics.timing_summary(per_clip_removed),
        'end_raw': metrics.timing_summary(end),
        'end_pooled_offset_removed': metrics.timing_summary(end, median(end) or 0.0)}
    uncaptioned = sum(clips[c]['uncaptioned_seconds'] for c in names)
    outside = sum(len(clips[c]['outside_caption_words']) for c in names)
    summary['outside_caption'] = {'words': outside, 'uncaptioned_seconds': uncaptioned,
                                  'words_per_uncaptioned_minute': outside / uncaptioned * 60 if uncaptioned else None}
    summary['missed'] = {'deleted_words': summary['captioned']['del'],
                         'deleted_share': metrics.rate(summary['captioned']['del'], summary['captioned']['ref_words']),
                         'chunks_fully_missed': sum(clips[c]['chunks_fully_missed'] for c in names)}
    audio = sum(clips[c]['audio_seconds'] for c in names)
    phases = {k: [clips[c]['phase_seconds'].get(k) for c in names] for k in ('asr_model_load', 'asr_inference', 'alignment_cpu')}
    work = sum(x or 0 for x in phases['asr_inference']) + sum(x or 0 for x in phases['alignment_cpu'])
    peaks = [clips[c]['gpu_peak_memory_mib'] for c in names if clips[c]['gpu_peak_memory_mib'] is not None]
    starts = [clips[c]['gpu_at_start'] for c in names if clips[c]['gpu_at_start']]
    summary['runtime'] = {
        'audio_seconds': audio,
        'model_load_median_s': median([x for x in phases['asr_model_load'] if x is not None]),
        'recognition_total_s': sum(x or 0 for x in phases['asr_inference']),
        'alignment_total_s': sum(x or 0 for x in phases['alignment_cpu']),
        'real_time_factor_recognition_plus_alignment': work / audio,
        'real_time_factor_wall': sum(clips[c]['wall_seconds'] for c in names) / audio,
        'gpu_peak_memory_mib_max': max(peaks) if peaks else None,
        'gpu_memory_at_start_mib_median': median([s['memory_used_mib'] for s in starts]),
        'gpu_utilisation_at_start_percent_max': max((s['utilisation_percent'] for s in starts), default=None)}
    return summary


def score(args):
    root = Path(args.root)
    references = load_references(root)
    terms = sorted({t for clip in pooled(references) for t in references[clip].get('terms', [])})
    per_clip, failures = {}, []
    for path in sorted((root / 'runs').glob('*/*/*/result.json')):
        result = read_json(path)
        if result['clip'] not in references:
            continue
        key = (result['profile'], result['variant'])
        if 'words' not in result or result.get('state') != 'complete':
            failures.append({'profile': key[0], 'variant': key[1], 'clip': result['clip'],
                             'state': result.get('state', result['prepare_state']),
                             'error_code': result.get('error_code') or result.get('prepare_error')})
            if 'words' not in result:
                continue
        per_clip.setdefault(key, {})[result['clip']] = score_clip(
            references[result['clip']], result, terms, set(result['hint_terms']), args.pad)
    keep = set(pooled(references))
    summaries = {key: summarise({c: v for c, v in clips.items() if c in keep}) for key, clips in per_clip.items()}
    hints = []
    for (profile, variant), clips in per_clip.items():
        base = per_clip.get((profile, 'none'))
        if variant == 'none' or not base:
            continue
        names = sorted(set(clips) & set(base) & keep)
        rows = []
        for clip in names:
            before, after = base[clip], clips[clip]
            rows.append({'clip': clip,
                         'wer_none': metrics.rate(before['captioned']['errors'], before['captioned']['ref_words']),
                         'wer_hints': metrics.rate(after['captioned']['errors'], after['captioned']['ref_words']),
                         'term_errors_none': sum(not t['correct'] for t in before['terms']),
                         'term_errors_hints': sum(not t['correct'] for t in after['terms']),
                         'term_occurrences': len(after['terms']),
                         'hinted_term_occurrences': sum(t['hinted'] for t in after['terms']),
                         'hinted_term_errors_none': sum(not b['correct'] for b, a in zip(before['terms'], after['terms']) if a['hinted']),
                         'hinted_term_errors_hints': sum(a['hinted'] and not a['correct'] for a in after['terms'])})
        pairs = lambda source, key='captioned': [(source[c][key]['errors'], source[c][key]['ref_words']) for c in names]
        term_pairs = lambda source: [(sum(not t['correct'] for t in source[c]['terms']), len(source[c]['terms'])) for c in names]
        hints.append({'profile': profile, 'variant': variant, 'per_clip': rows,
                      'wer_delta': summaries[(profile, variant)]['captioned']['wer'] - summaries[(profile, 'none')]['captioned']['wer'],
                      'wer_delta_ci95': metrics.bootstrap_delta_ci(pairs(base), pairs(clips)),
                      'term_error_delta_ci95': metrics.bootstrap_delta_ci(term_pairs(base), term_pairs(clips))})
    comparisons = []
    profiles = sorted({p for p, v in per_clip if v == 'none'})
    for a in profiles:
        for b in profiles:
            if a < b:
                names = sorted(set(per_clip[(a, 'none')]) & set(per_clip[(b, 'none')]) & keep)
                pa = [(per_clip[(a, 'none')][c]['captioned']['errors'], per_clip[(a, 'none')][c]['captioned']['ref_words']) for c in names]
                pb = [(per_clip[(b, 'none')][c]['captioned']['errors'], per_clip[(b, 'none')][c]['captioned']['ref_words']) for c in names]
                comparisons.append({'a': a, 'b': b, 'wer_b_minus_a': sum(e for e, _ in pb) / sum(t for _, t in pb) - sum(e for e, _ in pa) / sum(t for _, t in pa),
                                    'ci95': metrics.bootstrap_delta_ci(pa, pb)})
    results = {
        'generated_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'outside_span_pad_s': args.pad, 'term_list': terms,
        'pooled_clips': sorted(keep), 'heldout_halves': heldout_halves(references),
        'references': {clip: {'speech_chunks': len(reference_tokens(ref)[1]),
                              'reference_words': len(reference_tokens(ref)[0]),
                              'conditions': ref.get('conditions', []), 'pooled': ref.get('pooled', True)}
                       for clip, ref in references.items()},
        'failures': failures,
        'summaries': [{'profile': p, 'variant': v, **s} for (p, v), s in sorted(summaries.items())],
        'profile_comparisons_no_hints': comparisons, 'hints': hints,
        'per_clip': [{'profile': p, 'variant': v, 'clip': c, **s}
                     for (p, v), clips in sorted(per_clip.items()) for c, s in sorted(clips.items())]}
    write_json(root / 'results.json', results)
    (root / 'results.md').write_text(render(results), encoding='utf8')
    print(str(root / 'results.json'))


def pct(value):
    return '-' if value is None else f'{100 * value:.1f}%'


def ms(value):
    return '-' if value is None else f'{1000 * value:+.0f} ms' if value < 0 or value > 0 else '0 ms'


def render(results):
    lines = ['## Accuracy by profile and hint variant (pooled clips, captioned spans)', '',
             '| Profile | Hints | Ref words | Sub | Del | Ins | WER | 95% CI | WER incl. words outside captions | Term errors |',
             '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for s in results['summaries']:
        c, ci = s['captioned'], s['captioned']['wer_ci95']
        lines.append(f"| {s['profile']} | {s['variant']} | {c['ref_words']} | {c['sub']} | {c['del']} | {c['ins']} | "
                     f"{pct(c['wer'])} | {pct(ci[0]) + ' to ' + pct(ci[1]) if ci else '-'} | {pct(s['all_words']['wer'])} | "
                     f"{s['terms']['errors']}/{s['terms']['occurrences']} ({pct(s['terms']['error_rate'])}) |")
    lines += ['', '## Timing against caption-chunk onset and end (no hints)', '',
              '| Profile | Onsets scored | Constant offset | Median abs | p90 abs | Within 100 ms | Within 250 ms | '
              'After offset removed: median | p90 | within 100 ms | within 250 ms | End offset | End median abs | End p90 abs |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for s in results['summaries']:
        if s['variant'] != 'none':
            continue
        t = s['timing']
        raw, fixed, end = t['onset_raw'], t['onset_pooled_offset_removed'], t['end_raw']
        if not raw['n']:
            continue
        lines.append(f"| {s['profile']} | {raw['n']}/{t['chunks']} | {ms(t['onset_constant_offset_s'])} | "
                     f"{1000 * raw['median_abs_s']:.0f} ms | {1000 * raw['p90_abs_s']:.0f} ms | {pct(raw['within_100ms'])} | {pct(raw['within_250ms'])} | "
                     f"{1000 * fixed['median_abs_s']:.0f} ms | {1000 * fixed['p90_abs_s']:.0f} ms | {pct(fixed['within_100ms'])} | {pct(fixed['within_250ms'])} | "
                     f"{ms(t['end_constant_offset_s'])} | {1000 * end['median_abs_s']:.0f} ms | {1000 * end['p90_abs_s']:.0f} ms |")
    lines += ['', '## Words outside captions, missed words, runtime (no hints)', '',
              '| Profile | Words outside captioned spans | per uncaptioned minute | Missed ref words | Chunks fully missed | '
              'Model load (median) | Recognition | Alignment | RTF (recognition + alignment) | RTF (wall, incl. load) | Peak GPU memory | GPU memory at start |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for s in results['summaries']:
        if s['variant'] != 'none':
            continue
        o, m, r = s['outside_caption'], s['missed'], s['runtime']
        per_minute = '-' if o['words_per_uncaptioned_minute'] is None else f"{o['words_per_uncaptioned_minute']:.1f}"
        lines.append(f"| {s['profile']} | {o['words']} | {per_minute} | {m['deleted_words']} ({pct(m['deleted_share'])}) | "
                     f"{m['chunks_fully_missed']}/{s['timing']['chunks']} | {r['model_load_median_s']:.2f} s | {r['recognition_total_s']:.1f} s | "
                     f"{r['alignment_total_s']:.1f} s | {r['real_time_factor_recognition_plus_alignment']:.3f} | {r['real_time_factor_wall']:.3f} | "
                     f"{r['gpu_peak_memory_mib_max']} MiB | {r['gpu_memory_at_start_mib_median']:.0f} MiB |")
    lines += ['', '## Per-clip WER (captioned spans, no hints)', '']
    profiles = sorted({r['profile'] for r in results['per_clip']})
    lines += ['| Clip | Ref words | ' + ' | '.join(profiles) + ' |', '| --- | --- | ' + ' | '.join('---' for _ in profiles) + ' |']
    for clip, info in results['references'].items():
        cells = []
        for profile in profiles:
            row = next((r for r in results['per_clip'] if (r['profile'], r['variant'], r['clip']) == (profile, 'none', clip)), None)
            cells.append(pct(metrics.rate(row['captioned']['errors'], row['captioned']['ref_words'])) if row else '-')
        lines.append(f"| {clip}{'' if info['pooled'] else ' (not pooled)'} | {info['reference_words']} | " + ' | '.join(cells) + ' |')
    lines += ['', '## Vocabulary hints: change against no hints', '',
              '| Profile | Variant | WER change | 95% CI | Term errors none -> hints | Hinted-term errors none -> hints |',
              '| --- | --- | --- | --- | --- | --- |']
    for h in results['hints']:
        ci = h['wer_delta_ci95']
        rows = h['per_clip']
        lines.append(f"| {h['profile']} | {h['variant']} | {100 * h['wer_delta']:+.1f} pt | "
                     f"{f'{100 * ci[0]:+.1f} to {100 * ci[1]:+.1f} pt' if ci else '-'} | "
                     f"{sum(r['term_errors_none'] for r in rows)} -> {sum(r['term_errors_hints'] for r in rows)} of {sum(r['term_occurrences'] for r in rows)} | "
                     f"{sum(r['hinted_term_errors_none'] for r in rows)} -> {sum(r['hinted_term_errors_hints'] for r in rows)} of {sum(r['hinted_term_occurrences'] for r in rows)} |")
    lines += ['', '### Per-clip hint deltas', '',
              '| Profile | Variant | Clip | WER none | WER hints | Term errors none | Term errors hints | Term occurrences (hinted) |',
              '| --- | --- | --- | --- | --- | --- | --- | --- |']
    for h in results['hints']:
        for r in h['per_clip']:
            lines.append(f"| {h['profile']} | {h['variant']} | {r['clip']} | {pct(r['wer_none'])} | {pct(r['wer_hints'])} | "
                         f"{r['term_errors_none']} | {r['term_errors_hints']} | {r['term_occurrences']} ({r['hinted_term_occurrences']}) |")
    if results['failures']:
        lines += ['', '## Runs that did not complete', '']
        lines += [f"- {f['profile']} / {f['variant']} / {f['clip']}: {f['state']} ({f['error_code']})" for f in results['failures']]
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--root', required=True, help='Evidence folder holding references/, runs/ and results')
    commands = parser.add_subparsers(dest='command', required=True)
    e = commands.add_parser('extract')
    e.add_argument('--video', required=True)
    e.add_argument('--clip', required=True)
    e.add_argument('--ffmpeg', default='ffmpeg')
    e.add_argument('--ffprobe', default='ffprobe')
    e.add_argument('--width', type=int, default=540, help='Analysis width in pixels')
    e.add_argument('--step', type=int, default=4, help='Read text on every Nth frame; ends are refined on every frame')
    e.add_argument('--min-height', type=float, default=14, help='Ignore text lines shorter than this at analysis width')
    e.add_argument('--presence', type=float, default=0.6, help='Share of caption edges that must persist in a frame')
    e.add_argument('--per-sheet', type=int, default=40)
    e.add_argument('--end', type=float, help='Stop after this many seconds of the clip')
    e.add_argument('--region', default='0,0,1,1',
                   help='left,top,right,bottom as frame fractions; text centred outside is ignored')
    e.set_defaults(handler=extract)
    c = commands.add_parser('cpu')
    c.set_defaults(handler=make_cpu_profile)
    r = commands.add_parser('run')
    r.add_argument('--profiles', nargs='+', choices=('quick', 'large', 'cpu'), default=['quick', 'large', 'cpu'])
    r.add_argument('--variants', nargs='+', choices=VARIANTS, default=list(VARIANTS))
    r.add_argument('--clips', nargs='+')
    r.set_defaults(handler=run)
    s = commands.add_parser('score')
    s.add_argument('--pad', type=float, default=0.5,
                   help='Seconds around a caption span inside which a hypothesis word still counts as captioned speech')
    s.set_defaults(handler=score)
    args = parser.parse_args(argv)
    args.handler(args)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
