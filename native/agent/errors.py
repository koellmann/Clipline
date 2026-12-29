"""One error shape for every agent command: a stable code, a sentence, and the next step."""


class AgentError(Exception):
    def __init__(self, code, message, next_step='', detail=''):
        super().__init__(message)
        self.code, self.message, self.next_step, self.detail = code, message, next_step, detail

    def as_dict(self):
        value = {'code': self.code, 'message': self.message}
        if self.next_step:
            value['next'] = self.next_step
        if self.detail:
            value['detail'] = str(self.detail)[:2000]
        return value


class Cancelled(Exception):
    """The job was cancelled at a point where nothing is left half done."""


def describe(error):
    """The agent error for any exception a service raises."""
    from native.core.creator_library import LibraryError
    from native.core.project_store import SnapshotError, StoreBusy
    from native.services.packaged_runtime import PackageError
    if isinstance(error, AgentError):
        return error
    message = str(error) or type(error).__name__
    if isinstance(getattr(error, 'code', None), str) and isinstance(getattr(error, 'detail', None), str):
        return AgentError(error.code, message, detail=error.detail)  # Sources and the analysis write these for people.
    if isinstance(error, PackageError):
        return AgentError('PACKAGE_DAMAGED', message, 'Install Clipline again.')
    if isinstance(error, StoreBusy):
        return AgentError('MOMENT_BUSY', message, 'Wait until the app or the other job has saved, then run the command again.')
    if isinstance(error, SnapshotError):
        return AgentError('SAVED_EDIT_UNREADABLE', message, 'Create the Moment again.')
    if isinstance(error, LibraryError):
        return AgentError('LIBRARY_REFUSED', message, 'Use `library` to see the current records.')
    if isinstance(error, (ValueError, TypeError)):
        return AgentError('REFUSED', message)
    return AgentError('UNEXPECTED', message, 'Run `job resume`. If it fails again, read the log of the job.',
                      detail=type(error).__name__)
