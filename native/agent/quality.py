"""Prove that finished clips are fit to post: decode every file once in full and compare it with what was asked for."""
from __future__ import annotations

from fractions import Fraction
import math
from pathlib import Path
import re

from native.agent.media import AnalysisError, MediaFacts, probe, run_ffmpeg
from native.services.export_recipes import LOUDNESS

LOUDNESS_TARGET = LOUDNESS['target_lufs']
LOUDNESS_TOLERANCE = 2.5
# Shares of a portrait picture that TikTok, Reels and Shorts put buttons and text over. The apps publish no
# common numbers; these follow the widest published guidance (Meta and YouTube for top and bottom).
APP_AREAS = {'top': 0.14, 'bottom': 0.35, 'right': 0.12, 'left': 0.04}
# The column of buttons does not reach above this height.
_BUTTONS_FROM = 0.45
_KNOWN = {'duration', 'width', 'height', 'size', 'fps', 'captions', 'loudness', 'app_areas', 'files', 'landscape', 'portrait'}
_BOX_KEYS = ({'x', 'y', 'w', 'h'}, {'x', 'y', 'width', 'height'}, {'left', 'top', 'right', 'bottom'})


def _expected_for(expected: dict, path: Path, place: int, facts: MediaFacts) -> dict:
    """Shared values, then the values for this file: by position or name in ``files``, or by picture shape."""
    shape = 'portrait' if facts.has_video and facts.height > facts.width else 'landscape'
    own = expected.get(shape) or {}
    files = expected.get('files')
    if isinstance(files, dict):
        own = next((files[key] for key in (str(path), path.name, path.stem, shape) if key in files), own)
    elif files:
        own = files[place] if place < len(files) else own
    return {**{key: value for key, value in expected.items() if key not in ('files', 'landscape', 'portrait')}, **own}


def _size(expected: dict) -> tuple[int, int] | None:
    size = expected.get('size')
    if isinstance(size, str):
        size = re.split(r'\s*[x×]\s*', size.strip().lower())
    if size:
        return int(size[0]), int(size[1])
    if expected.get('width') and expected.get('height'):
        return int(expected['width']), int(expected['height'])
    return None


def _box(caption, width: int, height: int) -> tuple[float, float, float, float]:
    """Left, top, right and bottom as shares of the picture. Values above 2 are pixels."""
    where = caption
    if isinstance(caption, dict):
        where = caption.get('box', caption)
    if isinstance(where, dict):
        keys = next((keys for keys in _BOX_KEYS if keys <= where.keys()), None)
        if keys is None:
            raise AnalysisError('A caption position needs x, y, w and h, or left, top, right and bottom.', code='EXPECTED')
        if 'left' in keys:
            sides = [float(where[key]) for key in ('left', 'top', 'right', 'bottom')]
        else:
            x, y = float(where['x']), float(where['y'])
            sides = [x, y, x + float(where['w' if 'w' in keys else 'width']), y + float(where['h' if 'h' in keys else 'height'])]
    else:
        x, y, w, h = map(float, where)
        sides = [x, y, x + w, y + h]
    if max(map(abs, sides)) > 2:
        sides = [sides[0] / width, sides[1] / height, sides[2] / width, sides[3] / height]
    return tuple(sides)


def _check_captions(expected, facts, problem, areas) -> int:
    captions = expected['captions']
    if isinstance(captions, dict) or (captions and not isinstance(captions[0], (dict, list, tuple))):
        captions = [captions]
    for caption in captions:
        left, top, right, bottom = _box(caption, facts.width, facts.height)
        at = caption.get('start') if isinstance(caption, dict) else None
        slack = 0.001
        if left < -slack or top < -slack or right > 1 + slack or bottom > 1 + slack:
            problem('caption_outside_picture', f'A caption reaches outside the picture (left {left:.0%}, top {top:.0%}, '
                    f'right {right:.0%}, bottom {bottom:.0%}).', at)
            continue
        if facts.height <= facts.width:
            continue
        covered = []
        if top < areas['top'] - slack:
            covered.append('the top bar')
        if bottom > 1 - areas['bottom'] + slack:
            covered.append('the text at the bottom')
        if left < areas['left'] - slack:
            covered.append('the left edge')
        if right > 1 - areas['right'] + slack and bottom > _BUTTONS_FROM:
            covered.append('the buttons on the right')
        if covered:
            problem('caption_under_app', f'Phone apps can cover this caption with {" and ".join(covered)} (it reaches from '
                    f'{left:.0%} to {right:.0%} across and {top:.0%} to {bottom:.0%} down).', at)
    return len(captions)


