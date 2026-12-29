"""Works through a whole stream, one part after the other, in a process that does not need the window.

One import holds at most 30 minutes. The plan in <workspace>/agent/stream-work.json says which parts there are and what
happened so far. While this process runs, only it writes the plan; the window reads it.
"""
import json
from pathlib import Path
import re
import subprocess
import sys
import time
import traceback

from native.agent import background
from native.agent.jobs import ACTIVE, Jobs
from native.agent.store import FileLock, new_id, read_json, write_json
from native.services.durable_native_exports import process_gone, process_identity
from native.services.vod_slicer import DEFAULT_HANDLE_US

COMMAND = 'work-through-stream'
PART_SECONDS = 30 * 60
EXTRA_SECONDS = DEFAULT_HANDLE_US // 1_000_000  # The import adds this on each side, and it counts toward the 30 minutes.
FAILED = {'message': 'Clipline could not do this. Try again.'}
STAGES = {
    'Making the captions.': 'edit', 'Correcting the captions.': 'edit', 'Creating the Moment.': 'edit',
    'Opening the editor in the background.': 'edit', 'Cutting.': 'edit', 'Adding the titles.': 'edit', 'Saving the edit.': 'edit',
    'Exporting.': 'render', 'Checking the finished files.': 'render',
}


def agent_program():
    if getattr(sys, 'frozen', False):
        return [str(Path(sys.executable).with_name('clipline-agent.exe'))]
    return [sys.executable, str(Path(__file__).resolve().parents[2] / 'clipline_agent.py')]


