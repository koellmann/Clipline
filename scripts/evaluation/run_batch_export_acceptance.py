"""Real-run acceptance of batch export: queue, cancel, process death, restart, resume.

Creates real Moments from one local video in an explicit workspace, then drives
``BatchExports`` in separate child processes so cancel, kill and resume cross
real process boundaries:

1. run A exports the first Moment and cancels during the second render;
2. run B retries; this script kills that process during the third render;
3. run C is a new process that resumes and finishes the batch.

Writes ``result.json`` with every delivered file's ffprobe facts and SHA-256.
The workspace must already hold ``runtime-manifests`` written by
``scripts/engine/build_local_runtime.py --workspace <workspace> --runtime-dir <private dir>``.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from native.core.creator_library import CreatorLibrary
from native.core.project_store import ProjectStore
from native.services import native_moment
from native.services.batch_exports import BatchExports
from native.services.caption_worker.evidence import hash_file
from native.services.editor_runtime import load_editor_runtime
from native.services.export_runtime import load_export_runtime
from native.services.signature_kit import create_and_register_signature_kit
from native.services.workspace_library import WorkspaceLibrary

MOMENTS = 4
HELPER = 'clipline-export-snapshot.exe'


def background(function):
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(function).result()


def make_source(path, ffmpeg, seconds):
    subprocess.run([
        ffmpeg, '-y', '-v', 'error',
        '-f', 'lavfi', '-i', f'testsrc2=size=1920x1080:rate=60:duration={seconds},'
        'drawbox=x=0:y=0:w=460:h=324:color=0x2a6fb0@1.0:t=fill',
        '-f', 'lavfi', '-i', f'sine=frequency=440:sample_rate=48000:duration={seconds}',
        '-c:v', 'libx264', '-preset', 'veryfast', '-pix_fmt', 'yuv420p',
        '-c:a', 'aac', '-b:a', '192k', '-ac', '2', '-ar', '48000', '-movflags', '+faststart', str(path),
    ], check=True)


def probe(ffprobe, path):
    raw = json.loads(subprocess.check_output(
        [ffprobe, '-v', 'error', '-count_frames', '-show_streams', '-show_format', '-of', 'json', str(path)], text=True))
    video = next(s for s in raw['streams'] if s['codec_type'] == 'video')
    audio = next((s for s in raw['streams'] if s['codec_type'] == 'audio'), None)
    return {
        'width': video['width'], 'height': video['height'], 'codec': video['codec_name'],
        'frame_rate': video['r_frame_rate'], 'frames_decoded': int(video['nb_read_frames']),
        'video_duration_s': float(video['duration']), 'format_duration_s': float(raw['format']['duration']),
        'audio': None if audio is None else {
            'codec': audio['codec_name'], 'sample_rate': int(audio['sample_rate']),
            'channels': audio['channels'], 'duration_s': float(audio['duration'])},
    }


def render_progress(workspace, batch, position):
    """What the current render of one batch row has put on disk; None before its native capture."""
    connection = sqlite3.connect(Path(workspace, 'library.sqlite').as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        row = connection.execute(
            'SELECT i.state,j.output_set_id FROM export_batch_items i JOIN durable_job_intents j ON j.idempotency=i.attempt'
            ' WHERE i.batch_id=? AND i.position=?', (batch, position)).fetchone()
    finally:
        connection.close()
    if row is None or row[0] != 'rendering':
        return None
    execution = Path(workspace) / 'exports' / 'executions' / row[1]
    if not (execution / 'native-capture.json').is_file():
        return None
    return {'execution': str(execution), 'runtime_receipt_written': (execution / 'runtime.json').exists(),
            'media_bytes': {path.name: path.stat().st_size for path in sorted((execution / 'media').glob('*.mp4'))}}


def wait_mid_render(workspace, batch, position, stop=lambda: False, settle=1.5):
    """Block until that row's native render has been running for a moment; return what was on disk."""
    seen = None
    while not stop():
        state = render_progress(workspace, batch, position)
        if state is not None:
            seen = seen or time.monotonic()
            if time.monotonic() - seen >= settle:
                return state
        time.sleep(.1)
    return None


