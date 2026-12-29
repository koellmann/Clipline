"""Tests for caption word audio audition extraction."""
import shutil
import subprocess
import wave

import pytest

from native.services.caption_audition import extract_audition_wav


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='ffmpeg required')
def test_extract_audition_wav_creates_bounded_mono_pcm(tmp_path):
    media = tmp_path / 'sample.mp4'
    subprocess.run([
        'ffmpeg', '-y', '-v', 'error',
        '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=30:duration=5',
        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=5',
        '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac',
        str(media),
    ], check=True)

    wav_path = extract_audition_wav(
        media,
        start_us=2_000_000,
        end_us=2_500_000,
        pad_us=500_000,
        output_dir=tmp_path / 'out',
    )
    assert wav_path.is_file()
    with wave.open(str(wav_path), 'rb') as w:
        assert w.getnchannels() == 1
        assert w.getframerate() == 48000
        duration_s = w.getnframes() / w.getframerate()
        assert 1.2 <= duration_s <= 1.8
