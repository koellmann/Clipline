"""Choose a range of a long recording or Twitch VOD and turn it into a Moment source."""
from __future__ import annotations

from pathlib import Path
import re
import threading
import uuid

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QHBoxLayout, QLabel, QLineEdit, QListWidget, QPushButton,
    QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from native.services import twitch_api
from native.services.vod_slicer import (
    DEFAULT_HANDLE_US, MIX_ALL_TRACKS, SliceError, clamp_slice_window, format_duration,
    inspect_recording, marker_window, remove_unfinished, slice_local_recording, slice_vod_range,
)


_HMS_RE = re.compile(r'^(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:\.(\d+))?$')
RECORDING_TAB, VOD_TAB = 0, 1


def parse_timecode_us(text: str) -> int:
    """Parse 'HH:MM:SS', 'MM:SS', or plain seconds into microseconds."""
    cleaned = text.strip()
    if not cleaned:
        raise ValueError('Enter a time, for example 00:12:30.')
    match = _HMS_RE.fullmatch(cleaned)
    if match:
        h = int(match.group(1) or 0)
        m = int(match.group(2))
        s = int(match.group(3))
        frac = match.group(4) or ''
        micros = int((frac + '000000')[:6])
        return ((h * 3600) + (m * 60) + s) * 1_000_000 + micros
    try:
        seconds = float(cleaned)
    except ValueError:
        raise ValueError('Enter a time as hours:minutes:seconds, for example 00:12:30.') from None
    if not 0 <= seconds < 1_000_000:
        raise ValueError('Enter a time as hours:minutes:seconds, for example 00:12:30.')
    return int(round(seconds * 1_000_000))


