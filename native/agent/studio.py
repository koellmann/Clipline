"""The workspace and services that the app uses, opened without its window.

Every method here belongs to a background thread: the services refuse the main one.
"""
from functools import cached_property
import json
from pathlib import Path
import re
import time

from native.agent.errors import AgentError
from native.agent.store import FileLock, digest, new_id, read_json, write_json
from native.core.creator_library import LibraryError
from native.services import packaged_runtime
from native.services.paths import APP_STATE_DIR, RUNTIME_DIR
from native.services.runtime_manifests import WorkspaceManifests, resolve_workspace_manifests
from native.services.workspace_library import WorkspaceLibrary

US = 1_000_000
# The caption worker reads sources up to 180 s, so a Moment from a longer file gets its own short source.
CAPTION_SOURCE_US = 180 * US
SLICE_HANDLE_US = 5 * US


def seconds(us):
    return round(us / US, 3)


def microseconds(value, name):
    if type(value) not in (int, float) or not 0 <= value < 1e7:
        raise AgentError('BAD_TIME', f'"{name}" must be a number of seconds, zero or more.')
    return round(value * US)


class Studio:
    def __init__(self, workspace=None):
        self.directory = Path(workspace or APP_STATE_DIR / 'creator').absolute()
        self.agent = self.directory / 'agent'
        self.library = WorkspaceLibrary(self.directory)

    @cached_property
    def installed(self):
        """The pinned manifests, exactly as the app resolves them, and the caption installer of a package."""
        root = packaged_runtime.package_root()
        if root is None:
            return resolve_workspace_manifests(self.directory), None
        lock = FileLock(self.agent / 'package.lock')
        while not lock.acquire():
            time.sleep(0.2)
        try:
            return packaged_runtime.prepare(root, RUNTIME_DIR)
        finally:
            lock.release()

    @property
    def manifests(self) -> WorkspaceManifests:
        return self.installed[0]

    @cached_property
    def editor_runtime(self):
        from native.services.editor_runtime import load_editor_runtime
        if self.manifests.editor is None:
            raise AgentError('EDITOR_MISSING', 'The editor files are not installed in this workspace.',
                             'Install the Clipline package, or run scripts/engine/build_local_runtime.py in a source checkout.')
        return load_editor_runtime(self.manifests.editor)

    @cached_property
    def export_runtime(self):
        from native.services.export_runtime import load_export_runtime
        if self.manifests.export is None:
            raise AgentError('EXPORTER_MISSING', 'The export files are not installed in this workspace.',
                             'Install the Clipline package, or run scripts/engine/build_local_runtime.py in a source checkout.')
        return load_export_runtime(self.manifests.export)

    @cached_property
    def caption_runtimes(self):
        from native.services.caption_runtime import load_caption_runtimes
        return load_caption_runtimes(self.manifests.captions) if self.manifests.captions else ()

    @property
    def ffmpeg(self):
        return self.export_runtime.ffmpeg.path

    @property
    def ffprobe(self):
        return self.export_runtime.ffprobe.path

    def caption_choices(self):
        """Installed caption models, each with whether this computer can run it."""
        from native.services.caption_provisioning import nvidia_card_ready
        card = None
        rows = []
        for runtime in self.caption_runtimes:
            needs_card = 'cuda_runtime' in json.loads(Path(runtime.profile[0]).read_bytes())
            if needs_card and card is None:
                card = nvidia_card_ready()
            rows.append({'name': runtime.display_name, 'needs_nvidia_card': needs_card,
                         'usable': not needs_card or card, 'sha256': runtime.profile[1]})
        return rows

    def controller(self):
        return self.editor_runtime.controller(self.library, caption_runtime=self.caption_runtimes or None,
                                              export_runtime=self.export_runtime)

    def preferences(self):
        return read_json(self.agent / 'preferences.json') or {}

    def prefer(self, changes, forget=()):
        lock = FileLock(self.agent / 'preferences.lock')
        if not lock.acquire():
            raise AgentError('BUSY', 'Another Clipline command is saving preferences. Try again.')
        try:
            value = {name: item for name, item in {**self.preferences(), **changes}.items() if name not in forget}
            write_json(self.agent / 'preferences.json', value)
        finally:
            lock.release()
        return value

    # --- sources ------------------------------------------------------------------------------
    def _source_path(self, source_id):
        return self.agent / 'sources' / f'{source_id}.json'

    def source(self, reference):
        """A source record from its id or from the path of a recording."""
        if not isinstance(reference, str) or not reference.strip():
            raise AgentError('BAD_SOURCE', 'Give the path of a recording or a source id.')
        if re.fullmatch(r'source-[0-9a-f]{10}', reference):
            value = read_json(self._source_path(reference))
            if value is None:
                raise AgentError('UNKNOWN_SOURCE', f'There is no source {reference} in this workspace.',
                                 'Run `library --kind sources`, or give the path of the recording.')
            if not Path(value['path']).is_file():
                raise AgentError('MISSING', f'The file of this source is gone: {value["path"]}',
                                 'Put the file back, or import it from its new place.')
            return value
        return self.import_file(reference)

    def import_file(self, path):
        from native.services.vod_slicer import inspect_recording
        inspection = inspect_recording(path, ffprobe_exe=self.ffprobe)
        summary = inspection.summary
        value = {
            'id': 'source-' + inspection.identity['sample_sha256'][:10], 'kind': 'recording',
            'path': str(inspection.path), 'duration': seconds(summary.duration_us),
            'width': summary.width, 'height': summary.height,
            'audio_tracks': [{'track': stream.audio_ordinal, 'title': stream.title, 'channels': stream.channels}
                             for stream in summary.audio_streams],
            'speech_track': inspection.speech_track_guess if summary.audio_streams else None,
            'identity': inspection.identity}
        write_json(self._source_path(value['id']), value)
        return value

    def import_slice(self, sliced, title):
        """A converted VOD range: registered in the library like the app does, and usable as a source here."""
        from native.services.source_moment_preparation import SourceMomentPreparation
        asset = SourceMomentPreparation(self.library, python=self.editor_runtime.python).add_slice(sliced)
        value = self.import_file(asset.path)
        value.update(kind='vod-range', title=title, asset=asset.id,
                     original_start=seconds(sliced.provenance['actual_start_us']))
        write_json(self._source_path(value['id']), value)
        return value

    def sources(self):
        paths = sorted((self.agent / 'sources').glob('source-*.json'), key=lambda path: path.stat().st_mtime, reverse=True)
        return [read_json(path) for path in paths]

    # --- layouts ------------------------------------------------------------------------------
    def find_facecam(self, source, start, end, cancel=None):
        """Where the camera is in this recording, and whether the range shows it. No answer is no facecam."""
        from native.agent.facecam import find_facecam
        from native.agent.media import AnalysisError
        work = self.agent / 'work' / source['id']
        work.mkdir(parents=True, exist_ok=True)
        try:
            return find_facecam(Path(source['path']), duration=source['duration'], start=start, end=end,
                                ffmpeg=Path(self.ffmpeg), workdir=work, cancel=cancel)
        except AnalysisError as error:
            return {'state': 'unknown', 'why': str(error)}

    def kit_for(self, source, *, start, end, kit=None, layout=None, facecam=None, cancel=None):
        """The kit for this range: {kit, version, note, facecam}.

        ``facecam`` is a position, 'none', or None to look for the camera. The creator's own kit for this
        picture size comes before a new one, as long as its facecam box shows a camera in this recording.
        """
        from native.services.signature_kit import SIGNATURE_STYLES, create_and_register_signature_kit
        size = (source['width'], source['height'])
        with self.library._library() as library:
            rows, cursor = [], 0
            while cursor is not None:
                page = library.list_kits(after=cursor, limit=200)
                rows += page['items']
                cursor = page['next_cursor']
            usable, boxes = [], {}
            for row in rows:
                descriptor = library.kit(row.id, row.version)
                profile = next((p for p in descriptor['layout_profiles'] if (p['source_width'], p['source_height']) == size), None)
                if not descriptor['properties'] and set(descriptor['asset_refs']) == {'native_template'} and profile:
                    usable.append(row)
                    boxes[row.id] = profile['regions'].get('facecam')

        def result(chosen, note):
            return {'kit': chosen.id, 'version': chosen.version, 'note': note,
                    'facecam': {'region': boxes[chosen.id], 'found': seen}}

        seen = None if facecam == 'none' else self.find_facecam(source, start, end, cancel)
        if kit is not None:
            chosen = [row for row in usable if row.id == kit or row.name == kit]
            if not chosen:
                raise AgentError('KIT_UNUSABLE', f'No Creator Kit "{kit}" fits a source of {size[0]}x{size[1]}.',
                                 'Run `library --kind kits`, or leave out the kit.')
            return result(chosen[-1], '')
        if layout is not None and layout not in {style[0] for style in SIGNATURE_STYLES}:
            raise AgentError('BAD_LAYOUT', f'"{layout}" is not a layout.', 'Use ' + ' or '.join(s[0] for s in SIGNATURE_STYLES) + '.')
        note, gameplay = '', None
        if isinstance(facecam, dict):
            box = check_region(facecam)
        elif facecam == 'none':
            box = None
        else:
            box, gameplay, note = placed(seen, size)
        record = self.agent / 'kits.json'
        made = read_json(record) or {}
        own = [row for row in usable if row.id not in {item['kit'] for item in made.values()}]
        if layout is None and facecam is None and own and gameplay is None and shows(boxes[own[-1].id], seen, box):
            return result(own[-1], f'Used your Creator Kit "{own[-1].name}".')
        layout = layout or ('square' if box else 'tall')
        key = digest([size, layout, box, gameplay])
        known = made.get(key)
        if known:
            chosen = next((row for row in usable if row.id == known['kit']), None)
            if chosen is not None:
                return result(chosen, note)
        setup, _ = create_and_register_signature_kit(
            self.library, helper_exe=self.editor_runtime.helper.path, seed_media=self._seed(source),
            name=f'Agent {layout} {size[0]}x{size[1]} {key[:4]}', source_width=size[0], source_height=size[1],
            layout_style=layout, facecam_region=box, gameplay_region=gameplay)
        made[key] = {'kit': setup.kit_id, 'version': setup.version}
        write_json(record, made)
        return {'kit': setup.kit_id, 'version': setup.version, 'note': note,
                'facecam': {'region': box, 'found': seen}}

    def create_kit(self, source, name, *, layout, facecam, gameplay):
        """A kit of the creator's own. The newest one is the default for its picture size."""
        from native.services.signature_kit import create_and_register_signature_kit
        setup, _ = create_and_register_signature_kit(
            self.library, helper_exe=self.editor_runtime.helper.path, seed_media=self._seed(source), name=name,
            source_width=source['width'], source_height=source['height'], layout_style=layout,
            facecam_region=facecam, gameplay_region=gameplay)
        return {'kit': setup.kit_id, 'version': setup.version, 'name': name, 'layout': layout, 'facecam': facecam,
                'game': gameplay}

    def _seed(self, source):
        """The media a new kit is built on. A kit takes one sound track, and a recording can have several."""
        from native.services.vod_slicer import slice_local_recording
        if len(source['audio_tracks']) == 1:
            return Path(source['path'])
        return slice_local_recording(
            Path(source['path']), self.directory / 'slices' / f'{new_id("kit")}.mp4', start_us=0,
            end_us=min(2 * US, round(source['duration'] * US)), speech_audio_ordinal=source['speech_track'],
            ffmpeg_exe=self.ffmpeg, ffprobe_exe=self.ffprobe).path

    # --- moments ------------------------------------------------------------------------------
    def create_moment(self, source, *, start, end, title, kit_id, kit_version, track=None, cancel=None):
        """Create the Moment and its first saved edit, so that the app and the exporter can use it at once."""
        from native.core.project_store import ProjectStore
        from native.services.native_moment import create_native_moment
        from native.services.source_moment_preparation import PreparationContext, SourceMomentPreparation
        from native.services.vod_slicer import slice_local_recording
        start_us, end_us = microseconds(start, 'start'), microseconds(end, 'end')
        length = round(source['duration'] * US)
        if not start_us < end_us <= length + US:
            raise AgentError('BAD_RANGE', f'The range {start:g} to {end:g} s does not fit this source of {source["duration"]:g} s.',
                             'Choose a start before the end, both inside the source.')
        end_us = min(end_us, length)
        if end_us - start_us > CAPTION_SOURCE_US - 2 * SLICE_HANDLE_US:
            raise AgentError('RANGE_TOO_LONG', 'An agent Moment can be up to 170 seconds long, because captions stop there.',
                             'Choose a shorter range, or make the Moment in the app.')
        if not isinstance(title, str) or not title.strip():
            raise AgentError('BAD_TITLE', 'A Moment needs a title.')
        preparation = SourceMomentPreparation(self.library, python=self.editor_runtime.python)
        context = None
        if length <= CAPTION_SOURCE_US and track is None and len(source['audio_tracks']) <= 1:
            asset = self.library.register_file(source['path'])
            context = preparation.inspect_local(asset.id)
        if not isinstance(context, PreparationContext):
            sliced = slice_local_recording(
                Path(source['path']), self.directory / 'slices' / f'{new_id("agent")}.mp4', start_us=start_us, end_us=end_us,
                pre_handle_us=SLICE_HANDLE_US, post_handle_us=SLICE_HANDLE_US,
                speech_audio_ordinal=source['speech_track'] if track is None else track,
                cancel=cancel, ffmpeg_exe=self.ffmpeg, ffprobe_exe=self.ffprobe)
            offset = sliced.provenance['actual_start_us']
            asset = preparation.add_slice(sliced)
            start_us, end_us = start_us - offset, end_us - offset
            context = preparation.inspect_local(asset.id)
        if preparation.has_unsettled:
            preparation.settle_local()
        choice = preparation.kit(kit_id, kit_version)
        if choice.refusal:
            raise AgentError('KIT_UNUSABLE', choice.refusal)
        size = (source['width'], source['height'])
        profile = next((row for row in choice.profiles if (row[2], row[3]) == size), choice.profiles[0])
        moment = preparation.create(
            asset_id=asset.id, expected_source_ticket=context.source.ticket, title=title.strip(),
            source_in_us=start_us, source_out_us=min(end_us, context.source.duration_us), kit_id=choice.kit_id,
            kit_version=choice.version, profile_id=profile[0], scene_key=profile[1],
            expected_kit_sha256=choice.descriptor_sha256)
        create_native_moment(
            self.library.database, moment.id, moment.revision, profile_id=profile[0], scene_key=profile[1],
            helper=self.editor_runtime.helper, python=self.editor_runtime.python,
            store=ProjectStore(self.moment_directory(moment.id)), runs=self.directory / 'native-create-runs', cancel=cancel)
        return moment.id

    def moment_directory(self, moment_id):
        return self.directory.resolve() / 'moments' / moment_id

    def moment(self, moment_id):
        """(moment, origin) with the error an agent can act on."""
        with self.library._library() as library:
            try:
                return library.moment(moment_id), library.moment_origin(moment_id)
            except LibraryError:
                raise AgentError('UNKNOWN_MOMENT', f'There is no Moment {moment_id} in this library.',
                                 'Run `library` to see the Moments.') from None

    def layout_of(self, moment_id):
        moment, origin = self.moment(moment_id)
        with self.library._library() as library:
            kit = library.kit(moment.kit_id, moment.kit_version)
        if origin and (origin['kit_id'], origin['kit_version']) == (moment.kit_id, moment.kit_version):
            return moment, kit, (origin['profile_id'], origin['scene_key'])
        profile = kit['layout_profiles'][0]
        return moment, kit, (profile['id'], profile['scene_key'])

    def snapshot(self, moment_id):
        from native.core.project_store import ProjectStore
        store = self.moment_directory(moment_id)
        return ProjectStore(store).load() if store.is_dir() else None

    def is_open(self, moment_id):
        return (self.moment_directory(moment_id) / 'editor-lifecycle.json').exists()


