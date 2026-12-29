"""Tests for Twitch VODs, VOD markers, range slicing, and multi-track OBS intake."""
from fractions import Fraction
import json
import shutil
import sqlite3
import subprocess
import urllib.error
from unittest.mock import patch

import pytest

from native.core.twitch_inbox import (
    TwitchVod,
    TwitchVodMarker,
    VodSliceOrigin,
    parse_vod_duration_us,
)
from native.services import twitch_api
from native.core.creator_library import CreatorLibrary, FingerprintMismatch
from native.services.twitch_intake_client import (
    MOMENT_SOURCE_PROFILE, PROFILE, IntakeError, RecordingRefused, classify_long_probe, classify_probe,
)
from native.services.vod_slicer import (
    MIX_ALL_TRACKS,
    SliceError,
    clamp_slice_window,
    inspect_recording,
    marker_window,
    probe_media_streams,
    slice_local_recording,
    target_frame_rate,
)


def test_parse_vod_duration_us():
    assert parse_vod_duration_us('3h22m14s') == ((3 * 3600) + (22 * 60) + 14) * 1_000_000
    assert parse_vod_duration_us('45m10s') == ((45 * 60) + 10) * 1_000_000
    assert parse_vod_duration_us('30s') == 30_000_000
    with pytest.raises(ValueError):
        parse_vod_duration_us('')
    with pytest.raises(ValueError):
        parse_vod_duration_us('invalid')


def test_twitch_vod_and_marker_from_helix():
    vod = TwitchVod.from_helix({
        'id': '2345678901',
        'user_id': '12345',
        'user_login': 'deutschmark',
        'title': 'Helldivers 2 Marathon',
        'created_at': '2026-11-30T20:00:00Z',
        'duration': '4h10m5s',
        'view_count': 4200,
        'url': 'https://www.twitch.tv/videos/2345678901',
        'thumbnail_url': 'https://static-cdn.jtvnw.net/thumb.jpg',
    })
    assert vod.id == '2345678901'
    assert vod.duration_us == ((4 * 3600) + (10 * 60) + 5) * 1_000_000

    marker = TwitchVodMarker.from_helix({
        'id': 'm-1',
        'created_at': '2026-11-30T21:15:00Z',
        'position_seconds': 4500,
        'description': 'insane clutch',
        'URL': 'https://www.twitch.tv/videos/2345678901?t=1h15m0s',
    }, video_id='2345678901')
    assert marker.position_us == 4_500_000_000
    assert marker.description == 'insane clutch'


def test_vods_page_and_vod_markers_pagination():
    with patch.object(twitch_api, '_get', return_value={
        'data': [{
            'id': '999',
            'user_id': '42',
            'user_login': 'mark',
            'title': 'Stream 1',
            'created_at': '2026-12-01T18:00:00Z',
            'duration': '2h0m0s',
            'view_count': 100,
            'url': 'https://www.twitch.tv/videos/999',
        }],
        'pagination': {'cursor': 'next-page-token'},
    }):
        page = twitch_api.vods_page('42', first=10)
        assert len(page.items) == 1
        assert page.items[0].id == '999'
        assert page.next_cursor == 'next-page-token'

    with patch.object(twitch_api, '_get', return_value={
        'data': [{
            'user_id': '42',
            'videos': [{
                'video_id': '999',
                'markers': [
                    {'id': 'b', 'created_at': '2026-12-01T19:00:00Z', 'position_seconds': 3600, 'description': 'late'},
                    {'id': 'a', 'created_at': '2026-12-01T18:10:00Z', 'position_seconds': 600, 'description': 'early'},
                ],
            }],
        }],
        'pagination': {},
    }):
        markers = twitch_api.vod_markers('999')
        assert [m.id for m in markers] == ['a', 'b']


def test_clamp_slice_window_handles():
    # Near start clamps pre-handle to 0
    assert clamp_slice_window(2_000_000, 12_000_000, 60_000_000) == (0, 17_000_000)
    # Near end clamps post-handle to total duration
    assert clamp_slice_window(50_000_000, 58_000_000, 60_000_000) == (45_000_000, 60_000_000)
    # A VOD shorter than the range and its handles gives the whole VOD
    assert clamp_slice_window(1_000_000, 30_000_000, 8_000_000) == (0, 8_000_000)
    with pytest.raises(SliceError):
        clamp_slice_window(10_000_000, 10_000_000, 60_000_000)
    with pytest.raises(SliceError, match='after the end'):
        clamp_slice_window(70_000_000, 80_000_000, 60_000_000)