def _stretches(log: str, begin: str, finish: str, duration: float) -> list[tuple[float, float]]:
    found, open_at = [], None
    for name, value in re.findall(rf'({begin}|{finish}):\s*(-?[\d.]+)', log):
        if name == begin:
            open_at = max(0.0, float(value))
        elif open_at is not None:
            found.append((round(open_at, 2), round(float(value), 2)))
            open_at = None
    if open_at is not None:
        found.append((round(open_at, 2), round(duration, 2)))
    return found


def _last(pattern: str, text: str) -> float | None:
    found = re.findall(pattern, text)
    try:
        value = float(found[-1]) if found else None
    except ValueError:
        return None
    return value if value is not None and math.isfinite(value) else None


def _decode(path: Path, facts: MediaFacts, ffmpeg) -> tuple[str, int]:
    arguments = ['-loglevel', 'level+info', '-threads', '2', '-i', str(path.resolve()), '-filter_threads', '1']
    if facts.has_video:
        arguments += ['-map', '0:v:0', '-vf', 'scale=w=480:h=480:force_original_aspect_ratio=decrease:flags=bilinear,'
                      'blackdetect=d=0.2:pic_th=0.98:pix_th=0.06,freezedetect=n=-60dB:d=1', '-fps_mode', 'passthrough']
    if facts.audio:
        arguments += ['-map', '0:a:0', '-af', 'ebur128=peak=true:framelog=quiet,astats=measure_perchannel=RMS_level:'
                      'measure_overall=Peak_level+Flat_factor,silencedetect=n=-50dB:d=0.3']
    progress = []
    log = run_ffmpeg(ffmpeg, arguments + ['-f', 'null', '-progress', 'pipe:1', '-'], on_output=progress.append, name=path.name)
    frames = re.findall(rb'frame=\s*(\d+)', b''.join(progress))
    return log, int(frames[-1]) if frames else 0


def _check_file(path: Path, facts: MediaFacts, expected: dict, ffmpeg, problem) -> dict:
    measured = {'duration': round(facts.duration, 3)}
    skipped = []
    log, frames = _decode(path, facts, ffmpeg)
    faults = [line for line in log.splitlines() if '[error]' in line or '[fatal]' in line]
    if faults:
        problem('damaged', f'FFmpeg reports {len(faults)} errors while it reads this file: {faults[0].split("] ")[-1][:160]}')
    measured['decode_errors'] = len(faults)

    if not facts.has_video:
        problem('no_picture', 'This file has no picture.')
    else:
        width, height = (facts.height, facts.width) if facts.rotation % 180 else (facts.width, facts.height)
        picture = facts.video_duration or facts.duration
        measured.update(width=width, height=height, fps=round(facts.fps or 0, 3), frames=frames, picture_duration=round(picture, 3))
        size = _size(expected)
        if size is None:
            skipped.append('size')
        elif size != (width, height):
            problem('wrong_size', f'The picture is {width}x{height}, not {size[0]}x{size[1]}.')
        if not expected.get('fps'):
            skipped.append('fps')
        elif abs((facts.fps or 0) - float(Fraction(str(expected['fps'])))) > 0.05:
            problem('wrong_frame_rate', f'The frame rate is {facts.fps or 0:.2f}, not {float(Fraction(str(expected["fps"]))):.2f}.')
        if facts.fps and abs(frames / facts.fps - picture) > max(0.1, 3 / facts.fps):
            problem('missing_frames', f'{frames} pictures were read; {picture:.2f} s need {picture * facts.fps:.0f}.')
        measured['black'] = _stretches(log, 'black_start', 'black_end', picture)
        for start, end in measured['black']:
            problem('black_picture', f'The picture is black for {end - start:.1f} s.', start)
        measured['frozen'] = _stretches(log, 'freeze_start', 'freeze_end', picture)
        for start, end in measured['frozen']:
            if not any(first <= start + 0.1 and end - 0.1 <= last for first, last in measured['black']):
                problem('frozen_picture', f'The picture stands still for {end - start:.1f} s.', start)
        if expected.get('captions'):
            measured['captions_checked'] = _check_captions(expected, facts, problem, {**APP_AREAS, **(expected.get('app_areas') or {})})
        else:
            skipped.append('captions')

    if not expected.get('duration'):
        skipped.append('duration')
    else:
        allowed = max(0.12, 2 / facts.fps) if facts.fps else 0.12
        if abs(facts.duration - float(expected['duration'])) > allowed:
            problem('wrong_length', f'The clip is {facts.duration:.2f} s long, not {float(expected["duration"]):.2f} s.')

    if not facts.audio:
        problem('no_sound', 'This file has no sound track.')
    else:
        _check_sound(facts, expected, log, measured, problem)
    if skipped:
        measured['not_checked'] = skipped
    return measured


