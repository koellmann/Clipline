"""FFmpeg access shared by the agent analysis modules: low priority, two threads, no graphics card."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
from fractions import Fraction
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from native.services.vod_slicer import SliceError, _run_ffprobe

_IDLE = getattr(subprocess, 'IDLE_PRIORITY_CLASS', 0)


class AnalysisError(RuntimeError):
    """The message is plain language and safe to show to the creator."""
    def __init__(self, message, *, code='ANALYSIS_FAILED', detail=''):
        super().__init__(message)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class AudioTrack:
    ordinal: int
    duration: float | None
    start: float
    title: str

    @property
    def is_microphone(self) -> bool:
        return any(word in self.title.casefold() for word in ('mic', 'voice', 'speech', 'mikro'))


@dataclass(frozen=True)
class MediaFacts:
    duration: float
    start: float
    width: int | None
    height: int | None
    fps: float | None
    video_duration: float | None
    video_start: float
    rotation: int
    audio: tuple[AudioTrack, ...]

    @property
    def has_video(self) -> bool:
        return self.width is not None


def _creation_flags() -> int:
    if os.name != 'nt':
        return 0
    kernel = ctypes.windll.kernel32
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    kernel.GetPriorityClass.argtypes = [ctypes.c_void_p]
    # A child of an idle process stays idle. Idle is not the default: on a busy PC the analysis would never end.
    own = kernel.GetPriorityClass(kernel.GetCurrentProcess())
    return subprocess.CREATE_NO_WINDOW | (_IDLE if own == _IDLE else subprocess.BELOW_NORMAL_PRIORITY_CLASS)


def _number(value) -> float | None:
    try:
        return float(Fraction(str(value)))
    except (ValueError, ZeroDivisionError):
        return None


def _stream_duration(stream: dict) -> float | None:
    found = _number(stream.get('duration'))
    if found is None:
        clock = str((stream.get('tags') or {}).get('DURATION', '')).split(':')
        if len(clock) == 3:
            parts = [_number(part) for part in clock]
            if None not in parts:
                found = parts[0] * 3600 + parts[1] * 60 + parts[2]
    return found


def probe(path: Path, ffprobe) -> MediaFacts:
    path = Path(path)
    if not path.is_file():
        raise AnalysisError(f'The file {path.name} is missing.', code='MISSING')
    if path.stat().st_size == 0:
        raise AnalysisError(f'The file {path.name} is empty.', code='UNREADABLE')
    try:
        data = _run_ffprobe(path, str(ffprobe))
    except SliceError as refused:
        raise AnalysisError(f'The file {path.name} cannot be opened.', code='UNREADABLE', detail=refused.detail) from None
    streams, container = data.get('streams') or [], data.get('format') or {}
    video = next((s for s in streams if s.get('codec_type') == 'video'
                  and not (s.get('disposition') or {}).get('attached_pic')), None)
    audio = [s for s in streams if s.get('codec_type') == 'audio']
    if video is None and not audio:
        raise AnalysisError(f'The file {path.name} has no picture and no sound.', code='UNREADABLE')
    duration = _number(container.get('duration')) or max(
        (d for d in map(_stream_duration, streams) if d), default=0)
    if duration <= 0:
        raise AnalysisError(f'The file {path.name} has no usable length.', code='UNREADABLE')
    rotation = 0
    for side in (video or {}).get('side_data_list') or []:
        rotation = int(_number(side.get('rotation')) or rotation)
    return MediaFacts(
        duration=duration,
        start=_number(container.get('start_time')) or 0.0,
        width=int(video['width']) if video else None,
        height=int(video['height']) if video else None,
        fps=_number(video.get('avg_frame_rate')) if video else None,
        video_duration=_stream_duration(video) if video else None,
        video_start=(_number(video.get('start_time')) or 0.0) if video else 0.0,
        rotation=rotation,
        audio=tuple(AudioTrack(n, _stream_duration(s), _number(s.get('start_time')) or 0.0,
                               str((s.get('tags') or {}).get('title') or '')) for n, s in enumerate(audio)),
    )


def run_ffmpeg(ffmpeg, arguments: list[str], *, folder: Path | None = None, on_output=None, chunk: int = 65536,
               name: str = 'This file') -> str:
    """Run FFmpeg to the end and return its log. ``on_output`` receives standard output in whole chunks."""
    program = shutil.which(str(ffmpeg)) or str(ffmpeg)
    if not os.path.isfile(program):
        raise AnalysisError('FFmpeg is not installed. Install the local FFmpeg tools, then restart Clipline.', code='TOOLS')
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(
            [os.path.abspath(program), '-hide_banner', '-nostdin', '-nostats', *arguments], cwd=folder,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if on_output else subprocess.DEVNULL, stderr=log,
            creationflags=_creation_flags())
        try:
            if on_output:
                with process.stdout as pipe:
                    while data := pipe.read(chunk):
                        on_output(data)
            process.wait()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        log.seek(0)
        text = log.read().decode('utf-8', 'replace')
    if process.returncode != 0:
        raise AnalysisError(f'{name} could not be read to the end.', code='UNREADABLE', detail=text.strip()[-600:])
    return text
