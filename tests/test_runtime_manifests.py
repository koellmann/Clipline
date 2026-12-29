"""Workspace-local pinned runtime manifest resolution and generation."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PySide6.QtWidgets import QApplication
import pytest

from native.services.editor_runtime import load_editor_runtime
from native.services.export_recipes import GPU_RECIPE_ID
from native.services.export_runtime import load_export_runtime
from native.services.intake_runtime import load_intake_runtime
from native.services.runtime_manifests import (
    DEFAULT_MANIFEST_DIRNAME,
    resolve_workspace_manifests,
    write_pinned_manifests,
)


def _touch(path: Path, payload: bytes = b'bin') -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def test_write_and_resolve_workspace_pinned_manifests(tmp_path):
    bin_dir = tmp_path / 'bin'
    editor_exe = _touch(bin_dir / 'filmcraft.exe', b'editor')
    kit_exe = _touch(bin_dir / 'clipline-creator-kit.exe', b'kit')
    export_exe = _touch(bin_dir / 'clipline-export-snapshot.exe', b'export')
    dxc1 = _touch(bin_dir / 'dxcompiler.dll', b'dxc1')
    dxc2 = _touch(bin_dir / 'dxil.dll', b'dxc2')
    python_exe = _touch(tmp_path / 'tools' / 'python.exe', b'py')
    ffmpeg_exe = _touch(tmp_path / 'tools' / 'ffmpeg.exe', b'ff')
    ffprobe_exe = _touch(tmp_path / 'tools' / 'ffprobe.exe', b'fp')

    code_root = tmp_path / 'closure'
    gate = _touch(code_root / 'native' / 'services' / 'caption_audio_gate.py', b'# gate')
    _touch(code_root / 'native' / 'services' / 'twitch_transfer_worker.py', b'# worker')
    _touch(code_root / 'native' / 'core' / 'schema.sql', b'-- sql')

    workspace = tmp_path / 'workspace'
    written = write_pinned_manifests(
        workspace / DEFAULT_MANIFEST_DIRNAME,
        editor_exe=editor_exe,
        creator_kit_exe=kit_exe,
        export_helper_exe=export_exe,
        python_exe=python_exe,
        ffmpeg_exe=ffmpeg_exe,
        ffprobe_exe=ffprobe_exe,
        gate_script=gate,
        intake_code_root=code_root,
        twitch_client_id='public-client-123',
        native_source_pin_sha256='b' * 64,
        recipe_id=GPU_RECIPE_ID,
        dxc_libraries=(dxc1, dxc2),
    )

    assert load_editor_runtime(written['editor']).managed_exit is True
    exp = load_export_runtime(written['export'])
    assert exp.recipe_id == GPU_RECIPE_ID
    assert len(exp.runtime_libraries) == 2
    assert load_intake_runtime(written['intake']).client_id == 'public-client-123'

    resolved = resolve_workspace_manifests(workspace)
    assert resolved.editor == written['editor']
    assert resolved.export == written['export']
    assert resolved.intake == written['intake']

    override = tmp_path / 'custom_editor.json'
    overridden = resolve_workspace_manifests(workspace, editor=override)
    assert overridden.editor == override
    assert overridden.export == written['export']

    disabled = resolve_workspace_manifests(workspace, use_defaults=False)
    assert disabled.editor is None
    assert disabled.export is None
    assert disabled.intake is None


def test_creator_desktop_loads_workspace_default_manifests_when_present(tmp_path):
    import creator_desktop

    manifest_dir = tmp_path / DEFAULT_MANIFEST_DIRNAME
    manifest_dir.mkdir(parents=True)
    for name in ('editor.json', 'intake.json', 'export.json'):
        (manifest_dir / name).write_text('{}', encoding='utf8')

    fake_window = SimpleNamespace(library=object(), show=lambda: None)
    fake_editor = SimpleNamespace(python=tmp_path / 'python.exe', controller=lambda library, **kw: object())
    fake_intake = SimpleNamespace(client_id='pub')
    fake_export = object()

    with (
        patch.object(creator_desktop, 'CreatorLibraryWindow', return_value=fake_window),
        patch.object(QApplication, 'exec', return_value=0),
        patch('native.services.editor_runtime.load_editor_runtime', return_value=fake_editor) as load_ed,
        patch('native.services.intake_runtime.load_intake_runtime', return_value=fake_intake) as load_in,
        patch('native.services.export_runtime.load_export_runtime', return_value=fake_export) as load_ex,
        patch('native.ui.workspace_editor.EditorCompanionBinding'),
        patch('native.ui.workspace_creative.CreativeCompanionBinding'),
        patch('native.services.workspace_intake.WorkspaceIntakeController'),
        patch('native.ui.workspace_intake.IntakeCompanionBinding'),
    ):
        assert creator_desktop.main(['--workspace', str(tmp_path)]) == 0
        load_ed.assert_called_once_with(manifest_dir / 'editor.json')
        load_in.assert_called_once_with(manifest_dir / 'intake.json')
        load_ex.assert_called_once_with(manifest_dir / 'export.json')


def test_creator_desktop_no_default_manifests_flag_skips_workspace_defaults(tmp_path):
    import creator_desktop

    manifest_dir = tmp_path / DEFAULT_MANIFEST_DIRNAME
    manifest_dir.mkdir(parents=True)
    (manifest_dir / 'intake.json').write_text('{}', encoding='utf8')

    fake_window = SimpleNamespace(show=lambda: None)
    with (
        patch.object(creator_desktop, 'CreatorLibraryWindow', return_value=fake_window),
        patch.object(QApplication, 'exec', return_value=0),
        patch('native.services.intake_runtime.load_intake_runtime') as load_in,
    ):
        assert creator_desktop.main(['--workspace', str(tmp_path), '--no-default-manifests']) == 0
        load_in.assert_not_called()
