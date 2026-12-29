"""What the commands do, step by step, with the services of the app."""
from dataclasses import replace
from importlib import import_module
import json
from pathlib import Path

from native.agent import transcripts
from native.agent.editing import FORMATS, EditSession, timeline_view
from native.agent.errors import AgentError, Cancelled
from native.agent.store import read_json, write_json
from native.services.export_recipes import GPU_RECIPE_ID, MASTER_4K_RECIPE_ID, SOFTWARE_RECIPE_ID, software_video

PRESETS = {
    'master': (MASTER_4K_RECIPE_ID, 'The 4K master that the app exports.'),
    'gpu': (GPU_RECIPE_ID, 'Smaller files, made on the graphics card.'),
    'software': (SOFTWARE_RECIPE_ID, 'Smaller files, made without the graphics card. Slow.'),
}
TITLE_DEFAULTS = {'seconds': 2.5, 'place': 'upper_middle', 'style': 'yellow_pill', 'formats': list(FORMATS)}


# --- finding ----------------------------------------------------------------------------------
def analysis(name):
    try:
        return import_module(f'native.agent.{name}')
    except ModuleNotFoundError as error:
        raise AgentError('ANALYSIS_MISSING', 'This Clipline build does not contain the analysis part.',
                         'Install the complete Clipline package.', detail=error) from error


def find_moments(studio, source, context, *, count, min_seconds, max_seconds, chat=None, use_transcript=True, track=None):
    from native.services import whisper_cpp
    finder = analysis('moments')
    notes, lines = [], None
    if use_transcript and source['audio_tracks']:
        if whisper_cpp.is_ready():
            lines = transcripts.transcribe(studio, source, context, track=track)['lines']
        else:
            notes.append('The words were not used, because the speech engine is not installed. Run `setup transcript`.')
    messages = None
    if chat is not None:
        messages = read_json(chat)
        if not isinstance(messages, list):
            raise AgentError('BAD_CHAT', 'The chat file must be a JSON list of {time, text, user_count}.',
                             'Give times in seconds from the start of the recording.')
    context.heavy()
    context.progress('Looking for the best moments.')
    work = studio.agent / 'work' / source['id']
    work.mkdir(parents=True, exist_ok=True)
    found = context.abrupt(finder.find_moments, Path(source['path']), transcript=lines, chat=messages, limit=count,
                           min_seconds=min_seconds, max_seconds=max_seconds, ffmpeg=Path(studio.ffmpeg), workdir=work)
    return {'source': source['id'], 'moments': [{'number': number, **row} for number, row in enumerate(found, 1)],
            'notes': notes}


# --- editing ----------------------------------------------------------------------------------
def pick_captions(studio, wanted=None):
    choices = studio.caption_choices()
    if not choices:
        raise AgentError('CAPTIONS_NOT_INSTALLED', 'No caption model is installed.',
                         'Run `setup captions`, or choose Set up captions in the app.')
    if wanted is not None:
        choices = [row for row in choices if wanted.casefold() in row['name'].casefold()]
        if not choices:
            raise AgentError('UNKNOWN_CAPTION_MODEL', f'No installed caption model is called "{wanted}".',
                             'Run `status` to see the installed models.')
    usable = [row for row in choices if row['usable']]
    if not usable:
        from native.services.caption_provisioning import NO_CARD
        raise AgentError('NO_GRAPHICS_CARD', NO_CARD)
    return next((row for row in usable if row['name'].startswith('Best')), usable[0])


def view_path(studio, moment_id):
    return studio.agent / 'moments' / f'{moment_id}.json'


