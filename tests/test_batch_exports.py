"""Real SQLite, durable jobs and verified copies; only the native process boundary is replaced.

The crash tests end a real child process mid-batch and resume from this one.
"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
import uuid

import pytest

from native.core.creator_library import CreatorLibrary
from native.core.project_store import ProjectStore
from native.services import batch_exports as module
from native.services.batch_exports import BatchExports
from native.services.caption_worker.client import write_once
from native.services.caption_worker.evidence import hash_file
from native.services.native_export_client import ExportOutcome, NativeExportClient, QualifiedProgram
from native.services.workspace_library import WorkspaceLibrary
from tests.test_native_exports import FixtureStoppedProcess, case, fixture_runtime


def background(function):
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(function).result(30)


def observed(client, snapshot, directory, *, cancel, timeout=120):
    """Authored helper observation: one linked owner, no accepted captions."""
    return {'validation': {'owners': [{'owner': 5, 'linksRevision': 0}]}, 'ownerMetadata': {'5': {}}}


def failed_runtime(self, envelope, directory, *, cancel, timeout, verify_native, execution):
    directory.mkdir(parents=True)
    execution.register(FixtureStoppedProcess())
    cleanup = execution.stop()
    result = {'schema': 1, 'state': 'failed', 'fault': 'authored render failure', 'process_disposition': 'stopped',
              'scopes': cleanup['scopes'], 'engine': envelope['engine'],
              'snapshot_sha256': envelope['snapshot']['sha256'], 'native': None, 'outputs': []}
    write_once(directory / 'runtime.json', result)
    return ExportOutcome(result, execution)


def add_moments(root, count):
    """Saved Moments with their own committed snapshots under the workspace moment stores."""
    moments = []
    with CreatorLibrary(root / 'library.sqlite') as library:
        first = library.list_moments()['items'][0]
        for index in range(count):
            moment = library.create_moment(title=f'Batch {index + 1}', source_asset_id=first.source_asset_id,
                source_in_us=0, source_out_us=1000000, kit_id=first.kit_id, kit_version=1)
            ProjectStore(root / 'moments' / moment.id).publish(b'authored snapshot %d' % index, expected_generation=None,
                revision=0, engine='filmcraft', engine_version='0.9.0', suffix='.fcproj')
            moments.append(moment.id)
    return moments


def service_for(root, client):
    return BatchExports(WorkspaceLibrary(root), SimpleNamespace(client=lambda: client))


@pytest.fixture
def batch(case, monkeypatch):
    calls = []
    def runtime(self, envelope, directory, **kwargs):
        calls.append(envelope['project_id'])
        with CreatorLibrary(case['database']) as library:
            assert {row['resource'] for row in library.jobs.resources()} == {'heavy', 'io'}
        return (case.get('runtime') or fixture_runtime)(self, envelope, directory, **kwargs)
    monkeypatch.setattr(NativeExportClient, 'run', runtime)
    monkeypatch.setattr(module, 'inspect_snapshot', observed)
    case['calls'] = calls
    case['moments'] = add_moments(case['root'], 3)
    case['out'] = case['root'] / 'delivered'
    case['out'].mkdir()
    return case, service_for(case['root'], case['client'])


def delivered(item):
    return [Path(path).read_bytes() for path in item.paths]


def test_batch_exports_each_saved_moment_and_refuses_the_rest_with_reasons(batch):
    case, service = batch
    with CreatorLibrary(case['database']) as library:
        unsaved = library.create_moment(title='Never opened', source_asset_id=case['source'].id, source_in_us=0,
            source_out_us=1000000, kit_id=case['kit'], kit_version=1).id
    open_in_editor, open_elsewhere = case['moments'][1], add_moments(case['root'], 1)[0]
    (case['root'] / 'moments' / open_elsewhere / 'editor-lifecycle.json').write_text('{}')
    selected = [case['moments'][0], unsaved, open_in_editor, open_elsewhere, str(uuid.uuid4()), case['moments'][2]]
    created = background(lambda: service.create(selected, case['out'], open_moments=(open_in_editor,)))
    assert [item.state for item in created.items] == ['queued', 'refused', 'refused', 'refused', 'refused', 'queued']
    assert 'no saved edit' in created.items[1].message and 'open in the editor' in created.items[2].message
    assert 'open in the editor' in created.items[3].message and 'no longer in the library' in created.items[4].message
    seen = []
    view = background(lambda: service.run(created.id, cancel=threading.Event(), progress=seen.append))
    assert [item.state for item in view.items] == ['completed', 'refused', 'refused', 'refused', 'refused', 'completed']
    assert case['calls'] == [case['moments'][0], case['moments'][2]]
    for item in (view.items[0], view.items[5]):
        assert [Path(path).name for path in item.paths] == ['landscape.mp4', 'portrait.mp4']
        originals = sorted((Path(item.evidence) / 'media').iterdir())
        assert delivered(item) == [path.read_bytes() for path in originals]
        assert Path(item.paths[0]).parent.parent == case['out']
    assert any(item.state == 'rendering' for progress in seen for item in progress.items)
    # A new owner over the same library reads the same durable batch.
    assert background(service_for(case['root'], case['client']).latest) == view
    assert not view.can_resume and not view.can_retry
    with CreatorLibrary(case['database']) as library:
        assert library.jobs.resources() == []


def test_cancel_stops_the_current_render_and_cancels_the_rest_then_retry_runs_only_those(batch):
    case, service = batch
    cancel = threading.Event()
    def cancelled_midway(self, envelope, directory, **kwargs):
        if envelope['project_id'] == case['moments'][1]:
            cancel.set()
        return fixture_runtime(self, envelope, directory, **kwargs)
    case['runtime'] = cancelled_midway
    created = background(lambda: service.create(case['moments'], case['out']))
    view = background(lambda: service.run(created.id, cancel=cancel))
    assert [item.state for item in view.items] == ['completed', 'cancelled', 'cancelled']
    assert view.items[1].paths == () and view.items[2].message == 'Cancelled before it started.'
    assert case['calls'] == case['moments'][:2] and view.can_retry and not view.can_resume
    assert sorted(path.name for path in case['out'].iterdir()) == [Path(view.items[0].paths[0]).parent.name]
    with CreatorLibrary(case['database']) as library:
        assert library.jobs.resources() == []
    first = delivered(view.items[0])
    case['runtime'] = None
    view = background(lambda: service.run(created.id, cancel=threading.Event(), retry=True))
    assert [item.state for item in view.items] == ['completed'] * 3
    assert case['calls'] == case['moments'][:2] + case['moments'][1:]
    assert delivered(view.items[0]) == first and all(len(item.paths) == 2 for item in view.items)


def test_failed_moment_does_not_stop_the_rest_and_retry_renders_it_again(batch):
    case, service = batch
    case['runtime'] = lambda self, envelope, directory, **kwargs: (
        failed_runtime if envelope['project_id'] == case['moments'][1] else fixture_runtime)(self, envelope, directory, **kwargs)
    created = background(lambda: service.create(case['moments'], case['out']))
    view = background(lambda: service.run(created.id, cancel=threading.Event()))
    assert [item.state for item in view.items] == ['completed', 'failed', 'completed']
    assert view.items[1].detail == 'authored render failure' and view.items[1].paths == ()
    case['runtime'] = None
    view = background(lambda: service.run(created.id, cancel=threading.Event(), retry=True))
    assert [item.state for item in view.items] == ['completed'] * 3
    assert case['calls'] == [*case['moments'], case['moments'][1]]


def test_failed_copy_keeps_the_verified_render_and_retry_only_copies(batch, monkeypatch):
    case, service = batch
    original = module.copy_exclusive
    def copy(source, destination, expected):
        if destination.name == 'portrait.mp4':
            raise OSError('authored destination failure')
        return original(source, destination, expected)
    monkeypatch.setattr(module, 'copy_exclusive', copy)
    created = background(lambda: service.create(case['moments'][:1], case['out']))
    view = background(lambda: service.run(created.id, cancel=threading.Event()))
    assert view.items[0].state == 'failed' and 'Saved 1 of 2' in view.items[0].message
    assert [Path(path).name for path in view.items[0].paths] == ['landscape.mp4']
    monkeypatch.setattr(module, 'copy_exclusive', original)
    view = background(lambda: service.run(created.id, cancel=threading.Event(), retry=True))
    assert view.items[0].state == 'completed' and len(view.items[0].paths) == 2
    assert case['calls'] == case['moments'][:1]


def test_unconfirmed_render_stop_holds_the_batch_without_starting_another_render(batch):
    case, service = batch
    def lost(self, envelope, directory, **kwargs):
        raise OSError('lost process outcome')
    case['runtime'] = lost
    created = background(lambda: service.create(case['moments'], case['out']))
    view = background(lambda: service.run(created.id, cancel=threading.Event()))
    assert [item.state for item in view.items] == ['interrupted', 'queued', 'queued']
    assert 'Restart Clipline' in view.items[0].message
    # This live process still owns the claim, so nothing may settle or rerun it.
    view = background(lambda: service.run(created.id, cancel=threading.Event()))
    assert [item.state for item in view.items] == ['interrupted', 'queued', 'queued']
    assert case['calls'] == case['moments'][:1]
    with CreatorLibrary(case['database']) as library:
        assert len(library.jobs.resources()) == 2


def test_busy_heavy_slot_leaves_the_batch_queued_for_resume(batch):
    case, service = batch
    from tests.test_native_exports import owner, submit
    with CreatorLibrary(case['database']) as library:
        submit(case, owner(case, library))
        library.jobs.claim_next(owner_id=str(uuid.uuid4()), kinds=['render'])
    created = background(lambda: service.create(case['moments'], case['out']))
    view = background(lambda: service.run(created.id, cancel=threading.Event()))
    assert [item.state for item in view.items] == ['queued'] * 3 and view.can_resume
    assert 'Another render' in view.items[0].message and case['calls'] == []


def test_second_runner_cannot_drive_a_running_batch(batch):
    case, service = batch
    started, release = threading.Event(), threading.Event()
    def slow(self, envelope, directory, **kwargs):
        started.set()
        assert release.wait(10)
        return fixture_runtime(self, envelope, directory, **kwargs)
    case['runtime'] = slow
    created = background(lambda: service.create(case['moments'][:1], case['out']))
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(lambda: service.run(created.id, cancel=threading.Event()))
        try:
            assert started.wait(10)
            assert background(lambda: service.view(created.id)).running
            with pytest.raises(ValueError, match='already running'):
                background(lambda: service_for(case['root'], case['client']).run(created.id, cancel=threading.Event()))
        finally:
            release.set()
        assert running.result(10).items[0].state == 'completed'


@pytest.mark.parametrize('death', ['render', 'copy'])
def test_process_death_mid_batch_resumes_without_rerendering_completed_moments(batch, death):
    case, service = batch
    created = background(lambda: service.create(case['moments'], case['out']))
    child = subprocess.run([sys.executable, '-m', 'tests.test_batch_exports', str(case['root']), created.id,
                            case['moments'][1], death], cwd=Path(__file__).resolve().parents[1],
                           capture_output=True, text=True, timeout=60)
    assert child.returncode == 86, child.stderr
    view = background(lambda: service.view(created.id))
    assert [item.state for item in view.items] == ['completed', 'interrupted', 'queued']
    assert 'Clipline closed' in view.items[1].message and not view.running and view.can_resume
    assert view.items[1].paths == ()
    # Every file under a final name is complete: the finished Moment's pair and, when the process
    # ended between two copies, the one fully copied file of the interrupted Moment.
    published = [path for path in case['out'].rglob('*.mp4') if not path.name.startswith('.')]
    assert {str(path) for path in published} >= set(view.items[0].paths)
    assert len(published) == (2 if death == 'render' else 3)
    assert all(path.read_bytes().startswith(b'authored media fixture') for path in published)
    first = delivered(view.items[0])
    with CreatorLibrary(case['database']) as library:
        held = library.jobs.resources()
        assert len(held) == (2 if death == 'render' else 0)
    view = background(lambda: service.run(created.id, cancel=threading.Event()))
    assert [item.state for item in view.items] == ['completed'] * 3
    assert delivered(view.items[0]) == first and all(len(item.paths) == 2 for item in view.items)
    # In this process: the interrupted render runs again only if it never completed; the first never does.
    assert case['calls'] == (case['moments'][1:] if death == 'render' else case['moments'][2:])
    with CreatorLibrary(case['database']) as library:
        assert library.jobs.resources() == []
        if death == 'render':
            abandoned = library.jobs.job(held[0]['job_id'])
            assert abandoned['state'] == 'failed'
            execution = case['root'] / 'exports' / 'executions' / abandoned['output_set_id']
            assert (execution / 'QUARANTINE.json').is_file() and (execution / 'media' / 'landscape.mp4').is_file()
    assert not list(case['out'].rglob('*.part'))
    for item in view.items:
        for path in item.paths:
            original = Path(item.evidence) / 'media' / Path(path).name
            assert hash_file(path) == hash_file(original)


def _die_mid_batch(root, batch_id, moment_id, death):
    """Child process: export until the named Moment, then end without any cleanup."""
    root = Path(root)
    program = root / 'qualified-fixture.exe'
    qualified = QualifiedProgram(program, hash_file(program))
    client = NativeExportClient(qualified, qualified, qualified, qualified, root / 'gate.py',
                                engine_version='0.9.0-test-fixture', source_pin_sha256='a' * 64)
    def runtime(self, envelope, directory, **kwargs):
        if death == 'render' and envelope['project_id'] == moment_id:
            (directory / 'media').mkdir(parents=True)
            (directory / 'media' / 'landscape.mp4').write_bytes(b'partial render')
            os._exit(86)
        return fixture_runtime(self, envelope, directory, **kwargs)
    NativeExportClient.run = runtime
    module.inspect_snapshot = observed
    copies = []
    original = module.copy_exclusive
    def copy(source, destination, expected):
        copies.append(destination)
        if death == 'copy' and len(copies) == 4:
            destination.with_name('.' + destination.name + '.dead.part').write_bytes(b'partial copy')
            os._exit(86)
        return original(source, destination, expected)
    module.copy_exclusive = copy
    background(lambda: service_for(root, client).run(batch_id, cancel=threading.Event()))


if __name__ == '__main__':
    _die_mid_batch(*sys.argv[1:])
