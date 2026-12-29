"""Every agent command once: its name, its parameters and what it runs. The command line and the MCP server share it."""
from dataclasses import dataclass
import json
from pathlib import Path
import re

from native.agent import chain, operations
from native.agent.editing import FORMATS
from native.agent.errors import AgentError
from native.agent.jobs import Jobs
from native.agent.store import new_id, read_json
from native.agent.studio import US, seconds
from native.services.paths import DEFAULT_OUTPUT_DIR


@dataclass(frozen=True)
class Command:
    name: str
    description: str
    params: dict
    run: object
    required: tuple = ()
    job: bool = False
    writes: bool = True

    def schema(self):
        properties = {name: {key: value for key, value in spec.items()} for name, spec in self.params.items()}
        if self.job:
            properties['wait_seconds'] = {'type': 'number', 'description':
                'How long to wait for the result. After that the job continues and you get its id.'}
        return {'type': 'object', 'properties': properties, 'required': list(self.required), 'additionalProperties': False}


def text(description, **extra):
    return {'type': 'string', 'description': description, **extra}


def number(description):
    return {'type': 'number', 'description': description}


def flag(description):
    return {'type': 'boolean', 'description': description}


def texts(description, **items):
    return {'type': 'array', 'items': {'type': 'string', **items}, 'description': description}


# --- values -----------------------------------------------------------------------------------
def clock(value, name):
    """Seconds, m:ss or h:mm:ss."""
    if type(value) in (int, float):
        result = float(value)
    else:
        match = re.fullmatch(r'(?:(?:(\d+):)?(\d+):)?(\d+(?:\.\d+)?)', str(value).strip())
        if not match:
            raise AgentError('BAD_TIME', f'"{value}" is not a time for {name}.', 'Use seconds, m:ss or h:mm:ss.')
        hours, minutes, rest = match.groups()
        result = int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(rest)
    if not 0 <= result < 1e6:
        raise AgentError('BAD_TIME', f'The time for {name} is out of range.', 'Use seconds, m:ss or h:mm:ss.')
    return result


def span(value):
    start, dash, end = str(value).partition('-')
    if not dash:
        raise AgentError('BAD_CUT', f'"{value}" is not a range.', 'Write a cut as start-end, for example 3.2-5.1.')
    return clock(start, 'the cut'), clock(end, 'the cut')


def region(value):
    if value in (None, 'auto'):
        return None
    if value == 'none':
        return value
    try:
        x, y, w, h = (float(part) for part in str(value).split(','))
    except ValueError:
        raise AgentError('BAD_FACECAM', f'"{value}" is not a facecam position.',
                         'Write x,y,w,h in parts of the picture, for example 0,0,0.24,0.3, or none, or auto.') from None
    from native.agent.studio import check_region
    return check_region({'x': x, 'y': y, 'w': w, 'h': h})


def correction(value):
    wrong, sign, right = str(value).partition('=')
    if not sign or not wrong.strip() or not right.strip():
        raise AgentError('BAD_CORRECTION', f'"{value}" is not a correction.',
                         'Write wrong=right, or the id of one word: ID=right.')
    key = 'word' if re.fullmatch(r'[0-9a-f-]{32,36}|w\d+', wrong.strip()) else 'from'
    return {key: wrong.strip(), 'to': right.strip()}


def folder_of(params):
    return params.get('folder') or str(DEFAULT_OUTPUT_DIR)


def formats_of(params):
    return [name for name in FORMATS if name in (params.get('formats') or FORMATS)]


def title_of(params, kind):
    """None when nothing about this title was asked for; {'kind': None} removes it."""
    if params.get(f'remove_{kind}'):
        return {('cta' if kind == 'ending' else kind): None}
    if params.get(kind) is None:
        return {}
    return {('cta' if kind == 'ending' else kind): {
        'text': params[kind], 'seconds': params.get('title_seconds'), 'place': params.get('title_place'),
        'style': params.get('title_style'), 'formats': params.get('title_formats'),
        'link': params.get('ending_link') if kind == 'ending' else None}}


