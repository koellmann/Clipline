"""Release gate 4 evidence: intake breadth through the real intake path.

Regenerates the fixture matrix with FFmpeg, runs every fixture through
probe -> convert range -> shared file with origin -> Prepare Moment, measures
the converted range (frame count, landmark position, A/V offset, kept audio
track) and writes ``results.json`` plus ``report.md``.

    python scripts/evaluation/run_intake_matrix.py --out <folder> [--large-dir <folder>] \
        [--bin-dir <native release dir>] fixtures matrix scale vod limits report

``limits`` needs ``--bin-dir`` (clipline-creator-kit.exe, clipline-export-snapshot.exe).
Nothing here signs in to Twitch or touches the default Clipline workspace.
"""
from __future__ import annotations

import argparse
from fractions import Fraction
import functools
import http.server
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
import uuid

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy

from native.core.twitch_inbox import TwitchVod
from native.services.caption_worker.evidence import digest, hash_file
from native.services.export_recipes import MASTER_4K_RECIPE_ID, export_recipe
from native.services.source_moment_preparation import RangeRequired, SourceMomentPreparation
from native.services.twitch_intake_client import LONG_PROFILE, MOMENT_SOURCE_PROFILE
from native.services.vod_slicer import (
    MIX_ALL_TRACKS, SliceError, inspect_recording, slice_local_recording, slice_vod_range,
)
from native.services.workspace_library import WorkspaceLibrary
from scripts.evaluation.intake_fixtures import (
    BURST_HZ, FIXTURES, TRACK_TONES, build, build_refusals, fixture_path,
)

FFMPEG = shutil.which('ffmpeg')
FFPROBE = shutil.which('ffprobe')


def background(function, *args, **kwargs):
    """Library and intake services refuse the main thread."""
    box = {}
    def run():
        try:
            box['value'] = function(*args, **kwargs)
        except BaseException as error:
            box['error'] = error
    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    if 'error' in box:
        raise box['error']
    return box['value']


def probe(path):
    return json.loads(subprocess.check_output(
        [FFPROBE, '-v', 'error', '-count_packets', '-show_streams', '-show_format', '-of', 'json', str(path)],
        encoding='utf-8'))


def stream_facts(path):
    data = probe(path)
    video = next(s for s in data['streams'] if s['codec_type'] == 'video')
    audios = [s for s in data['streams'] if s['codec_type'] == 'audio']
    return {
        'container': data['format']['format_name'], 'bytes': int(data['format']['size']),
        'duration': float(data['format']['duration']), 'video_codec': video['codec_name'],
        'pix_fmt': video.get('pix_fmt'), 'width': video['width'], 'height': video['height'],
        'avg_frame_rate': video['avg_frame_rate'], 'r_frame_rate': video['r_frame_rate'],
        'video_start_time': video.get('start_time'), 'video_frames': int(video.get('nb_read_packets', 0)),
        'sample_aspect_ratio': video.get('sample_aspect_ratio'),
        'audio': [{'codec': a['codec_name'], 'channels': a['channels'], 'sample_rate': a['sample_rate'],
                   'start_time': a.get('start_time'), 'title': (a.get('tags') or {}).get('title', '')} for a in audios],
    }


def audio_samples(path, start, seconds):
    raw = subprocess.check_output([FFMPEG, '-v', 'error', '-ss', f'{start:.6f}', '-i', str(path), '-t', f'{seconds:.6f}',
                                   '-map', '0:a:0', '-ac', '1', '-ar', '48000', '-f', 's16le', '-'])
    return numpy.frombuffer(raw, dtype='<i2').astype(numpy.float64) / 32768


def burst_time(path, expected):
    """Onset of the 2500 Hz landmark, in seconds, searched within 2 s of ``expected``."""
    start = max(0.0, expected - 2)
    samples = audio_samples(path, start, 4)
    if not len(samples):
        return None
    carrier = numpy.exp(-2j * numpy.pi * BURST_HZ * numpy.arange(len(samples)) / 48000)
    window = 240
    envelope = numpy.abs(numpy.convolve(samples * carrier, numpy.ones(window) / window, mode='valid'))
    above = numpy.nonzero(envelope > 0.15)[0]
    # The 5 ms window crosses half amplitude when half of it is inside the burst.
    return None if not len(above) else start + (above[0] + window / 2) / 48000


def track_tones(path, at):
    """Relative level of each identity tone over one second that holds no landmark."""
    samples = audio_samples(path, at, 1.0)[:48000]
    if len(samples) < 48000:
        return {}
    spectrum = numpy.abs(numpy.fft.rfft(samples)) / 24000
    return {str(tone): round(float(spectrum[tone]), 4) for tone in TRACK_TONES}


def flash_time(path, expected):
    """Onset of the white top-left box in file time, searched within 2 s of ``expected``. Works for any frame timing."""
    start = max(0.0, expected - 2)
    text = subprocess.check_output([FFMPEG, '-v', 'error', '-ss', f'{start:.6f}', '-i', str(path), '-t', '4', '-map', '0:v:0',
                                    '-vf', 'crop=48:48:8:8,signalstats,metadata=mode=print:key=lavfi.signalstats.YAVG:file=-',
                                    '-f', 'null', '-'], encoding='utf-8')
    at = None
    for line in text.splitlines():
        if line.startswith('frame:'):
            at = float(line.rsplit('pts_time:', 1)[1])
        elif line.startswith('lavfi.signalstats.YAVG=') and float(line.split('=', 1)[1]) > 128:
            return start + at
    return None