def placed(seen, size):
    """(facecam box, gameplay part, note) for what the search for a camera found."""
    if seen['state'] == 'found' and seen['in_clip']:
        return seen['region'], None, 'The facecam was found in the recording. Give facecam as x,y,w,h to change its position.'
    if seen['state'] == 'camera_only':
        # The 4:5 part of the picture with the face in its middle.
        wide = min(1.0, 0.8 * size[1] / size[0])
        middle = seen['face']['x'] + seen['face']['w'] / 2
        return None, {'x': min(1 - wide, max(0.0, middle - wide / 2)), 'y': 0.0, 'w': wide, 'h': 1.0}, (
            'The camera fills this recording, so the layout has no facecam box.')
    why = {'found': 'The recording has a facecam, but no face was seen in this clip',
           'none': 'No facecam was found in this recording',
           'unknown': 'It is not known whether this recording has a facecam'}[seen['state']]
    return None, None, f'{why}, so the layout has no facecam box. Give facecam as x,y,w,h if there is one.'


def shows(own, seen, box):
    """The facecam box of the creator's kit holds the face that was found, or both have none."""
    if own is None or box is None:
        return own is None and box is None
    x, y = (seen['face'][side] + seen['face'][size] / 2 for side, size in ('xw', 'yh'))
    return own['x'] <= x <= own['x'] + own['w'] and own['y'] <= y <= own['y'] + own['h']


def check_region(region):
    if (not isinstance(region, dict) or set(region) != {'x', 'y', 'w', 'h'}
            or any(type(value) not in (int, float) for value in region.values())
            or region['x'] < 0 or region['y'] < 0 or region['w'] <= 0 or region['h'] <= 0
            or region['x'] + region['w'] > 1.0001 or region['y'] + region['h'] > 1.0001):
        raise AgentError('BAD_FACECAM', 'The facecam position must be x, y, w and h in parts of the picture, from 0 to 1.',
                         'Example for the top left corner: 0,0,0.24,0.3')
    return {name: float(region[name]) for name in ('x', 'y', 'w', 'h')}
