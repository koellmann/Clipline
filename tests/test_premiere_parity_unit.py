"""Unit tests for 4K Premiere-parity export recipes, Signature Kit profiles, and yellow hooks."""
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from native.services.caption_runtime import load_caption_runtime
from native.services.export_recipes import (
    GPU_RECIPE_ID,
    MASTER_4K_RECIPE_ID,
    SOFTWARE_RECIPE_ID,
    export_recipe,
)
from native.services.signature_kit import build_signature_profile, create_signature_template
from native.services.workspace_creative import TitleDraft


def test_4k_master_export_recipes_match_premiere_reference():
    r = export_recipe(MASTER_4K_RECIPE_ID)
    assert r['h264Profile'] == 'main'
    assert r['bitrateKbps'] == 50000
    assert r['gpuRendering'] == 'auto'
    assert r['hardwareEncoding'] == 'auto'
    assert r['burnCaptions'] is True
    assert r['audio'] == {'codec': 'aac', 'sample_rate': 48000, 'channels': 2, 'bitrate_kbps': 320}
    assert 'loudnessLufs' not in r

    # Existing legacy recipes remain byte-for-byte unchanged
    assert set(export_recipe(SOFTWARE_RECIPE_ID)) == {
        'id', 'format', 'range', 'gpuRendering', 'hardwareEncoding', 'burnCaptions', 'audio', 'scale',
    }
    assert export_recipe(GPU_RECIPE_ID)['gpuRendering'] == 'auto'


def test_yellow_hook_banner_draft_fields():
    draft = TitleDraft(
        kind='hook',
        recipe='manual',
        text='Day 15 of asking for Tim Dillon in GTA 6',
        evidence_confirmed=True,
        duration=3.5,
        placement='upper_middle',
        style='yellow_pill',
    )
    fields = draft.command_fields()
    assert fields['placement'] == 'upper_middle'
    assert fields['style'] == 'yellow_pill'
    assert fields['durationSeconds'] == 3.5

    classic = TitleDraft('hook', 'H04', 'i picked the worst time to reload', True, 2.0, 'top', '', 'classic')
    assert 'style' not in classic.command_fields()


def test_caption_runtime_schema3_accepts_max_words(tmp_path):
    worker = tmp_path / 'worker.py'
    backend = tmp_path / 'backend.py'
    evidence = tmp_path / 'evidence.py'
    for p in (worker, backend, evidence):
        p.write_text('# stub', encoding='utf8')
    pin = 'a' * 64
    manifest = {
        'schema': 3,
        'purpose': 'caption-test',
        'display_name': 'Best Local (Viral 4-Word)',
        'profile': {'path': str(tmp_path / 'profile.json'), 'sha256': pin},
        'python': {'path': str(tmp_path / 'python.exe'), 'sha256': pin},
        'worker': {'path': str(worker), 'sha256': pin},
        'ffmpeg': {'path': str(tmp_path / 'ffmpeg.exe'), 'sha256': pin},
        'ffprobe': {'path': str(tmp_path / 'ffprobe.exe'), 'sha256': pin},
        'vocabulary_hints': 'faster-whisper.hotwords.v1',
        'assets_verified': [
            {'path': str(worker), 'sha256': pin},
            {'path': str(backend), 'sha256': pin},
            {'path': str(evidence), 'sha256': pin},
        ],
        'observed_utc': '2026-12-03T19:00:00Z',
        'limits': {'max_seconds': 180},
        'caption_projection_profile': {
            'rules': {
                'maxChars': 32, 'lines': 2, 'minDurationUs': 200000,
                'maxDurationUs': 3000000, 'gapFrames': 0, 'breakPauseUs': 400000,
                'maxWords': 4,
            },
            'defaultSettings': '',
        },
    }
    path = tmp_path / 'caption.json'
    path.write_text(json.dumps(manifest), encoding='utf8')
    loaded = load_caption_runtime(path)
    assert loaded.projection['rules']['maxWords'] == 4


def test_build_signature_profile_and_template_invocation(tmp_path):
    profile = build_signature_profile(source_width=1920, source_height=1080)
    assert profile['source_width'] == 1920
    assert profile['source_height'] == 1080
    assert 'gameplay' in profile['regions']

    seed = tmp_path / 'clip.mp4'
    seed.write_bytes(b'stub')
    helper = tmp_path / 'clipline-creator-kit.exe'
    helper.write_bytes(b'stub')
    out = tmp_path / 'out.fcproj'

    class FakeProc:
        returncode = 0
        stdout = json.dumps({'status': 'pass', 'layoutStyle': 'tall'})
        stderr = ''

    with patch('native.services.signature_kit.subprocess.run', return_value=FakeProc()) as run_mock:
        receipt = create_signature_template(helper, seed, out, profile=profile, layout_style='tall')
        assert receipt['layoutStyle'] == 'tall'
        argv = run_mock.call_args.args[0]
        assert argv[1] == 'init-signature'
        assert argv[4] == 'tall'
