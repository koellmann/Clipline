"""Long work as a separate process with an id, progress, cancel and resume.

A job is a command name and its parameters. A resumed job runs the same command
again; the steps it already finished return their recorded result.
"""
import ctypes
import os
from pathlib import Path
import re
import sys
import threading
import time
import traceback
from types import SimpleNamespace

from native.agent import background
from native.agent.errors import AgentError, Cancelled, describe
from native.agent.store import FileLock, digest, new_id, read_json, write_json
from native.services.durable_native_exports import process_gone, process_identity

ACTIVE = ('queued', 'running')
NORMAL_PRIORITY, BELOW_NORMAL_PRIORITY = 0x20, 0x4000


class Jobs:
    def __init__(self, workspace):
        self.workspace = Path(workspace)
        self.directory = self.workspace / 'agent' / 'jobs'

    def _path(self, job_id):
        if not isinstance(job_id, str) or not re.fullmatch(r'job-[0-9a-f]{10}', job_id):
            raise AgentError('UNKNOWN_JOB', f'"{job_id}" is not a job id.', 'Use `job list` to see the jobs.')
        return self.directory / f'{job_id}.json'

    def _read(self, job_id):
        value = read_json(self._path(job_id))
        if value is None:
            raise AgentError('UNKNOWN_JOB', f'There is no job {job_id} in this workspace.', 'Use `job list` to see the jobs.')
        return value

    def record(self, job_id):
        value = self._read(job_id)
        if value['state'] in ACTIVE:
            process = value['runner'] or read_json(self._path(job_id).with_suffix('.process'))
            if process is not None and process_gone(process):
                value = self._read(job_id)  # The job can have ended normally since the first read.
                if value['state'] in ACTIVE:
                    value.update(state='interrupted', progress={'message': 'The process of this job ended before the job did.'})
        return value

    def view(self, job_id):
        value = self.record(job_id)
        view = {'job': value['id'], 'command': value['command'], 'state': value['state'], 'progress': value['progress']}
        if value['state'] == 'completed':
            view['result'] = value['result']
        elif value['state'] == 'failed':
            view['error'] = value['error']
        if value['state'] in ('failed', 'cancelled', 'interrupted'):
            view['next'] = f'Run `job resume {value["id"]}` to continue. Finished steps are kept.' + (
                f' The render of "{value["rendering"]}" was not finished, so it starts again from the beginning.'
                if value.get('rendering') else '')
        elif value['state'] in ACTIVE:
            view['next'] = f'Run `job state {value["id"]}` to see the progress, or `job cancel {value["id"]}` to stop.'
        return view

    def list(self, limit=20):
        paths = sorted(self.directory.glob('job-*.json'), key=lambda path: path.stat().st_mtime, reverse=True)
        rows = []
        for path in paths[:limit]:
            value = self.record(path.stem)
            rows.append({'job': value['id'], 'command': value['command'], 'state': value['state'],
                         'progress': value['progress'], 'params': value['params']})
        return rows

    def start(self, command, params):
        job_id = new_id('job')
        write_json(self._path(job_id), {
            'id': job_id, 'command': command, 'params': params, 'state': 'queued',
            'progress': {'message': 'Starting.'}, 'runner': None, 'steps': {}, 'result': None, 'error': None})
        self._launch(job_id)
        return job_id

    def resume(self, job_id):
        value = self.record(job_id)
        if value['state'] in ACTIVE:
            raise AgentError('JOB_ACTIVE', 'This job is still at work.', f'Run `job state {job_id}`.')
        if value['state'] == 'completed':
            raise AgentError('JOB_COMPLETE', 'This job is complete, so there is nothing to resume.',
                             f'Run `job state {job_id}` to see its result.')
        self._cancel_path(job_id).unlink(missing_ok=True)
        value.update(state='queued', runner=None, error=None, progress={'message': 'Starting again.' + (
            f' The render of "{value["rendering"]}" starts from the beginning.' if value.get('rendering') else '')})
        write_json(self._path(job_id), value)
        self._launch(job_id)
        return self.view(job_id)

    def cancel(self, job_id):
        value = self.record(job_id)
        if value['state'] not in ACTIVE:
            raise AgentError('JOB_NOT_ACTIVE', f'This job is already {value["state"]}.', f'Run `job state {job_id}`.')
        self._cancel_path(job_id).touch()
        return self.view(job_id)

    def _cancel_path(self, job_id):
        return self._path(job_id).with_suffix('.cancel')

    def wait(self, job_id, seconds=None, on_progress=lambda view: None):
        deadline = None if seconds is None else time.monotonic() + seconds
        last = None
        while True:
            view = self.view(job_id)
            if view['progress'] != last:
                last = view['progress']
                on_progress(view)
            if view['state'] not in ACTIVE or deadline is not None and time.monotonic() >= deadline:
                return view
            time.sleep(0.3)

    def _launch(self, job_id):
        program = ([sys.executable] if getattr(sys, 'frozen', False)
                   else [sys.executable, str(Path(__file__).resolve().parents[2] / 'clipline_agent.py')])
        command = [*program, '--workspace', str(self.workspace), 'run-job', job_id]
        record = self._path(job_id).with_suffix('.process')
        record.unlink(missing_ok=True)
        with self._path(job_id).with_suffix('.log').open('ab') as log:
            identity = process_identity(background.start(command, log))
        if identity is not None:
            write_json(record, identity)

    def run(self, job_id, execute):
        """The body of the job process. ``execute(command, params, context)`` returns the result."""
        lock = FileLock(self._path(job_id).with_suffix('.lock'))
        if not lock.acquire():
            return
        context = JobContext(self, job_id)
        try:
            context.save(state='running', runner=process_identity(), progress={'message': 'Started.'})
            result = execute(context.value['command'], context.value['params'], context)
            context.save(state='completed', result=result, progress={'message': 'Complete.'})
        except Cancelled:
            context.save(state='cancelled', progress={'message': 'Cancelled.'})
        except Exception as error:
            traceback.print_exc()
            if context.cancel.is_set():
                context.save(state='cancelled', progress={'message': 'Cancelled.'})
            else:
                context.save(state='failed', error=describe(error).as_dict(), progress={'message': 'Failed.'})
        finally:
            context.release_heavy()
            lock.release()


