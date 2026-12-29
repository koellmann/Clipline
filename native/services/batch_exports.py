"""Durable batch export of saved Moments over the existing native render owner.

A batch pins, per Moment, the checkpoint that was current when it was queued.
The batch, its rows and their results live in the library database. Each row
runs as one existing durable render job, so the one-heavy-job admission, the
verification and the verified copy are the single export's own.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from native.core.creator_library import CreatorLibrary, LibraryError
from native.core.project_store import NativeSnapshot, ProjectStore, SnapshotError
from native.services.abandoned_claims import release_abandoned_claims
from native.services.failure_messages import export_failure
from native.services.caption_worker.evidence import hash_file
from native.services.durable_native_exports import (
    DurableNativeExports, ExportOwnershipError, process_gone, process_identity)
from native.services.native_export_client import ExportCancelled, ExportExecution, OwnedProcess
from native.services.workspace_exports import copy_exclusive, delivery_folder_name
from native.services.workspace_library import WorkspaceLibrary


SCHEMA = (
    "CREATE TABLE export_batches(sequence INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL UNIQUE,"
    "folder TEXT NOT NULL,compositions TEXT NOT NULL,created_utc TEXT NOT NULL,runner TEXT)",
    "CREATE TABLE export_batch_items(batch_id TEXT NOT NULL REFERENCES export_batches(id),position INTEGER NOT NULL,"
    "moment_id TEXT NOT NULL,title TEXT NOT NULL,state TEXT NOT NULL CHECK(state IN "
    "('queued','rendering','completed','failed','cancelled','interrupted','refused')),message TEXT NOT NULL,"
    "snapshot TEXT,delivery TEXT NOT NULL,attempt TEXT,paths TEXT NOT NULL DEFAULT '[]',"
    "evidence TEXT NOT NULL DEFAULT '',detail TEXT NOT NULL DEFAULT '',PRIMARY KEY(batch_id,position))",
)
MAX_MOMENTS = 200
OPEN = 'This Moment is open in the editor or was not closed cleanly. Save and close it, then export it again.'
UNSAVED = 'This Moment has no saved edit. Open it and save it, then export it again.'
UNREADABLE = 'The saved edit of this Moment cannot be read.'
CLOSED_MIDWAY = 'Clipline closed during this export. Resume to finish it.'
HELD = 'The render process did not stop cleanly. Restart Clipline, then resume this batch.'
WAITING = 'Another render or caption job is running. Resume when it finishes.'


@dataclass(frozen=True)
class BatchItem:
    position: int
    moment_id: str
    title: str
    state: str
    message: str
    paths: tuple = ()
    evidence: str = ''
    detail: str = ''


@dataclass(frozen=True)
class BatchView:
    id: str
    folder: str
    items: tuple
    running: bool

    @property
    def can_resume(self):
        return not self.running and any(item.state in ('queued', 'interrupted') for item in self.items)

    @property
    def can_retry(self):
        return not self.running and any(item.state in ('failed', 'cancelled') for item in self.items)


def install_schema(connection):
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='export_batch_items'").fetchone():
        _add_loudness(connection)
        return
    connection.execute('BEGIN IMMEDIATE')
    try:
        if not connection.execute("SELECT 1 FROM sqlite_master WHERE name='export_batch_items'").fetchone():
            for statement in SCHEMA:
                connection.execute(statement)
        connection.execute('COMMIT')
    except BaseException:
        connection.execute('ROLLBACK')
        raise
    _add_loudness(connection)


def _add_loudness(connection):
    """Batches queued by an older version keep the sound level they were queued with."""
    if 'loudness' not in {row[1] for row in connection.execute('PRAGMA table_info(export_batches)')}:
        try:
            connection.execute('ALTER TABLE export_batches ADD COLUMN loudness INTEGER NOT NULL DEFAULT 0')
        except sqlite3.OperationalError as error:
            if 'duplicate column' not in str(error):
                raise


def inspect_snapshot(client, snapshot, directory, *, cancel, timeout=120):
    """Have the qualified export helper open a copy of a saved snapshot and describe it.

    The helper stops at its first gate: nothing is captured or rendered.
    """
    directory.mkdir(parents=True)
    working = directory / 'working.fcproj'
    with working.open('xb') as stream:
        stream.write(snapshot.document)
        stream.flush()
        os.fsync(stream.fileno())
    execution = ExportExecution({'inspection': str(directory), 'snapshot_sha256': snapshot.sha256})
    try:
        client.admit(execution)
        execution.hold(working, snapshot.sha256)
        client.helper.verify()
        child = OwnedProcess([str(client.helper.path), str(working), client.recipe_id], directory / 'native', cancel,
                             time.monotonic() + timeout, events=True, execution=execution)
        child.send(b'start\n')
        return child.event('ready')['observation']
    finally:
        execution.stop()
        if not execution.closed:
            raise ExportOwnershipError('The helper that reads the saved edit did not stop', [execution])


def export_identity(observation):
    """The linked owner inventory and accepted-caption pin stored in a saved snapshot."""
    owners = observation['validation']['owners']
    if len(owners) != 1:
        raise ValueError('The saved edit must hold exactly one linked Moment.')
    caption = observation['ownerMetadata'][str(owners[0]['owner'])].get('clipline.acceptedCaptions.v1')
    pin = json.loads(caption)['pin'] if caption is not None else None
    return [{'owner': owners[0]['owner'], 'revision': owners[0]['linksRevision']}], pin


class BatchExports:
    def __init__(self, workspace, runtime):
        if type(workspace) is not WorkspaceLibrary:
            raise ValueError('Use the canonical WorkspaceLibrary owner')
        self.workspace, self.runtime = workspace, runtime
        self.directory = workspace.directory / 'exports'
        self.retained = []

    @contextmanager
    def _library(self):
        WorkspaceLibrary.require_background()
        self.workspace.directory.mkdir(parents=True, exist_ok=True)
        with CreatorLibrary(self.workspace.database) as library:
            install_schema(library.connection)
            yield library

    def _admit(self, library, moment_id, open_moments):
        try:
            title = library.moment(moment_id).title
        except (LibraryError, ValueError, TypeError, AttributeError):
            return 'Unknown Moment', None, 'This Moment is no longer in the library.'
        store = self.workspace.directory.resolve() / 'moments' / moment_id
        if moment_id in open_moments or (store / 'editor-lifecycle.json').exists():
            return title, None, OPEN
        if not (store / 'CURRENT.json').is_file():
            return title, None, UNSAVED
        try:
            snapshot = ProjectStore(store).load()
        except SnapshotError:
            return title, None, UNREADABLE
        if snapshot.engine != 'filmcraft' or snapshot.path.suffix != '.fcproj':
            return title, None, UNREADABLE
        return title, {'generation': snapshot.generation, 'revision': snapshot.revision, 'sha256': snapshot.sha256,
                       'engine_version': snapshot.engine_version, 'path': str(snapshot.path)}, ''

    def create(self, moment_ids, folder, *, compositions=('landscape', 'portrait'), open_moments=(), loudness=True):
        """Queue the saved checkpoint of each Moment; a Moment that cannot export is recorded as refused."""
        target = Path(folder)
        if not target.is_absolute() or not target.is_dir():
            raise ValueError('Choose an existing local output folder.')
        moments = list(dict.fromkeys(moment_ids))
        if not 1 <= len(moments) <= MAX_MOMENTS:
            raise ValueError(f'Select between 1 and {MAX_MOMENTS} Moments.')
        compositions = [mode for mode in ('landscape', 'portrait') if mode in compositions]
        if not compositions:
            raise ValueError('Select at least one format to export.')
        with self._library() as library:
            batch = str(uuid.uuid4())
            rows = []
            for position, moment_id in enumerate(moments):
                title, snapshot, reason = self._admit(library, moment_id, open_moments)
                rows.append((batch, position, moment_id, title, 'refused' if reason else 'queued', reason,
                             json.dumps(snapshot) if snapshot else None,
                             delivery_folder_name(title, str(uuid.uuid4())[:8])))
            with library._write():
                library.connection.execute(
                    'INSERT INTO export_batches(id,folder,compositions,created_utc,loudness) VALUES(?,?,?,?,?)',
                    (batch, str(target), json.dumps(compositions), datetime.now(timezone.utc).isoformat(), int(loudness)))
                library.connection.executemany(
                    'INSERT INTO export_batch_items(batch_id,position,moment_id,title,state,message,snapshot,delivery)'
                    ' VALUES(?,?,?,?,?,?,?,?)', rows)
            return self._view(library.connection, batch)

    def latest(self):
        with self._library() as library:
            row = library.connection.execute('SELECT id FROM export_batches ORDER BY sequence DESC LIMIT 1').fetchone()
            return self._view(library.connection, row[0]) if row else None

    def view(self, batch_id):
        with self._library() as library:
            return self._view(library.connection, batch_id)

    @staticmethod
    def _view(connection, batch_id):
        batch = connection.execute('SELECT folder,runner FROM export_batches WHERE id=?', (batch_id,)).fetchone()
        if batch is None:
            raise ValueError('Unknown batch export.')
        running = batch['runner'] is not None and not process_gone(json.loads(batch['runner']))
        items = []
        for row in connection.execute('SELECT * FROM export_batch_items WHERE batch_id=? ORDER BY position', (batch_id,)):
            state, message = row['state'], row['message']
            if state == 'rendering' and not running:
                state, message = 'interrupted', CLOSED_MIDWAY
            items.append(BatchItem(row['position'], row['moment_id'], row['title'], state, message,
                                   tuple(json.loads(row['paths'])), row['evidence'], row['detail']))
        return BatchView(batch_id, batch['folder'], tuple(items), running)

    def run(self, batch_id, *, cancel, progress=lambda view: None, retry=False):
        """Export every queued or interrupted row in order; retry also requeues failed and cancelled rows."""
        with self._library() as library:
            c = library.connection
            runner = DurableNativeExports(library, self.directory, self.runtime.client())
            with library._write():
                batch = c.execute('SELECT * FROM export_batches WHERE id=?', (batch_id,)).fetchone()
                if batch is None:
                    raise ValueError('Unknown batch export.')
                if batch['runner'] is not None and not process_gone(json.loads(batch['runner'])):
                    raise ValueError('This batch export is already running.')
                c.execute('UPDATE export_batches SET runner=? WHERE id=?', (json.dumps(process_identity()), batch_id))
            try:
                release_abandoned_claims(c, self.workspace.directory)
                c.execute("UPDATE export_batch_items SET state='interrupted',message=? WHERE batch_id=? AND state='rendering'",
                          (CLOSED_MIDWAY, batch_id))
                if retry:
                    c.execute("UPDATE export_batch_items SET state='queued',message='',detail='' WHERE batch_id=?"
                              " AND state IN ('failed','cancelled')", (batch_id,))
                while True:
                    item = c.execute("SELECT * FROM export_batch_items WHERE batch_id=? AND state IN"
                                     " ('queued','interrupted') ORDER BY position LIMIT 1", (batch_id,)).fetchone()
                    if item is None:
                        break
                    if cancel.is_set():
                        c.execute("UPDATE export_batch_items SET state='cancelled',message='Cancelled before it started.'"
                                  " WHERE batch_id=? AND state IN ('queued','interrupted')", (batch_id,))
                        break
                    if not self._export(library, runner, batch, item, cancel, progress):
                        break
            finally:
                # Reached only while this process lives; a dead runner is recognised by its identity.
                c.execute("UPDATE export_batch_items SET state='interrupted',message=? WHERE batch_id=? AND state='rendering'",
                          (HELD, batch_id))
                c.execute('UPDATE export_batches SET runner=NULL WHERE id=?', (batch_id,))
            return self._view(c, batch_id)

    def _snapshot(self, pinned):
        path = Path(pinned['path'])
        try:
            document = path.read_bytes()
        except OSError:
            raise ValueError('The queued saved edit is no longer on disk.') from None
        return NativeSnapshot(pinned['generation'], pinned['revision'], 'filmcraft', pinned['engine_version'],
                              pinned['sha256'], path, document)

    def _fault(self, runner, job):
        try:
            settlement = runner.jobs.settlement(job['id'])
            summary = runner._read('results', settlement['result_ref'])
            if summary['fault']:
                return summary['fault']
            runtime = self.directory / 'executions' / job['output_set_id'] / 'runtime.json'
            return json.loads(runtime.read_text(encoding='utf8'))['fault'] or ''
        except Exception:
            return ''

    def _export(self, library, runner, batch, item, cancel, progress):
        """Run one row to a recorded state. False stops the batch with later rows still queued."""
        c, jobs = library.connection, runner.jobs
        key = (batch['id'], item['position'])

        def update(state, message, **fields):
            fields.update(state=state, message=message)
            c.execute('UPDATE export_batch_items SET ' + ','.join(name + '=?' for name in fields)
                      + ' WHERE batch_id=? AND position=?', (*fields.values(), *key))
            progress(self._view(c, batch['id']))

        update('rendering', 'Checking the saved edit…')
        try:
            compositions = json.loads(batch['compositions'])
            known = c.execute('SELECT id FROM durable_job_intents WHERE idempotency=?', (item['attempt'],)).fetchone()
            job = jobs.job(known[0]) if known else None
            if job is not None and job['state'] in ('running', 'cancel-requested', 'interrupted'):
                update('interrupted', HELD)
                return False
            if job is None or job['state'] in ('failed', 'cancelled'):
                snapshot = self._snapshot(json.loads(item['snapshot']))
                attempt = str(uuid.uuid4())
                owners, pin = export_identity(inspect_snapshot(
                    runner.client, snapshot, self.directory / 'inspections' / attempt, cancel=cancel))
                moment = library.moment(item['moment_id'])
                # Recorded first: a run that stops after submitting finds this same job again.
                update('rendering', 'Checking the saved edit…', attempt=attempt)
                job = runner.submit(snapshot, project_id=moment.id,
                                    kit_pin={'kit_id': moment.kit_id, 'version': moment.kit_version},
                                    accepted_pin=pin, owners=owners, compositions=compositions,
                                    loudness=bool(batch['loudness']), idempotency_key=attempt)
            evidence = str(self.directory / 'executions' / job['output_set_id'])
            if job['state'] == 'queued':
                update('rendering', 'Rendering ' + ' and '.join(compositions) + '…')
                result = runner.run_next(job_id=job['id'], cancel=cancel)
                if result is None:
                    if cancel.is_set():
                        jobs.request_cancel(job['id'], expected_revision=job['revision'])
                        update('cancelled', 'Cancelled before rendering. No files were saved.')
                        return True
                    update('queued', WAITING)
                    return False
                job = result.job
                if result.execution is not None and not result.execution.closed:
                    self.retained.append(result.execution)
            if job['state'] == 'completed':
                self._deliver(runner, batch, item, job, compositions, update)
            elif job['state'] == 'cancelled':
                update('cancelled', 'Cancelled. No files were saved.', evidence=evidence)
            elif job['state'] == 'failed':
                fault = self._fault(runner, job)
                update('failed', export_failure(evidence, fault) + ' No files were saved.', evidence=evidence, detail=fault)
            else:
                update('interrupted', HELD, evidence=evidence)
                return False
        except ExportCancelled:
            update('cancelled', 'Cancelled. No files were saved.')
        except ExportOwnershipError as error:
            self.retained.extend(error.executions)
            update('interrupted', HELD, detail=str(error)[:1000])
            return False
        except Exception as error:
            detail = (str(error) or type(error).__name__)[:1000]
            update('failed', f"This Moment could not be exported: {detail.rstrip('.')}. "
                             'Open the Moment and save it, then export it again.', detail=detail)
        return True

    def _deliver(self, runner, batch, item, job, compositions, update):
        update('rendering', 'Copying the verified files…')
        receipt = runner.completed_receipt(job['id'])
        folder = Path(batch['folder']) / item['delivery']
        folder.mkdir(exist_ok=True)
        for leftover in folder.glob('.*.part'):
            leftover.unlink()  # A copy cut short by a closed process; this row alone writes here.
        paths, errors = [], []
        outputs = receipt['runtime']['outputs']
        for output in outputs:
            destination = folder / (output['composition'] + '.mp4')
            try:
                # A run that stopped after publishing this file left exactly these verified bytes.
                if destination.is_file() and hash_file(destination) == output['sha256']:
                    paths.append(str(destination))
                else:
                    paths.append(copy_exclusive(output['path'], destination, output['sha256']))
            except Exception as error:
                errors.append(output['composition'].capitalize() + ': ' + str(error))
        evidence = str(self.directory / 'executions' / job['output_set_id'])
        if errors:
            update('failed', f'Saved {len(paths)} of {len(outputs)} files. Retry to copy the rest.',
                   paths=json.dumps(paths), evidence=evidence, detail=' '.join(errors)[:1000])
        else:
            update('completed', ' and '.join(compositions).capitalize() + (' are' if len(outputs) > 1 else ' is') + ' ready.',
                   paths=json.dumps(paths), evidence=evidence, detail='')
