"""Release acceptance driver for the Clipline package.

Frozen as ``clipline-acceptance.exe`` beside ``Clipline.exe`` (never shipped), it runs the
same frozen services the app runs, one step per process so persistence between steps is real:

    clipline-acceptance.exe <step> --record <result.json> [options]

Steps: tools, moment, caption-offline, caption-setup, captions, edit, reopen, kill, recover, recording, batch.
From a source checkout pass ``--package-root <assembled Clipline folder>``.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback

if not getattr(sys, 'frozen', False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from native.services import packaged_runtime
from native.services.paths import APP_STATE_DIR, RUNTIME_DIR

POOL = ThreadPoolExecutor(1)


def bg(fn, *args, **kwargs):
    """Library and editor services refuse the main thread."""
    return POOL.submit(fn, *args, **kwargs).result()


def sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def plain(value, depth=0):
    """JSON-safe view of service outcomes for the record."""
    if depth > 6:
        return repr(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple, set, frozenset)):
        return [plain(item, depth + 1) for item in value]
    if hasattr(value, '__dataclass_fields__'):
        return {name: plain(getattr(value, name), depth + 1) for name in value.__dataclass_fields__
                if name not in ('owner',)}
    if hasattr(value, 'items'):
        return {str(key): plain(item, depth + 1) for key, item in value.items()}
    return repr(value)


class Run:
    def __init__(self, args):
        self.args = args
        self.record = {'step': args.step, 'frozen': bool(getattr(sys, 'frozen', False)),
                       'executable': sys.executable, 'started_unix': time.time(), 'events': []}
        self.root = Path(args.package_root).resolve() if args.package_root else packaged_runtime.package_root()
        if self.root is None:
            raise SystemExit('Run the frozen driver from the install folder, or pass --package-root.')
        self.workspace_dir = APP_STATE_DIR / 'creator'
        self.record['environment'] = {name: os.environ.get(name) for name in
                                      ('PATH', 'LOCALAPPDATA', 'APPDATA', 'USERPROFILE', 'TEMP', 'PYTHONPATH', 'PYTHONHOME')}
        self.record['package_root'] = str(self.root)

    def timed(self, name, fn, *args, **kwargs):
        started = time.perf_counter()
        try:
            value = fn(*args, **kwargs)
        except BaseException as error:
            self.record['events'].append({'name': name, 'seconds': round(time.perf_counter() - started, 3),
                                          'error': f'{type(error).__name__}: {error}'})
            raise
        self.record['events'].append({'name': name, 'seconds': round(time.perf_counter() - started, 3),
                                      'result': plain(value)})
        return value

    def note(self, name, value):
        self.record['events'].append({'name': name, 'result': plain(value)})

    # --- shared setup -------------------------------------------------------------------------
    def prepare(self):
        stamp = RUNTIME_DIR / 'package' / 'verified.json'
        self.note('verified_stamp_present_before', stamp.is_file())
        self.manifests, self.provisioner = self.timed('package.prepare', packaged_runtime.prepare, self.root, RUNTIME_DIR)
        self.note('manifests', {path.name: sha256(path) for path in
                                (self.manifests.editor, self.manifests.export, self.manifests.intake, *self.manifests.captions)})
        return self.manifests

    def controller(self, *, captions=True):
        from native.services.caption_runtime import load_caption_runtimes
        from native.services.editor_runtime import load_editor_runtime
        from native.services.export_runtime import load_export_runtime
        from native.services.workspace_library import WorkspaceLibrary
        self.prepare()
        self.library = WorkspaceLibrary(self.workspace_dir)
        self.editor_runtime = load_editor_runtime(self.manifests.editor)
        self.export_runtime = load_export_runtime(self.manifests.export)
        caption_runtime = load_caption_runtimes(self.manifests.captions) if captions and self.manifests.captions else None
        self.ctl = self.editor_runtime.controller(self.library, caption_runtime=caption_runtime,
                                                  export_runtime=self.export_runtime)
        return self.ctl

    def state(self):
        path = self.workspace_dir / 'acceptance-state.json'
        return json.loads(path.read_text(encoding='utf8')) if path.is_file() else {}

    def save_state(self, **values):
        path = self.workspace_dir / 'acceptance-state.json'
        path.write_text(json.dumps({**self.state(), **values}, indent=1), encoding='utf8')

    def bridge(self, command, params=None):
        return bg(self.ctl._session.bridge.execute, command, params or {})

    def timeline(self):
        """Clip counts per linked sequence, read from the live editor."""
        validation = self.bridge('clipline.validate', {})
        owner = validation['owners'][0]
        summary = {'revision': validation.get('revision'), 'linksRevision': owner.get('linksRevision'),
                   'units': len(owner.get('units', [])), 'sequences': owner.get('sequences')}
        return summary, validation

    def open_moment(self):
        state = self.state()
        outcome = self.timed('editor.open', bg, self.ctl.open, state['moment_id'], state['moment_revision'],
                             profile_id=state['profile_id'], scene_key=state['scene_key'], cancel=threading.Event())
        return outcome

    def save_and_close(self):
        outcome = self.timed('editor.save_and_close', bg, self.ctl.save_and_close, cancel=threading.Event())
        deadline = time.monotonic() + 60
        while outcome.state == 'close_pending' and time.monotonic() < deadline:
            time.sleep(0.5)
            outcome = bg(self.ctl.check_close)
        self.note('editor.closed', outcome)
        return outcome

    # --- steps --------------------------------------------------------------------------------
    def step_tools(self):
        manifests = self.prepare()
        from native.services.editor_runtime import load_editor_runtime
        from native.services.export_runtime import load_export_runtime
        from native.services.intake_runtime import load_intake_runtime
        from native.services.tools import TOOLS
        editor = load_editor_runtime(manifests.editor)
        export = load_export_runtime(manifests.export)
        intake = load_intake_runtime(manifests.intake)
        programs = {'editor': editor.editor.path, 'creator_kit': editor.helper.path, 'python': editor.python,
                    'export_helper': export.helper.path, 'ffmpeg': export.ffmpeg.path, 'ffprobe': export.ffprobe.path,
                    'intake_worker': intake.worker.path}
        self.note('programs', {name: {'path': str(path), 'sha256': sha256(path),
                                      'inside_package': Path(path).resolve().is_relative_to(self.root)}
                               for name, path in programs.items()})
        self.note('discovered_ffprobe', TOOLS.ffprobe)
        version = subprocess.run([str(editor.python), '-I', '-c', 'import sys,sqlite3,ssl;print(sys.version)'],
                                 capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        self.note('worker_python', {'returncode': version.returncode, 'version': version.stdout.strip(),
                                    'stderr': version.stderr.strip()[:400]})
        assert version.returncode == 0
        assert all(item['inside_package'] for item in self.record['events'][-3]['result'].values())

    def step_moment(self):
        from native.services.signature_kit import create_and_register_signature_kit
        from native.services.source_moment_preparation import SourceMomentPreparation
        from native.services.vod_slicer import probe_media_streams
        self.controller(captions=False)
        clip = Path(self.args.clip).resolve(strict=True)
        probe = self.timed('probe', probe_media_streams, clip)
        setup, receipt = self.timed('kit.create', bg, lambda: create_and_register_signature_kit(
            self.library, helper_exe=self.editor_runtime.helper.path, seed_media=clip, name='Acceptance Kit',
            source_width=probe.width, source_height=probe.height))
        preparation = SourceMomentPreparation(self.library, python=self.editor_runtime.python)

        def create():
            asset = self.library.register_file(str(clip))
            context = preparation.inspect_local(asset.id)
            if preparation.has_unsettled:
                preparation.settle_local()
            choice = preparation.kit(setup.kit_id, setup.version)
            assert not choice.refusal, choice.refusal
            profile_id, scene_key = choice.profiles[0][0], choice.profiles[0][1]
            created = preparation.create(
                asset_id=asset.id, expected_source_ticket=context.source.ticket, title='Acceptance Moment',
                source_in_us=0, source_out_us=context.source.duration_us, kit_id=choice.kit_id,
                kit_version=choice.version, profile_id=profile_id, scene_key=scene_key,
                expected_kit_sha256=choice.descriptor_sha256)
            return created, profile_id, scene_key

        created, profile_id, scene_key = self.timed('moment.create', bg, create)
        moment = getattr(created, 'created', created)
        self.save_state(moment_id=moment.id, moment_revision=moment.revision, profile_id=profile_id,
                        scene_key=scene_key, clip=str(clip), clip_sha256=sha256(clip))
        self.note('moments_page', bg(self.library.page, 'moments'))

    def _caption_dialog(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from native.ui.caption_setup import CaptionSetupDialog
        self.prepare()
        app = QApplication.instance() or QApplication(sys.argv[:1])
        dialog = CaptionSetupDialog(self.provisioner)
        dialog.show()
        return app, dialog

    def _pump(self, app, dialog, *, stop_after_bytes=None):
        samples, last, started = [], 0.0, time.perf_counter()
        stopped = False

        def sample(stage, done, total):
            nonlocal last, stopped
            now = time.perf_counter() - started
            if now - last >= 5 or not samples or samples[-1]['stage'] != stage:
                samples.append({'t': round(now, 1), 'stage': stage, 'done': done, 'total': total,
                                'status': dialog.status.text()})
                last = now
            if stop_after_bytes and stage == 'download' and done >= stop_after_bytes and not stopped:
                stopped = True
                dialog.stop.click()

        dialog.signals.progress.connect(sample)
        dialog.start.click()
        while dialog.thread is not None:
            app.processEvents()
            time.sleep(0.02)
        app.processEvents()
        return {'seconds': round(time.perf_counter() - started, 1), 'samples': samples,
                'final_status': dialog.status.text(), 'button': dialog.start.text(), 'ready': dialog.ready}

    def step_caption_offline(self):
        app, dialog = self._caption_dialog()
        self.provisioner.attempts, self.provisioner.retry_seconds = 2, 0.5
        self.note('size_label', dialog.size.text())
        result = self._pump(app, dialog)
        self.note('offline_attempt', result)
        assert not result['ready'] and 'internet connection' in result['final_status']

    def step_caption_setup(self):
        app, dialog = self._caption_dialog()
        keys = dialog.selected()
        self.note('selected_profiles', keys)
        self.note('size_label', dialog.size.text())
        self.note('remaining_bytes_before', self.provisioner.remaining_bytes(keys))
        result = self._pump(app, dialog, stop_after_bytes=self.args.stop_after_bytes)
        self.note('setup', result)
        self.note('remaining_bytes_after', self.provisioner.remaining_bytes(keys) if not result['ready'] else 0)
        partial = sorted(str(path.relative_to(self.provisioner.runtime_root)) + f':{path.stat().st_size}'
                         for path in self.provisioner.runtime_root.rglob('*.part'))
        self.note('partial_files', partial)
        if self.args.stop_after_bytes:
            assert not result['ready']
            return
        assert result['ready'], result['final_status']
        self.note('installed_profiles', self.provisioner.installed_profiles())
        self.note('caption_manifests', sorted(path.name for path in
                                              (RUNTIME_DIR / 'package' / 'manifests').glob('caption-*.json')))
        self.note('install_folder_untouched', self._package_matches_manifest())

    def _package_matches_manifest(self):
        manifest = json.loads((self.root / 'package-manifest.json').read_text(encoding='utf8'))
        listed = {item['path']: item['sha256'] for item in manifest['files']}
        present = {path.relative_to(self.root).as_posix() for path in self.root.rglob('*') if path.is_file()}
        allowed_extra = {'package-manifest.json', 'clipline-acceptance.exe'}
        changed = [name for name, pin in listed.items()
                   if not (self.root / name).is_file() or sha256(self.root / name) != pin]
        return {'changed': changed, 'extra': sorted(present - set(listed) - allowed_extra)}

    def step_caption_no_card(self):
        """Without a usable NVIDIA card, setup offers only the processor model and an open Moment says so."""
        from native.services.caption_provisioning import NO_CARD, nvidia_card_ready
        assert not nvidia_card_ready(), 'Hide the card with CUDA_VISIBLE_DEVICES=-1 for this step'
        _, dialog = self._caption_dialog()
        self.note('setup', {'status': dialog.status.text(), 'selected': dialog.selected(), 'size': dialog.size.text()})
        assert dialog.status.text() == NO_CARD and dialog.selected() == ['cpu']
        ctl, state = self.controller(), self.state()
        outcome = self.open_moment()
        assert outcome.state == 'open', outcome.message
        self.note('captions.offered', ctl._captions is not None)
        context = None
        if ctl._captions is not None:
            context = self.timed('captions.context', bg, ctl.caption_context, state['moment_id'], state['moment_revision'])
        closed = self.save_and_close()
        assert context is None or context.message == NO_CARD and not context.can_generate and not context.streams
        assert closed.state == 'closed', closed.message

    def step_vod(self):
        """Fetch and convert a range of a VOD that a local server stands in for."""
        import functools
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
        from native.core.twitch_inbox import TwitchVod
        from native.services.vod_slicer import probe_media_streams, slice_vod_range, ytdlp_command
        self.controller(captions=False)
        media = Path(self.args.clip).resolve(strict=True)
        server = ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(SimpleHTTPRequestHandler, directory=str(media.parent)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.note('downloader', ytdlp_command(self.editor_runtime.python))
        vod = TwitchVod(id='1', user_id='1', user_login='acceptance', title='Acceptance VOD', created_at='2026-01-01T00:00:00Z',
                        duration_us=probe_media_streams(media).duration_us, view_count=0,
                        source_url='https://www.twitch.tv/videos/1')
        sliced = self.timed('vod.slice', slice_vod_range, vod, self.library.directory / 'slices' / 'acceptance-vod.mp4',
                            start_us=round(self.args.start * 1_000_000), end_us=round(self.args.end * 1_000_000),
                            media_url=f'http://127.0.0.1:{server.server_port}/{media.name}',
                            python_exe=self.editor_runtime.python)
        self.note('output', self._probe(sliced.path))

    def step_edit(self):
        if self.args.without_exit_stop:
            from native.services import workspace_editor
            workspace_editor.finished_but_running = lambda *_: False
        ctl = self.controller()
        assert self.args.without_captions or self.manifests.captions, 'Caption runtime is not installed'
        state = self.state()
        outcome = self.open_moment()
        assert outcome.state == 'open', outcome.message
        before, validation = self.timeline()
        self.note('timeline.before', before)
        self.note('validation.before', validation)

        # One linked split at 6 s on the active sequence, then trim the first unit's tail by 30 frames.
        self.note('edit.razor', self.bridge('timeline.razor', {'seconds': 6.0}))
        after_split, validation = self.timeline()
        self.note('timeline.after_split', after_split)
        first_clip = self._gameplay_clip(validation, 0)
        self.note('edit.trim', self.bridge('timeline.trim', {'clip': first_clip, 'edge': 'out', 'mode': 'regular',
                                                              'deltaFrames': -30}))
        after_trim, validation = self.timeline()
        self.note('timeline.after_trim', after_trim)
        self.note('validation.after_trim', validation)
        assert after_split['units'] == before['units'] + 1
        checkpoint = self.timed('editor.checkpoint', bg, ctl.checkpoint)
        assert checkpoint.state == 'open', checkpoint.message

        if not self.args.without_captions:
            self._caption(ctl, state)

        out_dir = Path(self.args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        messages = []
        delivery = self.timed('export.both', bg, ctl._exports.run, str(out_dir), cancel=threading.Event(),
                              progress=messages.append, compositions=['landscape', 'portrait'])
        self.note('export.progress', messages)
        assert delivery.state == 'completed', delivery.message
        self.note('export.outputs', [self._probe(Path(path)) for path in delivery.paths])
        self.save_state(exports=[str(path) for path in delivery.paths])
        closed = self.save_and_close()
        assert closed.state == 'closed' and closed.app_close_allowed, closed.message

    def _caption(self, ctl, state):
        """Generate and accept captions for the open Moment with the smallest installed model."""
        context = self.timed('captions.context', bg, ctl.caption_context, state['moment_id'], state['moment_revision'])
        assert context.profile_choices, context.message
        small = next(choice for choice in context.profile_choices if choice['name'].startswith(('Quick', 'Processor')))
        context = self.timed('captions.context.small', bg, ctl.caption_context, state['moment_id'],
                             state['moment_revision'], profile_sha256=small['sha256'])
        stream = context.streams[0]
        tracks = [{'sequence': group['sequence'], 'track': group['tracks'][0]['id']} for group in context.track_choices]
        generated = self.timed('captions.generate', bg, ctl.generate_captions, context.context_token,
                               {'stream_index': stream['stream_index'], 'channels': stream['channels'], 'tracks': tracks},
                               cancel=threading.Event())
        assert generated.state == 'proposal', generated.message
        proposal = generated.proposal
        accepted = self.timed('captions.accept', bg, ctl.accept_caption_proposal, context.context_token,
                              proposal['job_id'], proposal['transcript_id'], proposal['hypothesis_id'],
                              proposal['alignment_id'])
        if accepted.repair is not None and getattr(accepted.repair, 'state', None) == 'saved_pending':
            accepted = self.timed('captions.apply', bg, ctl.repair_captions, context.context_token, 'apply',
                                  accepted.repair)
        self.note('captions.final_state', {'state': accepted.state, 'message': accepted.message,
                                           'repair_state': getattr(accepted.repair, 'state', None)})
        self.save_state(transcript_id=proposal['transcript_id'])

    def step_captions(self):
        ctl = self.controller()
        assert self.manifests.captions, 'Caption runtime is not installed'
        outcome = self.open_moment()
        assert outcome.state == 'open', outcome.message
        try:
            self._caption(ctl, self.state())
        finally:
            closed = self.save_and_close()
        assert closed.state == 'closed', closed.message

    def step_recording(self):
        """Convert a range of a long recording into a second Moment and save its first edit."""
        from native.services.signature_kit import create_and_register_signature_kit
        from native.services.source_moment_preparation import SourceMomentPreparation
        from native.services.vod_slicer import slice_local_recording
        ctl = self.controller(captions=False)
        recording = Path(self.args.clip).resolve(strict=True)
        label = f'{self.args.start:g}-{self.args.end:g}'
        sliced = self.timed('recording.convert', slice_local_recording, recording,
                            self.library.directory / 'slices' / f'acceptance-recording-{label}.mp4',
                            start_us=round(self.args.start * 1_000_000), end_us=round(self.args.end * 1_000_000),
                            speech_audio_ordinal=self.args.track)
        preparation = SourceMomentPreparation(self.library, python=self.editor_runtime.python)
        setup, _ = self.timed('kit.create', bg, lambda: create_and_register_signature_kit(
            self.library, helper_exe=self.editor_runtime.helper.path, seed_media=sliced.path,
            name=f'Acceptance Recording Kit {label}', source_width=sliced.probe.width, source_height=sliced.probe.height))

        def create():
            asset = preparation.add_slice(sliced)
            source = preparation.inspect_local(asset.id).source
            choice = preparation.kit(setup.kit_id, setup.version)
            profile_id, scene_key = choice.profiles[0][0], choice.profiles[0][1]
            moment = preparation.create(
                asset_id=asset.id, expected_source_ticket=source.ticket, title=f'Acceptance Recording {label}',
                source_in_us=0, source_out_us=source.duration_us, kit_id=choice.kit_id, kit_version=choice.version,
                profile_id=profile_id, scene_key=scene_key, expected_kit_sha256=choice.descriptor_sha256)
            return moment, profile_id, scene_key

        moment, profile_id, scene_key = self.timed('moment.create', bg, create)
        outcome = self.timed('editor.open', bg, ctl.open, moment.id, moment.revision, profile_id=profile_id,
                             scene_key=scene_key, cancel=threading.Event())
        assert outcome.state == 'open', outcome.message
        closed = self.save_and_close()
        assert closed.state == 'closed', closed.message
        self.save_state(recording_moment_id=moment.id, recording_slice=str(sliced.path))

    def step_batch(self):
        """Export every saved acceptance Moment as one batch."""
        from native.services.batch_exports import BatchExports
        self.controller(captions=False)
        state = self.state()
        out_dir = Path(self.args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        moments = [state[name] for name in ('moment_id', 'recording_moment_id') if name in state]
        batches = BatchExports(self.library, self.export_runtime)
        created = self.timed('batch.create', bg, batches.create, moments, str(out_dir))
        view = self.timed('batch.run', bg, batches.run, created.id, cancel=threading.Event())
        assert all(item.state == 'completed' for item in view.items), [(item.message, item.detail) for item in view.items]
        self.note('batch.outputs', [self._probe(Path(path)) for item in view.items for path in item.paths])

    @staticmethod
    def _gameplay_clip(validation, unit_index):
        """The gameplay clip of one linked unit on the portrait sequence, which a new Moment opens."""
        unit = validation['owners'][0]['units'][unit_index]
        role = next(role for role in unit['roles'] if role.get('role') == 'gameplay')
        return role['clips']['portrait']

    def _probe(self, path):
        ffprobe = self.export_runtime.ffprobe.path
        raw = subprocess.run([str(ffprobe), '-v', 'error', '-count_frames', '-show_entries',
                              'format=duration,size:stream=codec_type,codec_name,width,height,r_frame_rate,nb_read_frames,'
                              'sample_rate,channels', '-of', 'json', str(path)],
                             capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
        return {'path': str(path), 'bytes': path.stat().st_size, 'sha256': sha256(path),
                'ffprobe': json.loads(raw.stdout) if raw.returncode == 0 else raw.stderr[:400]}

    def _saved_records(self):
        from native.core.creator_library import CreatorLibrary
        from native.services.durable_native_exports import DurableNativeExports
        state = self.state()

        def read():
            result = {'moments': plain(self.library.page('moments').entries)}
            with CreatorLibrary(self.library.database) as library:
                moment = library.moment(state['moment_id'])
                result['moment'] = {'id': moment.id, 'revision': moment.revision}
                selection = library.caption_selections.selected(moment.id, moment.revision)
                result['caption_selection'] = plain(selection)
                if selection:
                    transcript = selection['transcript_id']
                    result['caption_head'] = plain(library.captions.head(transcript))
                exports = DurableNativeExports(library, self.library.directory / 'exports', self.export_runtime.client())
                receipts = []
                for job in library.jobs.list_jobs(limit=200)['items']:
                    if job['kind'] == 'render' and job['state'] == 'completed':
                        receipt = exports.completed_receipt(job['id'])
                        receipts.append({'job_id': job['id'], 'project_id': receipt['request'].get('project_id'),
                                         'outputs': plain(receipt['runtime'].get('outputs'))})
                result['export_receipts'] = receipts
            return result

        return bg(read)

    def step_reopen(self):
        ctl = self.controller()
        state = self.state()
        records = self.timed('library.read', self._saved_records)
        assert any(entry['id'] == state['moment_id'] for entry in records['moments'])
        assert 'transcript_id' not in state or records['caption_selection'], 'No accepted captions are selected for the Moment'
        assert records['export_receipts'], 'No export receipt survived the restart'
        self.note('delivered_files', [{'path': path, 'exists': Path(path).is_file(),
                                       'sha256': sha256(path) if Path(path).is_file() else None}
                                      for path in state.get('exports', [])])
        outcome = self.open_moment()
        assert outcome.state == 'open', outcome.message
        summary, validation = self.timeline()
        self.note('timeline.reopened', summary)
        self.note('validation.reopened', validation)
        closed = self.save_and_close()
        assert closed.state == 'closed', closed.message

    def step_kill(self):
        ctl = self.controller()
        outcome = self.open_moment()
        assert outcome.state == 'open', outcome.message
        before, _ = self.timeline()
        self.note('timeline.before', before)
        self.note('edit.razor.saved', self.bridge('timeline.razor', {'seconds': 12.0}))
        checkpoint = self.timed('editor.checkpoint', bg, ctl.checkpoint)
        self.note('timeline.checkpointed', self.timeline()[0])
        self.note('edit.razor.unsaved', self.bridge('timeline.razor', {'seconds': 15.0}))
        self.note('timeline.at_kill', self.timeline()[0])
        pid = ctl._session.child_pid
        handle = ctypes.windll.kernel32.OpenProcess(0x0001, False, pid)
        killed = bool(ctypes.windll.kernel32.TerminateProcess(handle, 1))
        ctypes.windll.kernel32.CloseHandle(handle)
        self.note('editor.killed', {'pid': pid, 'terminated': killed})
        assert killed
        time.sleep(2)
        self.note('status.after_kill', ctl.status())
        self.note('checkpoint.after_kill', self.timed('editor.checkpoint.after_kill', bg, ctl.checkpoint))
        self.note('recover_working', self.timed('editor.recover_working', bg, ctl.recover_working))
        self.note('cleanup', self.timed('editor.cleanup', bg, ctl.cleanup))
        self.note('status.final', ctl.status())
        reopened = self.open_moment()
        self.note('same_process_reopen', reopened)
        if reopened.state == 'open':
            self.note('timeline.same_process_reopen', self.timeline()[0])
            self.save_and_close()

    def step_recover(self):
        ctl = self.controller()
        self.note('status.initial', ctl.status())
        outcome = self.open_moment()
        if outcome.state != 'open':
            self.note('recover_working', self.timed('editor.recover_working', bg, ctl.recover_working))
            self.note('cleanup', self.timed('editor.cleanup', bg, ctl.cleanup))
            outcome = self.open_moment()
        self.record['recovered'] = outcome.state == 'open'
        if outcome.state == 'open':
            summary, validation = self.timeline()
            self.note('timeline.recovered', summary)
            closed = self.save_and_close()
            self.note('closed', closed)
        self.note('records', self._saved_records())
        assert self.record['recovered'], outcome.message


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('step', choices=('tools', 'moment', 'caption-offline', 'caption-setup', 'captions', 'edit',
                                         'reopen', 'kill', 'recover', 'recording', 'batch', 'caption-no-card', 'vod'))
    parser.add_argument('--record', type=Path, required=True)
    parser.add_argument('--package-root', type=Path)
    parser.add_argument('--clip', type=Path)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--stop-after-bytes', type=int)
    parser.add_argument('--without-captions', action='store_true')
    parser.add_argument('--without-exit-stop', action='store_true',
                        help='edit: only wait for the editor process, to see whether it ends by itself')
    parser.add_argument('--start', type=float, help='recording: first second of the range')
    parser.add_argument('--end', type=float, help='recording: last second of the range')
    parser.add_argument('--track', type=int, help='recording: speech audio track')
    args = parser.parse_args(argv)
    run = Run(args)
    code = 0
    started = time.perf_counter()
    try:
        getattr(run, 'step_' + args.step.replace('-', '_'))()
        run.record['passed'] = True
    except BaseException as error:
        run.record['passed'] = False
        run.record['failure'] = ''.join(traceback.format_exception(error))[-6000:]
        code = 1
    run.record['seconds'] = round(time.perf_counter() - started, 3)
    args.record.parent.mkdir(parents=True, exist_ok=True)
    args.record.write_text(json.dumps(run.record, indent=1), encoding='utf8')
    print(json.dumps({'step': args.step, 'passed': run.record['passed'], 'seconds': run.record['seconds']}))
    sys.stdout.flush()
    # Service threads and retained owners must not keep a finished step alive.
    os._exit(code)


if __name__ == '__main__':
    main()
