"""Real library window, job runner and durable batch; only the native process boundary is replaced."""
import os
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from pathlib import Path
import threading
import time
from types import SimpleNamespace

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QPushButton

from native.ui.creator_library import CreatorLibraryWindow
from tests.test_batch_exports import batch, case, fixture_runtime


def pump(app, predicate):
    deadline = time.monotonic() + 15
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(.005)
    assert predicate()


def library_window(app, case):
    window = CreatorLibraryWindow(case['root'])
    window.export_runtime = SimpleNamespace(client=lambda: case['client'])
    window.show()
    pump(app, lambda: not window.runner._jobs)
    window.load_view('moments')
    pump(app, lambda: not window.runner._jobs)
    return window


def close(app, window):
    pump(app, lambda: not window.runner._jobs)
    window.close()
    window.deleteLater()
    app.processEvents()


def states(dialog):
    return [dialog.table.item(row, 1).text() for row in range(dialog.table.rowCount())]


def test_select_moments_export_cancel_retry_and_reopen_after_restart(batch):
    case, _ = batch
    app = QApplication.instance() or QApplication([])
    started, cancel_seen = threading.Event(), threading.Event()
    def gated(self, envelope, directory, **kwargs):
        if envelope['project_id'] == case['moments'][1]:
            started.set()
            assert kwargs['cancel'].wait(10)
            cancel_seen.set()
        return fixture_runtime(self, envelope, directory, **kwargs)
    case['runtime'] = gated
    window = library_window(app, case)
    binding = window.batch_binding
    try:
        assert binding.export.isVisible() and not binding.export.isEnabled() and not binding.reopen.isVisible()
        titles = [entry.columns[0] for entry in window.model.entries]
        for row, title in enumerate(titles):
            if title.startswith('Batch'):
                index = window.proxy.index(row, 0)
                window.table.selectionModel().select(index, window.table.selectionModel().SelectionFlag.Select
                                                     | window.table.selectionModel().SelectionFlag.Rows)
        assert len(window.selected_entries()) == 3 and window.selected_entry() is None
        assert binding.export.isEnabled() and not window.open.isEnabled()
        binding.export.click()
        dialog = binding.dialog
        assert states(dialog) == ['Ready'] * 3 and dialog.start.isVisible() and not dialog.resume.isVisible()
        dialog.start.click()
        assert dialog.status.text() == 'Choose an output folder first.' and not binding.busy
        dialog.folder.setText(str(case['out']))
        dialog.start.click()
        pump(app, started.is_set)
        pump(app, lambda: states(dialog) == ['Exported', 'Exporting', 'Queued'])
        assert dialog.cancel.isVisible() and not dialog.done_button.isEnabled() and not dialog.start.isVisible()
        assert not window.acquire_action(object()) and not binding.export.isEnabled()
        dialog.reject()
        assert dialog.isVisible()
        dialog.cancel.click()
        pump(app, lambda: not binding.busy and not window.runner._jobs)
        assert cancel_seen.is_set() and states(dialog) == ['Exported', 'Cancelled', 'Cancelled']
        assert dialog.retry.isVisible() and not dialog.resume.isVisible() and not dialog.cancel.isVisible()
        assert 'landscape.mp4' in dialog.results.toPlainText() and dialog.status.text() == '1 of 3 Moments exported.'
        for button in dialog.findChildren(QPushButton):
            assert button.focusPolicy() & Qt.FocusPolicy.TabFocus
        assert dialog.table.focusPolicy() & Qt.FocusPolicy.TabFocus
        dialog.done_button.click()
        app.processEvents()
        assert binding.dialog is None and binding.reopen.isVisible()
    finally:
        close(app, window)

    # A new window over the same library offers the unfinished batch.
    case['runtime'] = None
    window = library_window(app, case)
    binding = window.batch_binding
    try:
        assert 'unfinished Moments' in window.message.text() and binding.reopen.isVisible()
        binding.reopen.click()
        dialog = binding.dialog
        assert states(dialog) == ['Exported', 'Cancelled', 'Cancelled'] and not dialog.folder.isEnabled()
        assert dialog.folder.text() == str(case['out'])
        dialog.retry.click()
        pump(app, lambda: not binding.busy and not window.runner._jobs)
        assert states(dialog) == ['Exported'] * 3 and not dialog.retry.isVisible()
        assert case['calls'] == [*case['moments'][:2], *case['moments'][1:]]
        files = [line for line in dialog.results.toPlainText().splitlines() if line.endswith('.mp4')]
        assert len(files) == 6 and all(Path(line).is_file() for line in files)
        dialog.done_button.click()
    finally:
        close(app, window)