def check_slice(path, provenance, source, t0, *, kept_tone=None):
    """Measure one converted range against the same landmarks measured in its source.

    The landmark is generated at ``t0``, but a container may place it a few milliseconds later
    (Matroska shifts every stream by the AAC encoder delay), so the source file is the reference.
    """
    facts = stream_facts(path)
    rate = Fraction(facts['avg_frame_rate'])
    frame = float(1 / rate)
    begin = provenance['actual_start_us'] / 1_000_000
    wanted = provenance['actual_end_us'] / 1_000_000 - begin
    source_video, source_audio = flash_time(source, t0), (burst_time(source, t0) if facts['audio'] else None)
    checks = {
        'frame_rate': facts['avg_frame_rate'], 'constant_frame_rate': facts['avg_frame_rate'] == facts['r_frame_rate'],
        'frames': facts['video_frames'], 'frames_expected': round(wanted * rate),
        'zero_origin': Fraction(facts['video_start_time']) == 0 and all(Fraction(a['start_time']) == 0 for a in facts['audio']),
        'format': [facts['container'].split(',')[0], facts['video_codec'], facts['pix_fmt'], facts['sample_aspect_ratio'],
                   [(a['codec'], a['channels']) for a in facts['audio']]],
        'video_landmark_expected_s': None if source_video is None else round(source_video - begin, 6),
    }
    video_at = None if source_video is None else flash_time(path, source_video - begin)
    checks['video_landmark_s'] = video_at
    passed = (abs(checks['frames'] - checks['frames_expected']) <= 1 and checks['zero_origin'] and checks['constant_frame_rate']
              and video_at is not None and abs(video_at - (source_video - begin)) <= frame + 1e-6)
    if facts['audio']:
        audio_at = None if source_audio is None else burst_time(path, source_audio - begin)
        checks['audio_landmark_expected_s'] = None if source_audio is None else round(source_audio - begin, 6)
        checks['audio_landmark_s'] = None if audio_at is None else round(audio_at, 6)
        measured = audio_at is not None and video_at is not None
        checks['source_av_offset_ms'] = None if source_audio is None or source_video is None else round((source_audio - source_video) * 1000, 2)
        checks['av_offset_ms'] = round((audio_at - video_at) * 1000, 2) if measured else None
        # Sync is judged as the change against the source, within one output frame.
        checks['av_offset_change_ms'] = round(checks['av_offset_ms'] - checks['source_av_offset_ms'], 2) if measured else None
        passed = passed and measured and abs(audio_at - (source_audio - begin)) <= frame \
            and abs(checks['av_offset_change_ms']) <= frame * 1000
        tones = track_tones(path, max(0.0, source_audio - begin - 1.5)) if measured else {}
        checks['identity_tones'] = tones
        if kept_tone is not None:
            loud = sorted(tone for tone, level in tones.items() if level > 0.03)
            checks['kept_tones'] = loud
            passed = passed and loud == sorted(str(tone) for tone in kept_tone)
    checks['passed'] = bool(passed)
    return facts, checks


class Bench:
    """A private workspace, its preparation service and one Kit per source frame size."""
    def __init__(self, out: Path, bin_dir: Path | None):
        self.out, self.bin_dir = out, bin_dir
        self.workspace = WorkspaceLibrary(out / 'workspace')
        self.service = SourceMomentPreparation(self.workspace, python=Path(sys.executable))
        self.slices = self.workspace.directory / 'slices'
        self.kits = {}

    def kit(self, source: Path, width: int, height: int):
        key = (width, height)
        if key not in self.kits:
            if self.bin_dir is not None:
                from native.services.signature_kit import create_and_register_signature_kit
                setup, _ = background(create_and_register_signature_kit, self.workspace,
                                      helper_exe=self.bin_dir / 'clipline-creator-kit.exe', seed_media=source,
                                      name=f'Gate 4 {width}x{height} {uuid.uuid4().hex[:6]}', source_width=width,
                                      source_height=height)
            else:
                from native.services.creator_kit_setup import CreatorKitSetup
                from native.services.signature_kit import build_signature_profile
                template = self.workspace.directory / 'templates' / f'placeholder_{width}x{height}.fcproj'
                template.parent.mkdir(parents=True, exist_ok=True)
                template.write_text(json.dumps({'placeholder': [width, height]}), encoding='utf8')
                setup = background(CreatorKitSetup(self.workspace).save, name=f'Gate 4 {width}x{height} {uuid.uuid4().hex[:6]}',
                                   vocabulary=[], profiles=[build_signature_profile(source_width=width, source_height=height)],
                                   template_path=str(template))
            self.kits[key] = setup
        return self.kits[key]

    def admit(self, sliced, title):
        """Converted range -> shared file with origin -> Prepare Moment -> saved Moment."""
        asset = background(self.service.add_slice, sliced)
        return self.prepare(asset.id, sliced.path, title)

    def prepare(self, asset_id, path, title):
        context = background(self.service.inspect_local, asset_id)
        if isinstance(context, RangeRequired):
            return None, context
        source = context.source
        setup = self.kit(Path(path), source.facts['video']['width'], source.facts['video']['height'])
        choice = background(self.service.kit, setup.kit_id, setup.version)
        profile = choice.profiles[0]
        moment = background(self.service.create, asset_id=asset_id, expected_source_ticket=source.ticket, title=title,
                            source_in_us=0, source_out_us=source.duration_us, kit_id=choice.kit_id, kit_version=choice.version,
                            profile_id=profile[0], scene_key=profile[1], expected_kit_sha256=choice.descriptor_sha256)
        def stored_records():
            with self.workspace._library() as library:
                return library.source_slice(asset_id), library.moment_origin(moment.id)
        stored, origin = background(stored_records)
        return {'moment_id': moment.id, 'asset_id': asset_id, 'source_out_us': source.duration_us,
                'origin_kind': origin['kind'], 'stored_slice_origin': stored, 'profile': profile[:2]}, context


