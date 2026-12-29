"""First-use caption setup: one dialog that downloads, checks and installs the caption tools."""
import sys
import threading

from PySide6.QtCore import QObject, QProcess, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout,
)

from native.services.caption_provisioning import (
    NO_CARD, PROCESSOR_TIME, Cancelled, ProvisioningError, needs_card, nvidia_card_ready)


def _size(count):
    return f'{count / 1e9:.1f} GB' if count >= 1e8 else f'{max(count / 1e6, 0.1):.0f} MB'


class _Signals(QObject):
    progress = Signal(str, object, object)
    finished = Signal(object)
    failed = Signal(str, bool)


class CaptionSetupDialog(QDialog):
    def __init__(self, provisioner, parent=None):
        super().__init__(parent)
        self.provisioner = provisioner
        self.thread = self.cancel = None
        self.ready = False
        self.card = nvidia_card_ready()
        self.setWindowTitle('Set up captions')
        self.setMinimumWidth(480)
        body = QVBoxLayout(self)
        self.summary = QLabel('Captions are made on this PC. Clipline downloads the caption tools once.')
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        body.addWidget(self.summary)
        installed = set(provisioner.installed_profiles())
        self.choices = {}
        for profile in sorted(provisioner.lock['profiles'], key=lambda item: item['key'] != 'quick'):
            box = QCheckBox(profile['display_name'].split(' (')[0])
            box.setChecked(profile['key'] in installed or profile['key'] == ('quick' if self.card else 'cpu'))
            box.setEnabled(self._available(profile['key'], installed))
            box.toggled.connect(self._sized)
            self.choices[profile['key']] = box
            body.addWidget(box)
        self.size = QLabel()
        self.size.setWordWrap(True)
        body.addWidget(self.size)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setAccessibleName('Caption setup progress')
        body.addWidget(self.bar)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setAccessibleName('Caption setup status')
        body.addWidget(self.status)
        row = QHBoxLayout()
        row.addStretch()
        self.start = QPushButton('Download')
        self.start.setProperty('primary', True)
        self.start.clicked.connect(self._start)
        row.addWidget(self.start)
        self.stop = QPushButton('Close')
        self.stop.clicked.connect(self.reject)
        row.addWidget(self.stop)
        body.addLayout(row)
        self.signals = _Signals(self)
        self.signals.progress.connect(self._progress)
        self.signals.finished.connect(self._finished)
        self.signals.failed.connect(self._failed)
        self.status.setText('' if self.card else NO_CARD)
        self._sized()

    def _available(self, key, installed):
        profile = next(item for item in self.provisioner.lock['profiles'] if item['key'] == key)
        return key not in installed and (self.card or not needs_card(profile))

    def selected(self):
        return [key for key, box in self.choices.items() if box.isChecked()]

    def _sized(self):
        keys = self.selected()
        remaining = self.provisioner.remaining_bytes(keys) if keys else 0
        size = f'Download size: {_size(remaining)}.' if remaining else ''
        self.size.setText(' '.join(filter(None, (size, PROCESSOR_TIME if self.choices['cpu'].isChecked() else ''))))
        self.start.setEnabled(bool(keys) and self.thread is None and not self.ready)

    def _start(self):
        keys = self.selected()
        self.cancel = threading.Event()
        for box in self.choices.values():
            box.setEnabled(False)
        self.start.setEnabled(False)
        self.stop.setText('Stop')
        self.status.setText('Starting the download...')

        def work(cancel=self.cancel):
            try:
                written = self.provisioner.run(
                    keys, cancel=cancel, progress=lambda *values: self.signals.progress.emit(*values))
            except ProvisioningError as error:
                self.signals.failed.emit(str(error), isinstance(error, Cancelled))
            except Exception as error:
                self.signals.failed.emit(f'Caption setup did not finish: {error}', False)
            else:
                self.signals.finished.emit(written)

        self.thread = threading.Thread(target=work, name='caption-setup', daemon=True)
        self.thread.start()

    def _progress(self, stage, done, total):
        if stage == 'download':
            self.bar.setRange(0, 1000)
            self.bar.setValue(int(1000 * done / total) if total else 0)
            self.status.setText(f'Downloading: {_size(done)} of {_size(total)}')
        elif stage == 'install':
            self.bar.setRange(0, total)
            self.bar.setValue(done)
            self.status.setText(f'Installing: {done} of {total}')
        else:
            self.bar.setRange(0, 0)
            self.status.setText('Checking the downloaded files...')

    def _settled(self):
        self.thread = self.cancel = None
        self.bar.setRange(0, 1000)
        self.stop.setText('Close')
        self.stop.setEnabled(True)

    def _finished(self, written):
        self._settled()
        self.ready = True
        self.bar.setValue(1000)
        self.size.setText('')
        self.status.setText('Captions are ready. Restart Clipline to use them.')
        self.start.setText('Restart Clipline')
        self.start.clicked.disconnect()
        self.start.clicked.connect(self.accept)
        self.start.setEnabled(True)

    def _failed(self, message, stopped):
        self._settled()
        self.status.setText(message)
        installed = set(self.provisioner.installed_profiles())
        for key, box in self.choices.items():
            box.setEnabled(self._available(key, installed))
        self.start.setText('Download' if stopped else 'Try again')
        self._sized()

    def reject(self):
        if self.thread is not None:
            # The worker reports back through _failed; partial files stay for the next attempt.
            self.cancel.set()
            self.stop.setEnabled(False)
            self.status.setText('Stopping...')
            return
        super().reject()


class CaptionSetupBinding(QObject):
    """Adds the setup entry to the library toolbar while a caption profile is still missing."""

    def __init__(self, window, provisioner):
        super().__init__(window)
        self.window, self.provisioner = window, provisioner
        self.button = QPushButton()
        self.button.clicked.connect(self.open)
        window.tools.addWidget(self.button)
        self._refresh()

    def _refresh(self):
        installed = self.provisioner.installed_profiles()
        self.button.setText('More caption models' if installed else 'Set up captions')
        self.button.setVisible(len(installed) < len(self.provisioner.lock['profiles']))

    def open(self):
        dialog = CaptionSetupDialog(self.provisioner, self.window)
        restart = dialog.exec() == QDialog.DialogCode.Accepted
        self._refresh()
        if restart and self.window.close():
            QProcess.startDetached(sys.executable, sys.argv[1:])
        elif restart:
            self.window.message.setText('Finish the open edit, then restart Clipline to use captions.')