def apply_edit(studio, moment_id, context, *, cuts=(), trim_start=0, trim_end=0, titles=None, captions=None,
               corrections=(), punch=None):
    """Make every requested change in one editor session and save it once.

    ``titles`` maps hook/cta to a title, or to None to remove it. ``captions`` is None, or {'model', 'again'}.
    """
    titles = titles or {}
    model = pick_captions(studio, captions['model']) if captions is not None else None
    defaults = title_preferences(studio) if titles else {}
    drafts = {kind: draft(kind, {**defaults, **given(title)}) for kind, title in titles.items() if title is not None}
    context.heavy()
    with EditSession(studio, moment_id, context) as edit:
        rows, fps, _ = edit.segments()
        ranges = list(cuts)
        if trim_start:
            ranges.append((0, trim_start))
        if trim_end:
            ranges.append((rows[-1]['end'] / fps - trim_end, rows[-1]['end'] / fps))
        present = edit.titles()
        # A cut would shift or split a title, so every title goes back on after the cuts.
        keep = {kind: from_record([row for row in present if row['kind'] == kind])
                for kind in {row['kind'] for row in present} if kind not in titles} if ranges else {}
        if ranges or titles:
            edit.clear_titles(set(titles) | set(keep))
        if ranges:
            context.progress('Cutting.')
            edit.cut(ranges)
        if captions is not None:
            context.progress('Making the captions.')
            edit.ensure_captions(model['sha256'], again=captions['again'])
        if corrections:
            context.progress('Correcting the captions.')
            edit.correct_words(corrections)
        if keep or drafts:
            context.progress('Adding the titles.')
        for kind, title in {**{kind: draft(kind, title) for kind, title in keep.items()}, **drafts}.items():
            for role in title[1]:
                edit.add_title(role, title[0])
        if punch is not None:
            outcome = edit.controller.add_facecam_punch(at_frame=round(punch * fps), duration_frames=round(fps))
            if outcome.state != 'open' or outcome.error_type:
                raise AgentError('PUNCH_REFUSED', 'The facecam zoom could not be added.',
                                 'Give a time inside the clip.', detail=outcome.message)
        view = describe(edit)
    snapshot = studio.snapshot(moment_id)
    write_json(view_path(studio, moment_id), {'sha256': snapshot.sha256, **view})
    return view


def given(values):
    return {name: value for name, value in values.items() if value is not None}


def title_preferences(studio):
    saved = studio.preferences()
    return {name: saved[f'title_{name}'] for name in TITLE_DEFAULTS if f'title_{name}' in saved}


def draft(kind, title):
    from native.services.workspace_creative import TitleDraft
    title = {**TITLE_DEFAULTS, **given(title)}
    link = title.get('link') or ''
    value = TitleDraft(kind=kind, recipe='manual' if kind == 'hook' else 'stream' if link else 'question', text=title['text'],
                       evidence_confirmed=True, duration=float(title['seconds']), placement=title['place'],
                       destination=link, style=title['style'])
    try:
        value.command_fields()
    except ValueError as error:
        raise AgentError('BAD_TITLE', str(error)) from error
    return value, title['formats']


def from_record(rows):
    row = rows[0]
    style = row.get('style')
    return {'text': row['text'], 'seconds': min(10.0, max(0.25, round(row['end'] - row['start'], 3))),
            'place': row.get('placement'), 'style': style.get('base') if isinstance(style, dict) else style,
            'link': row.get('destination'), 'formats': [item['format'] for item in rows]}


def describe(edit):
    """The clip on its own clock: length, kept parts, titles, and every caption word with its id."""
    rows, fps, _ = edit.segments()
    owner = edit.owner()
    sizes = {role: edit.sequence(owner, role)['settings'] for role in FORMATS}
    view = {'seconds': round(rows[-1]['end'] / fps, 3), 'fps': fps,
            'sizes': {role: [settings['width'], settings['height']] for role, settings in sizes.items()},
            'parts': [{'start': round(row['start'] / fps, 3), 'end': round(row['end'] / fps, 3),
                       'source_start': round(row['source_start'], 3), 'source_end': round(row['source_end'], 3)}
                      for row in rows],
            'titles': [{name: row.get(name) for name in ('kind', 'format', 'text', 'start', 'end')} for row in edit.titles()],
            'captions': None}
    if edit.studio.caption_runtimes:
        edit.caption_context()
        if edit.words is not None:
            view['captions'] = timeline_view(rows, fps, edit.words.words)
    return view


