"""Pinned workspace runtime manifests for turnkey Creator Library launches.

This module never discovers tools from PATH or weakens SHA256 admission.
Build-time tooling writes explicit SHA256-pinned manifests into a workspace's
``runtime-manifests/`` folder; ``creator_desktop.py`` loads them only when
present inside the selected workspace and not overridden on the command line.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path

from native.services.caption_worker.evidence import hash_file
from native.services.editor_runtime import load_editor_runtime
from native.services.export_recipes import GPU_RECIPE_ID
from native.services.export_runtime import load_export_runtime
from native.services.intake_runtime import WORKER as INTAKE_WORKER_REL, load_intake_runtime

DEFAULT_MANIFEST_DIRNAME = 'runtime-manifests'


@dataclass(frozen=True)
class WorkspaceManifests:
    editor: Path | None = None
    intake: Path | None = None
    export: Path | None = None
    captions: tuple[Path, ...] = ()


def resolve_workspace_manifests(
    workspace: Path,
    *,
    editor: Path | None = None,
    intake: Path | None = None,
    export: Path | None = None,
    captions: list[Path] | tuple[Path, ...] | None = None,
    use_defaults: bool = True,
) -> WorkspaceManifests:
    """Resolve explicit CLI manifests with optional workspace-local defaults."""
    explicit_captions = tuple(captions) if captions else ()
    if not use_defaults:
        return WorkspaceManifests(editor=editor, intake=intake, export=export, captions=explicit_captions)

    manifest_dir = Path(workspace) / DEFAULT_MANIFEST_DIRNAME
    if not manifest_dir.is_dir():
        return WorkspaceManifests(editor=editor, intake=intake, export=export, captions=explicit_captions)

    resolved_editor = editor
    if resolved_editor is None:
        candidate = manifest_dir / 'editor.json'
        if candidate.is_file():
            resolved_editor = candidate

    resolved_intake = intake
    if resolved_intake is None:
        candidate = manifest_dir / 'intake.json'
        if candidate.is_file():
            resolved_intake = candidate

    resolved_export = export
    if resolved_export is None and resolved_editor is not None:
        candidate = manifest_dir / 'export.json'
        if candidate.is_file():
            resolved_export = candidate

    resolved_captions = explicit_captions
    if not resolved_captions and resolved_editor is not None:
        candidates = sorted(p for p in manifest_dir.glob('caption-*.json') if p.is_file())
        if candidates:
            resolved_captions = tuple(candidates[:4])

    return WorkspaceManifests(
        editor=resolved_editor,
        intake=resolved_intake,
        export=resolved_export,
        captions=resolved_captions,
    )


def collect_intake_code_inventory(code_root: Path) -> dict[str, str]:
    """Hash every managed ``native/**/*.py`` and ``native/**/*.sql`` file."""
    root = Path(code_root).resolve(strict=True)
    native_dir = root / 'native'
    if not native_dir.is_dir():
        raise ValueError(f'Managed native package not found under {root}')
    inventory: dict[str, str] = {}
    for path in sorted(native_dir.rglob('*')):
        if not path.is_file() or '__pycache__' in path.parts:
            continue
        if path.suffix not in ('.py', '.sql'):
            continue
        rel = path.relative_to(root).as_posix()
        inventory[rel] = hash_file(path)
    if INTAKE_WORKER_REL not in inventory:
        raise ValueError(f'Missing managed worker {INTAKE_WORKER_REL} under {root}')
    return inventory


def _program_record(path: Path, version: str | None = None) -> dict[str, str]:
    resolved = Path(path).resolve(strict=True)
    record = {'path': str(resolved), 'sha256': hash_file(resolved)}
    if version is not None:
        record['version'] = version
    return record


def write_pinned_manifests(
    manifest_dir: Path,
    *,
    editor_exe: Path,
    creator_kit_exe: Path,
    export_helper_exe: Path,
    python_exe: Path,
    ffmpeg_exe: Path,
    ffprobe_exe: Path,
    gate_script: Path,
    intake_code_root: Path,
    twitch_client_id: str,
    native_source_pin_sha256: str,
    engine_version: str = 'filmcraft-0.21.1-clipline',
    recipe_id: str = GPU_RECIPE_ID,
    dxc_libraries: tuple[Path, Path] | None = None,
    dxc_version: str = 'microsoft-dxc',
    python_version: str = 'python',
    ffmpeg_version: str = 'ffmpeg',
    ffprobe_version: str = 'ffprobe',
    gate_version: str = 'clipline-gate-v1',
) -> dict[str, Path]:
    """Write and round-trip verify pinned editor, export, and intake manifests."""
    out = Path(manifest_dir)
    out.mkdir(parents=True, exist_ok=True)

    editor_payload = {
        'schema': 2,
        'managed_exit_protocol': 1,
        'creator_kit_helper': _program_record(creator_kit_exe, engine_version),
        'editor': _program_record(editor_exe, engine_version),
        'python': str(Path(python_exe).resolve(strict=True)),
    }
    editor_path = out / 'editor.json'
    editor_path.write_text(json.dumps(editor_payload, indent=2) + '\n', encoding='utf8')
    load_editor_runtime(editor_path)

    export_payload: dict[str, object] = {
        'schema': 3 if dxc_libraries is not None else 2,
        'helper': _program_record(export_helper_exe, engine_version),
        'ffprobe': _program_record(ffprobe_exe, ffprobe_version),
        'ffmpeg': _program_record(ffmpeg_exe, ffmpeg_version),
        'python': _program_record(python_exe, python_version),
        'gate': _program_record(gate_script, gate_version),
        'engine_version': engine_version,
        'native_source_pin_sha256': native_source_pin_sha256,
        'recipe_id': recipe_id,
    }
    if dxc_libraries is not None:
        export_payload['runtime_libraries'] = [
            _program_record(lib, dxc_version) for lib in dxc_libraries
        ]
    export_path = out / 'export.json'
    export_path.write_text(json.dumps(export_payload, indent=2) + '\n', encoding='utf8')
    load_export_runtime(export_path)

    code_root = Path(intake_code_root).resolve(strict=True)
    inventory = collect_intake_code_inventory(code_root)
    worker_path = code_root / INTAKE_WORKER_REL
    intake_payload = {
        'schema': 1,
        'python': _program_record(python_exe),
        'worker': {'path': str(worker_path), 'sha256': inventory[INTAKE_WORKER_REL]},
        'gate': _program_record(gate_script),
        'ffprobe': _program_record(ffprobe_exe),
        'code_root': str(code_root),
        'code': inventory,
        'client_id': twitch_client_id,
    }
    intake_path = out / 'intake.json'
    intake_path.write_text(json.dumps(intake_payload, indent=2) + '\n', encoding='utf8')
    load_intake_runtime(intake_path)

    return {'editor': editor_path, 'export': export_path, 'intake': intake_path}
