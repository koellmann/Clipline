"""make-clips: every decision and every finished step of a run in one record, so that one change repeats only what follows from it."""
from pathlib import Path
import re
import traceback

from native.agent import operations
from native.agent.errors import AgentError, Cancelled, describe
from native.agent.store import FileLock, digest, new_id, read_json, write_json


def path_of(studio, run_id):
    if not isinstance(run_id, str) or not re.fullmatch(r'run-[0-9a-f]{10}', run_id):
        raise AgentError('UNKNOWN_RUN', f'"{run_id}" is not a run id.', 'Run `library --kind runs`.')
    return studio.agent / 'runs' / run_id / 'run.json'


def load(studio, run_id):
    value = read_json(path_of(studio, run_id))
    if value is None:
        raise AgentError('UNKNOWN_RUN', f'There is no run {run_id} in this workspace.', 'Run `library --kind runs`.')
    return value


def save(studio, run):
    write_json(path_of(studio, run['id']), run)


def create(studio, source, settings):
    run = {'id': new_id('run'), 'source': source['id'], 'settings': settings, 'found': None, 'clips': []}
    save(studio, run)
    return run['id']


def list_runs(studio):
    paths = sorted((studio.agent / 'runs').glob('run-*/run.json'), key=lambda path: path.stat().st_mtime, reverse=True)
    rows = []
    for path in paths[:50]:
        run = read_json(path)
        rows.append({'run': run['id'], 'source': run['source'], 'clips': [clip['decision']['title'] for clip in run['clips']]})
    return rows


def locked(studio, run_id):
    lock = FileLock(path_of(studio, run_id).with_suffix('.lock'))
    if not lock.acquire():
        raise AgentError('RUN_BUSY', 'A job is at work on this run.', 'Wait for it, or cancel it with `job cancel`.')
    return lock


def change(studio, run_id, number, changes):
    if not changes:
        raise AgentError('NOTHING_TO_CHANGE', 'Give at least one new decision for this clip.')
    run = load(studio, run_id)
    lock = locked(studio, run_id)
    try:
        run = load(studio, run_id)
        clip = next((clip for clip in run['clips'] if clip['number'] == number), None)
        if clip is None:
            raise AgentError('UNKNOWN_CLIP', f'This run has no clip {number}.', f'Run `show-run {run_id}`.')
        clip['decision'].update(changes)
        save(studio, run)
    finally:
        lock.release()
    return {'run': run_id, 'clip': number, 'decision': clip['decision'],
            'next': f'Run `make-clips --run {run_id}` to make this clip again.'}


def run(studio, run, context):
    lock = locked(studio, run['id'])
    try:
        run = load(studio, run['id'])
        settings, source = run['settings'], studio.source(run['source'])
        if run['found'] is None:
            run['found'] = operations.find_moments(
                studio, source, context, count=settings['count'], min_seconds=settings['min_seconds'],
                max_seconds=settings['max_seconds'], chat=settings['chat'], track=settings['track'])
            run['clips'] = [{'number': row['number'], 'why': {name: row.get(name) for name in ('score', 'reasons', 'signals')},
                             'suggested_hook': row.get('hook'), 'steps': {}, 'problem': None, 'decision': {
                                 'start': row['start'], 'end': row['end'],
                                 'title': row.get('title') or f'{Path(source["path"]).stem} {row["number"]}',
                                 'hook': (row.get('hook') or None) if settings['hooks'] else None, 'layout': settings['layout'],
                                 'facecam': settings['facecam'], 'kit': settings['kit'], 'cuts': [], 'corrections': [],
                                 'dropped': False}} for row in run['found']['moments']]
            save(studio, run)
        if not run['clips']:
            raise AgentError('NOTHING_FOUND', 'No part of this recording stands out enough for a clip.',
                             'Run `find-moments` with other limits, or use `create-moment` with your own times.')
        active = [clip for clip in run['clips'] if not clip['decision']['dropped']]
        for position, clip in enumerate(active, 1):
            context.check()
            try:
                make(studio, run, source, clip, Labelled(context, f'Clip {position} of {len(active)}: '))
                clip['problem'] = None
            except Cancelled:
                raise
            except Exception as error:
                if context.cancel.is_set():
                    raise Cancelled from error
                traceback.print_exc()
                clip['problem'] = describe(error).as_dict()  # The other clips are still worth making.
            save(studio, run)
        result = report(studio, run)
        if active and not any(clip.get('files') for clip in result['clips']):
            first = active[0]['problem']
            raise AgentError('NO_CLIP_FINISHED', f'No clip was finished. The first problem: {first["message"]}',
                             first.get('next') or f'Run `show-run {run["id"]}`.', detail=run['id'])
        return result
    finally:
        lock.release()


class Labelled:
    """The job context with the clip's number in front of every progress message."""
    def __init__(self, context, label):
        self._context, self._label = context, label

    def __getattr__(self, name):
        return getattr(self._context, name)

    def progress(self, message, **fields):
        self._context.progress(self._label + message, **fields)


