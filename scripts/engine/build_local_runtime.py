"""Install compiled FilmCraft binaries and pinned SHA256 manifests for Clipline.

Copies the built FilmCraft GUI, clipline-creator-kit, clipline-export-snapshot,
and app-local Microsoft DXC DLL pair into an immutable app-local runtime folder,
stages a clean read-only snapshot of the managed ``native/`` Python/SQL intake
closure, and writes verified pinned manifests into ``<workspace>/runtime-manifests/``.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from native.services.caption_worker.evidence import hash_file
from native.services.export_recipes import MASTER_4K_RECIPE_ID, SUPPORTED_RECIPE_IDS
from native.services.paths import APP_STATE_DIR
from native.services.runtime_manifests import DEFAULT_MANIFEST_DIRNAME, write_pinned_manifests
from native.services.twitch_auth import _DEFAULT_CLIENT_ID


def _stage_intake_closure(repo_root: Path, dest_root: Path) -> Path:
    if dest_root.exists():
        shutil.rmtree(dest_root)
    src_native = repo_root / 'native'
    for path in sorted(src_native.rglob('*')):
        if not path.is_file() or '__pycache__' in path.parts:
            continue
        if path.suffix not in ('.py', '.sql'):
            continue
        target = dest_root / path.relative_to(repo_root)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    return dest_root


def install_local_runtime(
    *,
    release_dir: Path,
    workspace: Path,
    runtime_dir: Path,
    dxc_dir: Path | None,
    ffmpeg_exe: Path,
    ffprobe_exe: Path,
    python_exe: Path,
    pin_path: Path,
    repo_root: Path = REPO_ROOT,
    recipe_id: str = MASTER_4K_RECIPE_ID,
    twitch_client_id: str = _DEFAULT_CLIENT_ID,
) -> dict[str, Path]:
    bin_dir = runtime_dir / 'bin'
    bin_dir.mkdir(parents=True, exist_ok=True)

    installed = {}
    for name in ('filmcraft.exe', 'clipline-creator-kit.exe', 'clipline-export-snapshot.exe'):
        src = release_dir / name
        if not src.is_file():
            raise FileNotFoundError(f'Compiled native binary missing: {src}')
        dst = bin_dir / name
        shutil.copy2(src, dst)
        installed[name] = dst

    for support_dll in ('libunwind.dll', 'libc++.dll'):
        src_dll = release_dir / support_dll
        if src_dll.is_file():
            shutil.copy2(src_dll, bin_dir / support_dll)

    dxc_pair = None
    if dxc_dir is not None:
        dxc_paths = []
        for dll in ('dxcompiler.dll', 'dxil.dll'):
            src = dxc_dir / dll
            if not src.is_file():
                raise FileNotFoundError(f'Required DXC DLL missing: {src}')
            dst = bin_dir / dll
            shutil.copy2(src, dst)
            dxc_paths.append(dst)
        dxc_pair = (dxc_paths[0], dxc_paths[1])

    pin_sha = hash_file(pin_path)
    pin_data = json.loads(pin_path.read_text(encoding='utf8'))
    engine_version = f"filmcraft-{pin_data['version']}-clipline"

    closure_root = _stage_intake_closure(repo_root, runtime_dir / 'intake-closure')
    gate_script = closure_root / 'native' / 'services' / 'caption_audio_gate.py'

    return write_pinned_manifests(
        workspace / DEFAULT_MANIFEST_DIRNAME,
        editor_exe=installed['filmcraft.exe'],
        creator_kit_exe=installed['clipline-creator-kit.exe'],
        export_helper_exe=installed['clipline-export-snapshot.exe'],
        python_exe=python_exe,
        ffmpeg_exe=ffmpeg_exe,
        ffprobe_exe=ffprobe_exe,
        gate_script=gate_script,
        intake_code_root=closure_root,
        twitch_client_id=twitch_client_id,
        native_source_pin_sha256=pin_sha,
        engine_version=engine_version,
        recipe_id=recipe_id,
        dxc_libraries=dxc_pair,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Install compiled Clipline FilmCraft runtime and pinned manifests')
    default_release = APP_STATE_DIR / 'build-target-gnullvm' / 'release'
    if not default_release.is_dir():
        default_release = APP_STATE_DIR / 'build-target' / 'release'
    parser.add_argument('--release-dir', type=Path, default=default_release)
    parser.add_argument('--workspace', type=Path, default=APP_STATE_DIR / 'creator')
    parser.add_argument('--runtime-dir', type=Path, default=APP_STATE_DIR / 'runtime' / 'filmcraft')
    parser.add_argument('--dxc-dir', type=Path, default=APP_STATE_DIR / 'build-toolchain' / 'dxc' / 'bin' / 'x64')
    parser.add_argument('--ffmpeg', type=Path, default=Path(shutil.which('ffmpeg') or ''))
    parser.add_argument('--ffprobe', type=Path, default=Path(shutil.which('ffprobe') or ''))
    parser.add_argument('--python', type=Path, default=Path(sys.executable))
    parser.add_argument('--pin', type=Path, default=REPO_ROOT / 'vendor' / 'filmcraft' / 'pin.json')
    parser.add_argument('--recipe-id', choices=SUPPORTED_RECIPE_IDS, default=MASTER_4K_RECIPE_ID)
    args = parser.parse_args(argv)

    dxc_dir = args.dxc_dir if args.dxc_dir and args.dxc_dir.is_dir() else None
    if dxc_dir is None:
        print(f'No DirectX shader compiler in {args.dxc_dir}. Export uses the older built-in compiler, '
              'which Clipline is not tested with. Pass --dxc-dir to add it.',
              file=sys.stderr)
    written = install_local_runtime(
        release_dir=args.release_dir,
        workspace=args.workspace,
        runtime_dir=args.runtime_dir,
        dxc_dir=dxc_dir,
        ffmpeg_exe=args.ffmpeg,
        ffprobe_exe=args.ffprobe,
        python_exe=args.python,
        pin_path=args.pin,
        recipe_id=args.recipe_id,
    )
    print(json.dumps({k: str(v) for k, v in written.items()}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