# --- commands ---------------------------------------------------------------------------------
def status(studio, params, context):
    from native.services import packaged_runtime, whisper_cpp
    from native.services.twitch_auth import current_token
    from native.services.vod_slicer import ytdlp_command
    parts, following = {}, []

    def part(name, probe, next_step=''):
        try:
            parts[name] = {'ready': True, **(probe() or {})}
        except AgentError as error:
            parts[name] = {'ready': False, 'why': error.message}
            following.append(error.next_step or next_step)
        except Exception as error:
            parts[name] = {'ready': False, 'why': str(error) or type(error).__name__}
            following.append(next_step)

    part('editor', lambda: {'version': studio.editor_runtime.editor.version}, 'Install Clipline again.')
    part('export', lambda: {'recipe': studio.export_runtime.recipe_id}, 'Install Clipline again.')

    def transcript():
        if not whisper_cpp.is_ready():
            raise AgentError('', 'The speech engine is not installed.', 'Run `setup transcript`.')
        return {'language': 'en'}

    def captions():
        choices = studio.caption_choices()
        chosen = operations.pick_captions(studio)
        return {'uses': chosen['name'], 'models': [{key: row[key] for key in ('name', 'usable')} for row in choices]}

    def analysis():
        operations.analysis('moments')
        operations.analysis('quality')

    def vod():
        return {'channel': channel(studio), 'connected': bool(current_token()),
                'downloader': Path(ytdlp_command(studio.editor_runtime.python)[0]).name}

    part('transcript', transcript)
    part('captions', captions)
    part('analysis', analysis)
    part('vod', vod)
    root = packaged_runtime.package_root()
    return {'workspace': str(studio.directory), 'installed_package': str(root) if root else None, 'parts': parts,
            'ready_for_make_clips': all(parts[name]['ready'] for name in ('editor', 'export', 'analysis')),
            'next': list(dict.fromkeys(step for step in following if step))}


def library(studio, params, context):
    kind = params.get('kind') or 'moments'
    if kind == 'sources':
        return {'kind': kind, 'items': [{name: row.get(name) for name in ('id', 'kind', 'path', 'title', 'duration', 'width', 'height')}
                                        for row in studio.sources()]}
    if kind == 'runs':
        return {'kind': kind, 'items': chain.list_runs(studio)}
    after = int(params.get('after') or 0)
    page = studio.library.page(kind, after)
    columns = {'moments': ('title', 'source', 'kit', 'range'), 'kits': ('name', 'version'),
               'clips': ('title', 'created', 'length', 'views'), 'assets': ('name', 'size', 'folder')}[kind]
    rows = []
    for entry in page.entries:
        row = {'id': entry.id, **dict(zip(columns, entry.columns))}
        if kind == 'moments':
            row['open_in_editor'] = studio.is_open(entry.id)
        rows.append(row)
    return {'kind': kind, 'items': rows, 'next_after': page.next_cursor}


def on_twitch(read, *args, **options):
    from native.services.twitch_public import TwitchPublicError
    try:
        return read(*args, **options)
    except TwitchPublicError as error:
        raise AgentError('TWITCH_UNREACHABLE', str(error), 'Check the channel or the link, then try again.') from error


def channel(studio):
    """The creator's own channel: the saved one, or the connected one."""
    from native.services.twitch_auth import load_session
    login = studio.preferences().get('channel') or (load_session() or {}).get('login')
    if not login:
        raise AgentError('NO_CHANNEL', 'Clipline does not know your Twitch channel.',
                         'Save its name with `preferences --channel NAME`, or connect Twitch in the Clipline app.')
    return login.lower()


def own(studio, login, thing):
    creator = channel(studio)
    if not login or login.lower() != creator:
        raise AgentError('OTHER_CHANNEL', f'This {thing} is from the channel {login}, not from {creator}.',
                         f'Use a {thing} of your own channel.')


def clips(studio, params, context):
    from native.services import twitch_public
    found = on_twitch(
        twitch_public.channel_clips, studio.editor_runtime.python, channel(studio), period=params.get('period') or 'month',
        count=int(params.get('count') or 20), with_vod=bool(params.get('with_vod')))
    for clip in found:
        clip['footage_around'] = twitch_public.has_vod(clip)
        if clip['footage_around']:
            clip['watch_from_before'] = f"https://www.twitch.tv/videos/{clip['vod']}?t={max(0, clip['vod_start'] - 60)}s"
    return {'channel': channel(studio), 'clips': found}


def vods(studio, params, context):
    from native.services import twitch_api, twitch_public
    from native.services.twitch_auth import current_token
    if not params.get('vod') and not current_token():
        return {'channel': channel(studio), 'vods': on_twitch(
            twitch_public.channel_vods, studio.editor_runtime.python, channel(studio))}
    twitch = connected(twitch_api)
    if params.get('vod'):
        vod = find_vod(twitch_api, twitch, params['vod'])
        return {'vod': vod.id, 'title': vod.title, 'duration': seconds(vod.duration_us), 'markers': [
            {'at': seconds(marker.position_us), 'text': getattr(marker, 'description', '')}
            for marker in twitch_api.vod_markers(vod.id)]}
    page = twitch_api.vods_page(twitch['id'], 20)
    return {'channel': twitch['login'], 'vods': [
        {'vod': vod.id, 'title': vod.title, 'created': vod.created_at, 'duration': seconds(vod.duration_us)}
        for vod in page.items]}


def connected(twitch_api):
    try:
        return twitch_api.current_user()
    except twitch_api.TwitchAuthError as error:
        raise AgentError('TWITCH_NOT_CONNECTED', str(error), 'Connect Twitch in the Clipline app, then try again.') from error
    except RuntimeError as error:
        raise AgentError('TWITCH_UNREACHABLE', str(error), 'Try again later.') from error