def helper_processes(workspace):
    """Export helper processes whose command line names this workspace."""
    script = ("Get-CimInstance Win32_Process -Filter \"Name='" + HELPER + "'\" | "
              "ForEach-Object { $_.ProcessId.ToString() + '|' + $_.CommandLine }")
    output = subprocess.check_output(['powershell', '-NoProfile', '-Command', script], text=True)
    marker = str(Path(workspace).resolve()).lower()
    return [line for line in output.splitlines() if marker in line.lower()]


def phase_run(args):
    """Child process: one BatchExports.run; optionally cancel during one row's render."""
    service = BatchExports(WorkspaceLibrary(args.workspace), load_export_runtime(args.export_manifest))
    cancel, finished, observed = threading.Event(), threading.Event(), {}
    if args.cancel_position is not None:
        def watch():
            state = wait_mid_render(args.workspace, args.batch, args.cancel_position, finished.is_set)
            if state is not None:
                observed.update(state)
                cancel.set()
        threading.Thread(target=watch, daemon=True).start()
    try:
        view = background(lambda: service.run(args.batch, cancel=cancel, retry=args.retry))
    finally:
        finished.set()
    print(json.dumps({'view': asdict(view), 'cancelled_at': observed or None}))
    return 0


def prepare(workspace, editor, source, seconds_each):
    """Register the source, a real Signature Kit, and saved native Moments. One Moment stays unsaved."""
    library = WorkspaceLibrary(workspace)
    setup, _ = create_and_register_signature_kit(
        library, helper_exe=editor.helper.path, seed_media=source, name='Batch acceptance Kit',
        source_width=1920, source_height=1080)
    profile = setup.descriptor['layout_profiles'][0]
    moments = []
    with CreatorLibrary(library.database) as records:
        asset = records.register_asset(source)
        for index in range(MOMENTS + 1):
            start = (index % MOMENTS) * seconds_each * 1_000_000
            title = f'Batch acceptance {index + 1}' if index < MOMENTS else 'Batch acceptance unsaved'
            moments.append(records.create_moment(
                title=title, source_asset_id=asset.id, source_in_us=start,
                source_out_us=start + seconds_each * 1_000_000, kit_id=setup.kit_id, kit_version=setup.version))
    # The helper is called directly with the canonical request: native_moment.check_receipt
    # (2026-12-05) rejects the Signature template's backdrop slot, so create_native_moment cannot be used.
    runs = library.directory / 'acceptance-create-runs'
    runs.mkdir(exist_ok=True)
    for moment in moments[:MOMENTS]:
        with CreatorLibrary(library.database) as records:
            facts = native_moment.admission(records, moment.id, moment.revision, profile['id'], profile['scene_key'])
        request, project = runs / (moment.id + '.json'), runs / (moment.id + '.fcproj')
        request.write_text(json.dumps(native_moment.request_value(facts, profile['id'], profile['scene_key'])), encoding='utf8')
        created = subprocess.run([str(editor.helper.path), 'instantiate', str(request), str(project)],
                                 capture_output=True, text=True, timeout=120)
        if created.returncode != 0 or json.loads(created.stdout).get('status') != 'pass':
            raise RuntimeError('Native Moment creation failed: ' + (created.stderr or created.stdout)[:500])
        ProjectStore(library.directory / 'moments' / moment.id).publish(
            project.read_bytes(), expected_generation=None, revision=1, engine='filmcraft',
            engine_version=editor.helper.version, suffix='.fcproj')
    return [moment.id for moment in moments]


def render_jobs(workspace, moments):
    """Every durable render job per Moment, oldest first."""
    connection = sqlite3.connect(Path(workspace, 'library.sqlite').as_uri() + '?mode=ro', uri=True, timeout=5)
    try:
        rows = connection.execute(
            "SELECT i.intent_json,h.state,i.output_set_id FROM durable_job_intents i JOIN durable_job_heads h"
            " ON h.job_id=i.id WHERE i.kind='render' ORDER BY i.sequence").fetchall()
        holds = connection.execute('SELECT COUNT(*) FROM durable_job_holds').fetchone()[0]
    finally:
        connection.close()
    jobs = {moment: [] for moment in moments}
    for intent, state, output in rows:
        project = json.loads(intent)['snapshot']['project_id']
        if project in jobs:
            jobs[project].append({'state': state, 'output_set_id': output})
    return jobs, holds