def test_range_longer_than_a_moment_names_the_real_limit():
    limit = MOMENT_SOURCE_PROFILE['max_duration_us']
    assert clamp_slice_window(0, limit, 4 * limit, pre_handle_us=0, post_handle_us=0) == (0, limit)
    with pytest.raises(SliceError) as refusal:
        clamp_slice_window(0, limit, 4 * limit)
    assert refusal.value.code == 'RANGE_TOO_LONG'
    assert f'{limit // 60_000_000} min' in str(refusal.value)


def test_marker_window_is_clamped_to_the_vod():
    vod = 3600_000_000
    assert marker_window(4_000_000, vod) == (0, 19_000_000)
    assert marker_window(3595_000_000, vod) == (3565_000_000, vod)
    assert marker_window(3_000_000, 8_000_000) == (0, 8_000_000)
    with pytest.raises(SliceError, match='after the end'):
        marker_window(vod, vod)


def _markers(*markers):
    return {'data': [{'user_id': '42', 'videos': [{'video_id': '999', 'markers': list(markers)}]}], 'pagination': {}}


def test_duplicate_markers_are_kept_once_by_marker_id():
    first = {'id': 'a', 'created_at': '2026-12-01T18:10:00Z', 'position_seconds': 600, 'description': 'early'}
    same_position = {**first, 'id': 'b'}
    pages = [{**_markers(first, dict(first), same_position), 'pagination': {'cursor': 'next'}}, _markers(dict(first))]
    with patch.object(twitch_api, '_get', side_effect=pages):
        markers = twitch_api.vod_markers('999')
    assert [m.id for m in markers] == ['a', 'b']


def test_expired_vod_and_missing_marker_permission_are_distinct_plain_states():
    def helix_failure(code):
        error = RuntimeError(f'Twitch API error {code}')
        error.__cause__ = urllib.error.HTTPError('https://api.twitch.tv', code, 'x', None, None)
        return error
    with patch.object(twitch_api, '_get', side_effect=helix_failure(404)):
        with pytest.raises(twitch_api.VodUnavailable, match='already saved are not affected'):
            twitch_api.vod_markers('999')
    missing_scope = twitch_api.TwitchAuthError('Twitch session expired')
    missing_scope.__cause__ = urllib.error.HTTPError('https://api.twitch.tv', 401, 'x', None, None)
    for failure in (helix_failure(403), missing_scope):
        with patch.object(twitch_api, '_get', side_effect=failure):
            with pytest.raises(twitch_api.TwitchAuthError, match='stream markers'):
                twitch_api.vod_markers('999')


def test_target_frame_rate_keeps_real_rates_and_fixes_variable_ones():
    ntsc = Fraction(60000, 1001)
    assert target_frame_rate(ntsc, ntsc) == ntsc
    assert target_frame_rate(Fraction(30), Fraction(30)) == 30
    # Variable frame rate: irregular average, nominal 60
    assert target_frame_rate(Fraction(2971, 100), Fraction(60)) == 60
    # Variable frame rate with a container tick as nominal rate
    assert target_frame_rate(Fraction(2971, 100), Fraction(1000)) == Fraction(30000, 1001)
    assert target_frame_rate(Fraction(240), Fraction(240)) == 120
    assert target_frame_rate(Fraction(48), Fraction(48)) == 48


def test_classify_long_probe_multi_track_obs():
    raw = {
        'format': {'format_name': 'matroska,webm', 'duration': '14400.5'},
        'streams': [
            {
                'index': 0, 'codec_type': 'video', 'codec_name': 'h264',
                'width': 1920, 'height': 1080, 'avg_frame_rate': '60/1',
                'start_time': '0.000000', 'time_base': '1/1000',
                'sample_aspect_ratio': '1:1', 'pix_fmt': 'yuv420p',
                'disposition': {'attached_pic': 0},
            },
            {
                'index': 1, 'codec_type': 'audio', 'codec_name': 'aac',
                'channels': 2, 'sample_rate': '48000', 'start_time': '0.0',
                'time_base': '1/1000', 'channel_layout': 'stereo',
                'tags': {'title': 'Game Audio'},
            },
            {
                'index': 2, 'codec_type': 'audio', 'codec_name': 'aac',
                'channels': 1, 'sample_rate': '48000', 'start_time': '0.0',
                'time_base': '1/1000', 'channel_layout': 'mono',
                'tags': {'title': 'Mic Isolated'},
            },
        ],
    }
    facts = classify_long_probe(raw, speech_audio_ordinal=1)
    assert facts['container'] == 'matroska'
    assert len(facts['audio_streams']) == 2
    assert facts['audio']['index'] == 2
    assert facts['audio']['title'] == 'Mic Isolated'

    with pytest.raises(IntakeError):
        classify_long_probe(raw, speech_audio_ordinal=5)