def any_vod(studio, vod_id):
    """A VOD of the creator's channel, with or without a Twitch connection."""
    from native.services import twitch_api, twitch_public
    from native.services.twitch_auth import current_token
    if current_token():
        return find_vod(twitch_api, connected(twitch_api), vod_id)
    match = re.search(r'(\d+)$', str(vod_id).split('?')[0].rstrip('/'))
    if not match:
        raise AgentError('VOD_NOT_FOUND', f'"{vod_id}" is not a VOD id or link.', 'Run `vods` to see the VODs.')
    vod = on_twitch(twitch_public.public_vod, studio.editor_runtime.python, match.group(1))
    own(studio, vod.user_login, 'VOD')
    return vod


def find_vod(twitch_api, twitch, vod_id):
    match = re.search(r'(\d+)$', str(vod_id).split('?')[0].rstrip('/'))
    cursor = None
    for _ in range(10):
        page = twitch_api.vods_page(twitch['id'], 100, after=cursor)
        for vod in page.items:
            if match and vod.id == match.group(1):
                return vod
        cursor = page.next_cursor
        if cursor is None:
            break
    raise AgentError('VOD_NOT_FOUND', f'The connected channel has no VOD {vod_id}. It may have expired.', 'Run `vods` to see the VODs.')


def import_clip(studio, params, context):
    """The clip with the footage around it, or the clip alone when Twitch has deleted the VOD."""
    from native.services import twitch_public
    clip = on_twitch(twitch_public.public_clip, studio.editor_runtime.python, params['clip'])
    own(studio, clip['channel'], 'clip')
    about = {'clip': clip['clip'], 'clip_title': clip['title'], 'footage_around': twitch_public.has_vod(clip)}
    if about['footage_around']:
        start = max(0, clip['vod_start'] - clock(params.get('before', 60), 'before'))
        source = import_vod(studio, context, clip['vod'], start, clip['vod_start'] + clip['duration'] + clock(
            params.get('after', 60), 'after'), bool(params.get('preview')))
        return {**source, **about, 'clip_start_in_source': round(clip['vod_start'] - source['original_start'], 3)}

    def fetch():
        context.heavy()
        context.progress('The VOD is gone from Twitch. Getting only the clip.')
        return studio.import_file(twitch_public.download_clip(
            studio.editor_runtime.python, clip, studio.directory / 'slices', ffmpeg=studio.ffmpeg, cancel=context.cancel))
    return {**context.step('fetch-clip', [clip['clip']], fetch), **about}


def import_source(studio, params, context):
    if params.get('clip'):
        return import_clip(studio, params, context)
    if not params.get('vod'):
        if not params.get('source'):
            raise AgentError('BAD_SOURCE', 'Give the path of a recording, or a VOD with a start and an end.')
        return studio.source(params['source'])
    if params.get('start') is None or params.get('end') is None:
        raise AgentError('BAD_RANGE', 'A VOD import needs a start and an end.', 'A range can be up to 30 minutes long.')
    return import_vod(studio, context, params['vod'], clock(params['start'], 'start'), clock(params['end'], 'end'),
                      bool(params.get('preview')))


def import_vod(studio, context, vod_id, start, end, preview):
    def fetch():
        from native.services.vod_slicer import slice_vod_range
        vod = any_vod(studio, vod_id)
        context.heavy()
        context.progress('Getting this part of the VOD.')
        sliced = slice_vod_range(
            vod, studio.directory / 'slices' / f'{new_id("vod")}.mp4', start_us=round(start * US), end_us=min(round(end * US), vod.duration_us),
            preview=preview, cancel=context.cancel, ffmpeg_exe=studio.ffmpeg, ffprobe_exe=studio.ffprobe, python_exe=studio.editor_runtime.python)
        return studio.import_slice(sliced, vod.title)
    return context.step('fetch', [vod_id, start, end, preview], fetch)


def transcript(studio, params, context):
    source = studio.source(params['source'])
    result = operations.transcripts.transcribe(studio, source, context, track=params.get('track'))
    start = clock(params.get('start') or 0, 'start')
    end = clock(params['end'], 'end') if params.get('end') is not None else source['duration']
    lines = [{name: line[name] for name in (('start', 'end', 'text', 'words') if params.get('words') else ('start', 'end', 'text'))}
             for line in result['lines'] if line['end'] > start and line['start'] < end]
    return {**result, 'lines': lines[:400], 'lines_left_out': max(0, len(lines) - 400)}


def find_moments(studio, params, context):
    return operations.find_moments(
        studio, studio.source(params['source']), context, count=int(params.get('count') or 10),
        min_seconds=float(params.get('min_seconds') or 12), max_seconds=float(params.get('max_seconds') or 90),
        chat=params.get('chat'), use_transcript=not params.get('without_transcript'), track=params.get('track'))


