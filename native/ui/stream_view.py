"""The painted parts of the start screen: the timeline of a stream, pictures, stages and the activity feed."""
import json
import shutil
import time

from PySide6.QtCore import QElapsedTimer, QObject, QPointF, QProcess, QRect, QRectF, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import QSizePolicy, QWidget

from native.services import packaged_runtime
from native.ui import theme

STAGES = (('download', 'Download'), ('find', 'Find moments'), ('edit', 'Cut and caption'), ('render', 'Render'))


def clock(seconds):
    minutes = int(seconds) // 60
    return f'{minutes // 60}:{minutes % 60:02}'


def stopwatch(seconds):
    minutes, seconds = divmod(int(max(0, seconds)), 60)
    return f'{minutes // 60}:{minutes % 60:02}:{seconds:02}' if minutes >= 60 else f'{minutes}:{seconds:02}'


def ffmpeg():
    root = packaged_runtime.package_root()
    if root is None:
        return shutil.which('ffmpeg')
    return str(root / json.loads((root / packaged_runtime.PACKAGE_MANIFEST).read_text(encoding='utf8'))['layout']['ffmpeg'])


class Pictures(QObject):
    """Pictures by address. The first question for one starts its loading; ``changed`` says that one came in."""
    changed = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self.known, self.waiting, self.reader = {}, [], None
        self.network = QNetworkAccessManager(self)

    def of(self, url):
        if url and url not in self.known:
            self.known[url] = None
            request = QNetworkRequest(QUrl(url))
            request.setTransferTimeout(30_000)
            reply = self.network.get(request)
            reply.finished.connect(lambda: self._came(url, reply))
        return self.known.get(url)

    def _came(self, url, reply):
        if reply.error() == QNetworkReply.NetworkError.NoError:
            self._keep(url, bytes(reply.readAll()))
        reply.deleteLater()

    def _keep(self, key, data):
        picture = QPixmap()
        if picture.loadFromData(data):
            self.known[key] = picture
            self.changed.emit()

    def of_video(self, path, at):
        key = (path, at)
        if key not in self.known:
            self.known[key] = None
            self.waiting.append(key)
            self._read_next()
        return self.known[key]

    def _read_next(self):
        program = ffmpeg()
        if self.reader is not None or not self.waiting or program is None:
            return
        key = self.waiting.pop(0)
        self.reader = QProcess(self)

        def ended(*_):
            data = bytes(self.reader.readAllStandardOutput())
            self.reader.deleteLater()
            self.reader = None
            self._keep(key, data)
            self._read_next()

        self.reader.finished.connect(ended)
        self.reader.start(program, ['-v', 'error', '-threads', '2', '-ss', str(key[1]), '-i', key[0], '-frames:v', '1',
                                    '-vf', 'scale=480:-2', '-c:v', 'mjpeg', '-f', 'image2pipe', '-'])


def frame_at(pictures, sheets, seconds):
    """(picture, the part of it) of the frame Twitch keeps for this moment of the stream."""
    number = min(sheets['count'] - 1, int(seconds / sheets['interval']))
    sheet, place = divmod(number, sheets['rows'] * sheets['cols'])
    picture = pictures.of(sheets['images'][sheet])
    row, column = divmod(place, sheets['cols'])
    return picture and (picture, QRect(column * sheets['width'], row * sheets['height'], sheets['width'], sheets['height']))


def cover(painter, target, picture, part=None):
    """Fill ``target`` with the middle of the picture."""
    part = QRectF(part or picture.rect())
    scale = min(part.width() / target.width(), part.height() / target.height())
    width, height = target.width() * scale, target.height() * scale
    painter.drawPixmap(QRectF(target), picture,
                       QRectF(part.center().x() - width / 2, part.center().y() - height / 2, width, height))


def tint(color, alpha):
    value = QColor(color)
    value.setAlphaF(max(0.0, min(1.0, alpha)))
    return value