def _long_raw(**video):
    return {'format': {'format_name': 'matroska,webm', 'duration': '600.0'}, 'streams': [{
        'index': 0, 'codec_type': 'video', 'codec_name': 'hevc', 'width': 1920, 'height': 1080,
        'avg_frame_rate': '60/1', 'r_frame_rate': '60/1', 'pix_fmt': 'yuv420p10le', **video}]}


@pytest.mark.parametrize('raw,code', [
    (_long_raw(color_transfer='smpte2084'), 'HDR'),
    (_long_raw(codec_name='mpeg2video'), 'VIDEO_CODEC'),
    (_long_raw(width=7680, height=4320), 'FRAME_SIZE'),
    ({'format': {'format_name': 'mov,mp4,m4a,3gp,3g2,mj2', 'duration': '5'},
      'streams': [{'index': 0, 'codec_type': 'audio', 'codec_name': 'aac'}]}, 'NO_VIDEO'),
    ({**_long_raw(), 'format': {'format_name': 'avi', 'duration': '600'}}, 'CONTAINER'),
    ({**_long_raw(), 'format': {'format_name': 'matroska,webm', 'duration': str(13 * 3600)}}, 'DURATION'),
])
def test_unsupported_recordings_are_refused_with_a_plain_reason(raw, code):
    with pytest.raises(RecordingRefused) as refusal:
        classify_long_probe(raw)
    assert refusal.value.code == code and refusal.value.reason.endswith('.')


def test_twitch_clip_profile_is_unchanged_and_moment_limit_is_separate():
    # Saved Twitch sources are bound to the hash of PROFILE; raising Moment limits must not touch it.
    assert (PROFILE['id'], PROFILE['max_duration_us'], PROFILE['max_bytes']) == ('clipline.twitch-own-source/1', 180_000_000, 2 * 1024**3)
    raw = {'format': {'format_name': 'mov,mp4,m4a,3gp,3g2,mj2', 'duration': '600.0'}, 'streams': [{
        'index': 0, 'codec_type': 'video', 'codec_name': 'h264', 'width': 1920, 'height': 1080, 'avg_frame_rate': '60/1',
        'start_time': '0.000000', 'time_base': '1/15360', 'sample_aspect_ratio': '1:1', 'pix_fmt': 'yuv420p'}]}
    with pytest.raises(IntakeError):
        classify_probe(raw)
    assert classify_probe(raw, max_duration_us=MOMENT_SOURCE_PROFILE['max_duration_us'])['duration'] == '600'
    raw['format']['duration'] = str(MOMENT_SOURCE_PROFILE['max_duration_us'] // 1_000_000 + 1)
    with pytest.raises(IntakeError):
        classify_probe(raw, max_duration_us=MOMENT_SOURCE_PROFILE['max_duration_us'])


needs_ffmpeg = pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason='ffmpeg required')


@pytest.fixture(scope='module')
def obs_recording(tmp_path_factory):
    """10 s HEVC 10-bit MKV, first timestamp 20 s, two audio tracks with different tones."""
    path = tmp_path_factory.mktemp('recording') / 'obs múlti.mkv'
    subprocess.run([
        'ffmpeg', '-y', '-v', 'error',
        '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=60:duration=10',
        '-f', 'lavfi', '-i', 'sine=frequency=300:sample_rate=48000:duration=10',
        '-f', 'lavfi', '-i', 'sine=frequency=900:sample_rate=44100:duration=10',
        '-map', '0:v:0', '-map', '1:a:0', '-map', '2:a:0', '-metadata:s:a:1', 'title=Mic',
        '-c:v', 'libx265', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p10le', '-x265-params', 'log-level=error',
        '-c:a', 'aac', '-b:a', '128k', '-output_ts_offset', '20', str(path),
    ], check=True)
    return path


def _dominant_tone(path):
    import struct
    raw = subprocess.check_output(['ffmpeg', '-v', 'error', '-i', str(path), '-t', '1', '-ac', '1', '-ar', '8000', '-f', 's16le', '-'])
    samples = struct.unpack(f'<{len(raw) // 2}h', raw)
    crossings = sum(1 for a, b in zip(samples, samples[1:]) if a < 0 <= b)
    return crossings * 8000 / len(samples)


