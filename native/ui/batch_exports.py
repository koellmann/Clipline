"""Batch export controls for the Moments list, on the library's action token and job runner."""
import threading

from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QPlainTextEdit, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout)

from native.services.batch_exports import BatchExports


STATES = {'queued': 'Queued', 'rendering': 'Exporting', 'completed': 'Exported', 'failed': 'Failed',
          'cancelled': 'Cancelled', 'interrupted': 'Interrupted', 'refused': 'Not exported'}


class BatchExportBinding(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.service = BatchExports(window.library, None)
        self.busy = False
        self.cancel = None
        self.latest = None
        self.dialog = None
        self.export = QPushButton('Export selected…')
        self.export.clicked.connect(self._export_selected)
        self.reopen = QPushButton('Last batch export…')
        self.reopen.clicked.connect(self._reopen)
        window.tools.addWidget(self.export)
        window.tools.addWidget(self.reopen)
        window.runner.run(lambda job: self.service.latest(), on_finished=self._loaded, on_error=lambda error: None)

    def runtime(self):
        controller = getattr(getattr(self.window, 'editor_binding', None), 'controller', None)
        return (getattr(self.window, 'export_runtime', None)
                or getattr(getattr(controller, '_exports', None), 'runtime', None))

    def open_moments(self):
        controller = getattr(getattr(self.window, 'editor_binding', None), 'controller', None)
        status = controller.status() if controller is not None else None
        return (status.moment_id,) if status is not None and status.moment_id and not status.app_close_allowed else ()

    def _loaded(self, view):
        self.latest = view
        if view is not None and (view.can_resume or view.can_retry):
            self.window.message.setText('The last batch export has unfinished Moments. '
                                        'Open Moments and choose Last batch export… to continue.')
        self.window._controls()

    def _gate_changed(self):
        window = self.window
        shown = window.kind == 'moments' and self.runtime() is not None
        free = window.action_allowed(self) and not window._action_busy and not self.busy
        self.export.setVisible(shown)
        self.export.setEnabled(free and bool(window.selected_entries()))
        self.reopen.setVisible(shown and self.latest is not None)
        self.reopen.setEnabled(free)
        if self.dialog is not None:
            self.dialog.controls()

    def _export_selected(self):
        entries = self.window.selected_entries()
        if entries and self.window.kind == 'moments':
            self._show(BatchExportDialog(self, moments=[(entry.id, entry.columns[0]) for entry in entries]))

    def _reopen(self):
        if self.latest is not None:
            self._show(BatchExportDialog(self, view=self.latest))

    def _show(self, dialog):
        self.dialog = dialog
        dialog.finished.connect(lambda _code: setattr(self, 'dialog', None))
        dialog.open()


class BatchExportDialog(QDialog):
    def __init__(self, binding, *, moments=None, view=None):
        super().__init__(binding.window)
        self.binding = binding
        self.moments = moments or []
        self.view = view
        self._reported = None
        self.setWindowTitle('Export Moments')
        self.setMinimumWidth(560)
        self.resize(760, 520)
        body = QVBoxLayout(self)
        label = QLabel('Output folder')
        body.addWidget(label)
        row = QHBoxLayout()
        self.folder = QLineEdit()
        self.folder.setAccessibleName('Batch export output folder')
        label.setBuddy(self.folder)
        row.addWidget(self.folder)
        self.browse = QPushButton('Choose folder…')
        self.browse.clicked.connect(self._choose)
        row.addWidget(self.browse)
        body.addLayout(row)
        self.loudness = QCheckBox('Set the sound to the usual social media level (-14 LUFS)')
        self.loudness.setChecked(True)
        body.addWidget(self.loudness)
        self.table = QTableWidget(0, 3)
        self.table.setAccessibleName('Moments in this batch export')
        self.table.setHorizontalHeaderLabels(['Moment', 'Status', 'Details'])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setTabKeyNavigation(False)
        self.table.verticalHeader().hide()
        self.table.setWordWrap(True)
        header = self.table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.setColumnWidth(0, 220)
        body.addWidget(self.table, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        body.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        self.progress.hide()
        body.addWidget(self.progress)
        self.results = QPlainTextEdit()
        self.results.setReadOnly(True)
        self.results.setTabChangesFocus(True)
        self.results.setAccessibleName('Exported files and details')
        self.results.setMaximumHeight(150)
        body.addWidget(self.results)
        buttons = QHBoxLayout()
        self.start = QPushButton('Start export')
        self.start.setDefault(True)
        self.start.clicked.connect(lambda: self._run(False))
        buttons.addWidget(self.start)
        self.resume = QPushButton('Resume')
        self.resume.clicked.connect(lambda: self._run(False))
        buttons.addWidget(self.resume)
        self.retry = QPushButton('Retry failed')
        self.retry.clicked.connect(lambda: self._run(True))
        buttons.addWidget(self.retry)
        self.cancel = QPushButton('Cancel export')
        self.cancel.clicked.connect(self._cancel)
        buttons.addWidget(self.cancel)
        buttons.addStretch()
        self.done_button = QPushButton('Done')
        self.done_button.clicked.connect(self.accept)
        buttons.addWidget(self.done_button)
        body.addLayout(buttons)
        if view is not None:
            self._show(view)
        else:
            self._rows([(title, 'Ready', '') for _, title in self.moments])
            self.status.setText('Choose an output folder.')
        self.controls()

    def _choose(self):
        path = QFileDialog.getExistingDirectory(self, 'Batch export output folder', self.folder.text())
        if path:
            self.folder.setText(path)

    def _rows(self, rows):
        self.table.setRowCount(len(rows))
        for index, values in enumerate(rows):
            for column, value in enumerate(values):
                self.table.setItem(index, column, QTableWidgetItem(value))
        self.table.resizeRowsToContents()

    def _show(self, view):
        self.view = view
        self.folder.setText(view.folder)
        self._rows([(item.title, STATES[item.state], item.message) for item in view.items])
        done = sum(item.state == 'completed' for item in view.items)
        self.status.setText(f'{done} of {len(view.items)} Moments exported.')
        lines = []
        for item in view.items:
            if item.paths or item.detail:
                lines.extend([item.title, *item.paths])
                if item.detail:
                    lines.extend(['Details: ' + item.detail, 'Export evidence: ' + item.evidence] if item.evidence
                                 else ['Details: ' + item.detail])
                lines.append('')
        self.results.setPlainText('\n'.join(lines).rstrip())

    def controls(self):
        b, view = self.binding, self.view
        free = b.window.action_allowed(b) and not b.busy and b.runtime() is not None
        self.folder.setEnabled(view is None and not b.busy)
        self.browse.setEnabled(view is None and not b.busy)
        self.loudness.setVisible(view is None)
        self.loudness.setEnabled(not b.busy)
        self.start.setVisible(view is None)
        self.start.setEnabled(free)
        self.resume.setVisible(view is not None and view.can_resume and not b.busy)
        self.resume.setEnabled(free)
        self.retry.setVisible(view is not None and view.can_retry and not b.busy)
        self.retry.setEnabled(free)
        self.cancel.setVisible(b.busy)
        self.cancel.setEnabled(b.cancel is not None and not b.cancel.is_set())
        self.done_button.setEnabled(not b.busy)

    def _run(self, retry):
        b = self.binding
        folder = self.folder.text().strip()
        if not folder:
            self.status.setText('Choose an output folder first.')
            return
        if b.busy or not b.window.acquire_action(b):
            return
        b.busy = True
        b.cancel = cancel = threading.Event()
        service = b.service
        service.runtime = b.runtime()
        batch = self.view.id if self.view is not None else None
        moments = [moment for moment, _ in self.moments]
        open_moments = b.open_moments()
        loudness = self.loudness.isChecked()
        self.progress.show()
        self.controls()

        def operation(job):
            def report(view):
                self._reported = view
                job.progress.emit('')
            identity = batch
            if identity is None:
                created = service.create(moments, folder, open_moments=open_moments, loudness=loudness)
                report(created)
                identity = created.id
            return service.run(identity, cancel=cancel, progress=report, retry=retry)
        b.window.runner.run(operation, on_progress=self._progress, on_finished=self._finish, on_error=self._error)

    def _progress(self, _message):
        if self._reported is not None:
            self._show(self._reported)
            self.controls()

    def _settle(self):
        b = self.binding
        b.busy = False
        b.cancel = None
        self.progress.hide()
        if self.view is not None:
            b.latest = self.view
        b.window.release_action(b)
        self.controls()

    def _finish(self, view):
        self._show(view)
        self._settle()

    def _error(self, message):
        if self._reported is not None:
            self._show(self._reported)
        self.status.setText(message)
        self._settle()

    def _cancel(self):
        if self.binding.cancel is not None:
            self.binding.cancel.set()
            self.status.setText('Cancelling. Exported Moments are kept.')
            self.controls()

    def reject(self):
        if not self.binding.busy:
            super().reject()

    def closeEvent(self, event):
        if self.binding.busy:
            event.ignore()
        else:
            super().closeEvent(event)
