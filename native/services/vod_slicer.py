"""Turn a range of a long recording or Twitch VOD into a Moment source.

Only the chosen range plus its context handles is read or downloaded. The
result is always the bounded Moment format: zero-origin, constant frame rate,
square-pixel 8-bit H.264 with at most one stereo AAC track, so the rest of
Clipline never sees HEVC, AV1, variable frame rates or multi-track audio.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import uuid

from native.core.twitch_inbox import TwitchVod, VodSliceOrigin
from native.services import packaged_runtime
from native.services.caption_worker.evidence import hash_file
from native.services.caption_worker.process_tree import ProcessTree
from native.services.durable_native_exports import process_gone, process_identity
from native.services.failure_messages import drive_full
from native.services.tools import TOOLS
from native.services.twitch_intake_client import (
    LONG_PROFILE, MOMENT_SOURCE_PROFILE, REFUSALS, IntakeError, RecordingRefused,
    classify_long_probe, classify_probe,
)


DEFAULT_HANDLE_US = 5_000_000
MAX_SLICE_DURATION_US = MOMENT_SOURCE_PROFILE['max_duration_us']
MARKER_BEFORE_US = 30_000_000
MARKER_AFTER_US = 15_000_000
MIX_ALL_TRACKS = 'mix'
_STANDARD_RATES = tuple(Fraction(*pair) for pair in (
    (24000, 1001), (24, 1), (25, 1), (30000, 1001), (30, 1), (50, 1), (60000, 1001), (60, 1), (120, 1)))
_CREATION_FLAGS = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class SliceError(RuntimeError):
    """The message is plain language and safe to show to the creator."""
    def __init__(self, message, *, code='SLICE_FAILED', detail=''):
        super().__init__(message)
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class AudioStreamInfo:
    index: int
    audio_ordinal: int
    codec: str
    channels: int
    sample_rate: int
    title: str = ''
    language: str = ''


@dataclass(frozen=True)
class MediaProbeSummary:
    duration_us: int
    width: int
    height: int
    fps: str
    video_codec: str
    audio_streams: tuple[AudioStreamInfo, ...]
    start_time_s: Fraction
    nominal_fps: str = ''
    sample_aspect_ratio: str = '1:1'


@dataclass(frozen=True)
class SlicedMedia:
    path: Path
    sha256: str
    size_bytes: int
    probe: MediaProbeSummary
    origin: VodSliceOrigin | None
    speech_audio_index: int | None
    provenance: dict | None = None


def format_duration(us: int) -> str:
    seconds = us / 1_000_000
    if seconds < 60:
        return f'{seconds:.0f} s' if seconds == int(seconds) else f'{seconds:.1f} s'
    minutes, rest = divmod(int(round(seconds)), 60)
    if minutes < 60:
        return f'{minutes} min {rest} s' if rest else f'{minutes} min'
    hours, minutes = divmod(minutes, 60)
    return f'{hours} h {minutes} min'


def format_bytes(size: int) -> str:
    return f'{size / 1024**3:.1f} GiB' if size >= 1024**3 else f'{size / 1024**2:.0f} MiB'


def clamp_slice_window(
    start_us: int,
    end_us: int,
    total_duration_us: int,
    *,
    pre_handle_us: int = DEFAULT_HANDLE_US,
    post_handle_us: int = DEFAULT_HANDLE_US,
) -> tuple[int, int]:
    """Expand [start_us, end_us] by context handles, clamped to [0, total_duration_us]."""
    if total_duration_us <= 0:
        raise SliceError('This source has no usable duration.', code='RANGE')
    if type(start_us) is not int or type(end_us) is not int or start_us < 0 or end_us <= start_us:
        raise SliceError('The end time must be after the start time.', code='RANGE')
    if pre_handle_us < 0 or post_handle_us < 0:
        raise SliceError('Extra time before and after cannot be negative.', code='RANGE')
    if start_us >= total_duration_us:
        raise SliceError(f'The start time is after the end of this source, which is {format_duration(total_duration_us)} long.',
                         code='RANGE')
    actual_start = max(0, start_us - pre_handle_us)
    actual_end = min(total_duration_us, end_us + post_handle_us)
    if actual_end - actual_start > MAX_SLICE_DURATION_US:
        raise SliceError(
            f'A Moment can be up to {format_duration(MAX_SLICE_DURATION_US)} long. This range with its extra time is '
            f'{format_duration(actual_end - actual_start)}. Choose a shorter range.', code='RANGE_TOO_LONG')
    return actual_start, actual_end


def marker_window(position_us: int, total_duration_us: int, *,
                  before_us: int = MARKER_BEFORE_US, after_us: int = MARKER_AFTER_US) -> tuple[int, int]:
    """Range suggested for a stream marker. Markers are set after the moment happened, so most of it is before."""
    if type(position_us) is not int or position_us < 0:
        raise SliceError('This marker has no usable position.', code='RANGE')
    if position_us >= total_duration_us:
        raise SliceError('This marker is after the end of the VOD. Twitch may still be processing the VOD.', code='RANGE')
    return max(0, position_us - before_us), min(total_duration_us, position_us + after_us)


def _run_ffprobe(path: Path, ffprobe: str) -> dict:
    try:
        proc = subprocess.run(
            [ffprobe, '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(path)],
            capture_output=True, encoding='utf-8', errors='replace', timeout=60, creationflags=_CREATION_FLAGS,
        )
    except subprocess.TimeoutExpired:
        raise SliceError(REFUSALS['UNREADABLE'], code='UNREADABLE') from None
    if proc.returncode != 0:
        raise SliceError(REFUSALS['UNREADABLE'], code='UNREADABLE', detail=proc.stderr.strip()[:300])
    try:
        return json.loads(proc.stdout or '{}')
    except json.JSONDecodeError:
        raise SliceError(REFUSALS['UNREADABLE'], code='UNREADABLE') from None


def _summary(data: dict) -> MediaProbeSummary:
    streams = data.get('streams') or []
    fmt = data.get('format') or {}
    videos = [s for s in streams if s.get('codec_type') == 'video' and s.get('disposition', {}).get('attached_pic', 0) == 0]
    if not videos:
        raise SliceError(REFUSALS['NO_VIDEO'], code='NO_VIDEO')
    v = videos[0]
    try:
        dur_s = Fraction(str(fmt.get('duration') or v.get('duration') or '0'))
        start_s = Fraction(str(v.get('start_time') or fmt.get('start_time') or '0'))
        width, height = int(v['width']), int(v['height'])
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        raise SliceError(REFUSALS['UNREADABLE'], code='UNREADABLE') from None
    if dur_s <= 0:
        raise SliceError(REFUSALS['UNREADABLE'], code='UNREADABLE')
    audios: list[AudioStreamInfo] = []
    for ordinal, s in enumerate(st for st in streams if st.get('codec_type') == 'audio'):
        tags = s.get('tags') or {}
        audios.append(AudioStreamInfo(
            index=int(s['index']),
            audio_ordinal=ordinal,
            codec=str(s.get('codec_name') or ''),
            channels=int(s.get('channels') or 0),
            sample_rate=int(s.get('sample_rate') or 0),
            title=str(tags.get('title') or ''),
            language=str(tags.get('language') or ''),
        ))
    return MediaProbeSummary(
        duration_us=int(dur_s * 1_000_000),
        width=width,
        height=height,
        fps=str(v.get('avg_frame_rate') or v.get('r_frame_rate') or '0/1'),
        video_codec=str(v.get('codec_name') or ''),
        audio_streams=tuple(audios),
        start_time_s=start_s,
        nominal_fps=str(v.get('r_frame_rate') or ''),
        sample_aspect_ratio=str(v.get('sample_aspect_ratio') or '1:1'),
    )


def _tool(name: str, explicit) -> str:
    found = str(explicit or shutil.which(TOOLS.get(name)) or '')
    if not found:
        raise SliceError('FFmpeg is not installed. Install the local FFmpeg tools, then restart Clipline.', code='TOOLS')
    return found


def _playable_summary(data: dict) -> MediaProbeSummary:
    """Matroska files whose first timestamp is not zero report their last timestamp as the duration."""
    summary = _summary(data)
    names = str((data.get('format') or {}).get('format_name', '')).split(',')
    playable = summary.duration_us - int(summary.start_time_s * 1_000_000)
    if 'matroska' in names and summary.start_time_s > 0 and playable > 0:
        return replace(summary, duration_us=playable)
    return summary


def probe_media_streams(path: Path, *, ffprobe_exe: Path | str | None = None) -> MediaProbeSummary:
    """Probe a local media file and return video + all audio stream descriptors."""
    ffprobe = _tool('ffprobe', ffprobe_exe)
    return _playable_summary(_run_ffprobe(Path(path), ffprobe))


def file_identity(path: Path) -> dict:
    """Identity of a recording that may be far too large to hash in full.

    ``sample_sha256`` covers the byte count plus the first and last MiB only.
    """
    resolved = Path(path).resolve(strict=True)
    stat = resolved.stat()
    sample = hashlib.sha256(str(stat.st_size).encode())
    with resolved.open('rb') as stream:
        sample.update(stream.read(1024 * 1024))
        if stat.st_size > 2 * 1024 * 1024:
            stream.seek(stat.st_size - 1024 * 1024)
            sample.update(stream.read(1024 * 1024))
    return {'path': str(resolved), 'bytes': stat.st_size, 'modified_ns': stat.st_mtime_ns,
            'sample_sha256': sample.hexdigest()}


@dataclass(frozen=True)
class RecordingInspection:
    path: Path
    summary: MediaProbeSummary
    facts: dict
    identity: dict

    @property
    def speech_track_guess(self) -> int:
        """First track whose title names a microphone or voice; otherwise the first track."""
        for stream in self.summary.audio_streams:
            if any(word in stream.title.casefold() for word in ('mic', 'voice', 'speech', 'mikro')):
                return stream.audio_ordinal
        return 0


def inspect_recording(path: Path | str, *, ffprobe_exe: Path | str | None = None) -> RecordingInspection:
    """Decide whether a local recording can be converted, in plain words when it cannot."""
    try:
        source = Path(path).resolve(strict=True)
    except OSError:
        raise SliceError('This file is missing. It may have been moved or deleted.', code='MISSING') from None
    if not source.is_file():
        raise SliceError('Choose a video file, not a folder.', code='MISSING')
    size = source.stat().st_size
    if size == 0:
        raise SliceError('This file is empty.', code='UNREADABLE')
    if size > LONG_PROFILE['max_bytes']:
        raise SliceError(f'This file is {format_bytes(size)}. Clipline reads recordings up to '
                         f'{format_bytes(LONG_PROFILE["max_bytes"])}. Split the recording first.', code='FILE_TOO_LARGE')
    ffprobe = _tool('ffprobe', ffprobe_exe)
    data = _run_ffprobe(source, ffprobe)
    try:
        facts = classify_long_probe(data)
    except RecordingRefused as refused:
        raise SliceError(refused.reason, code=refused.code) from None
    return RecordingInspection(source, _playable_summary(data), facts, file_identity(source))


def target_frame_rate(average: Fraction, nominal: Fraction) -> Fraction:
    """Constant frame rate for the Moment source. Variable frame rate video keeps its nominal rate."""
    def snap(rate):
        nearest = min(_STANDARD_RATES, key=lambda standard: abs(standard - rate))
        return nearest if abs(nearest - rate) <= rate / 500 else None
    constant = abs(average - nominal) <= nominal / 200
    rate = snap(average) if constant else snap(nominal)
    if rate is None:
        if constant and average <= 120:
            rate = average.limit_denominator(1001)
        else:
            # Variable frame rate with no standard nominal rate: the next standard rate that loses no frames.
            rate = next((standard for standard in _STANDARD_RATES if standard >= average), _STANDARD_RATES[-1])
    return min(rate, Fraction(120))


def _square_pixel_size(width: int, height: int, sample_aspect_ratio: str) -> tuple[int, int]:
    try:
        sar = Fraction(sample_aspect_ratio.replace(':', '/'))
    except (ValueError, ZeroDivisionError):
        sar = Fraction(1)
    if sar <= 0:
        sar = Fraction(1)
    even = lambda value: max(2, int(round(value / 2)) * 2)
    return even(width * sar), even(height)


def _seconds(us: int) -> str:
    return f'{us / 1_000_000:.6f}'


def _partials(folder: Path, stem: str) -> list[Path]:
    name = re.compile(re.escape(f'.{stem}.') + r'[0-9a-f]{8}\.(part\.mp4|raw\..+)')
    return [path for path in folder.iterdir() if name.fullmatch(path.name)]


def _delete(paths) -> bool:
    kept = False
    for path in paths:
        try:
            path.unlink()
        except OSError:
            kept = True
    return not kept


@contextmanager
def _unfinished(output: Path):
    """Name the process that writes the partial files of one output, so a later start can remove what a kill leaves."""
    output.parent.mkdir(parents=True, exist_ok=True)
    record = output.with_name(f'.{output.stem}.unfinished.json')
    record.write_text(json.dumps({'schema': 1, 'output': output.name, 'owner': process_identity()}), encoding='utf-8')
    try:
        yield
    finally:
        if _delete(_partials(output.parent, output.stem)):
            _delete([record])


def remove_unfinished(folder: Path) -> None:
    """Delete the partial files of conversions whose own process no longer runs. Everything else stays."""
    for record in Path(folder).glob('.*.unfinished.json'):
        try:
            value = json.loads(record.read_text(encoding='utf-8'))
            stem = Path(value['output']).stem
            if record.name != f'.{stem}.unfinished.json' or not process_gone(value['owner']):
                continue
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if _delete(_partials(record.parent, stem)):
            _delete([record])


def _run_cancellable(command, *, folder, cancel, timeout_seconds, failure):
    """Run a tool to completion; kill it on cancel or timeout. Diagnostics stay out of pipes."""
    with tempfile.TemporaryFile() as log:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                                   creationflags=_CREATION_FLAGS)
        try:
            # Windows ends the tool and its children when Clipline itself is killed.
            tree = ProcessTree(process)
        except OSError:
            tree = None  # The tool had already ended.
        waited = 0.0
        try:
            while True:
                try:
                    process.wait(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    waited += 0.2
                    if cancel is not None and cancel.is_set():
                        raise SliceError('Cancelled. Nothing was added.', code='CANCELLED') from None
                    if waited > timeout_seconds:
                        raise SliceError(failure + ' It took too long and was stopped.', code='TIMEOUT') from None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            if tree is not None:
                tree.stop()
                tree.close()
        log.seek(0)
        detail = log.read(65536).decode('utf-8', 'replace').strip()
    if process.returncode != 0:
        full = drive_full(folder)
        raise SliceError(f'The range was not converted: {full}' if full else failure, detail=detail[-600:])
    return detail


def _normalize(
    input_path: Path,
    output_path: Path,
    *,
    ffmpeg: str,
    source: MediaProbeSummary,
    start_us: int,
    duration_us: int,
    audio,
    cancel: threading.Event | None,
) -> Fraction:
    """Write the bounded Moment format atomically (.part -> rename). Returns the frame rate used."""
    part_path = output_path.with_name(f'.{output_path.stem}.{uuid.uuid4().hex[:8]}.part.mp4')
    rate = target_frame_rate(Fraction(source.fps), Fraction(source.nominal_fps or source.fps))
    width, height = _square_pixel_size(source.width, source.height, source.sample_aspect_ratio)
    # fps start_time=0 and aresample first_pts=0 pin both streams to the requested start
    # without moving one against the other, so sync is the source's own.
    video_filter = (f'fps={rate.numerator}/{rate.denominator}:start_time=0,'
                    f'scale={width}:{height}:out_color_matrix=bt709:out_range=tv,setsar=1,format=yuv420p')
    audio_filter = 'aresample=async=1:first_pts=0'
    command = [ffmpeg, '-y', '-v', 'error', '-nostdin', '-ss', _seconds(start_us), '-i', str(input_path),
               '-t', _seconds(duration_us), '-map', '0:v:0', '-vf', video_filter]
    if source.audio_streams:
        if audio == MIX_ALL_TRACKS and len(source.audio_streams) > 1:
            inputs = ''.join(f'[0:a:{stream.audio_ordinal}]' for stream in source.audio_streams)
            command += ['-filter_complex',
                        f'{inputs}amix=inputs={len(source.audio_streams)}:normalize=0,{audio_filter}[speech]',
                        '-map', '[speech]']
        else:
            command += ['-map', f'0:a:{0 if audio == MIX_ALL_TRACKS else audio}', '-af', audio_filter]
        command += ['-c:a', 'aac', '-b:a', '320k', '-ar', '48000', '-ac', '2']
    command += ['-c:v', 'libx264', '-preset', 'veryfast', '-crf', '16', '-bf', '0', '-pix_fmt', 'yuv420p',
                '-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709', '-color_range', 'tv',
                '-map_metadata', '-1', '-map_chapters', '-1', str(part_path)]
    _run_cancellable(command, folder=output_path.parent, cancel=cancel, timeout_seconds=600 + duration_us / 1_000_000 * 4,
                     failure='Clipline could not convert this range. The recording may be damaged there. '
                             'Choose another range, or check that the recording plays.')
    size = part_path.stat().st_size
    if size > MOMENT_SOURCE_PROFILE['max_bytes']:
        raise SliceError(f'This range makes a {format_bytes(size)} file. A Moment source can be up to '
                         f'{format_bytes(MOMENT_SOURCE_PROFILE["max_bytes"])}. Choose a shorter range.',
                         code='RANGE_TOO_LARGE')
    os.replace(part_path, output_path)
    return rate


def _copy(input_path: Path, output_path: Path, *, ffmpeg: str, source: MediaProbeSummary, duration_us: int, cancel) -> Fraction:
    """Put the downloaded pieces in an MP4 without a new encode of the picture."""
    part_path = output_path.with_name(f'.{output_path.stem}.{uuid.uuid4().hex[:8]}.part.mp4')
    _run_cancellable([ffmpeg, '-y', '-v', 'error', '-nostdin', '-i', str(input_path), '-t', _seconds(duration_us),
                      '-map', '0:v:0', '-map', '0:a:0?', '-c:v', 'copy', '-bsf:v', 'h264_metadata=sample_aspect_ratio=1/1',
                      '-c:a', 'aac', '-ar', '48000', '-ac', '2', '-af', 'aresample=async=1:first_pts=0',
                      '-map_metadata', '-1', str(part_path)],
                     folder=output_path.parent, cancel=cancel, timeout_seconds=600,
                     failure='Clipline could not read this part of the VOD. Choose another range.')
    os.replace(part_path, output_path)
    return target_frame_rate(Fraction(source.fps), Fraction(source.nominal_fps or source.fps))


def _admit_output(output: Path, ffprobe: str) -> tuple[dict, MediaProbeSummary]:
    data = _run_ffprobe(output, ffprobe)
    try:
        facts = classify_probe(data, max_duration_us=MOMENT_SOURCE_PROFILE['max_duration_us'] + 1_000_000)
    except IntakeError:
        output.unlink(missing_ok=True)
        raise SliceError('The converted range did not match the Moment format. Nothing was added.', code='OUTPUT') from None
    return facts, _summary(data)


def _audio_choice(source: MediaProbeSummary, speech_audio_ordinal):
    if not source.audio_streams:
        return None
    if speech_audio_ordinal == MIX_ALL_TRACKS:
        return MIX_ALL_TRACKS
    ordinal = 0 if speech_audio_ordinal is None else speech_audio_ordinal
    if type(ordinal) is not int or not 0 <= ordinal < len(source.audio_streams):
        raise SliceError(REFUSALS['AUDIO_TRACK_CHOICE'], code='AUDIO_TRACK_CHOICE')
    return ordinal


def _provenance(kind, original, *, requested, actual, handles, audio, source, sliced_summary, rate, sha256, size):
    track = None
    if isinstance(audio, int):
        stream = source.audio_streams[audio]
        track = {'ordinal': audio, 'title': stream.title, 'codec': stream.codec, 'channels': stream.channels,
                 'sample_rate': stream.sample_rate}
    return {
        'schema': 1, 'kind': kind, 'profile': MOMENT_SOURCE_PROFILE['id'], 'original': original,
        'original_media': {'duration_us': source.duration_us, 'width': source.width, 'height': source.height,
                           'video_codec': source.video_codec, 'average_frame_rate': source.fps,
                           'nominal_frame_rate': source.nominal_fps, 'start_time': str(source.start_time_s),
                           'audio_tracks': len(source.audio_streams)},
        'requested_start_us': requested[0], 'requested_end_us': requested[1],
        'actual_start_us': actual[0], 'actual_end_us': actual[1],
        'pre_handle_us': handles[0], 'post_handle_us': handles[1],
        'audio': None if audio is None else {'mode': 'mix' if audio == MIX_ALL_TRACKS else 'track', 'track': track},
        'slice': {'sha256': sha256, 'bytes': size, 'duration_us': sliced_summary.duration_us,
                  'frame_rate': f'{rate.numerator}/{rate.denominator}',
                  'width': sliced_summary.width, 'height': sliced_summary.height},
    }


def slice_local_recording(
    source_path: Path,
    output_path: Path,
    *,
    start_us: int,
    end_us: int,
    pre_handle_us: int = DEFAULT_HANDLE_US,
    post_handle_us: int = DEFAULT_HANDLE_US,
    speech_audio_ordinal: int | str | None = None,
    cancel: threading.Event | None = None,
    ffmpeg_exe: Path | str | None = None,
    ffprobe_exe: Path | str | None = None,
) -> SlicedMedia:
    """Convert one range of a local recording into a Moment source.

    ``start_us``/``end_us`` count from the first frame of the file, as a player shows them.
    ``speech_audio_ordinal`` is an audio track number, or MIX_ALL_TRACKS.
    """
    ffmpeg, ffprobe = _tool('ffmpeg', ffmpeg_exe), _tool('ffprobe', ffprobe_exe)
    inspection = inspect_recording(source_path, ffprobe_exe=ffprobe)
    source = inspection.summary
    actual_start, actual_end = clamp_slice_window(
        start_us, end_us, source.duration_us, pre_handle_us=pre_handle_us, post_handle_us=post_handle_us)
    audio = _audio_choice(source, speech_audio_ordinal)
    out = Path(output_path)
    with _unfinished(out):
        rate = _normalize(inspection.path, out, ffmpeg=ffmpeg, source=source, start_us=actual_start,
                          duration_us=actual_end - actual_start, audio=audio, cancel=cancel)
    _, out_probe = _admit_output(out, ffprobe)
    if actual_end - actual_start - out_probe.duration_us > 2_000_000 / rate:
        # The recording ended before its reported duration.
        actual_end = actual_start + out_probe.duration_us
    if file_identity(inspection.path) != inspection.identity:
        out.unlink(missing_ok=True)
        raise SliceError('The recording changed while Clipline was reading it. Wait until recording has finished, then try again.',
                         code='SOURCE_CHANGED')
    sha256, size = hash_file(out), out.stat().st_size
    return SlicedMedia(
        path=out, sha256=sha256, size_bytes=size, probe=out_probe, origin=None,
        speech_audio_index=out_probe.audio_streams[0].index if out_probe.audio_streams else None,
        provenance=_provenance('local-recording', inspection.identity, requested=(start_us, end_us),
                               actual=(actual_start, actual_end), handles=(pre_handle_us, post_handle_us), audio=audio,
                               source=source, sliced_summary=out_probe, rate=rate, sha256=sha256, size=size),
    )


# The bundled Python reads no PYTHONPATH.
_RUN_WHEEL = 'import sys; sys.path.insert(0, sys.argv.pop(1)); import yt_dlp; yt_dlp.main()'


def ytdlp_python(python_exe: Path | str | None = None) -> tuple[str, str]:
    """The Python that can import yt-dlp, and the wheel it must load first ('' when it is installed)."""
    package = packaged_runtime.package_root()
    if package is None:
        return str(python_exe or sys.executable), ''
    layout = json.loads((package / packaged_runtime.PACKAGE_MANIFEST).read_text(encoding='utf8'))['layout']
    return str(package / layout['python']), str(package / layout['ytdlp_wheel'])


def ytdlp_command(python_exe: Path | str | None = None) -> list[str]:
    """yt-dlp from the package, as an installed program, or as a module of the helper Python."""
    python, wheel = ytdlp_python(python_exe)
    if wheel:
        return [python, '-c', _RUN_WHEEL, wheel]
    program = shutil.which('yt-dlp')
    if program:
        return [program]
    return [python, '-m', 'yt_dlp']


VOD_UNAVAILABLE = ('Clipline could not get this VOD from Twitch. It may have expired or been deleted, or the '
                   'connection failed. Check that it still plays on Twitch, then try again.')


PIECES_AT_ONCE = 8


def _get_piece(url: str) -> bytes:
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=30) as answer:
                return answer.read()
        except OSError as error:
            failure = error
    raise SliceError(VOD_UNAVAILABLE, code='VOD_UNAVAILABLE', detail=type(failure).__name__) from None


def _pieces(playlist: str, base: str, start: float, end: float):
    """The addresses that cover [start, end] seconds and where the first piece starts, or None if they cannot be joined."""
    at, length, pieces, first, header = 0.0, 0.0, [], None, None
    for line in playlist.splitlines():
        line = line.strip()
        if line.startswith('#EXTINF:'):
            length = float(line[8:].split(',')[0])
        elif line.startswith('#EXT-X-MAP:'):
            match = re.search(r'URI="([^"]+)"', line)
            if not match or header is not None or 'BYTERANGE=' in line:
                return None
            header = match.group(1)
        elif line.startswith(('#EXT-X-KEY:', '#EXT-X-BYTERANGE:', '#EXT-X-STREAM-INF:')):
            return None
        elif line.startswith('#EXT-X-DISCONTINUITY') and start < at < end:
            return None
        elif line and not line.startswith('#'):
            if at + length > start and at < end:
                first = at if first is None else first
                pieces.append(line)
            at += length
    if not pieces:
        return None
    return [urllib.parse.urljoin(base, piece) for piece in ([header] if header else []) + pieces], first


def _download_pieces(address: str, raw: Path, *, start_us: int, end_us: int, cancel) -> int | None:
    """Join only the pieces of a streamed VOD that hold this range. Returns where the range starts in the file."""
    if not urllib.parse.urlsplit(address).path.endswith('.m3u8'):
        return None
    found = _pieces(_get_piece(address).decode('utf-8', 'replace'), address, start_us / 1_000_000, end_us / 1_000_000)
    if found is None:
        return None
    addresses, first = found
    with raw.open('wb') as stream, ThreadPoolExecutor(PIECES_AT_ONCE) as pool:
        for index in range(0, len(addresses), PIECES_AT_ONCE):
            if cancel is not None and cancel.is_set():
                raise SliceError('Cancelled. Nothing was added.', code='CANCELLED')
            for piece in pool.map(_get_piece, addresses[index:index + PIECES_AT_ONCE]):
                stream.write(piece)
    return start_us - round(first * 1_000_000)


def _media_address(command: list[str], chosen: str, page: str) -> str:
    try:
        done = subprocess.run(command + ['--no-playlist', '--quiet', '--no-warnings', '--no-cache-dir', '-f', chosen, '-g', page],
                              capture_output=True, encoding='utf-8', errors='replace', creationflags=_CREATION_FLAGS, timeout=120)
    except subprocess.TimeoutExpired:
        return ''
    addresses = done.stdout.split()
    if done.returncode or not addresses:
        raise SliceError(VOD_UNAVAILABLE, code='VOD_UNAVAILABLE', detail=done.stderr.strip()[-600:])
    return addresses[0] if len(addresses) == 1 else ''


def slice_vod_range(
    vod: TwitchVod,
    output_path: Path,
    *,
    start_us: int,
    end_us: int,
    pre_handle_us: int = DEFAULT_HANDLE_US,
    post_handle_us: int = DEFAULT_HANDLE_US,
    marker_id: str | None = None,
    media_url: str | None = None,
    preview: bool = False,
    cancel: threading.Event | None = None,
    ffmpeg_exe: Path | str | None = None,
    ffprobe_exe: Path | str | None = None,
    python_exe: Path | str | None = None,
) -> SlicedMedia:
    """Download only [start - pre, end + post] of a Twitch VOD and convert it into a Moment source.

    ``media_url`` replaces the address yt-dlp reads; the stored origin always names the VOD itself.
    ``preview`` gets the small picture that is enough to look and listen. It is not converted, so it can start some
    seconds before the range.
    """
    ffmpeg, ffprobe = _tool('ffmpeg', ffmpeg_exe), _tool('ffprobe', ffprobe_exe)
    actual_start, actual_end = clamp_slice_window(
        start_us, end_us, vod.duration_us, pre_handle_us=pre_handle_us, post_handle_us=post_handle_us)
    out = Path(output_path)
    raw = out.with_name(f'.{out.stem}.{uuid.uuid4().hex[:8]}.raw.mp4')
    downloader = ytdlp_command(python_exe)
    chosen = ('worst[height>=360][vcodec^=avc1]/worst[vcodec^=avc1]/worst' if preview
              else 'bestvideo[vcodec^=avc1]+bestaudio[acodec^=mp4a]/best[ext=mp4]/best')
    command = downloader + [
        '--no-playlist', '--no-progress', '--quiet', '--no-part', '--no-cache-dir',
        '--download-sections', f'*{_seconds(actual_start)}-{_seconds(actual_end)}',
        '--force-keyframes-at-cuts',
        '--ffmpeg-location', str(ffmpeg),
        '-f', chosen,
        '--merge-output-format', 'mp4',
        '-o', str(raw),
        media_url or vod.source_url,
    ]
    wanted = actual_end - actual_start
    with _unfinished(out):
        offset = _download_pieces(_media_address(downloader, chosen, media_url or vod.source_url), raw,
                                  start_us=actual_start, end_us=actual_end, cancel=cancel)
        if offset is None:
            offset = 0
            try:
                _run_cancellable(command, folder=out.parent, cancel=cancel, timeout_seconds=900 + wanted / 1_000_000 * 4,
                                 failure=VOD_UNAVAILABLE)
            except SliceError as error:
                if error.code == 'SLICE_FAILED':
                    error.code = 'VOD_UNAVAILABLE'
                raise
        if not raw.is_file() or not raw.stat().st_size:
            raise SliceError(VOD_UNAVAILABLE, code='VOD_UNAVAILABLE')
        downloaded = probe_media_streams(raw, ffprobe_exe=ffprobe)
        # Twitch can report a VOD longer than the media it still serves.
        duration = min(wanted, downloaded.duration_us - offset)
        if duration <= 0:
            raise SliceError(VOD_UNAVAILABLE, code='VOD_UNAVAILABLE')
        if preview and downloaded.video_codec == 'h264' and downloaded.sample_aspect_ratio in ('1:1', 'N/A'):
            actual_start -= offset
            duration = min(wanted + offset, downloaded.duration_us, MAX_SLICE_DURATION_US)
            rate = _copy(raw, out, ffmpeg=ffmpeg, source=downloaded, duration_us=duration, cancel=cancel)
        else:
            rate = _normalize(raw, out, ffmpeg=ffmpeg, source=downloaded, start_us=offset, duration_us=duration,
                              audio=_audio_choice(downloaded, None), cancel=cancel)
    _, out_probe = _admit_output(out, ffprobe)
    actual_end = actual_start + duration
    origin = VodSliceOrigin(
        video_id=vod.id, source_url=vod.source_url,
        requested_start_us=start_us, requested_end_us=end_us,
        actual_start_us=actual_start, actual_end_us=actual_end,
        pre_handle_us=pre_handle_us, post_handle_us=post_handle_us, marker_id=marker_id,
    )
    sha256, size = hash_file(out), out.stat().st_size
    provenance = _provenance(
        'twitch-vod', {**asdict(vod), 'marker_id': marker_id}, requested=(start_us, end_us),
        actual=(actual_start, actual_end), handles=(pre_handle_us, post_handle_us),
        audio=_audio_choice(downloaded, None), source=downloaded, sliced_summary=out_probe, rate=rate,
        sha256=sha256, size=size)
    # The media facts of a VOD describe the downloaded range, not the whole VOD.
    provenance['original_media']['duration_us'] = vod.duration_us
    return SlicedMedia(
        path=out, sha256=sha256, size_bytes=size, probe=out_probe, origin=origin,
        speech_audio_index=out_probe.audio_streams[0].index if out_probe.audio_streams else None,
        provenance=provenance,
    )