@needs_ffmpeg
def test_slice_becomes_the_bounded_moment_format_with_the_chosen_track(obs_recording, tmp_path):
    inspection = inspect_recording(obs_recording)
    assert inspection.summary.start_time_s == 20 and len(inspection.summary.audio_streams) == 2
    assert inspection.speech_track_guess == 1
    sliced = slice_local_recording(obs_recording, tmp_path / 'slice.mp4', start_us=3_000_000, end_us=6_000_000,
                                   pre_handle_us=1_000_000, post_handle_us=1_000_000, speech_audio_ordinal=1)
    raw = json.loads(subprocess.check_output(
        ['ffprobe', '-v', 'error', '-count_packets', '-show_streams', '-show_format', '-of', 'json', str(sliced.path)]))
    facts = classify_probe(raw)  # the unchanged bounded format: one H.264 video, at most one AAC track, zero origin
    assert facts['video']['pix_fmt'] == 'yuv420p' and facts['audio']['channels'] == 2
    video = next(s for s in raw['streams'] if s['codec_type'] == 'video')
    assert abs(int(video['nb_read_packets']) - 300) <= 1 and video['avg_frame_rate'] == video['r_frame_rate'] == '60/1'
    assert 880 <= _dominant_tone(sliced.path) <= 920
    origin = sliced.provenance
    assert (origin['requested_start_us'], origin['requested_end_us'], origin['actual_start_us'], origin['actual_end_us']) \
        == (3_000_000, 6_000_000, 2_000_000, 7_000_000)
    assert origin['original']['path'] == str(obs_recording.resolve()) and origin['original']['bytes'] == obs_recording.stat().st_size
    assert origin['audio'] == {'mode': 'track', 'track': {'ordinal': 1, 'title': 'Mic', 'codec': 'aac', 'channels': 1, 'sample_rate': 44100}}
    assert origin['slice']['sha256'] == sliced.sha256
    assert not list(tmp_path.glob('.*part*'))

    with CreatorLibrary(tmp_path / 'library.sqlite') as library:
        asset = library.register_source_slice(sliced.path, origin)
        assert library.source_slice(asset.id) == json.loads(json.dumps(origin))
        assert library.register_source_slice(sliced.path, origin) == asset
        with pytest.raises(sqlite3.DatabaseError, match='immutable'):
            library.connection.execute('DELETE FROM source_slices')
        other = tmp_path / 'other.bin'
        other.write_bytes(b'not the slice')
        with pytest.raises(FingerprintMismatch):
            library.register_source_slice(other, origin)


@needs_ffmpeg
def test_mixed_tracks_clamped_handles_and_plain_refusals(obs_recording, tmp_path):
    sliced = slice_local_recording(obs_recording, tmp_path / 'mix.mp4', start_us=1_000_000, end_us=9_500_000,
                                   speech_audio_ordinal=MIX_ALL_TRACKS)
    assert (sliced.provenance['actual_start_us'], sliced.provenance['actual_end_us']) == (0, sliced.provenance['original_media']['duration_us'])
    assert sliced.provenance['audio'] == {'mode': 'mix', 'track': None}
    assert len(sliced.probe.audio_streams) == 1
    with pytest.raises(SliceError) as refusal:
        slice_local_recording(obs_recording, tmp_path / 'never.mp4', start_us=0, end_us=1_000_000, speech_audio_ordinal=2)
    assert refusal.value.code == 'AUDIO_TRACK_CHOICE'
    text = tmp_path / 'notes.mp4'
    text.write_bytes(b'not a video')
    with pytest.raises(SliceError, match='cannot read this file as a video'):
        inspect_recording(text)
    with pytest.raises(SliceError, match='missing'):
        inspect_recording(tmp_path / 'gone.mkv')
    assert not (tmp_path / 'never.mp4').exists()


