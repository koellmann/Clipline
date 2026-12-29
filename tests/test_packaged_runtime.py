"""Installed-package admission: the shipped file list is the only source of tool pins."""
import hashlib
import json
from pathlib import Path

import pytest

from native.services import packaged_runtime
from native.services.editor_runtime import load_editor_runtime
from native.services.export_runtime import load_export_runtime
from native.services.intake_runtime import load_intake_runtime

LAYOUT = {
    'editor': 'bin/filmcraft.exe', 'creator_kit': 'bin/clipline-creator-kit.exe',
    'export_helper': 'bin/clipline-export-snapshot.exe', 'dxcompiler': 'bin/dxcompiler.dll', 'dxil': 'bin/dxil.dll',
    'ffmpeg': 'tools/clipline-ffmpeg.exe', 'ffprobe': 'tools/clipline-ffprobe.exe', 'python': 'python/python.exe',
    'pip_wheel': 'python/pip/pip.whl', 'gate': 'code/native/services/caption_audio_gate.py',
    'caption_worker': 'code/native/services/caption_worker/worker.py',
    'native_source_pin': 'code/vendor/filmcraft/pin.json',
}


def make_package(root: Path) -> Path:
    names = [*LAYOUT.values(), 'code/native/services/twitch_transfer_worker.py', 'Clipline.exe']
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(name.encode())
    files = [{'path': name, 'sha256': hashlib.sha256(name.encode()).hexdigest(), 'bytes': len(name)} for name in names]
    (root / 'package-manifest.json').write_text(json.dumps({
        'schema': 1, 'engine_version': 'filmcraft-0.9.0-clipline',
        'versions': {'python': 'cpython-3.12', 'ffmpeg': '8.0.1'}, 'layout': LAYOUT, 'files': files}))
    return root


def test_first_launch_writes_loadable_manifests_that_point_into_the_package(tmp_path):
    root = make_package(tmp_path / 'install')
    manifests, provisioner = packaged_runtime.prepare(root, tmp_path / 'runtime')
    editor = load_editor_runtime(manifests.editor)
    export = load_export_runtime(manifests.export)
    intake = load_intake_runtime(manifests.intake)
    assert editor.editor.path == root / 'bin' / 'filmcraft.exe' and editor.managed_exit
    assert editor.python == export.python.path == intake.python.path == root / 'python' / 'python.exe'
    assert export.ffmpeg.path == root / 'tools' / 'clipline-ffmpeg.exe'
    assert {library.path.name for library in export.runtime_libraries} == {'dxcompiler.dll', 'dxil.dll'}
    assert manifests.captions == ()
    assert provisioner.python == root / 'python' / 'python.exe'
    assert not [path for path in root.rglob('*') if path.is_file() and path.stat().st_mtime_ns
                > (root / 'package-manifest.json').stat().st_mtime_ns]


@pytest.mark.parametrize('name', ['bin/filmcraft.exe', 'tools/clipline-ffprobe.exe', 'python/python.exe',
                                  'code/native/services/twitch_transfer_worker.py'])
def test_changed_or_missing_tool_refuses_before_any_manifest_exists(tmp_path, name):
    root = make_package(tmp_path / 'install')
    (root / name).write_bytes(b'changed')
    with pytest.raises(packaged_runtime.PackageError, match=name):
        packaged_runtime.prepare(root, tmp_path / 'runtime')
    assert not list((tmp_path / 'runtime').rglob('editor.json'))
    (root / name).unlink()
    with pytest.raises(packaged_runtime.PackageError, match=name):
        packaged_runtime.prepare(root, tmp_path / 'runtime')


def test_second_launch_reuses_verified_manifests_and_a_moved_package_is_pinned_again(tmp_path, monkeypatch):
    root = make_package(tmp_path / 'install')
    first, _ = packaged_runtime.prepare(root, tmp_path / 'runtime')
    stamp = first.editor.read_bytes()
    monkeypatch.setattr(packaged_runtime, 'verify_package',
                        lambda root: pytest.fail('An unchanged package must not be hashed again'))
    again, _ = packaged_runtime.prepare(root, tmp_path / 'runtime')
    assert again.editor.read_bytes() == stamp
    monkeypatch.undo()
    moved = root.rename(tmp_path / 'moved')
    relocated, _ = packaged_runtime.prepare(moved, tmp_path / 'runtime')
    assert load_editor_runtime(relocated.editor).editor.path == moved / 'bin' / 'filmcraft.exe'