def run_fixtures(args, results):
    made = {}
    for fixture in FIXTURES:
        started = time.time()
        path = build(fixture, args.out / 'fixtures', args.large_dir / 'fixtures', ffmpeg=FFMPEG)
        made[fixture.name] = {'path': str(path), 'bytes': path.stat().st_size, 'build_seconds': round(time.time() - started, 1)}
    refusals = build_refusals(args.out / 'fixtures' / 'refusals', ffmpeg=FFMPEG)
    results['fixtures'] = made
    results['refusal_fixtures'] = {name: str(path) for name, path in refusals.items()}


def run_matrix(args, results):
    bench = Bench(args.out, args.bin_dir)
    rows = []
    for fixture in FIXTURES:
        if fixture.name.startswith('engine-'):
            continue
        path = fixture_path(fixture, args.out / 'fixtures', args.large_dir / 'fixtures')
        row = {'name': fixture.name, 'note': fixture.note, 'input': stream_facts(path)}
        speech = 1 if fixture.tracks > 1 else None
        try:
            started = time.time()
            sliced = slice_local_recording(
                path, bench.slices / f'{fixture.name}_{uuid.uuid4().hex[:8]}.mp4', start_us=(fixture.t0 - 3) * 1_000_000,
                end_us=(fixture.t0 + 4) * 1_000_000, pre_handle_us=2_000_000, post_handle_us=2_000_000,
                speech_audio_ordinal=speech)
            row['convert_seconds'] = round(time.time() - started, 2)
            row['provenance'] = sliced.provenance
            kept = None if not fixture.tracks else [TRACK_TONES[speech or 0]]
            row['slice'], row['checks'] = check_slice(sliced.path, sliced.provenance, path, fixture.t0, kept_tone=kept)
            row['moment'], _ = bench.admit(sliced, f'Gate 4 {fixture.name}')
            stored = row['moment'].pop('stored_slice_origin')
            row['provenance_stored'] = stored == json.loads(json.dumps(sliced.provenance))
            row['outcome'] = 'moment' if row['checks']['passed'] and row['provenance_stored'] else 'check-failed'
        except SliceError as refusal:
            row['outcome'], row['reason'], row['code'] = 'refused', str(refusal), refusal.code
        rows.append(row)
        print(fixture.name, row['outcome'], row.get('checks', {}).get('av_offset_ms'), flush=True)

    # The same recording with every track mixed, and with a range that runs past both ends.
    obs = next(f for f in FIXTURES if f.name == 'obs-4-track-mkv')
    path = fixture_path(obs, args.out / 'fixtures', args.large_dir / 'fixtures')
    sliced = slice_local_recording(path, bench.slices / f'obs_mix_{uuid.uuid4().hex[:8]}.mp4', start_us=12_000_000,
                                   end_us=19_000_000, pre_handle_us=2_000_000, post_handle_us=2_000_000,
                                   speech_audio_ordinal=MIX_ALL_TRACKS)
    facts, checks = check_slice(sliced.path, sliced.provenance, path, obs.t0, kept_tone=TRACK_TONES)
    rows.append({'name': 'obs-4-track-mkv (all tracks mixed)', 'input': stream_facts(path), 'slice': facts, 'checks': checks,
                 'provenance': sliced.provenance, 'outcome': 'moment' if checks['passed'] else 'check-failed'})
    sliced = slice_local_recording(path, bench.slices / f'obs_clamped_{uuid.uuid4().hex[:8]}.mp4', start_us=2_000_000,
                                   end_us=29_000_000, pre_handle_us=5_000_000, post_handle_us=5_000_000, speech_audio_ordinal=1)
    facts, checks = check_slice(sliced.path, sliced.provenance, path, obs.t0, kept_tone=[TRACK_TONES[1]])
    checks['clamped_to_file'] = (sliced.provenance['actual_start_us'], sliced.provenance['actual_end_us']) == (0, sliced.provenance['original_media']['duration_us'])
    rows.append({'name': 'obs-4-track-mkv (handles past both ends)', 'input': stream_facts(path), 'slice': facts, 'checks': checks,
                 'provenance': sliced.provenance, 'outcome': 'moment' if checks['passed'] and checks['clamped_to_file'] else 'check-failed'})

    # A file already in the Moment format is admitted as it is; anything else asks for a range.
    direct = []
    for name in ('h264-mp4-30', 'hevc-8bit-mp4', 'over-2-gib-mkv', 'long-65-min-mp4'):
        fixture = next(f for f in FIXTURES if f.name == name)
        path = fixture_path(fixture, args.out / 'fixtures', args.large_dir / 'fixtures')
        started = time.time()
        asset = background(bench.workspace.register_file, str(path))
        moment, context = bench.prepare(asset.id, path, f'Gate 4 direct {name}')
        direct.append({'name': name, 'seconds': round(time.time() - started, 1),
                       'outcome': 'moment without conversion' if moment else 'asks for a range',
                       'moment_id': moment and moment['moment_id']})
        print('direct', direct[-1], flush=True)

    refused = []
    for name, path in build_refusals(args.out / 'fixtures' / 'refusals', ffmpeg=FFMPEG).items():
        try:
            inspect_recording(path)
            refused.append({'name': name, 'outcome': 'ADMITTED (unexpected)'})
        except SliceError as refusal:
            refused.append({'name': name, 'outcome': 'refused', 'code': refusal.code, 'reason': str(refusal)})
    long = next(f for f in FIXTURES if f.name == 'long-65-min-mp4')
    path = fixture_path(long, args.out / 'fixtures', args.large_dir / 'fixtures')
    limit = MOMENT_SOURCE_PROFILE['max_duration_us']
    for name, request in (('range longer than a Moment', dict(start_us=0, end_us=limit + 60_000_000)),
                          ('start after the end of the file', dict(start_us=4000_000_000, end_us=4010_000_000)),
                          ('audio track that is not in the file', dict(start_us=0, end_us=5_000_000, speech_audio_ordinal=3))):
        try:
            slice_local_recording(path, bench.slices / 'never.mp4', **request)
            refused.append({'name': name, 'outcome': 'ADMITTED (unexpected)'})
        except SliceError as refusal:
            refused.append({'name': name, 'outcome': 'refused', 'code': refusal.code, 'reason': str(refusal)})
    results['matrix'] = rows
    results['direct_admission'] = direct
    results['refusals'] = refused