@needs_ffmpeg
def test_range_dialog_prefills_the_mic_track_and_refuses_bad_ranges_in_plain_words(obs_recording, tmp_path):
    from PySide6.QtWidgets import QApplication
    from native.ui.vod_slicer_dialog import VodSliceDialog, parse_timecode_us
    from native.workers import JobRunner
    QApplication.instance() or QApplication([])
    assert parse_timecode_us('01:02:03.5') == 3_723_500_000 and parse_timecode_us('90') == 90_000_000
    dialog = VodSliceDialog(tmp_path / 'slices', JobRunner(), inspection=inspect_recording(obs_recording))
    tracks = [dialog.obs_speech_track.itemText(i) for i in range(dialog.obs_speech_track.count())]
    assert tracks == ['1: Track 1', '2: Mic', 'All tracks mixed'] and dialog.obs_speech_track.currentData() == 1
    assert dialog.ok_button.isEnabled() and '00:00:00 to 00:00:10' in dialog.summary.text()
    dialog.obs_start.setText('00:00:08')
    dialog.obs_end.setText('00:00:04')
    assert not dialog.ok_button.isEnabled() and dialog.summary.text() == 'The end time must be after the start time.'
    dialog.obs_start.setText('abc')
    assert not dialog.ok_button.isEnabled() and 'hours:minutes:seconds' in dialog.summary.text()
    dialog.obs_start.setText('00:00:03')
    dialog.obs_end.setText('00:00:06')
    dialog.obs_handle.setValue(1)
    dialog._confirm()
    plan = dialog.result_plan
    assert (plan['kind'], plan['start_us'], plan['end_us'], plan['actual'], plan['speech_ordinal']) == \
        ('recording', 3_000_000, 6_000_000, (2_000_000, 7_000_000), 1)
    assert plan['output'].parent == tmp_path / 'slices'
    dialog.deleteLater()


@needs_ffmpeg
def test_library_flow_from_unsupported_shared_file_to_prepare_moment(obs_recording, tmp_path, monkeypatch):
    """Shared HEVC MKV -> Prepare Moment asks for a range -> converted -> Prepare Moment names the recording."""
    import time
    from PySide6.QtWidgets import QApplication
    from native.services.local_video_probe import OutsideMomentFormat
    from native.services.workspace_library import WorkspaceLibrary
    from native.ui.creator_library import CreatorLibraryWindow
    app = QApplication.instance() or QApplication([])

    def wait(condition, seconds=180):
        end = time.monotonic() + seconds
        while not condition():
            app.processEvents()
            assert time.monotonic() < end, 'Qt operation did not reach its expected state'
            time.sleep(.005)
        app.processEvents()

    class Probe:
        """The retained probe owner is doubled; it answers from a real ffprobe run of the selected file."""
        has_unsettled = False
        def __init__(self, **_):
            pass
        def inspect_video(self, asset, directory):
            raw = json.loads(subprocess.check_output(
                ['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', asset.path]))
            try:
                return classify_probe(raw, max_duration_us=MOMENT_SOURCE_PROFILE['max_duration_us'])
            except IntakeError:
                raise OutsideMomentFormat('outside') from None
    monkeypatch.setattr('native.services.local_video_probe.LocalVideoProbe', Probe)
    workspace = WorkspaceLibrary(tmp_path / 'workspace')
    workspace.directory.mkdir()
    with CreatorLibrary(workspace.database) as library:
        recording = library.register_asset(obs_recording)
    window = CreatorLibraryWindow(workspace.directory, open_moment=lambda *values: None)
    window.show()
    idle = lambda: not window.runner._jobs
    wait(idle)
    window.load_view('assets')
    wait(idle)
    window.table.selectRow(next(i for i, e in enumerate(window.model.entries) if e.id == recording.id))
    preparation, slicing = window.moment_preparation_binding, window.vod_slice_binding
    assert slicing.button.text() == 'Add recording or VOD…' and slicing.button.isEnabled()
    preparation.prepare.click()
    wait(lambda: idle() and slicing.dialog is not None)
    assert 'needs a range first' in window.message.text() and window._action_owner is None
    dialog = slicing.dialog
    assert dialog.obs_path_edit.text() == str(obs_recording.resolve()) and dialog.obs_speech_track.currentData() == 1
    dialog.obs_start.setText('00:00:02')
    dialog.obs_end.setText('00:00:05')
    dialog.obs_handle.setValue(1)
    dialog.ok_button.click()
    wait(lambda: idle() and preparation.dialog is not None and not preparation.dialog.busy)
    label = preparation.dialog.source_label.text()
    assert f'Recording: {obs_recording.name}, 00:00:01 to 00:00:06' in label and '320 × 180' in label
    slices = list((workspace.directory / 'slices').glob('*.mp4'))
    assert len(slices) == 1
    with CreatorLibrary(workspace.database) as library:
        asset = library.asset(preparation.dialog.context.source.asset.id)
        assert asset.path == str(slices[0]) and library.source_slice(asset.id)['original']['path'] == str(obs_recording.resolve())
    preparation.dialog.reject()
    wait(lambda: preparation.dialog is None)
    assert window._action_owner is None and slicing.button.isEnabled()
    window.close()
