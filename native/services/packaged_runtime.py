"""Runtime discovery for the installed (frozen) Clipline package.

The install folder is read-only at run time. ``package-manifest.json`` in its
root lists every shipped file with its SHA-256; it is the only source of pins.
On first launch, and whenever the package or its location changes, the bundled
tools are checked against that list and the machine-specific runtime manifests
are written under ``%LOCALAPPDATA%\\clipline\\runtime\\package``.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

from native.services.caption_provisioning import CaptionProvisioner
from native.services.caption_runtime import load_caption_runtimes
from native.services.caption_worker.evidence import hash_file
from native.services.export_recipes import MASTER_4K_RECIPE_ID, SOFTWARE_RECIPE_ID, software_video
from native.services.runtime_manifests import WorkspaceManifests, write_pinned_manifests
from native.services.twitch_auth import _DEFAULT_CLIENT_ID

PACKAGE_MANIFEST = 'package-manifest.json'
# Everything the app starts as a process or loads as code outside its own frozen folder.
VERIFIED_PREFIXES = ('bin/', 'tools/', 'python/', 'code/')


class PackageError(Exception):
    """The message is shown to the user as written."""


def package_root() -> Path | None:
    """The install folder of a frozen package, or None in a source checkout."""
    if not getattr(sys, 'frozen', False):
        return None
    root = Path(sys.executable).resolve().parent
    return root if (root / PACKAGE_MANIFEST).is_file() else None


def verify_package(root: Path) -> dict:
    """Check every bundled tool against the shipped manifest; return the parsed manifest."""
    root = Path(root)
    try:
        manifest = json.loads((root / PACKAGE_MANIFEST).read_text(encoding='utf8'))
        files = [item for item in manifest['files'] if item['path'].startswith(VERIFIED_PREFIXES)]
        layout = manifest['layout']
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise PackageError('Clipline cannot read its own file list. Install Clipline again.') from error
    listed = {item['path'] for item in files}
    if not files or any(layout[name] not in listed for name in layout):
        raise PackageError('Clipline cannot read its own file list. Install Clipline again.')
    for item in files:
        path = root / item['path']
        if not path.is_file() or path.stat().st_size != item['bytes'] or hash_file(path) != item['sha256']:
            raise PackageError(f"A Clipline file is missing or was changed: {item['path']}. Install Clipline again.")
    return manifest


def caption_provisioner(root: Path, layout: dict, runtime_dir: Path) -> CaptionProvisioner:
    root = Path(root)
    return CaptionProvisioner(
        runtime_root=Path(runtime_dir) / 'captions',
        manifest_dir=Path(runtime_dir) / 'package' / 'manifests',
        python=root / layout['python'],
        pip_wheel=root / layout['pip_wheel'],
        worker_source=(root / layout['caption_worker']).parent,
        ffmpeg=root / layout['ffmpeg'],
        ffprobe=root / layout['ffprobe'],
    )


def prepare(root: Path, runtime_dir: Path) -> tuple[WorkspaceManifests, CaptionProvisioner]:
    """Return verified runtime manifests for this install, writing them when the package changed."""
    root, state_dir = Path(root).resolve(), Path(runtime_dir) / 'package'
    manifest_dir, stamp_path = state_dir / 'manifests', state_dir / 'verified.json'
    recipe_id = SOFTWARE_RECIPE_ID if software_video() else MASTER_4K_RECIPE_ID
    stamp = {'root': str(root), 'package_manifest_sha256': hash_file(root / PACKAGE_MANIFEST), 'recipe_id': recipe_id}
    names = {name: manifest_dir / f'{name}.json' for name in ('editor', 'export', 'intake')}
    try:
        current = json.loads(stamp_path.read_text(encoding='utf8')) == stamp
    except (OSError, ValueError):
        current = False
    if current and all(path.is_file() for path in names.values()):
        layout = json.loads((root / PACKAGE_MANIFEST).read_text(encoding='utf8'))['layout']
        provisioner = caption_provisioner(root, layout, runtime_dir)
    else:
        manifest = verify_package(root)
        layout = manifest['layout']
        stamp_path.unlink(missing_ok=True)
        for stale in manifest_dir.glob('*.json') if manifest_dir.is_dir() else ():
            stale.unlink()
        code_root = root / 'code'
        write_pinned_manifests(
            manifest_dir,
            editor_exe=root / layout['editor'],
            creator_kit_exe=root / layout['creator_kit'],
            export_helper_exe=root / layout['export_helper'],
            python_exe=root / layout['python'],
            ffmpeg_exe=root / layout['ffmpeg'],
            ffprobe_exe=root / layout['ffprobe'],
            gate_script=root / layout['gate'],
            intake_code_root=code_root,
            twitch_client_id=_DEFAULT_CLIENT_ID,
            native_source_pin_sha256=hash_file(root / layout['native_source_pin']),
            engine_version=manifest['engine_version'],
            recipe_id=recipe_id,
            dxc_libraries=(root / layout['dxcompiler'], root / layout['dxil']),
            python_version=manifest['versions']['python'],
            ffmpeg_version=manifest['versions']['ffmpeg'],
            ffprobe_version=manifest['versions']['ffmpeg'],
        )
        provisioner = caption_provisioner(root, layout, runtime_dir)
        # Installed caption files pin the bundled Python and FFmpeg by path and hash.
        provisioner.refresh_manifests()
        stamp_path.write_text(json.dumps(stamp, indent=2) + '\n', encoding='utf8')
    captions = tuple(sorted(manifest_dir.glob('caption-*.json')))
    if captions:
        try:
            load_caption_runtimes(captions)
        except (OSError, ValueError, KeyError, TypeError):
            # Unusable caption files must not stop the editor; setup can repair them.
            captions = ()
    return WorkspaceManifests(editor=names['editor'], intake=names['intake'], export=names['export'],
                              captions=captions), provisioner