class JobContext:
    def __init__(self, jobs, job_id):
        self.jobs, self.path, self.job_id = jobs, jobs._path(job_id), job_id
        self.value = read_json(self.path)
        self.cancel = threading.Event()
        self._write, self._abrupt = threading.Lock(), False
        self._heavy = FileLock(jobs.workspace / 'agent' / 'heavy.lock')
        self._scope = self._own_children()
        threading.Thread(target=self._watch, daemon=True).start()

    @staticmethod
    def _own_children():
        """Everything this job starts ends with it; it also yields to the person's own work and to a stream."""
        from native.services.caption_worker.process_tree import ProcessTree
        kernel = ctypes.WinDLL('kernel32')
        kernel.GetCurrentProcess.restype = ctypes.c_void_p
        current = ctypes.c_void_p(kernel.GetCurrentProcess())
        if kernel.GetPriorityClass(current) == NORMAL_PRIORITY:
            kernel.SetPriorityClass(current, BELOW_NORMAL_PRIORITY)
        return ProcessTree(SimpleNamespace(pid=os.getpid()))

    def _watch(self):
        marker = self.jobs._cancel_path(self.job_id)
        while not marker.exists():
            time.sleep(0.3)
        self.cancel.set()
        while True:
            if self._abrupt:
                self.save(state='cancelled', progress={'message': 'Cancelled.'})
                os._exit(0)
            time.sleep(0.3)

    def save(self, **fields):
        with self._write:
            self.value.update(fields)
            write_json(self.path, self.value)

    def progress(self, message, **fields):
        self.save(progress={'message': message, **fields})

    def check(self):
        if self.cancel.is_set():
            raise Cancelled

    def abrupt(self, fn, *args, **kwargs):
        """Run work that only reads its inputs and cannot be asked to stop: a cancel ends the process."""
        self.check()
        self._abrupt = True
        try:
            return fn(*args, **kwargs)
        finally:
            self._abrupt = False

    def step(self, name, inputs, fn):
        """The recorded result of a finished step with the same inputs, or a new run of it."""
        self.check()
        key = digest(inputs)
        known = self.value['steps'].get(name)
        if known is not None and known['key'] == key:
            return known['value']
        value = fn()
        self.save(steps={**self.value['steps'], name: {'key': key, 'value': value}})
        return value

    def heavy(self):
        """One heavy job per workspace at a time; kept until this job ends."""
        if self._heavy.stream is not None:
            return
        said = False
        while not self._heavy.acquire():
            if not said:
                self.progress('Waiting for another agent job to finish.')
                said = True
            if self.cancel.wait(1):
                raise Cancelled

    def release_heavy(self):
        self._heavy.release()
