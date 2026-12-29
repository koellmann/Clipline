"""Release the resource holds of jobs whose owning process has ended.

Every worker lives in a kill-on-close Job Object held only by its owner, so the
owner ending ends them. A released job fails, or is cancelled if that was asked
for; its outputs stay where they are and are never accepted or retried here.
"""
import json
from pathlib import Path
import uuid

from native.core.durable_jobs import DurableJobs, JobError
from native.services.caption_worker.client import write_once
from native.services.durable_native_exports import ExportJobError, process_gone

DIRECTORIES = {'caption': 'captions/artifacts', 'render': 'exports', 'io': 'source-intake'}


def release_abandoned_claims(connection, workspace):
    cursor = 0
    reader = DurableJobs(connection)
    while cursor is not None:
        page = reader.list_jobs(after=cursor, limit=200, inflight_only=True)
        for row in page['items']:
            if row['kind'] in DIRECTORIES:
                try:
                    _release(connection, Path(workspace) / DIRECTORIES[row['kind']], reader.job(row['id']))
                except (FileNotFoundError, FileExistsError, ExportJobError, JobError):
                    pass  # A live process still owns it or releases it now, or it predates owner records.
        cursor = page['next_cursor']


def _release(connection, directory, job):
    owner = json.loads((directory / 'owners' / (job['owner_id'] + '.json')).read_bytes())
    if not process_gone(owner):
        return
    execution = directory / 'executions' / job['output_set_id']
    if execution.is_dir() and not (execution / 'QUARANTINE.json').exists():
        write_once(execution / 'QUARANTINE.json', {'state': 'abandoned', 'retained': True})
    attested = {key: job[source] for key, source in (
        ('job_id', 'id'), ('claim_token', 'claim_token'), ('intent_sha256', 'intent_sha256'),
        ('output_set_id', 'output_set_id'))}
    attested.update(process_disposition='stopped' if job['launch_ref'] else 'never_started',
                    outputs_disposition='quarantined' if execution.is_dir() else 'absent')
    outcome = 'cancelled' if job['cancel_requested'] else 'failed'
    (directory / 'abandoned').mkdir(exist_ok=True)
    summary = {'schema': 1, **attested, 'outcome': outcome, 'owner_process': owner,
               'fault': 'The owning process ended before this job settled'}
    evidence_id = str(uuid.uuid4())
    reference = {'id': evidence_id,
                 'sha256': write_once(directory / 'abandoned' / (evidence_id + '.json'), summary)}
    jobs = DurableJobs(connection, settlement_verifier=lambda _job, evidence: {
        **attested, 'result_ref': reference, 'evidence_ref': evidence})
    if job['state'] != 'interrupted':
        job = jobs.mark_interrupted(job['id'], expected_revision=job['revision'], reason='restart')
    jobs.reconcile(job['id'], expected_revision=job['revision'], claim_token=job['claim_token'],
                   outcome=outcome, evidence_ref=reference)
