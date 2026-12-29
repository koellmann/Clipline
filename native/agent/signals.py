"""Sound levels and picture change of a recording, read once in a stream and kept in the work folder.

One pass over the file. The picture uses key frames only, so a long recording is not decoded in full.
"""
from __future__ import annotations

from array import array
import base64
from dataclasses import dataclass
import hashlib
import json
import math
from operator import mul
import os
from pathlib import Path
import re
import tempfile
import zlib

from native.agent.media import AnalysisError, probe, run_ffmpeg
from native.services.tools import ffprobe_beside
from native.services.vod_slicer import file_identity

VERSION = 1
RATE = 16000
FRAME = 320
FRAMES_PER_SECOND = RATE // FRAME
FLOOR_DB = -90.0
_FULL_SCALE = 32768.0 ** 2
# Up to this length every picture is decoded; longer recordings use key frames only.
_EVERY_PICTURE_SECONDS = 180

_sum_of_products = getattr(math, 'sumprod', None) or (lambda a, b: sum(map(mul, a, b)))


@dataclass(frozen=True)
class Signals:
    duration: float
    # Tenths of a decibel below full scale for every 20 ms.
    level: array
    voice: array
    bright: array
    # (seconds, mean brightness 0-255, mean change against the picture before 0-255)
    pictures: list
    microphone: bool
    has_sound: bool
    has_picture: bool


def _pack(values: array) -> str:
    return base64.b85encode(zlib.compress(values.tobytes(), 6)).decode('ascii')


def _unpack(text: str) -> array:
    values = array('h')
    values.frombytes(zlib.decompress(base64.b85decode(text)))
    return values


def write_json(path: Path, value) -> None:
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.stem, suffix='.tmp')
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def read_json(path: Path):
    try:
        return json.loads(path.read_text('utf-8'))
    except (OSError, ValueError):
        return None


def media_key(media: Path) -> str:
    try:
        identity = file_identity(media)
    except OSError:
        raise AnalysisError(f'The file {Path(media).name} is missing.', code='MISSING') from None
    parts = [VERSION, identity['bytes'], identity['modified_ns'], identity['sample_sha256']]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:24]


class _Levels:
    """Turns three interleaved 16-bit channels into one level per channel for every 20 ms."""
    CHANNELS = 3

    def __init__(self):
        self.tracks = [array('h') for _ in range(self.CHANNELS)]
        self.rest = b''

    def feed(self, data: bytes) -> None:
        data = self.rest + data
        block = FRAME * self.CHANNELS * 2
        usable = len(data) - len(data) % block
        self.rest = data[usable:]
        samples = array('h')
        samples.frombytes(data[:usable])
        for channel, track in enumerate(self.tracks):
            one = samples[channel::self.CHANNELS].tolist()
            for at in range(0, len(one), FRAME):
                frame = one[at:at + FRAME]
                power = _sum_of_products(frame, frame) / FRAME / _FULL_SCALE
                track.append(round(10 * max(FLOOR_DB, 10 * math.log10(power))) if power else round(10 * FLOOR_DB))


def _pictures(log: Path) -> list:
    found, seconds, luma = [], None, None
    with log.open(encoding='ascii', errors='replace') as lines:
        for line in lines:
            if line.startswith('frame:'):
                match = re.search(r'pts_time:\s*(-?[\d.]+)', line)
                seconds = float(match.group(1)) if match else None
            elif line.startswith('lavfi.signalstats.YAVG='):
                luma = float(line.split('=')[1])
            elif line.startswith('lavfi.signalstats.YDIF=') and seconds is not None:
                found.append((round(seconds, 2), round(luma or 0, 1), round(float(line.split('=')[1]), 2)))
    return found


def _measure(media: Path, ffmpeg, folder: Path) -> Signals:
    facts = probe(media, ffprobe_beside(ffmpeg))
    arguments = ['-v', 'error', '-threads', '2']
    if facts.has_video and facts.duration > _EVERY_PICTURE_SECONDS:
        arguments += ['-discard:v', 'nokey', '-skip_frame:v', 'nokey']
    arguments += ['-i', str(Path(media).resolve()), '-filter_threads', '1', '-filter_complex_threads', '1']
    levels = _Levels()
    microphone = next((track for track in facts.audio if track.is_microphone), None)
    if facts.audio:
        whole = 0
        spoken = microphone.ordinal if microphone else 0
        mono = f'aresample={RATE}:async=1:first_pts=0,aformat=sample_fmts=flt:channel_layouts=mono'
        source = (f'[0:a:0]{mono},asplit=3[l][m][n]' if whole == spoken else
                  f'[0:a:{whole}]{mono}[l];[0:a:{spoken}]{mono},asplit=2[m][n]')
        arguments += ['-filter_complex',
                      f'{source};[l]highpass=f=50[a];[m]highpass=f=250,lowpass=f=3500[b];'
                      '[n]highpass=f=2000:p=2,lowpass=f=6000[c];[a][b][c]join=inputs=3:channel_layout=3.0:map=0.0-FL|1.0-FR|2.0-FC[out]',
                      '-map', '[out]', '-c:a', 'pcm_s16le', '-f', 's16le', 'pipe:1']
    with tempfile.TemporaryDirectory(dir=folder, prefix='signals-') as temporary:
        if facts.has_video:
            sample = '' if facts.duration > _EVERY_PICTURE_SECONDS else 'fps=2,'
            arguments += ['-map', '0:v:0', '-an', '-vf',
                          f'{sample}scale=160:90:flags=fast_bilinear,format=yuv420p,signalstats,'
                          'metadata=mode=print:file=pictures.txt', '-f', 'null', '-']
        run_ffmpeg(ffmpeg, arguments, folder=Path(temporary), on_output=levels.feed,
                   chunk=RATE * 2 * _Levels.CHANNELS, name=Path(media).name)
        log = Path(temporary) / 'pictures.txt'
        pictures = _pictures(log) if log.is_file() else []
    level, voice, bright = levels.tracks
    return Signals(facts.duration, level, voice, bright, pictures, microphone is not None,
                   any(value > 10 * FLOOR_DB for value in level), bool(pictures))


def read_signals(media: Path, *, ffmpeg, workdir: Path) -> Signals:
    folder = Path(workdir)
    folder.mkdir(parents=True, exist_ok=True)
    kept = folder / f'signals-{media_key(media)}.json'
    value = read_json(kept)
    if value:
        return Signals(value['duration'], _unpack(value['level']), _unpack(value['voice']), _unpack(value['bright']),
                       value['pictures'], value['microphone'], value['has_sound'], value['has_picture'])
    found = _measure(media, ffmpeg, folder)
    write_json(kept, {
        'duration': found.duration, 'level': _pack(found.level), 'voice': _pack(found.voice),
        'bright': _pack(found.bright), 'pictures': found.pictures, 'microphone': found.microphone,
        'has_sound': found.has_sound, 'has_picture': found.has_picture,
    })
    return found