def split(duration):
    """The whole stream in equal parts, so that no very short part is left at the end."""
    duration = int(duration)
    count = -(-duration // PART_SECONDS)
    edges = [duration * number // count for number in range(count + 1)]
    return list(zip(edges, edges[1:]))


def around(at, duration):
    """The one part to work on when a place on the stream was picked."""
    start = int(max(0, min(at - PART_SECONDS / 2, duration - PART_SECONDS)))
    return start, int(min(start + PART_SECONDS, duration))


def paths(workspace):
    folder = Path(workspace) / 'agent'
    return {name: folder / f'stream-work.{name}' for name in ('json', 'process', 'cancel', 'lock', 'log')}


def new_plan(title, parts, **about):
    return {'id': new_id('work'), 'title': title, 'state': 'running', 'current': 0, 'spent': 0, 'started': time.time(),
            'now': {'text': 'Starting.', 'at': time.time(), 'stage': 'download' if about.get('vod') else 'find'},
            'error': None, 'feed': [], **about,
            'parts': [{'start': start, 'end': end, 'offset': start, 'import': None, 'source': None, 'clips': None, 'run': None,
                       'said': [], 'done': False} for start, end in parts]}


def begin(workspace, plan):
    """Start the work, or go on with it. The parts that are done stay done."""
    files = paths(workspace)
    files['cancel'].unlink(missing_ok=True)
    plan.update(state='running', error=None, seen=False, started=time.time())
    write_json(files['json'], plan)
    program = [sys.executable] if getattr(sys, 'frozen', False) else [
        sys.executable, str(Path(__file__).resolve().parents[2] / 'creator_desktop.py')]
    with files['log'].open('ab') as log:
        write_json(files['process'], process_identity(background.start([*program, COMMAND, str(workspace)], log)))


def read(workspace):
    """The plan as it is now. Its state is ``interrupted`` when the work ended without a result."""
    files = paths(workspace)
    plan = read_json(files['json'])
    if plan and plan['state'] == 'running':
        process = read_json(files['process'])
        if process is None or process_gone(process):
            plan = read_json(files['json'])
            if plan['state'] == 'running':
                plan['state'] = 'interrupted'
    return plan


def cancel(workspace):
    paths(workspace)['cancel'].touch()


def leave(workspace, plan):
    """The result was seen, so the next start of Clipline shows the first screen again."""
    write_json(paths(workspace)['json'], {**plan, 'seen': True})


class Stopped(Exception):
    pass


class Failure(Exception):
    pass


class Work:
    def __init__(self, workspace):
        self.workspace, self.files = Path(workspace), paths(workspace)
        self.jobs = Jobs(workspace)
        self.plan = read_json(self.files['json'])

    def save(self):
        write_json(self.files['json'], self.plan)

    def say(self, text, **about):
        self.plan['feed'].append({'at': time.time(), 'part': self.plan['current'], 'text': text, **about})

    def ask(self, *arguments):
        done = subprocess.run([*agent_program(), '--workspace', str(self.workspace), *arguments], stdin=subprocess.DEVNULL,
                              capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            value = json.loads(done.stdout.decode('utf8'))
        except ValueError:
            raise Failure(FAILED) from None
        if value.get('error') and 'job' not in value:
            raise Failure(value['error'])
        return value['job']

    def job(self, part, name, *arguments, look=lambda record: None):
        """The finished record of one job of this part: a new one, or the one that was already started."""
        if part[name] is None:
            part[name] = self.ask(*arguments, '--no-wait')
            self.save()
        elif self.jobs.record(part[name])['state'] not in (*ACTIVE, 'completed'):
            self.ask('job', 'resume', part[name])
        said, asked = None, False
        while True:
            record = self.jobs.record(part[name])
            progress = record['progress']
            if progress != said:
                said = progress
                self.now(progress, name)
            look(record)
            if record['state'] not in ACTIVE:
                break
            if not asked and self.files['cancel'].exists():
                self.jobs.cancel(part[name])
                asked = True
            time.sleep(0.5)
        if self.files['cancel'].exists():
            raise Stopped
        if record['state'] == 'completed':
            return record
        if record['state'] == 'cancelled':
            raise Stopped
        raise Failure(record['error'] or {'message': 'The work stopped before it was finished.'})

    def now(self, progress, name):
        message, before = progress['message'], self.plan['now']
        if message in ('Complete.', 'Failed.', 'Cancelled.'):
            return
        clip = re.match(r'Clip (\d+) of (\d+): ', message)
        text = message[clip.end():] if clip else message
        if name == 'import':
            stage = 'download'
        elif clip:  # A message that is not in the list comes from the renderer or from the wait for it.
            stage = STAGES.get(text, 'render')
        else:
            stage = 'find'
        now = {'text': text, 'at': time.time(), 'stage': stage, 'clip': int(clip[1]) if clip else None,
               'clips': int(clip[2]) if clip else None}
        if text.startswith('Transcribing'):
            now.update(done=progress.get('done', 0), total=progress.get('total'))
        if text == before['text'] and now['clip'] == before.get('clip'):
            now['at'] = before['at']
        elif text not in ('Starting.', 'Started.'):
            self.say(text, clip=now['clip'])
        self.plan['now'] = now
        self.save()

    def found(self, part, record):
        """Say what the run file shows as soon as it shows it."""
        if part['run'] is None:
            step = record['steps'].get('run')
            if step is None:
                return
            part['run'] = step['value']
            self.save()
        run = read_json(self.workspace / 'agent' / 'runs' / part['run'] / 'run.json')
        if not run or not run['clips']:
            return
        count = len(run['clips'])
        new = [('found', f'Found {count} good moment{"s" if count > 1 else ""}.')]
        for clip in run['clips']:
            title = clip['decision']['title']
            if clip['problem']:
                new.append((clip['number'], f'“{title}” was not finished.'))
            elif 'check' in clip['steps']:
                new.append((clip['number'], f'“{title}” is ready.'))
        for key, text in new:
            if key not in part['said']:
                part['said'].append(key)
                self.say(text, good=True)
                self.save()

    def part(self, part):
        if self.plan.get('vod') and part['source'] is None:
            result = self.job(part, 'import', 'import', '--vod', self.plan['vod'], '--start', str(part['start'] + EXTRA_SECONDS),
                              '--end', str(part['end'] - EXTRA_SECONDS))['result']
            part.update(source=result['id'], offset=result['original_start'])
            self.save()
        try:
            self.job(part, 'clips', 'make-clips', part['source'] or self.plan['path'],
                     look=lambda record: self.found(part, record))
        except Failure as failure:
            if failure.args[0].get('code') != 'NOTHING_FOUND':
                raise
            self.say('Nothing stood out here.')
        part['done'] = True
        self.save()

    def run(self):
        for number, part in enumerate(self.plan['parts']):
            if part['done']:
                continue
            self.plan['current'] = number
            if self.files['cancel'].exists():
                raise Stopped
            self.part(part)
        for part in self.plan['parts']:
            run = part['run'] and read_json(self.workspace / 'agent' / 'runs' / part['run'] / 'run.json')
            if run and run['clips']:
                return
        raise Failure({'code': 'NOTHING_FOUND', 'message': 'Nothing in this recording stands out enough for a clip.'})

    def end(self, state, error=None):
        self.plan.update(state=state, error=error, spent=self.plan['spent'] + time.time() - self.plan['started'])
        self.save()


def work(workspace):
    """The body of the process."""
    lock = FileLock(paths(workspace)['lock'])
    if not lock.acquire():
        return 0
    todo = Work(workspace)
    try:
        todo.run()
        todo.end('completed')
    except Stopped:
        todo.end('cancelled')
    except Failure as failure:
        todo.end('failed', failure.args[0])
    except Exception:
        todo.end('failed', {'message': 'Clipline had an unexpected problem.', 'detail': traceback.format_exc()})
    finally:
        lock.release()
    return 0