def make(studio, run, source, clip, context):
    settings, decision = run['settings'], clip['decision']

    def step(name, inputs, fn, *, still_true=lambda value: True):
        context.check()
        key, known = digest(inputs), clip['steps'].get(name)
        if known is not None and known['key'] == key and still_true(known['value']):
            return known['value']
        value = fn()
        clip['steps'][name] = {'key': key, 'value': value}
        save(studio, run)
        return value

    def create_moment():
        context.heavy()
        context.progress('Creating the Moment.')
        chosen = studio.kit_for(source, start=decision['start'], end=decision['end'], kit=decision['kit'],
                                layout=decision['layout'], facecam=decision['facecam'], cancel=context.cancel)
        moment = studio.create_moment(source, start=decision['start'], end=decision['end'], title=decision['title'],
                                      kit_id=chosen['kit'], kit_version=chosen['version'], track=settings['track'],
                                      cancel=context.cancel)
        return {'moment': moment, 'note': chosen['note'], 'facecam': chosen['facecam']}

    # A cut or a correction cannot be taken back in a saved edit, so then the clip starts from a new Moment.
    if any(old not in decision['corrections'] for old in clip.get('corrected', [])):
        clip['steps'].clear()
    base = [source['identity']['sample_sha256'], *(decision[name] for name in (
        'start', 'end', 'title', 'layout', 'facecam', 'kit', 'cuts')), settings['track']]
    made = step('create', base, create_moment)
    moment_id = made['moment']

    def edit():
        notes, captions = [], None
        if settings['captions'] and source['audio_tracks']:
            try:
                operations.pick_captions(studio)
                captions = {'model': None, 'again': False}
            except AgentError as error:
                notes.append(f'No captions: {error.message} {error.next_step}'.strip())
        # The first saved edit is the untouched Moment. Later ones already hold the cuts.
        untouched = studio.snapshot(moment_id).revision == 1
        hook = {'hook': {'text': decision['hook']} if decision['hook'] else None}
        arguments = {'cuts': decision['cuts'] if untouched else (), 'titles': hook, 'corrections': decision['corrections']}
        try:
            view = operations.apply_edit(studio, moment_id, context, captions=captions, **arguments)
        except AgentError as error:
            if error.code != 'NO_SPEECH':
                raise
            notes.append('No captions: no speech was found.')
            view = operations.apply_edit(studio, moment_id, context, **{**arguments, 'corrections': ()})
        clip['corrected'] = decision['corrections']
        return {'edit': view, 'notes': notes}

    model = [row['sha256'] for row in studio.caption_choices() if row['usable']] if settings['captions'] else None

    def edit_after_recovery():
        try:
            return edit()
        except AgentError as error:
            if error.code != 'EDIT_RECOVERED':
                raise
            return edit()

    edited = step('edit', [moment_id, decision['hook'], decision['corrections'], model], edit_after_recovery)
    context.progress('Exporting.')
    saved = studio.snapshot(moment_id).sha256
    exported = step('export', [moment_id, saved, settings['formats'], settings['preset'], settings['folder']],
                    lambda: operations.export(studio, [moment_id], settings['folder'], context, formats=settings['formats'],
                                              preset=settings['preset'], step=f'export {moment_id} {saved}'),
                    still_true=lambda value: all(Path(path).is_file() for path in value['items'][0]['files'].values()))
    files = exported['items'][0]['files']
    step('check', files, lambda: operations.check(
        studio, list(files.values()), operations.expected(studio, moment_id), context))
    clip['notes'] = [note for note in (made['note'], *edited['notes']) if note]
    clip['content'] = content(studio, run, source, clip, made.get('facecam'))


def content(studio, run, source, clip, facecam):
    """How promising the clip is. The quality report says only whether the files are in order."""
    decision, score = clip['decision'], clip['why']['score']
    weak = operations.analysis('moments').WEAK_SCORE
    notes = operations.weak_points(studio, source, start=decision['start'], end=decision['end'], cuts=decision['cuts'],
                                   track=run['settings']['track'], facecam=facecam)
    if score < weak:
        notes.insert(0, f'Weak evidence: the score is {score:.2f}, below {weak:.2f}. Look at this clip before you use it.')
    if (clip['why'].get('signals') or {}).get('still_picture_share', 0) > 0.8:
        notes.append('The picture hardly moves.')
    found = next(row for row in run['found']['moments'] if row['number'] == clip['number'])
    if (found['start'], found['end']) != (decision['start'], decision['end']):
        notes.append('The score belongs to the range that was suggested first, not to the new one.')
    return {'strong': not notes, 'score': score, 'notes': notes}


def report(studio, run):
    clips = []
    for clip in run['clips']:
        steps = {name: item['value'] for name, item in clip['steps'].items()}
        row = {'clip': clip['number'], 'decision': clip['decision'], 'why': clip['why'],
               'moment': steps['create']['moment'] if 'create' in steps else None}
        if clip['decision']['dropped']:
            row['state'] = 'dropped'
        elif clip['problem']:
            row.update(state='problem', problem=clip['problem'])
        elif 'check' in steps:
            row.update(state='ready' if steps['check'].get('ok') else 'needs a look', files=steps['export']['items'][0]['files'],
                       quality=steps['check'], content=clip.get('content'), notes=clip.get('notes', []))
        else:
            row['state'] = 'not made yet'
        clips.append(row)
    return {'run': run['id'], 'source': run['source'], 'clips': clips, 'notes': (run['found'] or {}).get('notes', []),
            'next': f'To change one decision: `change-clip {run["id"]} NUMBER ...`, then `make-clips --run {run["id"]}`.'}
