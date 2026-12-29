"""Transient short WAV snippet extraction for caption word audition.

Extracts a bounded [start - pad, end + pad] mono 48 kHz WAV into a temporary
file so caption repair audition never holds locks on the canonical source file
or conflicts with ``_source_read_guard``.
"""
from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

from native.services.tools import TOOLS


DEFAULT_PAD_US = 500_000  # 0.5 seconds before/after the word
MAX_SNIPPET_US = 15_000_000  # 15 seconds maximum audition snippet


def extract_audition_wav(
    source_path: Path,
    start_us: int,
    end_us: int,
    *,
    pad_us: int = DEFAULT_PAD_US,
    audio_stream_ordinal: int = 0,
    output_dir: Path | None = None,
    ffmpeg_exe: Path | str | None = None,
) -> Path:
    """Write a transient PCM WAV around [start_us, end_us] for instant playback."""
    if start_us < 0 or end_us < start_us:
        raise ValueError('Invalid word timing interval for audition.')
    ffmpeg = str(ffmpeg_exe or shutil.which(TOOLS.ffmpeg) or '')
    if not ffmpeg:
        raise RuntimeError('FFmpeg is required for caption audio audition.')
    clip_start = max(0, start_us - max(0, pad_us))
    clip_end = end_us + max(0, pad_us)
    duration_us = min(MAX_SNIPPET_US, max(250_000, clip_end - clip_start))
    target_dir = Path(output_dir) if output_dir else Path(tempfile.gettempdir()) / 'clipline-audition'
    target_dir.mkdir(parents=True, exist_ok=True)
    wav_path = target_dir / f'audition-{uuid.uuid4().hex[:10]}.wav'
    cmd = [
        ffmpeg, '-y', '-v', 'error',
        '-ss', f'{clip_start / 1_000_000:.6f}',
        '-i', str(source_path),
        '-t', f'{duration_us / 1_000_000:.6f}',
        '-map', f'0:a:{audio_stream_ordinal}',
        '-vn', '-ac', '1', '-ar', '48000', '-c:a', 'pcm_s16le',
        str(wav_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if proc.returncode != 0 or not wav_path.is_file():
        raise RuntimeError(f'Audio audition extraction failed: {proc.stderr.strip()[:200]}')
    return wav_path