def child(args, batch, log, *extra):
    argv = [sys.executable, str(Path(__file__).resolve()), '--workspace', str(args.workspace),
            '--export-manifest', str(args.export_manifest), '--phase', 'run', '--batch', batch, *extra]
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=log, text=True)


def states(view):
    return [item['state'] for item in view['items']]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--workspace', type=Path, required=True)
    parser.add_argument('--evidence', type=Path, help='Folder for the source, delivered files, logs and result.json')
    parser.add_argument('--source', type=Path, help='Local video; a 1080p60 H.264/AAC clip is generated when omitted')
    parser.add_argument('--seconds-each', type=int, default=8, help='Source seconds per Moment')
    parser.add_argument('--editor-manifest', type=Path)
    parser.add_argument('--export-manifest', type=Path)
    parser.add_argument('--phase', choices=('all', 'run'), default='all')
    parser.add_argument('--batch')
    parser.add_argument('--retry', action='store_true')
    parser.add_argument('--cancel-position', type=int)
    args = parser.parse_args(argv)
    args.workspace = args.workspace.resolve()
    manifests = args.workspace / 'runtime-manifests'
    args.editor_manifest = args.editor_manifest or manifests / 'editor.json'
    args.export_manifest = args.export_manifest or manifests / 'export.json'
    if args.phase == 'run':
        return phase_run(args)

    evidence = args.evidence.resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    ffmpeg, ffprobe = shutil.which('ffmpeg'), shutil.which('ffprobe')
    editor = load_editor_runtime(args.editor_manifest)
    export = load_export_runtime(args.export_manifest)
    source = args.source
    if source is None:
        source = evidence / 'source_1080p60.mp4'
        if not source.is_file():
            make_source(source, ffmpeg, MOMENTS * args.seconds_each)
    delivered = evidence / 'delivered'
    delivered.mkdir(exist_ok=True)
    timeline, checks = [], {}
    started = time.monotonic()

    def note(event, **facts):
        timeline.append({'t_s': round(time.monotonic() - started, 2), 'event': event, **facts})
        print(f'[{timeline[-1]["t_s"]:8.2f}] {event}', flush=True)

    moments = background(lambda: prepare(args.workspace, editor, source, args.seconds_each))
    note('created real native Moments', moments=moments)
    service = BatchExports(WorkspaceLibrary(args.workspace), export)
    created = asdict(background(lambda: service.create(moments, delivered)))
    batch = created['id']
    note('queued batch', batch=batch, states=states(created))
    checks['unsaved_moment_refused_others_queued'] = (
        states(created) == ['queued'] * MOMENTS + ['refused'] and 'no saved edit' in created['items'][MOMENTS]['message'])

    with (evidence / 'run-a.stderr.log').open('w') as log:
        process = child(args, batch, log, '--cancel-position', '1')
        output, _ = process.communicate(timeout=3600)
    run_a = json.loads(output)
    note('run A ended (cancel during Moment 2)', exit_code=process.returncode, states=states(run_a['view']),
         cancelled_at=run_a['cancelled_at'])
    checks['cancel_mid_render'] = (
        states(run_a['view']) == ['completed', 'cancelled', 'cancelled', 'cancelled', 'refused']
        and run_a['cancelled_at'] is not None and not run_a['cancelled_at']['runtime_receipt_written']
        and run_a['view']['items'][1]['paths'] == [])
    first = {path: {'sha256': hash_file(path), 'mtime_ns': Path(path).stat().st_mtime_ns}
             for path in run_a['view']['items'][0]['paths']}
    checks['only_completed_moment_delivered_after_cancel'] = (
        sorted(str(path) for path in delivered.rglob('*') if path.is_file()) == sorted(first))

    with (evidence / 'run-b.stderr.log').open('w') as log:
        process = child(args, batch, log, '--retry')
        killed_at = wait_mid_render(args.workspace, batch, 2, lambda: process.poll() is not None)
        helpers_before = helper_processes(args.workspace)
        process.kill()
        process.wait(30)
    note('killed run B during Moment 3', killed_at=killed_at, helper_processes_before_kill=helpers_before,
         exit_code=process.returncode)
    deadline = time.monotonic() + 10
    while helper_processes(args.workspace) and time.monotonic() < deadline:
        time.sleep(.2)
    helpers_after = helper_processes(args.workspace)
    after_kill = asdict(background(lambda: service.view(batch)))
    jobs, holds = render_jobs(args.workspace, moments)
    note('state after kill, seen by a new owner', states=states(after_kill), helper_processes=helpers_after,
         resource_holds=holds)
    checks['killed_mid_render'] = killed_at is not None and not killed_at['runtime_receipt_written'] and bool(helpers_before)
    checks['kill_ended_export_helper'] = helpers_after == []
    checks['restart_shows_completed_and_interrupted'] = (
        states(after_kill) == ['completed', 'completed', 'interrupted', 'queued', 'refused']
        and not after_kill['running'] and not after_kill['items'][2]['paths'])
    checks['dead_process_still_held_render_slot'] = holds == 2
    files_after_kill = sorted(str(path) for path in delivered.rglob('*.mp4'))
    checks['no_file_delivered_for_interrupted_moment'] = (
        files_after_kill == sorted(after_kill['items'][0]['paths'] + after_kill['items'][1]['paths']))

    with (evidence / 'run-c.stderr.log').open('w') as log:
        process = child(args, batch, log)
        output, _ = process.communicate(timeout=3600)
    final = json.loads(output)['view']
    note('run C ended (resume in a new process)', exit_code=process.returncode, states=states(final))
    jobs, holds = render_jobs(args.workspace, moments)
    checks['resume_completes_batch'] = states(final) == ['completed'] * MOMENTS + ['refused']
    checks['resource_holds_released'] = holds == 0
    checks['completed_moment_never_rerendered'] = (
        [job['state'] for job in jobs[moments[0]]] == ['completed']
        and all({'sha256': hash_file(path), 'mtime_ns': Path(path).stat().st_mtime_ns} == facts
                for path, facts in first.items()))
    checks['render_job_history'] = (
        [job['state'] for job in jobs[moments[1]]] == ['cancelled', 'completed']
        and [job['state'] for job in jobs[moments[2]]] == ['failed', 'completed']
        and [job['state'] for job in jobs[moments[3]]] == ['completed'] and jobs[moments[4]] == [])
    abandoned = args.workspace / 'exports' / 'executions' / jobs[moments[2]][0]['output_set_id']
    checks['killed_render_quarantined'] = (abandoned / 'QUARANTINE.json').is_file() and not (abandoned / 'runtime.json').exists()

    outputs = []
    for item in final['items'][:MOMENTS]:
        for path in item['paths']:
            original = Path(item['evidence']) / 'media' / Path(path).name
            receipt = json.loads((Path(item['evidence']) / 'runtime.json').read_text(encoding='utf8'))
            recorded = next(o for o in receipt['outputs'] if o['composition'] == Path(path).stem)
            digest = hash_file(path)
            outputs.append({'moment': item['title'], 'path': path, 'bytes': Path(path).stat().st_size, 'sha256': digest,
                            'matches_verified_original': digest == hash_file(original) == recorded['sha256'],
                            'native_facts': {key: recorded['facts'][key] for key in ('width', 'height', 'frames', 'frameRate')},
                            **probe(ffprobe, path)})
    checks['two_files_per_moment'] = len(outputs) == 2 * MOMENTS
    checks['every_delivered_file_matches_verified_original'] = all(o['matches_verified_original'] for o in outputs)
    checks['probe_matches_native_facts'] = all(
        (o['width'], o['height'], o['frames_decoded']) == (o['native_facts']['width'], o['native_facts']['height'],
                                                           o['native_facts']['frames'])
        and o['audio'] is not None and o['audio']['sample_rate'] == 48000 and o['audio']['channels'] == 2 for o in outputs)
    checks['no_partial_copy_left'] = not list(delivered.rglob('*.part'))

    result = {'passed': all(checks.values()), 'checks': checks, 'workspace': str(args.workspace), 'batch': batch,
              'source': {'path': str(source), 'sha256': hash_file(source), **probe(ffprobe, source)},
              'recipe_id': export.recipe_id,
              'helper_sha256': export.helper.sha256, 'timeline': timeline, 'render_jobs': jobs,
              'final_view': final, 'outputs': outputs}
    (evidence / 'result.json').write_text(json.dumps(result, indent=2) + '\n', encoding='utf8')
    print(json.dumps({'passed': result['passed'], 'checks': checks, 'result': str(evidence / 'result.json')}, indent=2))
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