class Moving(QWidget):
    """A widget that repaints itself while it appears and while ``lively`` is set."""
    APPEAR = 0.7

    def __init__(self, parent=None):
        super().__init__(parent)
        self.lively = False
        self.age = QElapsedTimer()
        self.age.start()
        self.timer = QTimer(self)
        self.timer.setInterval(40)
        self.timer.timeout.connect(self._beat)

    def _beat(self):
        if not self.window().isMinimized():
            self.update()
        if not self.lively and self.seconds() > self.APPEAR + 0.2:
            self.timer.stop()

    def seconds(self):
        return self.age.elapsed() / 1000

    def appeared(self):
        return 1 - (1 - min(1, self.seconds() / self.APPEAR)) ** 3

    def wave(self, period=1.8):
        """0 to 1 and back, without an end."""
        place = self.seconds() / period % 1
        return 1 - abs(2 * place - 1)

    def live(self, lively):
        self.lively = lively
        if lively and self.isVisible():
            self.timer.start()
        self.update()

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()

    def hideEvent(self, event):
        super().hideEvent(event)
        self.timer.stop()

    def painter(self):
        painter = QPainter(self)
        painter.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        return painter

    def write(self, painter, box, text, *, size=13, color=theme.INK_MUTED, bold=False, align=Qt.AlignmentFlag.AlignLeft):
        font = QFont(self.font())
        font.setPixelSize(size)
        font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
        painter.setFont(font)
        painter.setPen(QColor(color))
        text = QFontMetrics(font).elidedText(text, Qt.TextElideMode.ElideRight, int(box.width()))
        painter.drawText(QRectF(box), int(align | Qt.AlignmentFlag.AlignVCenter), text)