def _check_sound(facts: MediaFacts, expected: dict, log: str, measured: dict, problem) -> None:
    sound = facts.audio[0]
    length = sound.duration or facts.duration
    summary = log.rsplit('Summary:', 1)[-1]
    loudness, true_peak = _last(r'\bI:\s+(-?[\d.]+|-inf|nan) LUFS', summary), _last(r'Peak:\s+(-?[\d.]+|-?inf) dBFS', summary)
    sample_peak = _last(r'Peak level dB:\s+(-?[\d.]+|-?inf)', log)
    flat = _last(r'Flat factor:\s+([\d.]+)', log)
    sides = [float(v) for v in re.findall(r'RMS level dB:\s+(-?[\d.]+|-inf)', log)]
    measured.update(sound_duration=round(length, 3), loudness_lufs=loudness, true_peak_dbtp=true_peak, sample_peak_dbfs=sample_peak)
    if sample_peak is None or sample_peak < -60 or loudness is None or loudness <= -69:
        problem('silent', 'The sound track holds no audible sound.')
        return
    target = float(expected.get('loudness') or LOUDNESS_TARGET)
    if abs(loudness - target) > LOUDNESS_TOLERANCE:
        way = 'quiet' if loudness < target else 'loud'
        problem(f'too_{way}', f'The loudness is {loudness:.1f} LUFS, {abs(loudness - target):.1f} dB too {way} for the target of {target:.0f}.')
    if (true_peak or -99) > 0 or (sample_peak > -0.05 and (flat or 0) > 1):
        problem('clipping', f'The sound is clipped: the true peak is {true_peak:.1f} dBTP, it should stay below -1.')
    if len(sides) == 2 and max(sides) > -60 and abs(sides[0] - sides[1]) > 20:
        problem('one_sided_sound', f'The {"right" if sides[0] > sides[1] else "left"} side is almost silent.')
    if facts.has_video:
        picture = facts.video_duration or facts.duration
        late = sound.start - facts.video_start
        measured['sound_starts_after_picture'] = round(late, 3)
        if abs(late) > 0.06:
            problem('sound_offset', f'The sound starts {abs(late) * 1000:.0f} ms {"after" if late > 0 else "before"} the picture.')
        if abs(length - picture) > 0.1:
            problem('sound_length', f'The sound is {length:.2f} s long and the picture is {picture:.2f} s long.')
    silence = _stretches(log, 'silence_start', 'silence_end', length)
    measured['silence'] = silence
    for start, end in silence:
        if start < 0.05 and end - start > 0.5:
            problem('silence_at_start', f'The clip starts with {end - start:.1f} s of silence.', start)
        elif end > length - 0.1 and end - start > 0.8:
            problem('silence_at_end', f'The clip ends with {end - start:.1f} s of silence.', start)


def check_export(files: list[Path], *, expected: dict, ffmpeg: Path, ffprobe: Path) -> dict:
    """Return {ok, problems, measurements}. ``ok`` is true only when every file opened and nothing was found.

    ``expected`` holds any of: duration (seconds), size [w, h] or width and height, fps, loudness (LUFS, -14 when
    missing), captions, app_areas. ``captions`` is a box or a list of boxes: {x, y, w, h} or {left, top, right,
    bottom}, as shares of the picture or in pixels, with an optional ``start`` in seconds. Values for one file go
    into ``landscape`` and ``portrait``, or into ``files`` (a list in the same order, or a dict by file name).
    A check without an expected value is listed in the measurements under ``not_checked``, and expected values with
    another name under ``expected_not_used``.
    """
    unknown = sorted(set(expected) - _KNOWN)
    problems, measurements = [], []
    if not files:
        problems.append({'code': 'no_files', 'detail': 'There is no file to check.'})
    for place, path in enumerate(map(Path, files)):
        def problem(code, detail, at=None):
            problems.append({'code': code, 'detail': detail, 'file': str(path), **({} if at is None else {'at': at})})
        try:
            facts = probe(path, ffprobe)
            measured = _check_file(path, facts, _expected_for(expected, path, place, facts), ffmpeg, problem)
        except AnalysisError as failed:
            if failed.code in ('TOOLS', 'EXPECTED'):
                raise
            problem('cannot_open', str(failed))
            measured = {}
        measurements.append({'file': str(path), **measured})
    lengths = [m['duration'] for m in measurements if 'duration' in m]
    if len(lengths) > 1 and max(lengths) - min(lengths) > 0.12:
        problems.append({'code': 'lengths_differ', 'detail': f'The files are {" and ".join(f"{s:.2f} s" for s in lengths)} long.'})
    return {'ok': not problems, 'problems': problems, 'measurements': {
        'files': measurements, **({'expected_not_used': unknown} if unknown else {})}}