def format_timecode_us(us: int) -> str:
    total_s = max(0, us // 1_000_000)
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    return f'{h:02d}:{m:02d}:{s:02d}'


def _plain(text=''):
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setWordWrap(True)
    return widget


class VodSliceDialog(QDialog):
    """Twitch requests and file inspection run on the shared runner, never on the GUI thread."""

    def __init__(self, slices_dir: Path, runner, parent=None, *, inspection=None):
        super().__init__(parent)
        self.slices_dir = Path(slices_dir)
        self.runner = runner
        self.result_plan: dict | None = None
        self.busy = False
        self._vods = []
        self._markers = []
        self._inspection = None

        self.setWindowTitle('Add recording or VOD')
        self.resize(720, 600)

        root = QVBoxLayout(self)
        self.tabs = QTabWidget()
        self.tabs.currentChanged.connect(self._summarize)
        root.addWidget(self.tabs, 1)

        recording_tab = QWidget()
        recording_layout = QVBoxLayout(recording_tab)
        pick_bar = QHBoxLayout()
        self.obs_path_edit = QLineEdit()
        self.obs_path_edit.setReadOnly(True)
        self.obs_path_edit.setAccessibleName('Chosen recording')
        self.obs_pick_btn = QPushButton('Choose recording…')
        self.obs_pick_btn.clicked.connect(self._pick_local_recording)
        pick_bar.addWidget(self.obs_path_edit, 1)
        pick_bar.addWidget(self.obs_pick_btn)
        recording_layout.addLayout(pick_bar)
        self.obs_info = _plain('Choose a recording of any length. Only the range you pick is converted.')
        recording_layout.addWidget(self.obs_info)
        recording_form = QFormLayout()
        self.obs_start = QLineEdit('00:00:00')
        self.obs_end = QLineEdit('00:00:30')
        self.obs_handle = self._handle_spin()
        self.obs_speech_track = QComboBox()
        self.obs_speech_track.setAccessibleName('Audio track')
        recording_form.addRow('&Start', self.obs_start)
        recording_form.addRow('&End', self.obs_end)
        recording_form.addRow('E&xtra time', self.obs_handle)
        recording_form.addRow('&Audio track', self.obs_speech_track)
        recording_layout.addLayout(recording_form)
        recording_layout.addStretch()
        self.tabs.addTab(recording_tab, 'Recording on this computer')

        vod_tab = QWidget()
        vod_layout = QVBoxLayout(vod_tab)
        vod_bar = QHBoxLayout()
        self.load_vods_btn = QPushButton('Load my VODs')
        self.load_vods_btn.clicked.connect(self._load_vods)
        vod_bar.addWidget(self.load_vods_btn)
        vod_bar.addStretch()
        vod_layout.addLayout(vod_bar)
        self.vod_list = QListWidget()
        self.vod_list.setAccessibleName('Twitch VODs')
        self.vod_list.currentRowChanged.connect(self._on_vod_selected)
        vod_layout.addWidget(self.vod_list, 1)
        vod_layout.addWidget(_plain('Stream markers. Select one to fill the range around it.'))
        self.marker_list = QListWidget()
        self.marker_list.setAccessibleName('Stream markers')
        self.marker_list.setMaximumHeight(120)
        self.marker_list.currentRowChanged.connect(self._on_marker_selected)
        vod_layout.addWidget(self.marker_list)
        vod_form = QFormLayout()
        self.vod_start = QLineEdit('00:00:00')
        self.vod_end = QLineEdit('00:00:30')
        self.vod_handle = self._handle_spin()
        vod_form.addRow('&Start', self.vod_start)
        vod_form.addRow('&End', self.vod_end)
        vod_form.addRow('E&xtra time', self.vod_handle)
        vod_layout.addLayout(vod_form)
        self.tabs.addTab(vod_tab, 'Twitch VOD')

        self.summary = _plain()
        self.summary.setAccessibleName('Chosen range')
        root.addWidget(self.summary)
        self.status_label = _plain()
        root.addWidget(self.status_label)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        self.ok_button = self.buttons.button(QDialogButtonBox.StandardButton.Ok)
        self.ok_button.setText('Convert range')
        self.buttons.accepted.connect(self._confirm)
        self.buttons.rejected.connect(self.reject)
        root.addWidget(self.buttons)
        for field in (self.obs_start, self.obs_end, self.vod_start, self.vod_end):
            field.textChanged.connect(self._summarize)
        for spin in (self.obs_handle, self.vod_handle):
            spin.valueChanged.connect(self._summarize)
        if inspection is not None:
            self._recording_inspected(inspection)
        self._summarize()

    @staticmethod
    def _handle_spin():
        spin = QSpinBox()
        spin.setRange(0, 30)
        spin.setValue(DEFAULT_HANDLE_US // 1_000_000)
        spin.setSuffix(' s before and after')
        return spin

    def _background(self, operation, finished, message):
        if self.busy:
            return
        self.busy = True
        self.status_label.setText(message)
        self._summarize()

        def settle(callback, value):
            self.busy = False
            self.status_label.setText('')
            callback(value)
            self._summarize()
        try:
            self.runner.run(operation, on_finished=lambda value: settle(finished, value),
                            on_error=lambda error: settle(self.status_label.setText, error.split(': ', 1)[-1]))
        except Exception as exc:
            settle(self.status_label.setText, str(exc))

    def _pick_local_recording(self):
        chosen, _ = QFileDialog.getOpenFileName(
            self, 'Choose recording', '', 'Videos (*.mkv *.mp4 *.mov *.webm);;All files (*.*)')
        if chosen:
            self._background(lambda job: inspect_recording(chosen), self._recording_inspected, 'Reading the recording…')

    def _recording_inspected(self, inspection):
        self._inspection = inspection
        summary = inspection.summary
        self.obs_path_edit.setText(str(inspection.path))
        self.obs_info.setText(
            f'{format_timecode_us(summary.duration_us)} long · {summary.width} × {summary.height} · '
            f'{len(summary.audio_streams)} audio track{"" if len(summary.audio_streams) == 1 else "s"}')
        self.obs_speech_track.clear()
        for stream in summary.audio_streams:
            name = stream.title or f'Track {stream.audio_ordinal + 1}'
            self.obs_speech_track.addItem(f'{stream.audio_ordinal + 1}: {name}', stream.audio_ordinal)
        if len(summary.audio_streams) > 1:
            self.obs_speech_track.addItem('All tracks mixed', MIX_ALL_TRACKS)
            self.obs_speech_track.setCurrentIndex(inspection.speech_track_guess)
        self.obs_speech_track.setEnabled(len(summary.audio_streams) > 1)
        self.obs_start.setText('00:00:00')
        self.obs_end.setText(format_timecode_us(min(summary.duration_us, 30_000_000)))
        self.tabs.setCurrentIndex(RECORDING_TAB)

    def _load_vods(self):
        def load(job):
            user = twitch_api.current_user()
            return twitch_api.vods_page(user['id'], first=25).items

        def loaded(vods):
            self._vods = list(vods)
            self.vod_list.clear()
            for vod in self._vods:
                self.vod_list.addItem(f'{vod.title or "Untitled stream"} · {vod.created_at[:10]} · {format_timecode_us(vod.duration_us)}')
            if not self._vods:
                self.status_label.setText('Twitch has no saved VODs for this channel. Check that VOD storage is on in your Twitch settings.')
        self._background(load, loaded, 'Loading your VODs…')

    def _on_vod_selected(self, row: int):
        self.marker_list.clear()
        self._markers = []
        if not 0 <= row < len(self._vods):
            return
        vod = self._vods[row]

        def loaded(markers):
            if self.vod_list.currentRow() != row:
                return
            self._markers = list(markers)
            for marker in self._markers:
                self.marker_list.addItem(f'{format_timecode_us(marker.position_us)} · {marker.description or "Marker"}')
        self._background(lambda job: twitch_api.vod_markers(vod.id), loaded, 'Loading stream markers…')

    def _on_marker_selected(self, row: int):
        vod_row = self.vod_list.currentRow()
        if not 0 <= row < len(self._markers) or not 0 <= vod_row < len(self._vods):
            return
        try:
            start, end = marker_window(self._markers[row].position_us, self._vods[vod_row].duration_us)
        except SliceError as refusal:
            self.status_label.setText(str(refusal))
            return
        self.vod_start.setText(format_timecode_us(start))
        self.vod_end.setText(format_timecode_us(end))

    def _plan(self):
        """The current choice, or a ValueError/SliceError that says what is missing in plain words."""
        if self.tabs.currentIndex() == VOD_TAB:
            row = self.vod_list.currentRow()
            if not 0 <= row < len(self._vods):
                raise ValueError('Load your VODs and select one.')
            vod = self._vods[row]
            start_us, end_us = parse_timecode_us(self.vod_start.text()), parse_timecode_us(self.vod_end.text())
            handle_us = self.vod_handle.value() * 1_000_000
            actual = clamp_slice_window(start_us, end_us, vod.duration_us, pre_handle_us=handle_us, post_handle_us=handle_us)
            marker_row = self.marker_list.currentRow()
            return {'kind': 'vod', 'vod': vod, 'output': self.slices_dir / f'vod_{vod.id}_{uuid.uuid4().hex[:8]}.mp4',
                    'start_us': start_us, 'end_us': end_us, 'handle_us': handle_us, 'actual': actual,
                    'marker_id': self._markers[marker_row].id if 0 <= marker_row < len(self._markers) else None}
        if self._inspection is None:
            raise ValueError('Choose a recording.')
        start_us, end_us = parse_timecode_us(self.obs_start.text()), parse_timecode_us(self.obs_end.text())
        handle_us = self.obs_handle.value() * 1_000_000
        actual = clamp_slice_window(start_us, end_us, self._inspection.summary.duration_us,
                                    pre_handle_us=handle_us, post_handle_us=handle_us)
        return {'kind': 'recording', 'path': self._inspection.path,
                'output': self.slices_dir / f'recording_{uuid.uuid4().hex[:12]}.mp4',
                'start_us': start_us, 'end_us': end_us, 'handle_us': handle_us, 'actual': actual,
                'speech_ordinal': self.obs_speech_track.currentData()}

    def _summarize(self, *_):
        try:
            start, end = self._plan()['actual']
            self.summary.setText(f'The Moment source will run from {format_timecode_us(start)} to {format_timecode_us(end)} '
                                 f'({format_duration(end - start)}).')
            valid = True
        except (ValueError, SliceError) as reason:
            self.summary.setText(str(reason))
            valid = False
        self.ok_button.setEnabled(valid and not self.busy)
        for widget in (self.obs_pick_btn, self.load_vods_btn, self.vod_list):
            widget.setEnabled(not self.busy)

    def _confirm(self):
        try:
            self.result_plan = self._plan()
        except (ValueError, SliceError) as reason:
            self.summary.setText(str(reason))
            return
        self.accept()

    def reject(self):
        if not self.busy:
            super().reject()


class VodSliceBinding:
    """Library entry point: recording or VOD range -> converted shared file -> Prepare Moment."""

    def __init__(self, window):
        self.window = window
        self.active = False
        self.dialog = None
        remove_unfinished(window.library.directory / 'slices')
        self.button = QPushButton('Add recording or VOD…')
        self.button.clicked.connect(lambda: self.open())
        window.tools.addWidget(self.button)
        window.moment_preparation_binding.slice_binding = self
        self._gate_changed()

    def _gate_changed(self):
        self.button.setEnabled(not self.active and self.dialog is None and self.window.action_allowed(self))

    def open(self, inspection=None):
        if self.active or self.dialog is not None or not self.window.action_allowed(self):
            return
        self.dialog = VodSliceDialog(self.window.library.directory / 'slices', self.window.runner, self.window,
                                     inspection=inspection)
        self.dialog.finished.connect(self._chosen)
        self._gate_changed()
        self.dialog.open()

    def _chosen(self, _result):
        dialog, self.dialog = self.dialog, None
        plan = dialog.result_plan
        dialog.deleteLater()
        if plan is None or not self.window.acquire_action(self):
            self._gate_changed()
            return
        self.active = True
        cancel = self.window._cancel = threading.Event()
        service = self.window.moment_preparation_binding.service
        self.window.message.setText('Converting the chosen range. A long range takes a few minutes…')
        self.window._controls()
        self._gate_changed()

        def operation(_job):
            try:
                if plan['kind'] == 'vod':
                    sliced = slice_vod_range(
                        plan['vod'], plan['output'], start_us=plan['start_us'], end_us=plan['end_us'],
                        pre_handle_us=plan['handle_us'], post_handle_us=plan['handle_us'],
                        marker_id=plan['marker_id'], cancel=cancel, python_exe=service.python)
                else:
                    sliced = slice_local_recording(
                        plan['path'], plan['output'], start_us=plan['start_us'], end_us=plan['end_us'],
                        pre_handle_us=plan['handle_us'], post_handle_us=plan['handle_us'],
                        speech_audio_ordinal=plan['speech_ordinal'], cancel=cancel)
            except SliceError as refusal:
                return refusal
            return service.add_slice(sliced)

        try:
            self.window.runner.run(operation, on_finished=self._converted,
                                   on_error=lambda error: self._converted(SliceError(error)))
        except Exception as exc:
            self._converted(SliceError(str(exc)))

    def _converted(self, result):
        self.active = False
        self.window._cancel = None
        self.window.release_action(self)
        self._gate_changed()
        if isinstance(result, SliceError):
            self.window.message.setText(str(result))
            return
        self.window.message.setText('Range converted and saved in Shared files.')
        self.window.moment_preparation_binding.prepare_asset(result.id)
