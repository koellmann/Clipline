"""The first screen: pick a stream or a video, watch it work, get the clips."""
import json
from pathlib import Path
import re
import time

from PySide6.QtCore import QProcess, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from native.agent import stream_work
from native.agent.store import read_json
from native.services import twitch_pictures
from native.ui import theme
from native.ui.stream_view import STAGES, Card, Feed, Pictures, Stages, Timeline, clock, ffmpeg, stopwatch


COLUMNS = 3
PLAIN = {
    'Starting.': 'Starting.',
    'Creating the Moment.': 'Getting the clip ready.',
    'Opening the editor in the background.': 'Getting the clip ready.',
    'Getting this part of the VOD.': 'Downloading this part of the stream.',
    'Cutting.': 'Cutting the clip.',
    'Exporting.': 'Rendering the clip.',
    'Waiting for another agent job to finish.': 'Waiting for other Clipline work to finish.',
    'Waiting for another render or caption job.': 'Waiting for other Clipline work to finish.',
}


def plain(text):
    """The sentence for the screen, without the parts that name a command."""
    text = re.sub(r'Transcribing part (\d+) of (\d+)\.', r'Listening to what is said, \1 of \2.', text)
    for technical, words in PLAIN.items():
        text = text.replace(technical, words)
    return re.sub(r'\s*[^.`]*(`[^`]*`[^.`]*)+\.?', '', text).strip()


def length(seconds):
    hours, minutes = divmod(round(seconds / 60), 60)
    return f'{hours} h {minutes} min' if hours else f'{minutes} min'


def number_of(count, thing):
    return f'{count} {thing}{"" if count == 1 else "s"}'