def run_scale(args, results):
    """Recordings at the size and duration limits of the convertible profile, made by stream copy."""
    bench = Bench(args.out, None)
    rows = []
    for name, base, loops in (('11.9 hour recording', 'long-65-min-mp4', 11), ('38 GiB recording', 'over-2-gib-mkv', 17)):
        fixture = next(f for f in FIXTURES if f.name == base)
        source = fixture_path(fixture, args.out / 'fixtures', args.large_dir / 'fixtures')
        path = source.with_name(f'scale_{loops}x_{source.name}')
        if not path.is_file():
            part = path.with_name('part-' + path.name)
            subprocess.run([FFMPEG, '-y', '-v', 'error', '-stream_loop', str(loops - 1), '-i', str(source), '-map', '0',
                            '-c', 'copy', str(part)], check=True)
            part.replace(path)
        row = {'name': name, 'input': stream_facts(path)}
        # The landmark of the last repeat: the far end of the file.
        t0 = fixture.duration * (loops - 1) + fixture.t0
        try:
            started = time.time()
            sliced = slice_local_recording(path, bench.slices / f'scale_{uuid.uuid4().hex[:8]}.mp4',
                                           start_us=(t0 - 3) * 1_000_000, end_us=(t0 + 4) * 1_000_000,
                                           pre_handle_us=2_000_000, post_handle_us=2_000_000,
                                           speech_audio_ordinal=1 if fixture.tracks > 1 else None)
            row['convert_seconds'] = round(time.time() - started, 2)
            row['slice'], row['checks'] = check_slice(sliced.path, sliced.provenance, path, t0)
            row['provenance'] = sliced.provenance
            row['outcome'] = 'moment source' if row['checks']['passed'] else 'check-failed'
        except SliceError as refusal:
            row['outcome'], row['reason'], row['code'] = 'refused', str(refusal), refusal.code
        rows.append(row)
        print(name, row['outcome'], row.get('checks'), flush=True)
    results['scale'] = rows


