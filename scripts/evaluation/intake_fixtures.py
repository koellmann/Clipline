"""Synthetic intake fixtures with measurable timing: used by run_intake_matrix.py.

Every fixture carries the same landmarks so a slice can be checked without
reading pixels by eye:
- a white 64x64 box in the top-left corner during [t0, t0 + 0.2) of source time;
- a 2500 Hz burst on every audio track during the same interval;
- a steady identity tone per audio track (300 Hz + 200 Hz * track ordinal).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess

TRACK_TONES = (300, 500, 700, 900)
BURST_HZ = 2500
BURST_SECONDS = 0.2


@dataclass(frozen=True)
class Fixture:
    name: str
    filename: str
    duration: int
    t0: int
    size: str = '640x360'
    rate: str = '30'
    video: tuple[str, ...] = ('-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p')
    audio: tuple[str, ...] = ('-c:a', 'aac', '-b:a', '128k')
    tracks: int = 1
    track_titles: tuple[str, ...] = ()
    channels: int = 2
    video_filter: str = ''
    output: tuple[str, ...] = ()
    large: bool = False
    note: str = ''


def _video(f: Fixture) -> str:
    graph = (f'testsrc2=size={f.size}:rate={f.rate}:duration={f.duration},'
             'drawbox=x=0:y=0:w=64:h=64:color=black:t=fill,'
             f"drawbox=x=0:y=0:w=64:h=64:color=white:t=fill:enable='between(t,{f.t0},{f.t0 + BURST_SECONDS})'")
    return graph + (',' + f.video_filter if f.video_filter else '')


def _audio(f: Fixture, ordinal: int) -> str:
    one = (f'0.1*sin(2*PI*{TRACK_TONES[ordinal]}*t)'
           f'+0.6*sin(2*PI*{BURST_HZ}*t)*between(t,{f.t0},{f.t0 + BURST_SECONDS})')
    layout = {1: 'mono', 2: 'stereo', 6: '5.1'}[f.channels]
    return f"aevalsrc='{'|'.join([one] * f.channels)}':s=48000:d={f.duration}:c={layout}"


H264 = ('-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p')
OBS_TITLES = ('Stream mix', 'Mic', 'Game', 'Discord')

FIXTURES = (
    Fixture('h264-mp4-30', 'h264_30.mp4', 20, 10, note='already inside the direct profile'),
    Fixture('h264-mp4-5994', 'h264_5994.mp4', 20, 10, rate='60000/1001'),
    Fixture('hevc-8bit-mp4', 'hevc8.mp4', 20, 10, rate='60000/1001',
            video=('-c:v', 'libx265', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-tag:v', 'hvc1', '-x265-params', 'log-level=error')),
    Fixture('hevc-10bit-mkv', 'hevc10.mkv', 20, 10, rate='60',
            video=('-c:v', 'libx265', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p10le', '-x265-params', 'log-level=error')),
    Fixture('av1-mp4', 'av1.mp4', 20, 10, video=('-c:v', 'libsvtav1', '-preset', '10', '-pix_fmt', 'yuv420p', '-svtav1-params', 'lp=4')),
    Fixture('av1-10bit-mkv', 'av1_10.mkv', 20, 10, rate='60',
            video=('-c:v', 'libsvtav1', '-preset', '10', '-pix_fmt', 'yuv420p10le', '-svtav1-params', 'lp=4')),
    Fixture('vp9-webm', 'vp9.webm', 20, 10, video=('-c:v', 'libvpx-vp9', '-deadline', 'realtime', '-cpu-used', '8', '-b:v', '1M', '-pix_fmt', 'yuv420p'),
            audio=('-c:a', 'libopus', '-b:a', '96k')),
    Fixture('mpeg4-mov', 'mpeg4.mov', 20, 10, video=('-c:v', 'mpeg4', '-q:v', '5')),
    Fixture('prores-mov', 'prores.mov', 20, 10, video=('-c:v', 'prores_ks', '-profile:v', '2', '-pix_fmt', 'yuv422p10le'),
            audio=('-c:a', 'pcm_s16le')),
    Fixture('vfr-mkv', 'vfr.mkv', 20, 10, rate='60', video_filter="select='not(mod(n,3))+lt(mod(n,7),2)'",
            output=('-fps_mode', 'vfr'), note='irregular frame drops, nominal 60 fps'),
    Fixture('nonzero-start-mkv', 'start_offset.mkv', 20, 10, output=('-output_ts_offset', '37.5'),
            note='first timestamp is 37.5 s'),
    Fixture('anamorphic-mp4', 'anamorphic.mp4', 20, 10, size='720x480', video_filter='setsar=32/27'),
    Fixture('obs-4-track-mkv', 'obs_4track.mkv', 30, 15, size='1920x1080', rate='60', tracks=4, track_titles=OBS_TITLES,
            audio=('-c:a', 'aac', '-b:a', '160k'), note='OBS style: 4 x 48 kHz tracks, track 2 is the mic'),
    Fixture('surround-5.1-mp4', 'surround51.mp4', 20, 10, channels=6, audio=('-c:a', 'aac', '-b:a', '384k')),
    Fixture('no-audio-mp4', 'noaudio.mp4', 20, 10, tracks=0),
    Fixture('unicode-path-mkv', 'ストリーム récord/клип 录像 ünï.mkv', 20, 10, rate='60',
            video=('-c:v', 'libx265', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-x265-params', 'log-level=error')),
    Fixture('long-12-min-mkv', 'long_12min.mkv', 720, 400, size='1280x720', rate='60', tracks=2, track_titles=('Stream mix', 'Mic'),
            large=True),
    Fixture('long-65-min-mp4', 'long_65min.mp4', 3900, 3000, video=H264 + ('-crf', '32'), audio=('-c:a', 'aac', '-b:a', '64k'),
            large=True, note='low bitrate'),
    Fixture('over-2-gib-mkv', 'over_2gib.mkv', 300, 150, size='1920x1080', rate='60', video_filter='noise=alls=30:allf=t',
            video=('-c:v', 'h264_nvenc', '-preset', 'p1', '-rc', 'cbr', '-b:v', '64M', '-pix_fmt', 'yuv420p'),
            tracks=2, track_titles=('Stream mix', 'Mic'), large=True, note='larger than 2 GiB'),
    Fixture('engine-30-min-mkv', 'engine_30min.mkv', 1830, 900, size='1920x1080', rate='60000/1001',
            video_filter='noise=alls=12:allf=t',
            video=('-c:v', 'h264_nvenc', '-preset', 'p1', '-rc', 'vbr', '-cq', '24', '-pix_fmt', 'yuv420p'),
            tracks=2, track_titles=('Stream mix', 'Mic'), large=True, note='source for the 5/10/30 minute engine limits'),
)


def fixture_path(f: Fixture, small_dir: Path, large_dir: Path) -> Path:
    return (large_dir if f.large else small_dir) / f.filename


def build(f: Fixture, small_dir: Path, large_dir: Path, *, ffmpeg: str) -> Path:
    path = fixture_path(f, small_dir, large_dir)
    if path.is_file() and path.stat().st_size:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name('part-' + path.name)
    command = [ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', _video(f)]
    for ordinal in range(f.tracks):
        command += ['-f', 'lavfi', '-i', _audio(f, ordinal)]
    command += ['-map', '0:v:0']
    for ordinal in range(f.tracks):
        command += ['-map', f'{ordinal + 1}:a:0']
        if ordinal < len(f.track_titles):
            command += [f'-metadata:s:a:{ordinal}', f'title={f.track_titles[ordinal]}']
    command += [*f.video, *(f.audio if f.tracks else ()), *f.output, str(part)]
    subprocess.run(command, check=True)
    part.replace(path)
    return path


def build_refusals(directory: Path, *, ffmpeg: str) -> dict[str, Path]:
    """Inputs that must be refused in plain words."""
    directory.mkdir(parents=True, exist_ok=True)
    made = {}
    audio_only = directory / 'audio_only.m4a'
    if not audio_only.is_file():
        subprocess.run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=5',
                        '-c:a', 'aac', str(audio_only)], check=True)
    made['audio-only'] = audio_only
    text = directory / 'not_a_video.mp4'
    text.write_bytes(b'This is not a video file.\n' * 64)
    made['not-a-video'] = text
    empty = directory / 'empty.mkv'
    empty.write_bytes(b'')
    made['empty-file'] = empty
    hdr = directory / 'hdr_pq.mkv'
    if not hdr.is_file():
        subprocess.run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=30:duration=5',
                        '-c:v', 'libx265', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p10le',
                        '-x265-params', 'log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc', str(hdr)], check=True)
    made['hdr-pq'] = hdr
    huge = directory / 'too_large_8k.mp4'
    if not huge.is_file():
        subprocess.run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=7680x4320:rate=30:duration=1',
                        '-c:v', 'hevc_nvenc', '-preset', 'p1', '-pix_fmt', 'yuv420p', str(huge)], check=True)
    made['frame-larger-than-4k'] = huge
    truncated = directory / 'truncated.mp4'
    if not truncated.is_file():
        whole = directory / 'whole_for_truncation.mp4'
        subprocess.run([ffmpeg, '-y', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=30:duration=10',
                        '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', str(whole)], check=True)
        data = whole.read_bytes()
        truncated.write_bytes(data[:len(data) // 3])
        whole.unlink()
    made['truncated-mp4'] = truncated
    return made