# --- exporting --------------------------------------------------------------------------------
def export(studio, moment_ids, folder, context, *, formats=FORMATS, preset=None, step='export'):
    from native.services.batch_exports import BatchExports
    runtime = studio.export_runtime
    if preset is not None and not software_video():
        runtime = replace(runtime, recipe_id=PRESETS[preset][0])
    folder = Path(folder).absolute()
    folder.mkdir(parents=True, exist_ok=True)
    batches = BatchExports(studio.library, runtime)
    context.heavy()
    known = context.value['steps'].get(step)

    def queue():
        for moment_id in moment_ids:
            studio.moment(moment_id)
        return batches.create(moment_ids, folder, compositions=tuple(formats)).id

    batch = context.step(step, [moment_ids, str(folder), list(formats), preset], queue)

    retry = known is not None
    again = ' (this render started again from the beginning)' if context.value.get('rendering') else ''

    def report(view):
        item = next((item for item in view.items if item.state == 'rendering'), None)
        if item is not None:
            if context.value.get('rendering') != item.title:
                context.save(rendering=item.title)
            context.progress(f'{item.title}: {item.message}{again}', done=item.position, total=len(view.items))

    while True:
        view = batches.run(batch, cancel=context.cancel, progress=report, retry=retry)
        retry = False
        if context.cancel.is_set():
            raise Cancelled
        if not any(item.state == 'queued' for item in view.items):
            break
        context.progress('Waiting for another render or caption job.')
        context.cancel.wait(5)
    items = [{'moment': item.moment_id, 'title': item.title, 'state': item.state, 'message': item.message,
              'files': {Path(path).stem: path for path in item.paths}, **({'detail': item.detail} if item.detail else {})}
             for item in view.items]
    result = {'batch': batch, 'folder': str(folder), 'items': items}
    if not any(item['state'] == 'completed' for item in items):
        raise AgentError('EXPORT_FAILED', items[0]['message'],
                         'Run `edit-moment` on it without changes to close it cleanly, then export again.'
                         if items[0]['state'] == 'refused' else 'Correct the cause, then run `job resume`.',
                         detail=json.dumps(items, ensure_ascii=False))
    context.save(rendering=None)
    return result


def weak_points(studio, source, *, start, end, cuts=(), track=None, facecam=None):
    """What can disappoint in this clip although its files are fine: cut sentences, and a facecam box without a face."""
    from native.agent import words as speech
    from native.agent.studio import shows
    notes = []
    opens = max((high for low, high in cuts if low <= 0.05), default=0)
    closes = min((low for low, high in cuts if start + high >= end - 0.05), default=end - start)
    start, end = start + opens, start + closes
    lines = transcripts.known(studio, source, track)
    words = speech.read_words(lines, source['duration'])
    if lines is None:
        notes.append('There is no transcript, so it is not known whether the clip starts and ends at a sentence.')
    elif not any(start <= word.start < end for word in words):
        notes.append('Nobody speaks in this clip.')
    else:
        for name, at in (('starts', start), ('ends', end)):
            kind = speech.edge_kind(words, at)
            if kind != 'sentence':
                notes.append(f'The clip {name} {"at a pause, not at a sentence" if kind == "pause" else kind}.')
    seen = (facecam or {}).get('found')
    if seen and facecam['region']:
        if seen['state'] != 'found' or not shows(facecam['region'], seen, facecam['region']):
            notes.append('No face was found in the facecam box, so it can show a part of the game.')
        elif seen['in_clip'] * 2 < seen['clip_samples']:
            notes.append(f'A face is visible in the facecam box in only {seen["in_clip"]} of {seen["clip_samples"]} samples.')
    return notes


def expected(studio, moment_id):
    """What the finished files must be, as far as the last agent edit still is the saved one."""
    view, snapshot = read_json(view_path(studio, moment_id)), studio.snapshot(moment_id)
    if view is None or snapshot is None or view['sha256'] != snapshot.sha256:
        return {}
    return {'duration': view['seconds'], 'fps': view['fps'], **{role: {'size': size} for role, size in view['sizes'].items()}}


def check(studio, files, expectation, context):
    checker = analysis('quality')
    context.heavy()
    context.progress('Checking the finished files.')
    return context.abrupt(checker.check_export, [Path(path) for path in files], expected=expectation,
                          ffmpeg=Path(studio.ffmpeg), ffprobe=Path(studio.ffprobe))