class Timeline(Moving):
    """The whole stream from left to right. It is where a part is picked, and where the work shows."""
    picked = Signal(object)
    TOP, STRIP, BOTTOM = 28, 100, 24
    KEY_STEP = 300

    def __init__(self, pictures, duration, *, window=None, parent=None):
        super().__init__(parent)
        self.pictures, self.duration, self.window_of = pictures, duration, window
        self.sheets = self.video = None
        self.markers, self.parts, self.moments = [], [], []
        self.examined = 0
        self.at = self.hover = self.pointed = None
        self.setFixedHeight(self.TOP + self.STRIP + self.BOTTOM)
        self.setAccessibleName('Timeline of the stream')
        if window:
            self.setMouseTracking(True)
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        pictures.changed.connect(self.update)

    def x(self, seconds):
        return self.width() * seconds / self.duration

    def _seconds(self, x):
        return max(0, min(self.duration, self.duration * x / self.width()))

    def _marker(self, position):
        near = [marker for marker in self.markers if abs(self.x(marker['at']) - position.x()) < 8]
        if position.y() > self.TOP + 4 or not near:
            return None
        return min(near, key=lambda marker: abs(self.x(marker['at']) - position.x()))

    def pick(self, at):
        self.at = at
        self.picked.emit(at)
        self.update()

    def mouseMoveEvent(self, event):
        if self.window_of:
            self.pointed, self.hover = self._marker(event.position()), self._seconds(event.position().x())
            self.update()

    def leaveEvent(self, event):
        self.pointed = self.hover = None
        self.update()

    def mousePressEvent(self, event):
        if not self.window_of or event.button() != Qt.MouseButton.LeftButton:
            return
        marker = self._marker(event.position())
        at = marker['at'] if marker else self._seconds(event.position().x())
        if self.at is not None and marker is None:
            start, end = self.window_of(self.at)
            if start <= at < end:
                at = None
        self.pick(at)

    def keyPressEvent(self, event):
        step = {Qt.Key.Key_Left: -self.KEY_STEP, Qt.Key.Key_Right: self.KEY_STEP}.get(event.key())
        if self.window_of and step:
            self.pick(max(0, min(self.duration, (self.at or 0) + step)))
        elif self.window_of and event.key() == Qt.Key.Key_Escape and self.at is not None:
            self.pick(None)
        else:
            super().keyPressEvent(event)

    def _frame(self, seconds):
        if self.sheets:
            return frame_at(self.pictures, self.sheets, seconds)
        if self.video:
            step = max(1, self.duration // 12)
            picture = self.pictures.of_video(self.video, int(seconds // step * step))
            return picture and (picture, None)
        return None

    def _box(self, start, end):
        return QRectF(self.x(start), self.TOP, max(4, self.x(end) - self.x(start)), self.STRIP)

    def _shade(self, painter, start, end, alpha):
        painter.fillRect(self._box(start, end), tint(theme.BG_INK, alpha))

    def _outline(self, painter, box, color, width=2):
        painter.setPen(QPen(QColor(color), width))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(box.adjusted(1, 1, -1, -1), 8, 8)

    def paintEvent(self, event):
        painter = self.painter()
        strip = QRectF(0, self.TOP, self.width(), self.STRIP)
        shown = QRectF(strip)
        shown.setWidth(strip.width() * self.appeared())
        shape = QPainterPath()
        shape.addRoundedRect(shown, 10, 10)
        painter.save()
        painter.setClipPath(shape)
        painter.fillRect(strip, QColor(theme.BG_PANEL))
        count = max(1, round(strip.width() / (self.STRIP * 16 / 9)))
        for number in range(count):
            frame = self._frame((number + 0.5) * self.duration / count)
            box = QRectF(number * strip.width() / count, self.TOP, strip.width() / count + 1, self.STRIP)
            if frame:
                cover(painter, box, *frame)
        self._paint_choice_shade(painter)
        self._paint_work(painter)
        painter.restore()
        self._paint_choice(painter)
        self._paint_marks(painter)
        self._paint_hours(painter)
        if self.hasFocus() and self.at is None:
            self._outline(painter, strip, theme.ACCENT_DEEP, 1)

    def _paint_choice_shade(self, painter):
        if self.at is not None:
            start, end = self.window_of(self.at)
            self._shade(painter, 0, start, 0.72)
            self._shade(painter, end, self.duration, 0.72)

    def _paint_choice(self, painter):
        if self.at is not None:
            self._outline(painter, self._box(*self.window_of(self.at)), theme.ACCENT, 3)
        if self.hover is not None:
            at = self.pointed['at'] if self.pointed else self.hover
            self._outline(painter, self._box(*self.window_of(at)), theme.INK_BRIGHT, 1)

    def _paint_work(self, painter):
        for part in self.parts:
            box = self._box(part['start'], part['end'])
            if part['state'] == 'waiting':
                painter.fillRect(box, tint(theme.BG_INK, 0.72))
            elif part['state'] == 'active':
                painter.fillRect(box, tint(theme.BG_INK, 0.3))
                if self.examined:
                    painter.fillRect(QRectF(box.x(), box.y(), box.width() * self.examined, box.height()), tint(theme.ACCENT, 0.28))
                elif self.lively:
                    painter.fillRect(box, tint(theme.ACCENT, 0.05 + 0.2 * self.wave()))
            elif part['state'] == 'failed':
                painter.fillRect(box, tint(theme.ERROR, 0.25))
            if part['start']:
                painter.fillRect(QRectF(box.x(), box.y(), 1, box.height()), tint(theme.BG_INK, 0.9))
        for part in self.parts:
            if part['state'] in ('active', 'failed'):
                self._outline(painter, self._box(part['start'], part['end']),
                              theme.ACCENT if part['state'] == 'active' else theme.ERROR, 3)

    def _paint_marks(self, painter):
        painter.setPen(Qt.PenStyle.NoPen)
        middle, grown = self.TOP - 10, self.appeared()
        for marker in self.markers:
            painter.setBrush(QColor(theme.INK_BRIGHT if marker is self.pointed else theme.PURPLE))
            size = (6 if marker is self.pointed else 4) * grown
            painter.drawEllipse(QPointF(max(5, min(self.width() - 5, self.x(marker['at']))), middle), size, size)
        for moment in self.moments:
            color = {'problem': theme.ERROR, 'ready': theme.ACCENT}.get(moment['state'], theme.INK_BRIGHT)
            alpha = 0.35 + 0.65 * self.wave() if moment['state'] == 'working' and self.lively else 1
            alpha = 0.45 if moment['state'] == 'waiting' else alpha
            painter.setBrush(tint(color, alpha))
            x = min(self.width() - 8, max(0, self.x((moment['at'] + moment['until']) / 2) - 4))
            painter.drawRoundedRect(QRectF(x, self.TOP - 17, 8, 12), 4, 4)
        if self.pointed:
            x = self.x(self.pointed['at'])
            room = QRectF(x + 12, 0, self.width() - x - 12, self.TOP - 2) if x < self.width() / 2 else QRectF(0, 0, x - 12, self.TOP - 2)
            painter.fillRect(room, QColor(theme.BG_INK))
            self.write(painter, room, self.pointed['title'], color=theme.INK_BRIGHT,
                       align=Qt.AlignmentFlag.AlignLeft if x < self.width() / 2 else Qt.AlignmentFlag.AlignRight)

    def _paint_hours(self, painter):
        y = self.TOP + self.STRIP + 4
        step = next(step for step in (300, 900, 1800, 3600, 7200, 14400, 86400) if self.duration / step <= 7)
        end = QRectF(self.width() - 60, y, 60, 20)
        for seconds in range(0, int(self.duration), step):
            box = QRectF(self.x(seconds) - (30 if seconds else 0), y, 60, 20)
            if box.right() < end.x() + 20:
                self.write(painter, box, clock(seconds), size=12, color=theme.INK_MUTED,
                           align=Qt.AlignmentFlag.AlignHCenter if seconds else Qt.AlignmentFlag.AlignLeft)
        self.write(painter, end, clock(self.duration), size=12, align=Qt.AlignmentFlag.AlignRight)


class Card(Moving):
    """A picture with a title and one line under it. ``value`` can change while the card is shown."""
    clicked = Signal()
    TEXT = 52

    def __init__(self, pictures, value, *, click=True, parent=None):
        super().__init__(parent)
        self.pictures, self.value, self.click, self.over = pictures, value, click, False
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setAccessibleName(value['title'])
        if click:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        pictures.changed.connect(self.update)
        self.change(value)

    def change(self, value):
        self.value = value
        self.live(value.get('state') == 'working' or bool(value.get('words')))

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return round(width * 9 / 16) + self.TEXT

    def sizeHint(self):
        return QSize(280, self.heightForWidth(280))

    def enterEvent(self, event):
        self.over = self.click
        self.update()

    def leaveEvent(self, event):
        self.over = False
        self.update()

    def mouseReleaseEvent(self, event):
        if self.click and event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.clicked.emit()

    def keyPressEvent(self, event):
        if self.click and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.clicked.emit()
        else:
            super().keyPressEvent(event)

    def _picture(self):
        value = self.value
        picture = value.get('video') and self.pictures.of_video(value['video'], 1)
        if picture:
            return picture, None
        if value.get('sheets'):
            return frame_at(self.pictures, value['sheets'], value['at'])
        picture = self.pictures.of(value.get('picture'))
        return picture and (picture, None)

    def paintEvent(self, event):
        painter, value = self.painter(), self.value
        painter.setOpacity(self.appeared())
        box = QRectF(0, 0, self.width(), self.height() - self.TEXT)
        shape = QPainterPath()
        shape.addRoundedRect(box, 10, 10)
        painter.save()
        painter.setClipPath(shape)
        painter.fillRect(box, QColor(theme.BG_PANEL))
        frame = self._picture()
        if frame:
            cover(painter, box, *frame)
        state = value.get('state')
        if state in ('waiting', 'problem'):
            painter.fillRect(box, tint(theme.BG_INK, 0.6))
        if value.get('words'):
            self._captions(painter, box, value['words'])
        painter.restore()
        if value.get('length'):
            tag = QRectF(box.right() - 78, box.bottom() - 30, 70, 22)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(tint(theme.BG_INK, 0.82))
            painter.drawRoundedRect(tag, 6, 6)
            self.write(painter, tag, value['length'], size=12, color=theme.INK_BRIGHT, align=Qt.AlignmentFlag.AlignHCenter)
        edge = theme.ACCENT if self.over or self.hasFocus() else {'working': theme.ACCENT, 'problem': theme.ERROR}.get(state)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(tint(edge or theme.BORDER, 0.4 + 0.6 * self.wave() if state == 'working' and self.lively else 1),
                            2 if edge else 1))
        painter.drawRoundedRect(box.adjusted(1, 1, -1, -1), 10, 10)
        top = box.bottom() + 6
        line = value.get('line')
        self.write(painter, QRectF(0, top, self.width(), 22), value['title'], size=15, color=theme.INK_BRIGHT, bold=True)
        if line:
            self.write(painter, QRectF(0, top + 21, self.width(), 20), line, color={
                'working': theme.ACCENT, 'ready': theme.ACCENT, 'problem': theme.ERROR}.get(state, theme.INK_MUTED))

    def _captions(self, painter, box, words):
        groups = [' '.join(words[start:start + 3]) for start in range(0, len(words), 3)]
        font = QFont(self.font())
        font.setPixelSize(max(13, round(box.height() / 9)))
        font.setWeight(QFont.Weight.Bold)
        text = QFontMetrics(font).elidedText(groups[int(self.seconds() / 1.2) % len(groups)], Qt.TextElideMode.ElideRight,
                                             int(box.width() - 16))
        path = QPainterPath()
        path.addText(box.center().x() - QFontMetrics(font).horizontalAdvance(text) / 2, box.bottom() - 14, font, text)
        painter.strokePath(path, QPen(QColor(theme.BG_INK), 4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                                      Qt.PenJoinStyle.RoundJoin))
        painter.fillPath(path, QColor(theme.INK_BRIGHT))


class Stages(Moving):
    """The four real stages of one clip, with the active one lit."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.stage, self.failed = 'download', False
        self.names = STAGES
        self.setFixedHeight(28)

    def change(self, stage, *, failed=False, download=True):
        self.stage, self.failed = stage, failed
        self.names = STAGES if download else STAGES[1:]
        self.setAccessibleName('Stage: ' + dict(STAGES)[stage])
        self.live(not failed)

    def paintEvent(self, event):
        painter = self.painter()
        font = QFont(self.font())
        font.setPixelSize(14)
        font.setWeight(QFont.Weight.DemiBold)
        widths = [QFontMetrics(font).horizontalAdvance(name) + 28 for _, name in self.names]
        gap = (self.width() - sum(widths)) / (len(widths) - 1)
        active = [key for key, _ in self.names].index(self.stage)
        x, middle = 0, self.height() / 2
        for number, ((key, name), width) in enumerate(zip(self.names, widths)):
            on = theme.ERROR if self.failed else theme.ACCENT
            painter.setPen(Qt.PenStyle.NoPen)
            if number == active:
                if self.lively:
                    painter.setBrush(tint(on, 0.35 * (1 - self.wave())))
                    painter.drawEllipse(QPointF(x + 9, middle), 5 + 4 * self.wave(), 5 + 4 * self.wave())
                painter.setBrush(QColor(on))
            else:
                painter.setBrush(QColor(theme.ACCENT_DEEP if number < active else theme.BORDER))
            painter.drawEllipse(QPointF(x + 9, middle), 5, 5)
            self.write(painter, QRectF(x + 24, 0, width, self.height()), name, size=14, bold=number == active,
                       color=on if number == active else theme.INK if number < active else theme.INK_DIM)
            if number < len(widths) - 1:
                painter.fillRect(QRectF(x + width + 10, middle - 1, gap - 20, 2),
                                 QColor(theme.ACCENT_DEEP if number < active else theme.BORDER))
            x += width + gap


class Feed(Moving):
    """The last things that happened. A new one comes in from below."""
    LINES, HEIGHT, APPEAR = 3, 24, 0.35

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []
        self.setFixedHeight(self.LINES * self.HEIGHT)

    def change(self, rows):
        rows = rows[-self.LINES - 1:]
        if rows != self.rows:
            self.rows = rows
            self.setAccessibleName(rows[-1]['text'])
            self.age.restart()
            self.timer.start()

    def paintEvent(self, event):
        painter = self.painter()
        moved = (1 - self.appeared()) * self.HEIGHT
        for back, row in enumerate(reversed(self.rows)):
            y = self.height() - (back + 1) * self.HEIGHT + moved
            painter.setOpacity(max(0, 1 - back * 0.28))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(theme.ACCENT if row.get('good') else theme.INK_DIM))
            painter.drawEllipse(QPointF(9, y + self.HEIGHT / 2), 3, 3)
            self.write(painter, QRectF(24, y, 48, self.HEIGHT), time.strftime('%H:%M', time.localtime(row['at'])), size=13,
                       color=theme.INK_DIM)
            self.write(painter, QRectF(76, y, self.width() - 76, self.HEIGHT), row['text'], size=14,
                       color=theme.INK_BRIGHT if row.get('good') else theme.INK)