class StartScreen(QWidget):
    def __init__(self, workspace, *, open_library, edit_moment, parent=None):
        super().__init__(parent)
        self.setObjectName('stage')
        self.workspace = Path(workspace)
        self.edit_moment = edit_moment
        self.pictures = Pictures(self)
        self.streams = None
        self.streams_problem = ''
        self.stream_pictures, self.sheets, self.twitch_clips, self.runs = {}, {}, None, {}
        self.at_home = False
        self.timeline = None
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._poll)

        page = QVBoxLayout(self)
        page.setContentsMargins(24, 16, 24, 16)
        page.setSpacing(0)
        top = QHBoxLayout()
        top.addStretch()
        top.addWidget(self._quiet('Library', open_library))
        page.addLayout(top)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.verticalScrollBar().setStyleSheet(
            'QScrollBar { background: transparent; width: 8px; }'
            f'QScrollBar::handle {{ background: {theme.BORDER}; border-radius: 4px; min-height: 40px; }}'
            'QScrollBar::add-line, QScrollBar::sub-line { height: 0; }'
            'QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }')
        inside = QWidget()
        inside.setObjectName('stage')
        scroll.setWidget(inside)
        page.addWidget(scroll, 1)
        middle = QHBoxLayout(inside)
        middle.setContentsMargins(12, 0, 12, 0)
        middle.addStretch(1)
        self.column = QWidget()
        self.column.setMaximumWidth(880)
        self.body = QVBoxLayout(self.column)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(12)
        middle.addWidget(self.column, 1000)
        middle.addStretch(1)

        plan = stream_work.read(self.workspace)
        if plan and not plan.get('seen'):
            self._work()
        else:
            self.home()

    def _button(self, text, action, *, primary=False):
        button = QPushButton(text)
        button.setProperty('primary', primary)
        button.clicked.connect(lambda checked=False: action())
        if primary:
            button.setStyleSheet('font-size: 20px; padding: 16px 24px;')
        return button

    def _quiet(self, text, action):
        button = self._button(text, action)
        button.setStyleSheet(
            f'QPushButton {{ background: transparent; border-color: transparent; color: {theme.INK}; }}'
            f'QPushButton:hover, QPushButton:focus {{ color: {theme.INK_BRIGHT}; border-color: {theme.BORDER}; }}')
        return button

    def _label(self, text, *, size=16, color=theme.INK):
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        label.setStyleSheet(f'font-size: {size}px; color: {color};')
        return label

    def _row(self, *widgets):
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        for widget in widgets:
            layout.addWidget(widget)
        layout.addStretch()
        return row

    def _grid(self, cards):
        """Rows of three. An empty place keeps its width, so that all cards have one size."""
        grid = QWidget()
        layout = QGridLayout(grid)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setHorizontalSpacing(16)
        layout.setVerticalSpacing(12)
        for column in range(COLUMNS):
            layout.setColumnStretch(column, 1)
        for number, card in enumerate(cards):
            layout.addWidget(card, number // COLUMNS, number % COLUMNS)
        return grid

    def _show(self, title, *widgets, width=880):
        self.at_home = False
        self.timeline = None
        self.timer.stop()
        self.column.setMaximumWidth(width)
        while self.body.count():
            old = self.body.takeAt(0).widget()
            if old is not None:
                old.hide()
                old.deleteLater()
        self.body.addStretch(2)
        self.body.addWidget(self._label(title, size=30, color=theme.INK_BRIGHT))
        for widget in widgets:
            self.body.addWidget(widget)
        self.body.addStretch(3)

    def _ask(self, arguments, done, failed):
        """Run one agent command without blocking the window."""
        process = QProcess(self)

        def ended(*_):
            process.deleteLater()
            try:
                value = json.loads(bytes(process.readAllStandardOutput()).decode('utf8'))
            except ValueError:
                value = {'error': {'message': 'Clipline could not do this. Try again.'}}
            if value.get('error') and 'job' not in value:
                failed(value['error'])
            else:
                done(value)

        def not_started(error):
            if error == QProcess.ProcessError.FailedToStart:
                process.deleteLater()
                failed({'message': 'A part of Clipline is missing. Install Clipline again.'})

        process.finished.connect(ended)
        process.errorOccurred.connect(not_started)
        program, *rest = stream_work.agent_program()
        process.start(program, [*rest, '--workspace', str(self.workspace), *arguments])

    def _read(self, command, done):
        """Pictures are a bonus: without them the screen works the same."""
        process = QProcess(self)

        def ended(*_):
            process.deleteLater()
            try:
                value = json.loads(bytes(process.readAllStandardOutput()).decode('utf8'))
            except ValueError:
                return
            done(value)

        process.finished.connect(ended)
        process.start(command[0], command[1:])

    def home(self):
        width = 560
        if self.streams:
            last = self.streams[0]
            show = [self._stream_card(last), self._button('Get clips from my last stream', lambda: self.choose(last), primary=True)]
        elif self.streams is None and not self.streams_problem:
            start = self._button('Get clips from my last stream', lambda: None, primary=True)
            start.setEnabled(False)
            show = [Card(self.pictures, {'title': 'Looking for your last stream…'}, click=False), start]
        else:
            show = [self._label(self.streams_problem or 'Twitch has no saved streams for your channel.', color=theme.INK_MUTED),
                    self._button('Look for my last stream again', self._find_streams, primary=True)]
        others = [self._quiet('Choose a video file…', self._choose_file)]
        if self.streams and len(self.streams) > 1:
            others.insert(0, self._quiet('Pick another stream', self.pick))
        if self._last_parts():
            others.append(self._quiet('My last clips', self._last_clips))
        self._show('Turn a stream into clips', *show, self._row(*others), width=width)
        self.at_home = True
        if self.streams is None and not self.streams_problem:
            self._find_streams()

    def _stream_card(self, stream):
        card = Card(self.pictures, {'title': stream['title'], 'length': length(stream['duration']),
                                    'picture': self.stream_pictures.get(stream['vod'])})
        card.clicked.connect(lambda: self.choose(stream))
        card.vod = stream['vod']
        return card

    def _find_streams(self):
        if self.streams_problem or self.streams == []:
            self.streams, self.streams_problem = None, ''
            self.home()
            return

        def done(value):
            self.streams = value['vods']
            if self.at_home:
                self.home()
            self._read(twitch_pictures.command('streams', value['channel']), pictures)
            self._ask(['clips', '--period', 'month', '--with-vod', '--count', '100'], clips, lambda error: None)

        def pictures(value):
            self.stream_pictures = value
            for card in self.column.findChildren(Card):
                if getattr(card, 'vod', None) in value:
                    card.change({**card.value, 'picture': value[card.vod]})

        def clips(value):
            self.twitch_clips = value['clips']
            if self.timeline is not None and self.timeline.window_of:
                self._mark(self.timeline)

        def failed(error):
            self.streams_problem = (
                'Clipline does not know your Twitch channel yet. Connect Twitch in the Library, or choose a video file.'
                if error.get('code') == 'NO_CHANNEL' else plain(error['message']))
            if self.at_home:
                self.home()

        self._ask(['vods'], done, failed)

    def pick(self):
        self._show('Pick a stream', self._grid([self._stream_card(stream) for stream in self.streams]),
                   self._row(self._quiet('Back', self.home)))

    def _timeline(self, duration, vod, *, window=None, video=None):
        timeline = Timeline(self.pictures, duration, window=window)
        timeline.vod, timeline.video = vod, video
        if vod in self.sheets:
            timeline.sheets = self.sheets[vod]
        elif vod:
            def came(value):
                self.sheets[vod] = value
                if self.timeline is not None and self.timeline.vod == vod:
                    self.timeline.sheets = value
                    self.timeline.update()
            self._read(twitch_pictures.command('frames', vod), came)
        return timeline

    def _mark(self, timeline):
        timeline.markers = [{'at': clip['vod_start'], 'title': clip['title']}
                            for clip in self.twitch_clips or [] if clip['vod'] == timeline.vod]
        timeline.update()
        timeline.picked.emit(timeline.at)

    def choose(self, stream):
        duration = int(stream['duration'])
        whole = duration <= stream_work.PART_SECONDS
        timeline = self._timeline(duration, stream['vod'],
                                  window=None if whole else lambda at: stream_work.around(at, duration))
        line = self._label('', color=theme.INK_MUTED)
        start = self._button('Start from the beginning', lambda: begin(), primary=True)

        def picked(at):
            if whole:
                line.setText(f'Clipline looks at all {length(duration)}.')
            elif at is None:
                start.setText('Start from the beginning')
                line.setText(f'Clipline goes through all {length(duration)}, or click a place to do only 30 minutes there.'
                             + (' The dots are your Twitch clips.' if timeline.markers else ''))
            else:
                first, last = stream_work.around(at, duration)
                start.setText(f'Start at {clock(first)}')
                line.setText(f'Only {clock(first)} to {clock(last)}. Click it again for the whole stream.')

        def begin():
            parts = stream_work.split(duration) if timeline.at is None else [stream_work.around(timeline.at, duration)]
            self._begin(stream_work.new_plan(stream['title'], parts, vod=stream['vod'], duration=duration))

        timeline.picked.connect(picked)
        actions = [start]
        if len(self.streams) > 1:
            actions.append(self._quiet('Pick another stream', self.pick))
        self._show(stream['title'], timeline, line, self._row(*actions, self._quiet('Back', self.home)))
        self.timeline = timeline
        self._mark(timeline)

    def _choose_file(self):
        path, _ = QFileDialog.getOpenFileName(
            self, 'Choose a video', '', 'Videos (*.mp4 *.mkv *.mov *.webm *.flv *.ts *.avi *.m4v);;All files (*)')
        if path:
            self.start_file(path)

    def start_file(self, path):
        probe = QProcess(self)

        def ended(*_):
            probe.deleteLater()
            found = re.search(r'Duration: (\d+):(\d+):(\d+)', bytes(probe.readAllStandardError()).decode('utf8', 'replace'))
            duration = int(found[1]) * 3600 + int(found[2]) * 60 + int(found[3]) if found else 0
            self._begin(stream_work.new_plan(Path(path).stem, [(0, duration)], path=path, duration=duration))

        self._show('Making your clips', self._label('Starting…', color=theme.INK_MUTED))
        probe.finished.connect(ended)
        probe.errorOccurred.connect(ended)
        probe.start(ffmpeg() or 'ffmpeg', ['-hide_banner', '-i', path])

    def _begin(self, plan):
        stream_work.begin(self.workspace, plan)
        self._work()

    def _run(self, name):
        path = self.workspace / 'agent' / 'runs' / name / 'run.json'
        try:
            changed = path.stat().st_mtime_ns
        except FileNotFoundError:
            return None
        if self.runs.get(name, (None,))[0] != changed:
            self.runs[name] = changed, read_json(path)
        return self.runs[name][1]

    def _clips(self, part, *, vod=None, now=None):
        """What the run file of this part says about each clip."""
        run = part['run'] and self._run(part['run'])
        rows = []
        for clip in run['clips'] if run else []:
            decision, steps = clip['decision'], {name: step['value'] for name, step in clip['steps'].items()}
            if decision['dropped']:
                continue
            row = {'id': (part['run'], clip['number']), 'title': decision['title'], 'at': part['offset'] + decision['start'],
                   'until': part['offset'] + decision['end'], 'sheets': self.sheets.get(vod), 'state': 'waiting',
                   'line': 'Waiting' if now else 'Not made yet', 'moment': steps['create']['moment'] if 'create' in steps else None}
            files = steps['export']['items'][0]['files'] if 'export' in steps else {}
            if clip['problem']:
                row.update(state='problem', line='Not finished. ' + plain(clip['problem']['message']))
            elif 'check' in steps:
                note = next(filter(None, map(plain, clip.get('notes') or [])), '')
                row.update(state='ready', line=note or 'Ready', video=files.get('landscape') or next(iter(files.values())),
                           play=files.get('portrait') or next(iter(files.values())))
            elif now and now.get('clip') == len(rows) + 1:
                row.update(state='working', line=dict(STAGES)[now['stage']])
            if 'edit' in steps and row['state'] != 'ready':
                row['words'] = [word['text'] for word in steps['edit']['edit']['captions'] or []]
            rows.append(row)
        return rows

    def _work(self):
        plan = stream_work.read(self.workspace)
        self.about = self._label('', color=theme.INK_MUTED)
        self.stages, self.step, self.feed = Stages(), self._label('', size=20, color=theme.INK_BRIGHT), Feed()
        self.cards, self.card_row = {}, QWidget()
        row = QHBoxLayout(self.card_row)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(16)
        self.stop = self._quiet('Cancel', self._cancel)
        timeline = self._work_timeline(plan)
        self._show('Making your clips', self.about, *([timeline] if timeline else []), self.stages, self.step, self.card_row,
                   self.feed, self._row(self.stop))
        self.timeline = timeline
        self.timer.start()
        self._poll()

    def _work_timeline(self, plan):
        return self._timeline(plan['duration'], plan.get('vod'), video=plan.get('path')) if plan['duration'] else None

    def _paint_work(self, timeline, plan, state):
        now = plan['now'] if state == 'active' else None
        timeline.parts = [{'start': part['start'], 'end': part['end'], 'state': 'done' if part['done'] else
                           state if number == plan['current'] else 'waiting'} for number, part in enumerate(plan['parts'])]
        timeline.moments = [clip for number, part in enumerate(plan['parts'])
                            for clip in self._clips(part, now=now if number == plan['current'] else None)]
        timeline.examined = now['done'] / now['total'] if now and now.get('total') else 0
        timeline.live(state == 'active')

    def _poll(self):
        plan = stream_work.read(self.workspace)
        if plan['state'] == 'completed':
            self._finished(plan)
            return
        if plan['state'] != 'running':
            self._stopped(plan)
            return
        now, part = plan['now'], plan['parts'][plan['current']]
        ready = sum(clip['state'] == 'ready' for each in plan['parts'] for clip in self._clips(each))
        facts = [plan['title'], stopwatch(plan['spent'] + time.time() - plan['started'])]
        if ready:
            facts.append(f'{number_of(ready, "clip")} ready')
        self.about.setText(' · '.join(facts))
        if self.timeline is not None:
            self._paint_work(self.timeline, plan, 'active')
        self.stages.change(now['stage'], download=bool(plan.get('vod')))
        where = f'{clock(part["start"])} to {clock(part["end"])}' if len(plan['parts']) > 1 else ''
        if now.get('clip'):
            where = f'Clip {now["clip"]} of {now["clips"]}'
        step = 'Stopping…' if not self.stop.isEnabled() else plain(now['text']).rstrip('.')
        self.step.setText(' · '.join(filter(None, (where, step, stopwatch(time.time() - now['at'])))))
        with_clips = [each for each in plan['parts'][:plan['current'] + 1] if each['run']]
        clips = self._clips(with_clips[-1], vod=plan.get('vod'), now=now if with_clips[-1] is part else None) if with_clips else []
        first = max(0, min((now.get('clip') or 1) - 2, len(clips) - COLUMNS))
        self._show_cards(clips[first:first + COLUMNS])
        self.feed.change([{**row, 'text': (f'Clip {row["clip"]}: ' if row.get('clip') else '') + plain(row['text'])}
                          for row in plan['feed']])

    def _show_cards(self, clips):
        row = self.card_row.layout()
        if list(self.cards) != [clip['id'] for clip in clips]:
            while row.count():
                old = row.takeAt(0).widget()
                if old is not None:
                    old.hide()
                    old.deleteLater()
            self.cards = {clip['id']: Card(self.pictures, clip, click=False) for clip in clips}
            for card in self.cards.values():
                row.addWidget(card, 1)
            if clips and len(clips) < COLUMNS:
                row.addStretch(COLUMNS - len(clips))
        for clip in clips:
            if self.cards[clip['id']].value != clip:
                self.cards[clip['id']].change(clip)
        self.card_row.setVisible(bool(clips))

    def _cancel(self):
        stream_work.cancel(self.workspace)
        self.stop.setEnabled(False)
        self._poll()

    def _stopped(self, plan):
        now, part, error = plan['now'], plan['parts'][plan['current']], plan['error'] or {}
        nothing = error.get('code') == 'NOTHING_FOUND'
        cancelled = plan['state'] == 'cancelled'
        reason = 'You stopped it.' if cancelled else plain(
            error.get('message') or '') or 'The work ended before it was finished.'
        detail = ''
        if error.get('code') == 'NO_CLIP_FINISHED':
            run = self._run(str(error.get('detail'))) or {'clips': []}
            detail = next((plain(clip['problem'].get('detail') or '') for clip in run['clips'] if clip['problem']), '')
        stages = Stages()
        stages.change(now['stage'], failed=not cancelled, download=bool(plan.get('vod')))
        stages.live(False)
        timeline = self._work_timeline(plan)
        place = dict(STAGES)[now['stage']]
        if len(plan['parts']) > 1:
            place += f', {clock(part["start"])} to {clock(part["end"])}'

        def over():
            stream_work.leave(self.workspace, plan)
            self.home()

        if nothing:
            actions = [self._button('Start over', over, primary=True)]
        else:
            actions = [self._button('Continue' if cancelled else 'Try again', lambda: self._begin(plan), primary=True),
                       self._quiet('Start over', over)]
        ready = sum(clip['state'] == 'ready' for each in plan['parts'] for clip in self._clips(each))
        if ready:
            actions.append(self._quiet(f'See {number_of(ready, "finished clip")}', lambda: self._finished(plan)))
        self._show(
            'No clips this time' if nothing else 'Stopped' if cancelled else 'This did not work',
            self._label(plan['title'], color=theme.INK_MUTED), *([timeline] if timeline else []),
            *([] if nothing else [stages, self._label(f'It stopped at: {place}.', color=theme.INK_MUTED)]),
            self._label(reason, size=20, color=theme.INK_BRIGHT if cancelled or nothing else theme.ERROR),
            *([self._label(detail, color=theme.INK_MUTED)] if detail else []),
            *([] if nothing else [self._label('Everything that is done stays done.', color=theme.INK_MUTED)]),
            self._row(*actions))
        self.timeline = timeline
        if timeline:
            self._paint_work(timeline, plan, 'done' if nothing else 'stopped' if cancelled else 'failed')

    def _finished(self, plan):
        if plan['state'] == 'completed':
            stream_work.leave(self.workspace, plan)
        self.clips([clip for part in plan['parts'] for clip in self._clips(part, vod=plan.get('vod'))])

    def _last_parts(self):
        plan = stream_work.read(self.workspace)
        parts = [part for part in plan['parts'] if part['run'] and self._clips(part)] if plan else []
        if parts:
            return parts
        runs = sorted((self.workspace / 'agent' / 'runs').glob('run-*/run.json'),
                      key=lambda path: path.stat().st_mtime, reverse=True)
        return next(([{'run': path.parent.name, 'offset': 0}] for path in runs if self._run(path.parent.name)['clips']), [])

    def _last_clips(self):
        self.clips([clip for part in self._last_parts() for clip in self._clips(part)])

    def clips(self, clips):
        cells, folder = [], None
        for clip in clips:
            video = clip.get('play')
            card = Card(self.pictures, clip, click=bool(video))
            if video:
                folder = folder or Path(video).parent
                card.clicked.connect(lambda path=video: QDesktopServices.openUrl(QUrl.fromLocalFile(path)))
            cell = QWidget()
            layout = QVBoxLayout(cell)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(4)
            layout.addWidget(card)
            actions = []
            if video:
                actions.append(self._button('Play', card.clicked.emit))
            if clip['moment']:
                actions.append(self._quiet('Edit', lambda moment=clip['moment']: self.edit_moment(moment)))
            layout.addWidget(self._row(*actions))
            layout.addStretch()
            cells.append(cell)
        last = [self._button('Get more clips', self.home, primary=True)]
        if folder:
            last.append(self._quiet('Open folder', lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))))
        self._show('Your clips', self._grid(cells), self._row(*last))
