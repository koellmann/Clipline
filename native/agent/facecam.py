"""Finds the creator's camera in a recording: a face that stays at one place while the rest of the picture changes.

The faces come from the face detector that Windows ships. It runs on the processor, on this computer only.
"""
from __future__ import annotations

import math
import os
from pathlib import Path
import subprocess
import tempfile

from native.agent.errors import Cancelled
from native.agent.media import AnalysisError, run_ffmpeg
from native.agent.store import read_json, write_json

VERSION = 1
WIDTH = 640
RECORDING_SAMPLES, CLIP_SAMPLES = 24, 8
# A face can turn away or hide behind a microphone, and a stream has scenes without the camera.
LOWEST_SHARE = 0.25
# From this share of the picture width on, the camera is the picture and not a box in it.
CAMERA_ONLY_FACE = 0.11
# The shape of the facecam box in the portrait layout.
BOX_SHAPE = 1.346

_FACES = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.FaceAnalysis.FaceDetector, Windows.Media.FaceAnalysis, ContentType = WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType = WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Storage, ContentType = WindowsRuntime]
$wait = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Get-Outcome($operation, $type) {
  $task = $wait.MakeGenericMethod($type).Invoke($null, @($operation)); $task.Wait(); return , $task.Result }
$detector = Get-Outcome ([Windows.Media.FaceAnalysis.FaceDetector]::CreateAsync()) ([Windows.Media.FaceAnalysis.FaceDetector])
foreach ($path in [IO.Directory]::GetFiles($env:CLIPLINE_FRAMES, '*.bmp')) {
  $file = Get-Outcome ([Windows.Storage.StorageFile]::GetFileFromPathAsync($path)) ([Windows.Storage.StorageFile])
  $stream = Get-Outcome ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
  $decoder = Get-Outcome ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
  $colour = Get-Outcome ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
  $grey = [Windows.Graphics.Imaging.SoftwareBitmap]::Convert($colour, [Windows.Graphics.Imaging.BitmapPixelFormat]::Gray8)
  $faces = Get-Outcome ($detector.DetectFacesAsync($grey)) ([System.Collections.Generic.IList[Windows.Media.FaceAnalysis.DetectedFace]])
  $boxes = @($faces | ForEach-Object { '{0},{1},{2},{3}' -f $_.FaceBox.X, $_.FaceBox.Y, $_.FaceBox.Width, $_.FaceBox.Height })
  [Console]::Out.WriteLine([IO.Path]::GetFileName($path) + ' ' + ($boxes -join ' '))
  $stream.Dispose()
}
"""


class _Frame:
    """The green channel of one small bitmap."""
    def __init__(self, path: Path):
        data = path.read_bytes()
        first = int.from_bytes(data[10:14], 'little')
        self.width, self.height = (int.from_bytes(data[at:at + 4], 'little', signed=True) for at in (18, 22))
        stride = (self.width * 3 + 3) // 4 * 4
        self.rows = [data[first + (self.height - 1 - y) * stride + 1:first + (self.height - 1 - y) * stride + self.width * 3:3]
                     for y in range(self.height)]
        self.faces = []


def _frames(media: Path, ffmpeg, times: list[float], folder: Path, cancel=None) -> list[_Frame]:
    paths = []
    for number, at in enumerate(times):
        if cancel is not None and cancel.is_set():
            raise Cancelled
        path = folder / f'{number:03d}.bmp'
        try:
            run_ffmpeg(ffmpeg, ['-v', 'error', '-threads', '2', '-ss', f'{at:.3f}', '-i', str(Path(media).resolve()), '-map', '0:v:0',
                                '-frames:v', '1', '-vf', f'scale={WIDTH}:-2:flags=area', '-pix_fmt', 'bgr24', str(path)],
                       name=Path(media).name)
        except AnalysisError as error:
            if error.code == 'TOOLS':
                raise
            continue  # A damaged spot costs one sample, not the answer.
        if path.is_file():
            paths.append(path)
    if not paths:
        return []
    shell = Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32' / 'WindowsPowerShell' / 'v1.0' / 'powershell.exe'
    try:
        done = subprocess.run([str(shell), '-NoProfile', '-NonInteractive', '-Command', _FACES], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding='utf8', errors='replace',
                              env={**os.environ, 'CLIPLINE_FRAMES': str(folder)}, creationflags=subprocess.CREATE_NO_WINDOW)
    except OSError as error:
        raise AnalysisError('The face detector of Windows did not start.', code='FACES', detail=str(error)) from error
    if done.returncode:
        raise AnalysisError('The face detector of Windows did not work.', code='FACES', detail=done.stderr.strip()[-600:])
    frames = {path.name: _Frame(path) for path in paths}
    for line in done.stdout.splitlines():
        name, *boxes = line.split()
        if name in frames:
            frames[name].faces = [tuple(int(value) for value in box.split(',')) for box in boxes]
    return list(frames.values())


def _near(one, other) -> bool:
    size = max(one[2], other[2])
    return (min(one[2], other[2]) > 0.6 * size
            and abs(one[0] + one[2] / 2 - other[0] - other[2] / 2) < 0.7 * size
            and abs(one[1] + one[3] / 2 - other[1] - other[3] / 2) < 0.7 * size)


def _seen(frames, place) -> list:
    return [(frame, face) for frame in frames for face in [next((f for f in frame.faces if _near(f, place)), None)] if face]


def _median(values):
    return sorted(values)[len(values) // 2]


def _alive(seen, place) -> bool:
    """A person moves. A picture of a face in an overlay or a menu does not."""
    x, y, w, h = place
    parts = [[value for row in frame.rows[y:y + h:2] for value in row[x:x + w:2]] for frame, _ in seen[:8]]
    changes = [sum(abs(a - b) for a, b in zip(one, other)) / max(1, len(one)) for one, other in zip(parts, parts[1:])]
    return bool(changes) and _median(changes) > 3


def _borders(frames, place) -> tuple[int | None, int | None, int | None, int | None]:
    """Left, top, right and bottom of the camera box: the straight lines that stay in the picture while the scene changes.

    None is a side without such a line.
    """
    x, y, w, h = place
    width, height = frames[0].width, frames[0].height
    rows, columns = range(max(0, y - h // 4), min(height, y + h + h // 2), 3), range(max(0, x - w // 3), min(width, x + w + w // 3), 3)

    def shares(at, upright):
        found = []
        for frame in frames:
            if upright:
                steps = [abs(frame.rows[row][at] - frame.rows[row][at - 1]) for row in rows]
            else:
                steps = [abs(a - b) for a, b in zip(frame.rows[at][columns.start:columns.stop:3],
                                                    frame.rows[at - 1][columns.start:columns.stop:3])]
            found.append(sum(step > 9 for step in steps) / len(steps))
        found.sort()
        return found[len(found) // 4], found[len(found) // 2]

    def line(outward, upright):
        """The outermost of the clearest lines. A window or a banner behind the camera gives weaker ones."""
        measured = [(at, *shares(at, upright)) for at in outward]
        for steadiness in (1, 2):
            best = max((row[steadiness] for row in measured), default=0)
            if best > 0.5:
                clear = [row[0] for row in measured if row[steadiness] >= 0.8 * best]
                place = len(clear) - 1
                while place and abs(clear[place] - clear[place - 1]) <= 5:  # A frame around the camera is two lines.
                    place -= 1
                return clear[place]
        return None

    reach = 4 * w
    left = line(range(max(1, x - w // 5) - 1, max(1, x - reach) - 1, -1), True)
    right = line(range(x + w + w // 5 + 1, min(width - 1, x + w + reach) + 1), True)
    top = line(range(max(1, y - h // 10) - 1, max(1, y - reach) - 1, -1), False)
    bottom = line(range(y + h + h // 5 + 1, min(height - 1, y + h + reach) + 1), False)
    return left, top, right, bottom


def _box(borders, place) -> tuple[float, float, float, float]:
    """The part of the camera that goes into the portrait layout: its shape, inside the borders, around the face."""
    left, top, right, bottom = borders
    x, y, w, h = place
    left, top, right, bottom = left + 1, top + 1, right - 1, bottom - 1
    wide = min(4 * w, right - left, (bottom - top) * BOX_SHAPE)
    high = wide / BOX_SHAPE
    at_x = min(right - wide, max(left, x + w / 2 - wide / 2))
    at_y = min(bottom - high, max(top, y + h / 2 - 0.45 * high))
    return at_x, at_y, wide, high


def _spread(start: float, end: float, count: int) -> list[float]:
    count = max(1, min(count, math.ceil(end - start)))
    return [start + (end - start) * (number + 0.5) / count for number in range(count)]


def _whole(frames) -> dict:
    if not frames:
        return {'state': 'unknown'}
    width, height = frames[0].width, frames[0].height
    groups = [_seen(frames, face) for frame in frames for face in frame.faces]
    seen = max(groups, key=len, default=[])
    facts = {'state': 'none', 'seen': len(seen), 'samples': len(frames)}
    if len(seen) < max(min(3, len(frames)), LOWEST_SHARE * len(frames)):
        return facts
    place = tuple(_median([face[side] for _, face in seen]) for side in range(4))
    if len(frames) > 1 and not _alive(seen, place):
        return facts
    x, y, w, h = place
    facts['face'] = {'x': round(x / width, 4), 'y': round(y / height, 4), 'w': round(w / width, 4), 'h': round(h / height, 4)}
    if w >= CAMERA_ONLY_FACE * width:
        return {**facts, 'state': 'camera_only'}
    left, top, right, bottom = _borders([frame for frame, _ in seen], place)
    if [left, top, right, bottom].count(None) > 2:
        return facts  # A face without a box around it can be a person in the game.
    x, y, w, h = _box((left or 0, top or 0, right or width, bottom or height), place)
    return {**facts, 'state': 'found', 'region': {'x': round(x / width, 4), 'y': round(y / height, 4),
                                                  'w': round(w / width, 4), 'h': round(h / height, 4)}}


def find_facecam(media: Path, *, duration: float, start: float, end: float, ffmpeg: Path, workdir: Path,
                 cancel=None) -> dict:
    """{state, face, region, seen, samples, in_clip, clip_samples}: where the camera is in the recording, and whether this clip shows it.

    ``state`` is found (a camera box), camera_only (the camera fills the picture), none, or unknown (no answer).
    """
    kept = Path(workdir) / f'facecam-{VERSION}.json'
    whole = read_json(kept)
    with tempfile.TemporaryDirectory(prefix='clipline-faces-') as folder:
        if whole is None:
            place = Path(folder) / 'recording'
            place.mkdir()
            whole = _whole(_frames(media, ffmpeg, _spread(0, duration, RECORDING_SAMPLES), place, cancel))
            write_json(kept, whole)
        if whole['state'] not in ('found', 'camera_only'):
            return whole
        place = Path(folder) / 'clip'
        place.mkdir()
        frames = _frames(media, ffmpeg, _spread(start, end, CLIP_SAMPLES), place, cancel)
        if not frames:
            return {**whole, 'in_clip': 0, 'clip_samples': 0}
        width, height = frames[0].width, frames[0].height
        face = tuple(whole['face'][side] * size for side, size in zip('xywh', (width, height, width, height)))
        return {**whole, 'in_clip': len(_seen(frames, face)), 'clip_samples': len(frames)}