def export_both(bin_dir: Path, project: Path, directory: Path):
    """Open the saved project headlessly, then render landscape and portrait with the pinned 4K recipe."""
    recipe_sha = digest(export_recipe(MASTER_4K_RECIPE_ID))
    process = subprocess.Popen([str(bin_dir / 'clipline-export-snapshot.exe'), str(project)], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=(directory / 'export.stderr.log').open('wb'))
    try:
        def exchange(line):
            process.stdin.write(line + b'\n')
            process.stdin.flush()
            return json.loads(process.stdout.readline().decode('utf8'))
        started = time.time()
        ready = exchange(b'start')
        if ready.get('event') != 'ready':
            raise RuntimeError(f'Unexpected ready event: {str(ready)[:400]}')
        opened = time.time() - started
        observation = ready['observation']
        owner = observation['validation']['owners'][0]
        outputs = [{'composition': name, 'sequence': owner['sequences'][name], 'path': str(directory / f'{name}.mp4')}
                   for name in ('landscape', 'portrait')]
        captured = exchange(json.dumps({
            'expectedProjectPath': str(project), 'expectedRevision': observation['revision'],
            'expectedLinksRevisions': [{'owner': owner['owner'], 'revision': owner['linksRevision']}],
            'expectedSnapshotSHA256': hash_file(project), 'expectedOwnerMetadataSHA256': observation['ownerMetadataSHA256'],
            'expectedRecipeSHA256': recipe_sha, 'outputs': outputs}).encode('utf8'))
        if captured.get('event') != 'captured':
            raise RuntimeError(f'Unexpected capture event: {str(captured)[:400]}')
        started = time.time()
        result = exchange(b'render')
        rendered = time.time() - started
        process.wait(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
    receipt = result.get('result') or {}
    return {'open_seconds': round(opened, 2), 'render_seconds': round(rendered, 1), 'state': receipt.get('state'),
            'performance': [output.get('performance') for output in receipt.get('outputs', [])],
            'outputs': {output['composition']: output['path'] for output in outputs},
            'failure': None if receipt.get('state') == 'completed' else str(result)[:800]}


def run_limits(args, results):
    if args.bin_dir is None:
        raise SystemExit('limits needs --bin-dir')
    from native.services import native_moment
    bench = Bench(args.out, args.bin_dir)
    fixture = next(f for f in FIXTURES if f.name == 'engine-30-min-mkv')
    path = fixture_path(fixture, args.out / 'fixtures', args.large_dir / 'fixtures')
    rows = results.setdefault('limits', [])
    for minutes in args.minutes:
        row = {'minutes': minutes, 'recording': stream_facts(path)}
        rows[:] = [old for old in rows if old['minutes'] != minutes] + [row]
        directory = args.out / 'limits' / f'{minutes:g}min_{uuid.uuid4().hex[:6]}'
        directory.mkdir(parents=True)
        length = int(minutes * 60_000_000)
        # Centre the range on the landmark so the export can be checked half-way in.
        start = fixture.t0 * 1_000_000 - length // 2
        started = time.time()
        sliced = slice_local_recording(path, bench.slices / f'limit_{minutes:g}min_{uuid.uuid4().hex[:8]}.mp4', start_us=start,
                                       end_us=start + length, pre_handle_us=0, post_handle_us=0, speech_audio_ordinal=1)
        row['convert_seconds'] = round(time.time() - started, 1)
        row['slice'], row['slice_checks'] = check_slice(sliced.path, sliced.provenance, path, fixture.t0, kept_tone=[TRACK_TONES[1]])
        started = time.time()
        row['moment'], _ = bench.admit(sliced, f'Gate 4 limit {minutes:g} min')
        row['moment'].pop('stored_slice_origin')
        row['prepare_seconds'] = round(time.time() - started, 1)

        def request():
            with bench.workspace._library() as library:
                moment = library.moment(row['moment']['moment_id'])
                facts = native_moment.admission(library, moment.id, moment.revision, *row['moment']['profile'])
                return native_moment.request_value(facts, *row['moment']['profile'])
        request_path = directory / 'instantiate.json'
        request_path.write_text(json.dumps(background(request)), encoding='utf8')
        project = directory / 'moment.fcproj'
        started = time.time()
        created = subprocess.run([str(args.bin_dir / 'clipline-creator-kit.exe'), 'instantiate', str(request_path), str(project)],
                                 capture_output=True, encoding='utf-8', errors='replace', timeout=900)
        row['instantiate_seconds'] = round(time.time() - started, 1)
        row['instantiate'] = 'pass' if created.returncode == 0 and json.loads(created.stdout).get('status') == 'pass' \
            else (created.stderr or created.stdout)[:600]
        save(args, results)
        if row['instantiate'] != 'pass':
            continue
        row['export'] = export_both(args.bin_dir, project.resolve(), directory.resolve())
        row['exports'] = {}
        half = length / 2_000_000
        for name, output in row['export']['outputs'].items():
            if not Path(output).is_file():
                continue
            facts = stream_facts(output)
            rate = Fraction(facts['avg_frame_rate'])
            audio_at = burst_time(output, half)
            row['exports'][name] = {
                **{key: facts[key] for key in ('bytes', 'duration', 'video_codec', 'width', 'height', 'avg_frame_rate', 'video_frames')},
                'frames_expected': round(length / 1_000_000 * rate), 'audio_landmark_s': audio_at,
                'audio_landmark_expected_s': half, 'mic_tone_kept': track_tones(output, half - 1.5),
                'passed': bool(abs(facts['video_frames'] - round(length / 1_000_000 * rate)) <= 1 and audio_at is not None
                               and abs(audio_at - half) <= float(1 / rate) + 0.025),
            }
        row['outcome'] = 'pass' if row['export']['state'] == 'completed' and len(row['exports']) == 2 \
            and all(output['passed'] for output in row['exports'].values()) and row['slice_checks']['passed'] else 'fail'
        save(args, results)
        print(minutes, row['outcome'], row['export'], flush=True)


HELIX_VOD = {'id': '2345678901', 'user_id': '12345', 'user_login': 'gate4', 'title': 'Recorded Helix payload',
             'created_at': '2026-11-30T20:00:00Z', 'duration': '2m0s', 'view_count': 3,
             'url': 'https://www.twitch.tv/videos/2345678901'}


def helix_markers(markers):
    return {'data': [{'user_id': '12345', 'user_login': 'gate4', 'videos': [{'video_id': HELIX_VOD['id'], 'markers': markers}]}],
            'pagination': {}}


def run_vod(args, results):
    """Everything after the Helix request and before Twitch's media servers, with a local HLS stand-in."""
    from unittest.mock import patch
    from native.services import twitch_api
    from native.services.vod_slicer import marker_window
    bench = Bench(args.out, args.bin_dir)
    site = args.out / 'vod-stand-in'
    playlist = site / 'vod.m3u8'
    t0 = 60
    if not playlist.is_file():
        site.mkdir(parents=True, exist_ok=True)
        from scripts.evaluation.intake_fixtures import Fixture, _audio, _video
        stand_in = Fixture('vod', 'vod', 120, t0, size='1280x720', rate='60')
        subprocess.run([FFMPEG, '-y', '-v', 'error', '-f', 'lavfi', '-i', _video(stand_in), '-f', 'lavfi', '-i', _audio(stand_in, 0),
                        '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-g', '120', '-c:a', 'aac', '-b:a', '160k',
                        '-f', 'hls', '-hls_time', '10', '-hls_playlist_type', 'vod',
                        '-hls_segment_filename', str(site / 'seg_%03d.ts'), str(playlist)], check=True)
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(site))
    handler.log_message = lambda *a, **k: None
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_address[1]}'
    rows = []
    try:
        with patch.object(twitch_api, '_get', return_value={'data': [HELIX_VOD], 'pagination': {}}):
            vod = twitch_api.vods_page('12345').items[0]
        payload = helix_markers([
            {'id': 'near-start', 'created_at': '2026-11-30T20:00:04Z', 'position_seconds': 4, 'description': 'opening'},
            {'id': 'middle', 'created_at': '2026-11-30T20:01:05Z', 'position_seconds': 65, 'description': 'clutch'},
            {'id': 'middle', 'created_at': '2026-11-30T20:01:05Z', 'position_seconds': 65, 'description': 'clutch'},
            {'id': 'near-end', 'created_at': '2026-11-30T20:01:57Z', 'position_seconds': 117, 'description': 'ending'},
        ])
        with patch.object(twitch_api, '_get', return_value=payload):
            markers = twitch_api.vod_markers(vod.id)
        rows.append({'name': 'duplicate marker in the Helix payload', 'markers_received': 4, 'markers_kept': [m.id for m in markers],
                     'outcome': 'pass' if [m.id for m in markers] == ['near-start', 'middle', 'near-end'] else 'fail'})
        for marker in markers:
            start, end = marker_window(marker.position_us, vod.duration_us)
            row = {'name': f'marker {marker.id} at {marker.position_us // 1_000_000} s', 'requested': [start, end]}
            started = time.time()
            sliced = slice_vod_range(vod, bench.slices / f'vod_{marker.id}_{uuid.uuid4().hex[:8]}.mp4', start_us=start, end_us=end,
                                     marker_id=marker.id, media_url=f'{base}/vod.m3u8')
            row['download_and_convert_seconds'] = round(time.time() - started, 1)
            row['actual'] = [sliced.origin.actual_start_us, sliced.origin.actual_end_us]
            row['clamped'] = sliced.origin.actual_start_us == max(0, start - 5_000_000) and sliced.origin.actual_end_us == min(vod.duration_us, end + 5_000_000)
            facts, checks = check_slice(sliced.path, sliced.provenance, playlist, t0) if sliced.origin.actual_start_us < t0 * 1_000_000 < sliced.origin.actual_end_us \
                else (stream_facts(sliced.path), None)
            row['slice'], row['checks'] = facts, checks
            wanted = (sliced.origin.actual_end_us - sliced.origin.actual_start_us) / 1_000_000
            row['duration_matches'] = abs(facts['duration'] - wanted) <= 2 / 60
            row['moment'], _ = bench.admit(sliced, f'Gate 4 VOD marker {marker.id}')
            stored = row['moment'].pop('stored_slice_origin')
            row['provenance_stored'] = (stored['kind'], stored['original']['id'], stored['original']['marker_id'],
                                        stored['requested_start_us'], stored['actual_end_us']) == \
                ('twitch-vod', vod.id, marker.id, start, sliced.origin.actual_end_us)
            row['outcome'] = 'pass' if row['clamped'] and row['duration_matches'] and row['provenance_stored'] \
                and (checks is None or checks['passed']) else 'fail'
            rows.append(row)
            print(row['name'], row['outcome'], row['actual'], checks and checks.get('av_offset_ms'), flush=True)

        short = TwitchVod.from_helix({**HELIX_VOD, 'id': '2345678902', 'duration': '8s', 'url': 'https://www.twitch.tv/videos/2345678902'})
        start, end = marker_window(3_000_000, short.duration_us)
        sliced = slice_vod_range(short, bench.slices / f'vod_short_{uuid.uuid4().hex[:8]}.mp4', start_us=start, end_us=end,
                                 media_url=f'{base}/vod.m3u8')
        rows.append({'name': 'VOD of 8 s, shorter than the marker range and handles', 'requested': [start, end],
                     'actual': [sliced.origin.actual_start_us, sliced.origin.actual_end_us], 'slice': stream_facts(sliced.path),
                     'outcome': 'pass' if (sliced.origin.actual_start_us, sliced.origin.actual_end_us) == (0, 8_000_000)
                     and abs(sliced.probe.duration_us - 8_000_000) <= 34_000 else 'fail'})

        # Twitch reports two minutes but serves less: the stored range is what was really received.
        stale = TwitchVod.from_helix({**HELIX_VOD, 'id': '2345678903', 'duration': '10m0s', 'url': 'https://www.twitch.tv/videos/2345678903'})
        sliced = slice_vod_range(stale, bench.slices / f'vod_stale_{uuid.uuid4().hex[:8]}.mp4', start_us=100_000_000, end_us=160_000_000,
                                 media_url=f'{base}/vod.m3u8')
        rows.append({'name': 'VOD metadata longer than the media Twitch serves', 'requested': [100_000_000, 160_000_000],
                     'actual': [sliced.origin.actual_start_us, sliced.origin.actual_end_us], 'slice_duration': sliced.probe.duration_us,
                     'outcome': 'pass' if sliced.origin.actual_end_us - sliced.origin.actual_start_us == sliced.probe.duration_us or
                     abs(sliced.origin.actual_end_us - 120_000_000) <= 100_000 else 'fail'})

        def catalog():
            with bench.workspace._library() as library:
                return library.list_assets(limit=200), library.list_moments(limit=200)
        before = background(catalog)
        try:
            slice_vod_range(vod, bench.slices / 'vod_missing.mp4', start_us=10_000_000, end_us=20_000_000,
                            media_url=f'{base}/expired.m3u8')
            missing = {'outcome': 'fail', 'reason': 'a missing VOD produced a file'}
        except SliceError as refusal:
            unchanged = before == background(catalog)
            leftovers = [p.name for p in bench.slices.glob('*vod_missing*')]
            missing = {'code': refusal.code, 'reason': str(refusal), 'library_unchanged': unchanged, 'leftover_files': leftovers,
                       'outcome': 'pass' if refusal.code == 'VOD_UNAVAILABLE' and unchanged and not leftovers else 'fail'}
        rows.append({'name': 'missing or expired VOD (HTTP 404)', **missing})
    finally:
        server.shutdown()
    results['vod'] = rows
    for row in rows:
        print(row['name'], row['outcome'], flush=True)