def create_moment(studio, params, context):
    source = studio.source(params['source'])
    start, end = clock(params['start'], 'start'), clock(params['end'], 'end')
    place = region(params.get('facecam'))

    def create():
        context.heavy()
        context.progress('Creating the Moment.')
        chosen = studio.kit_for(source, start=start, end=end, kit=params.get('kit'), layout=params.get('layout'), facecam=place,
                                cancel=context.cancel)
        moment = studio.create_moment(source, start=start, end=end, title=params['title'], kit_id=chosen['kit'],
                                      kit_version=chosen['version'],
                                      track=params.get('track'), cancel=context.cancel)
        return {'moment': moment, 'title': params['title'], 'source': source['id'], 'start': start, 'end': end,
                'facecam': chosen['facecam']['region'], 'notes': [note for note in (chosen['note'], *operations.weak_points(
                    studio, source, start=start, end=end, track=params.get('track'), facecam=chosen['facecam'])) if note]}
    return context.step('create', [source['id'], start, end, params['title'], params.get('kit'), params.get('layout'), place], create)


def create_kit(studio, params, context):
    source, facecam, game = studio.source(params['source']), region(params.get('facecam')), region(params.get('game'))
    if facecam is None:
        raise AgentError('BAD_FACECAM', 'A kit needs the place of the camera.', 'Give facecam as x,y,w,h, or none.')
    if game == 'none':
        raise AgentError('BAD_GAME', 'A kit needs a game picture.', 'Give game as x,y,w,h, or leave it out.')
    context.heavy()
    return context.step('kit', [source['id'], params['name'], params.get('layout'), facecam, game], lambda: studio.create_kit(
        source, params['name'], layout=params.get('layout') or 'reel', facecam=None if facecam == 'none' else facecam,
        gameplay=game))


def preferences(studio, params, context):
    forget = params.get('forget') or []
    changes = {name: value for name, value in params.items() if name != 'forget'}
    if 'channel' in changes:
        login = changes['channel'].strip().lower()
        if not re.fullmatch(r'[a-z0-9_]+', login):
            raise AgentError('BAD_CHANNEL', 'Give the Twitch channel name, as it appears in its address.')
        changes['channel'] = login
    if 'title_seconds' in changes and not 0.25 <= changes['title_seconds'] <= 10:
        raise AgentError('BAD_TIME', 'Choose a title duration between 0.25 and 10 seconds.')
    return {'preferences': studio.prefer(changes, forget) if changes or forget else studio.preferences()}


def show_moment(studio, params, context):
    moment, kit, layout = studio.layout_of(params['moment'])
    _, origin = studio.moment(moment.id)
    with studio.library._library() as records:
        asset, piece = records.asset(moment.source_asset_id), records.source_slice(moment.source_asset_id)
    snapshot = studio.snapshot(moment.id)
    shift = piece['actual_start_us'] if piece else 0
    value = {'moment': moment.id, 'title': moment.title, 'source_file': (piece['original'].get('path') if piece else None) or asset.path,
             'source_start': seconds(moment.source_in_us + shift), 'source_end': seconds(moment.source_out_us + shift),
             'kit': kit['name'], 'facecam': next(p for p in kit['layout_profiles'] if p['id'] == layout[0])['regions'].get('facecam'),
             'open_in_editor': studio.is_open(moment.id), 'saved_edit': snapshot.revision if snapshot else None}
    view = read_json(operations.view_path(studio, moment.id))
    if view is not None and snapshot is not None and view['sha256'] == snapshot.sha256:
        value['edit'] = {name: item for name, item in view.items() if name != 'sha256'}
    elif snapshot is not None and snapshot.revision > 1:
        value['edit'] = None
        value['notes'] = ['This Moment was edited in the app after the last agent edit. Run `edit-moment` without changes to read it.']
    return value


def edit_moment(studio, params, context):
    changes = {
        'cuts': [list(span(cut)) for cut in params.get('cut') or ()],
        'trim_start': clock(params.get('trim_start') or 0, 'trim_start'), 'trim_end': clock(params.get('trim_end') or 0, 'trim_end'),
        'titles': {**title_of(params, 'hook'), **title_of(params, 'ending')},
        'corrections': [correction(value) for value in params.get('correct') or ()],
        'punch': clock(params['facecam_zoom_at'], 'facecam_zoom_at') if params.get('facecam_zoom_at') is not None else None}
    if params.get('captions') or params.get('again'):
        changes['captions'] = {'model': None, 'again': False}
    moment_id = params['moment']
    studio.moment(moment_id)
    if params.get('layout') or params.get('facecam') or params.get('kit'):
        moment_id = context.step('new layout', [moment_id, params.get('layout'), params.get('facecam'), params.get('kit')],
                                 lambda: other_layout(studio, moment_id, params, context))
    before = context.step('base', moment_id, lambda: getattr(studio.snapshot(moment_id), 'sha256', None))

    def edit():
        current = getattr(studio.snapshot(moment_id), 'sha256', None)
        if current != before:
            raise AgentError('MOMENT_CHANGED', 'The saved edit changed after this job started, so the job would repeat its cuts.',
                             'Run `show-moment`. If the change is not there, run `edit-moment` again.')
        return operations.apply_edit(studio, moment_id, context, **changes)
    view = context.step('edit', [moment_id, changes], edit)
    return {'moment': moment_id, **({'replaces': params['moment']} if moment_id != params['moment'] else {}), 'edit': view}