def write_report(args, results):
    lines = ['# Release gate 4: intake matrix', '',
             f'Moment source limit in code: {MOMENT_SOURCE_PROFILE["max_duration_us"] // 60_000_000} minutes, '
             f'{MOMENT_SOURCE_PROFILE["max_bytes"] // 1024**3} GiB. Convertible recording limit: '
             f'{LONG_PROFILE["max_duration_us"] // 3_600_000_000} hours, {LONG_PROFILE["max_bytes"] // 1024**3} GiB.', '']
    if results.get('matrix'):
        lines += ['## Recordings converted to a Moment source', '',
                  '| Input | Container / video / audio | Input rate, size, length | Outcome | Frames (got / wanted) | Landmark s: video (wanted), audio (wanted) | A/V offset ms (in source) | Kept track tone | Origin stored | Convert s |',
                  '|---|---|---|---|---|---|---|---|---|---|']
        for row in results['matrix']:
            i = row['input']
            audio = ', '.join(f"{a['codec']} {a['channels']}ch" for a in i['audio']) or 'none'
            c = row.get('checks') or {}
            lines.append(
                f"| {row['name']} | {i['container'].split(',')[0]} / {i['video_codec']} {i['pix_fmt']} / {audio} | "
                f"{i['avg_frame_rate']} (nominal {i['r_frame_rate']}), {i['width']}x{i['height']}, {i['duration']:.0f} s, {i['bytes'] / 1024**2:.0f} MiB | "
                f"{row['outcome']}{': ' + row['reason'] if row.get('reason') else ''} | {c.get('frames')} / {c.get('frames_expected')} @ {c.get('frame_rate')} | "
                f"{c.get('video_landmark_s')} ({c.get('video_landmark_expected_s')}), {c.get('audio_landmark_s')} ({c.get('audio_landmark_expected_s')}) | {c.get('av_offset_ms')} ({c.get('source_av_offset_ms')}) | "
                f"{c.get('kept_tones')} | {row.get('provenance_stored', '')} | {row.get('convert_seconds', '')} |")
        lines.append('')
    if results.get('direct_admission'):
        lines += ['## Shared file chosen directly for Prepare Moment', '', '| File | Outcome | Seconds |', '|---|---|---|']
        lines += [f"| {r['name']} | {r['outcome']} | {r['seconds']} |" for r in results['direct_admission']] + ['']
    if results.get('refusals'):
        lines += ['## Refusals', '', '| Input | Outcome | Message shown |', '|---|---|---|']
        lines += [f"| {r['name']} | {r['outcome']} | {r.get('reason', '')} |" for r in results['refusals']] + ['']
    if results.get('scale'):
        lines += ['## Recordings at the convertible limits', '', '| Recording | Length, size | Outcome | A/V offset ms | Convert s |', '|---|---|---|---|---|']
        lines += [f"| {r['name']} | {r['input']['duration'] / 3600:.2f} h, {r['input']['bytes'] / 1024**3:.1f} GiB | {r['outcome']}"
                  f"{': ' + r['reason'] if r.get('reason') else ''} | {(r.get('checks') or {}).get('av_offset_ms')} | {r.get('convert_seconds', '')} |"
                  for r in results['scale']] + ['']
    if results.get('limits'):
        lines += ['## Engine limits (convert, Prepare Moment, native project, 4K export of both formats)', '',
                  '| Moment | Source size | Convert s | Prepare s | Native project | Open s | Render both s | Landscape | Portrait | Outcome |',
                  '|---|---|---|---|---|---|---|---|---|---|']
        for r in sorted(results['limits'], key=lambda row: row['minutes']):
            e, x = r.get('export') or {}, r.get('exports') or {}
            cell = lambda o: '' if not o else (f"{o['width']}x{o['height']} {o['avg_frame_rate']}, {o['video_frames']}/{o['frames_expected']} frames, "
                                               f"{o['bytes'] / 1024**3:.2f} GiB, audio landmark {o['audio_landmark_s']} (wanted {o['audio_landmark_expected_s']})")
            lines.append(f"| {r['minutes']:g} min | {r.get('slice', {}).get('bytes', 0) / 1024**3:.2f} GiB | {r.get('convert_seconds')} | {r.get('prepare_seconds')} | "
                         f"{r.get('instantiate')} ({r.get('instantiate_seconds')} s) | {e.get('open_seconds')} | {e.get('render_seconds')} | "
                         f"{cell(x.get('landscape'))} | {cell(x.get('portrait'))} | {r.get('outcome', e.get('failure') or 'not finished')} |")
        lines.append('')
    if results.get('vod'):
        lines += ['## Twitch VOD ranges and markers (recorded Helix payloads, local HLS stand-in)', '',
                  '| Case | Requested us | Actual us | Outcome | Detail |', '|---|---|---|---|---|']
        for r in results['vod']:
            detail = r.get('reason') or (r.get('checks') and f"A/V offset {r['checks'].get('av_offset_ms')} ms, frames {r['checks'].get('frames')}/{r['checks'].get('frames_expected')}") \
                or r.get('markers_kept') or ''
            lines.append(f"| {r['name']} | {r.get('requested', '')} | {r.get('actual', '')} | {r['outcome']} | {detail} |")
        lines.append('')
    (args.out / 'report.md').write_text('\n'.join(lines), encoding='utf8')