def other_layout(studio, moment_id, params, context):
    """The layout is fixed when a Moment is made, so another layout is a new Moment of the same range."""
    moment, _ = studio.moment(moment_id)
    with studio.library._library() as records:
        asset = records.asset(moment.source_asset_id)
    source = studio.import_file(asset.path)
    context.heavy()
    context.progress('Creating the Moment with the new layout.')
    start, end = seconds(moment.source_in_us), seconds(moment.source_out_us)
    chosen = studio.kit_for(source, start=start, end=end, kit=params.get('kit'), layout=params.get('layout'),
                            facecam=region(params.get('facecam')), cancel=context.cancel)
    return studio.create_moment(source, start=start, end=end, title=moment.title, kit_id=chosen['kit'],
                                kit_version=chosen['version'], cancel=context.cancel)


def captions(studio, params, context):
    studio.moment(params['moment'])
    view = context.step('captions', [params['moment'], params.get('model'), bool(params.get('again'))],
                        lambda: operations.apply_edit(studio, params['moment'], context, captions={
                            'model': params.get('model'), 'again': bool(params.get('again'))}))
    return {'moment': params['moment'], 'edit': view}


def export(studio, params, context):
    return operations.export(studio, list(params['moments']), folder_of(params), context, formats=formats_of(params),
                             preset=params.get('preset'))


def check_export(studio, params, context):
    files = params.get('files')
    if not files:
        if not params.get('moment'):
            raise AgentError('NOTHING_TO_CHECK', 'Give the files, or a Moment that was exported.')
        files = exported_files(studio, params['moment'], formats_of(params))
    for path in files:
        if not Path(path).is_file():
            raise AgentError('MISSING', f'This file does not exist: {path}', 'Export the Moment again.')
    expectation = operations.expected(studio, params['moment']) if params.get('moment') else {}
    return {'files': [str(path) for path in files], **operations.check(studio, files, expectation, context)}


def exported_files(studio, moment_id, formats):
    from native.services.batch_exports import BatchExports
    studio.moment(moment_id)
    with BatchExports(studio.library, studio.export_runtime)._library() as records:
        rows = records.connection.execute(
            "SELECT i.paths FROM export_batch_items i JOIN export_batches b ON b.id=i.batch_id"
            " WHERE i.moment_id=? AND i.state='completed' ORDER BY b.sequence DESC LIMIT 1", (moment_id,)).fetchall()
    files = [path for row in rows for path in json.loads(row[0]) if Path(path).stem in formats]
    if not files:
        raise AgentError('NOT_EXPORTED', 'This Moment has no finished export.', 'Run `export` for this Moment first.')
    return files


def setup(studio, params, context):
    if params['part'] == 'transcript':
        from native.services import whisper_cpp
        if not whisper_cpp.is_ready():
            context.abrupt(whisper_cpp.download, on_progress=context.progress)
        return {'part': 'transcript', 'ready': whisper_cpp.is_ready()}
    provisioner = studio.installed[1]
    if provisioner is None:
        raise AgentError('NEEDS_PACKAGE', 'Only the installed Clipline package can install the caption models.',
                         'In a source checkout, run scripts/engine/setup_caption_runtime.py.')
    from native.services.caption_provisioning import Cancelled as SetupCancelled, ProvisioningError
    keys = [params['model']] if params.get('model') else default_model(provisioner)
    context.heavy()
    last = [None]

    def progress(stage, done, total):
        step = (stage, done * 100 // total if total else 0)
        if step != last[0]:
            last[0] = step
            context.progress(f'Captions: {stage}.', done=done, total=total)
    try:
        written = provisioner.run(keys, progress=progress, cancel=context.cancel)
    except SetupCancelled:
        from native.agent.errors import Cancelled
        raise Cancelled from None
    except ProvisioningError as error:
        raise AgentError('CAPTION_SETUP_FAILED', str(error), 'Correct this, then run `job resume`.') from error
    return {'part': 'captions', 'ready': True, 'models': [Path(path).stem for path in written]}


def default_model(provisioner):
    from native.services.caption_provisioning import nvidia_card_ready
    keys = [profile['key'] for profile in provisioner.lock['profiles']]
    return ['cpu'] if 'cpu' in keys and not nvidia_card_ready() else ['quick']


def make_clips(studio, params, context):
    if params.get('run'):
        run = chain.load(studio, params['run'])
    else:
        if not params.get('source'):
            raise AgentError('BAD_SOURCE', 'Give a recording, or the id of an earlier run.')
        source = studio.source(params['source'])
        run_id = context.step('run', source['id'], lambda: chain.create(studio, source, {
            'count': int(params.get('count') or 3), 'min_seconds': float(params.get('min_seconds') or 12),
            'max_seconds': float(params.get('max_seconds') or 90), 'chat': params.get('chat'), 'track': params.get('track'),
            'formats': formats_of(params), 'folder': folder_of(params), 'preset': params.get('preset'),
            'layout': params.get('layout'), 'facecam': region(params.get('facecam')), 'kit': params.get('kit'),
            'captions': not params.get('without_captions'), 'hooks': not params.get('without_hooks')}))
        run = chain.load(studio, run_id)
    return chain.run(studio, run, context)


def show_run(studio, params, context):
    return chain.report(studio, chain.load(studio, params['run']))


def change_clip(studio, params, context):
    changes = {}
    for name in ('start', 'end'):
        if params.get(name) is not None:
            changes[name] = clock(params[name], name)
    for name in ('title', 'hook', 'layout', 'kit'):
        if params.get(name) is not None:
            changes[name] = params[name]
    if params.get('remove_hook'):
        changes['hook'] = None
    if params.get('facecam'):
        changes['facecam'] = region(params['facecam'])
    if params.get('cut') is not None:
        changes['cuts'] = [list(span(cut)) for cut in params['cut']]
    if params.get('correct') is not None:
        changes['corrections'] = [correction(value) for value in params['correct']]
    for name in ('drop', 'keep'):
        if params.get(name):
            changes['dropped'] = name == 'drop'
    return chain.change(studio, params['run'], int(params['clip']), changes)


def job(studio, params, context):
    jobs, action = Jobs(studio.directory), params.get('action') or 'state'
    if action == 'list':
        return {'jobs': jobs.list()}
    if not params.get('job'):
        raise AgentError('UNKNOWN_JOB', 'Give the id of the job.', 'Use `job list` to see the jobs.')
    if action == 'cancel':
        jobs.cancel(params['job'])
        return jobs.wait(params['job'], 20)
    if action == 'resume':
        jobs.resume(params['job'])
    return jobs.wait(params['job'], float(params.get('wait_seconds') or 0))


SOURCE = text('Path of a recording, or a source id.')
MOMENT = text('Moment id.')
CHAT = text('Path of a JSON file with chat messages: a list of {time, text, user_count}. Times are seconds in the recording.')
TRACK = {'type': 'integer', 'description': 'Audio track with the voice. The microphone track is the default.'}
LAYOUT = text('Shape of the game picture in the portrait format. The default is square, and tall without a facecam.', enum=['square', 'tall', 'reel'])
FACECAM = text('Facecam position in the recording as x,y,w,h in parts of the picture, for example 0,0,0.24,0.3. '
               '"none" leaves the facecam box out. The default "auto" looks for a camera in the recording.')
KIT = text('Creator Kit id or name. The default is your newest kit for this picture size, if its facecam box fits the recording.')
FORMAT_LIST = texts('Formats. Both are the default.', enum=list(FORMATS))
FOLDER = text(f'Folder for the finished files. The default is {DEFAULT_OUTPUT_DIR}.')
PRESET = text('Export setting. The default is the one the app uses.', enum=list(operations.PRESETS))
TITLE = {
    'title_seconds': number('How long the title shows, 0.25 to 10.'),
    'title_place': text('Where the title is.', enum=['top', 'upper_middle', 'bottom']),
    'title_style': text('Look of the title.', enum=['reel', 'yellow_pill', 'yellow_clean', 'classic']),
    'title_formats': texts('Formats that get the title. Both are the default.', enum=list(FORMATS))}
PREFERENCES = {**TITLE, 'formats': FORMAT_LIST, 'folder': FOLDER, 'preset': PRESET,
               'channel': text('Name of the creator\'s own Twitch channel.')}
CUT = texts('Parts to remove, each as start-end, for example 3.2-5.1. Times count from the start of the clip as it is now.')
CORRECT = texts('Caption corrections, each as wrong=right for every matching word, or ID=right for one word.')

COMMANDS = {command.name: command for command in (
    Command('status', 'What is installed and ready, and the next step for each part that is not.', {}, status, writes=False),
    Command('library', 'List what is in the library.', {
        'kind': text('What to list.', enum=['moments', 'sources', 'kits', 'clips', 'assets', 'runs']),
        'after': {'type': 'integer', 'description': 'Continue after this position (next_after of the previous page).'}},
        library, writes=False),
    Command('clips', 'The Twitch clips of the creator\'s channel, most viewed first: a start for new videos. footage_around says '
        'if the VOD is still online, so that `import` can also get what happened before and after. watch_from_before is a link '
        'that plays the VOD from one minute before the clip, without a download.', {
        'period': text('Which clips. The default is month.', enum=['day', 'week', 'month', 'all']),
        'count': {'type': 'integer', 'description': 'How many. The default is 20.'},
        'with_vod': flag('Only clips whose VOD is still online.')}, clips, writes=False),
    Command('vods', 'List the VODs of the creator\'s Twitch channel, or the stream markers of one VOD.', {
        'vod': text('VOD id or link, to list its stream markers.')}, vods, writes=False),
    Command('import', 'Read a recording, or get a part of a Twitch VOD, and return a source id with its length and audio tracks. '
        'Only the part is downloaded, up to 30 minutes. For a clip, it gets the clip with the footage before and after it.', {
        'source': text('Path of a recording.'), 'vod': text('VOD id or link of the creator\'s channel.'),
        'start': text('Start of the VOD range.'), 'end': text('End of the VOD range.'),
        'clip': text('Twitch clip link or id, from `clips`.'),
        'before': text('Footage before the clip. The default is 60 seconds.'),
        'after': text('Footage after the clip. The default is 60 seconds.'),
        'preview': flag('A small, fast picture to look and listen before you choose the part. Do not make the final clip from it.')},
        import_source, job=True),
    Command('transcript', 'The timed words of a recording (English).', {
        'source': SOURCE, 'start': text('Only lines after this time.'), 'end': text('Only lines before this time.'),
        'track': TRACK, 'words': flag('Also give the time of each word.')}, transcript, ('source',), job=True),
    Command('find-moments', 'Find the best parts of a recording, with a score, a title, a hook and the reasons.', {
        'source': SOURCE, 'count': {'type': 'integer', 'description': 'How many to return. The default is 10.'},
        'min_seconds': number('Shortest moment. The default is 12.'), 'max_seconds': number('Longest moment. The default is 90.'),
        'chat': CHAT, 'track': TRACK, 'without_transcript': flag('Use only sound, picture and chat.')},
        find_moments, ('source',), job=True),
    Command('create-moment', 'Make a Moment from a range of a recording. It shows in the app like any other.', {
        'source': SOURCE, 'start': text('Start in the recording.'), 'end': text('End in the recording. A Moment can be 170 s long.'),
        'title': text('Name of the Moment, also used for the export folder.'), 'layout': LAYOUT, 'facecam': FACECAM, 'kit': KIT,
        'track': TRACK}, create_moment, ('source', 'start', 'end', 'title'), job=True),
    Command('create-kit', 'Save a look as a Creator Kit: where the camera and the game are in the recording, and the layout. '
        'The newest kit for a picture size is the default for new Moments.', {
        'source': SOURCE, 'name': text('Name of the kit.'), 'layout': LAYOUT,
        'facecam': text('Camera position in the recording as x,y,w,h in parts of the picture, or none.'),
        'game': text('Part of the recording to use as the game picture, as x,y,w,h. The default is all of it.')},
        create_kit, ('source', 'name', 'facecam'), job=True),
    Command('preferences', 'See or save what the creator likes, so that later clips use it without asking again. Save here when '
        'the creator says how clips must always be.', {
        **PREFERENCES, 'forget': texts('Preferences to go back to the default.', enum=list(PREFERENCES))}, preferences),
    Command('show-moment', 'One Moment: its range, kept parts, titles, and caption words with their ids.', {'moment': MOMENT},
        show_moment, ('moment',), writes=False),
    Command('edit-moment', 'Change a Moment and save it. A new layout, facecam or kit makes a new Moment of the same range and '
        'returns its id. Only use hook and ending words that are true for this footage.', {
        'moment': MOMENT, 'cut': CUT, 'trim_start': text('Remove this much from the start.'),
        'trim_end': text('Remove this much from the end.'), 'hook': text('Title at the start. A line break starts a new line of the title.'),
        'remove_hook': flag('Remove the hook title.'), 'ending': text('Question or invitation at the end.'),
        'ending_link': text('Channel link (https) for an ending that invites to the stream.'),
        'remove_ending': flag('Remove the ending title.'), **TITLE,
        'captions': flag('Also make captions if there are none.'), 'correct': CORRECT,
        'facecam_zoom_at': text('Add a short facecam zoom at this time of the clip.'),
        'layout': LAYOUT, 'facecam': FACECAM, 'kit': KIT}, edit_moment, ('moment',), job=True),
    Command('captions', 'Make the captions of a Moment from its speech and put them in every format.', {
        'moment': MOMENT, 'model': text('Part of the name of an installed caption model.'),
        'again': flag('Make them new, also when there are captions already.')}, captions, ('moment',), job=True),
    Command('export', 'Render saved Moments to files. Nothing is uploaded.', {
        'moments': texts('Moment ids.'), 'folder': FOLDER, 'formats': FORMAT_LIST, 'preset': PRESET},
        export, ('moments',), job=True),
    Command('check-export', 'Check finished files for faults such as silence, black picture or a wrong length.', {
        'moment': text('Moment whose newest export is checked.'), 'files': texts('Files to check instead.'),
        'formats': FORMAT_LIST}, check_export, job=True),
    Command('make-clips', 'The whole chain: find the best moments, make, caption, export and check them. Give a run id to do a '
        'changed run again; finished steps are kept.', {
        'source': SOURCE, 'run': text('Id of an earlier run to continue.'),
        'count': {'type': 'integer', 'description': 'How many clips. The default is 3.'},
        'min_seconds': number('Shortest clip. The default is 12.'), 'max_seconds': number('Longest clip. The default is 90.'),
        'chat': CHAT, 'track': TRACK, 'layout': LAYOUT, 'facecam': FACECAM, 'kit': KIT, 'formats': FORMAT_LIST, 'folder': FOLDER,
        'preset': PRESET, 'without_captions': flag('Do not make captions.'), 'without_hooks': flag('Do not add hook titles.')},
        make_clips, job=True),
    Command('show-run', 'The clips of a make-clips run: decisions, files, reasons and quality reports.', {
        'run': text('Run id.')}, show_run, ('run',), writes=False),
    Command('change-clip', 'Change one decision in a run. Then run make-clips with the run id again.', {
        'run': text('Run id.'), 'clip': {'type': 'integer', 'description': 'Number of the clip in the run.'},
        'start': text('New start in the recording.'), 'end': text('New end in the recording.'), 'title': text('New name.'),
        'hook': text('New hook title.'), 'remove_hook': flag('No hook title.'), 'cut': CUT, 'correct': CORRECT,
        'layout': LAYOUT, 'facecam': FACECAM, 'kit': KIT, 'drop': flag('Leave this clip out.'),
        'keep': flag('Take a dropped clip back.')}, change_clip, ('run', 'clip')),
    Command('job', 'The state and result of a job, or cancel or resume it.', {
        'action': text('What to do. "state" is the default.', enum=['state', 'list', 'cancel', 'resume']),
        'job': text('Job id.'), 'wait_seconds': number('Wait this long for the job to finish.')}, job),
    Command('setup', 'Download a missing part: the transcript engine, or a caption model of the installed package.', {
        'part': text('What to install.', enum=['transcript', 'captions']),
        'model': text('Caption model: quick, best, or cpu where the package has it.')}, setup, ('part',), job=True),
)}


def check_params(command, params):
    """Refuse a wrong parameter before any work starts, with the name of the parameter."""
    known = command.schema()['properties']
    kinds = {'string': str, 'number': (int, float), 'integer': int, 'boolean': bool, 'array': list}
    for name, value in params.items():
        if name not in known:
            raise AgentError('UNKNOWN_PARAMETER', f'{command.name} has no parameter "{name}".',
                             'It takes: ' + (', '.join(known) or 'none') + '.')
        spec = known[name]
        times = spec['type'] == 'string' and type(value) in (int, float) and name in (
            'start', 'end', 'before', 'after', 'trim_start', 'trim_end', 'facecam_zoom_at')
        if not times and (not isinstance(value, kinds[spec['type']]) or type(value) is bool and spec['type'] != 'boolean'):
            raise AgentError('BAD_PARAMETER', f'"{name}" must be of the type {spec["type"]}.')
        allowed, values = (spec.get('enum'), [value]) if spec['type'] != 'array' else (spec['items'].get('enum'), value)
        if allowed and any(item not in allowed for item in values):
            raise AgentError('BAD_PARAMETER', f'"{name}" must be one of: {", ".join(allowed)}.')
        if spec['type'] == 'array' and not all(isinstance(item, str) for item in value):
            raise AgentError('BAD_PARAMETER', f'"{name}" must be a list of texts.')
    missing = [name for name in command.required if params.get(name) in (None, '', [])]
    if missing:
        raise AgentError('MISSING_PARAMETER', f'{command.name} needs: {", ".join(missing)}.')


def absolute(params):
    """A job can run or resume from another folder, so it gets full paths."""
    paths = {name: str(Path(params[name]).absolute()) for name in ('folder', 'chat') if params.get(name)}
    if params.get('source') and Path(params['source']).exists():
        paths['source'] = str(Path(params['source']).absolute())
    if params.get('files'):
        paths['files'] = [str(Path(path).absolute()) for path in params['files']]
    return {**params, **paths}


def execute(studio, name, params, *, wait=None, on_progress=lambda view: None):
    """Run a command, or start its job and wait for it. ``wait`` None means until it ends."""
    command = COMMANDS.get(name)
    if command is None:
        raise AgentError('UNKNOWN_COMMAND', f'There is no command "{name}".', 'Commands: ' + ', '.join(COMMANDS) + '.')
    params = {key: value for key, value in params.items() if value is not None}
    check_params(command, params)
    if name in ('export', 'check-export', 'make-clips') and not params.get('run'):
        params = {**{key: value for key, value in studio.preferences().items() if key in command.params}, **params}
    if not command.job:
        return command.run(studio, params, None)
    if params.pop('wait_seconds', None) is not None:
        raise AgentError('BAD_PARAMETER', '"wait_seconds" is an option of the caller.')
    jobs = Jobs(studio.directory)
    return jobs.wait(jobs.start(name, absolute(params)), wait, on_progress)