OWNED = {'fixtures': ('fixtures', 'refusal_fixtures'), 'matrix': ('matrix', 'direct_admission', 'refusals'),
         'scale': ('scale',), 'vod': ('vod',), 'limits': ('limits',), 'report': ()}


def save(args, results):
    """Merge only the sections of the steps this run owns, so steps may run side by side."""
    path = args.out / 'results.json'
    stored = json.loads(path.read_text(encoding='utf8')) if path.is_file() else {}
    for step in args.steps:
        for key in OWNED[step]:
            if key in results:
                stored[key] = results[key]
    path.write_text(json.dumps(stored, indent=1, default=str), encoding='utf8')
    return stored


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--out', type=Path, required=True, help='private evidence folder; holds workspace, small fixtures and results')
    parser.add_argument('--large-dir', type=Path, default=None, help='folder for fixtures of 0.5 GiB and more (default: --out)')
    parser.add_argument('--bin-dir', type=Path, default=None)
    parser.add_argument('--minutes', type=float, nargs='*', default=[5, 10, 30])
    parser.add_argument('steps', nargs='+', choices=('fixtures', 'matrix', 'scale', 'vod', 'limits', 'report'))
    args = parser.parse_args(argv)
    args.out = args.out.resolve()
    args.large_dir = (args.large_dir or args.out).resolve()
    if not FFMPEG or not FFPROBE:
        raise SystemExit('ffmpeg and ffprobe must be on PATH')
    results_path = args.out / 'results.json'
    results = json.loads(results_path.read_text(encoding='utf8')) if results_path.is_file() else {}
    steps = {'fixtures': run_fixtures, 'matrix': run_matrix, 'scale': run_scale, 'vod': run_vod, 'limits': run_limits,
             'report': write_report}
    for step in args.steps:
        steps[step](args, results)
        results.update(save(args, results))
    write_report(args, results)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
