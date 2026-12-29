"""Pin a developer CUDA WhisperX caption runtime that already has its Python packages.

The packaged app provisions captions itself on first use
(``native/services/caption_provisioning.py``). This script is the developer-side
equivalent for an existing ``<runtime-root>/venv`` (Python 3.12 with the packages in
``scripts/packaging/caption-runtime-pins.txt``): it downloads the same pinned model
files, then writes the same schema-3 manifests under
``%LOCALAPPDATA%/clipline/creator/runtime-manifests/``:
  1. ``caption-01-cuda-large-v3.json`` (Best — faster-whisper large-v3 CUDA float16)
  2. ``caption-02-cuda-small-en.json`` (Quick — faster-whisper small.en CUDA float16)
  3. ``caption-03-cpu-small-en.json`` (Processor — faster-whisper small.en CPU int8)
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from native.services.caption_provisioning import Download, fetch, load_lock, write_caption_manifests
from native.services.tools import TOOLS

DEFAULT_RUNTIME_ROOT = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'clipline' / 'runtime' / 'caption-cuda'
DEFAULT_WORKSPACE = Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'clipline' / 'creator'


def _resolve_ffmpeg_tools(workspace: Path, ffmpeg_arg: Path | None, ffprobe_arg: Path | None) -> tuple[Path, Path]:
    if ffmpeg_arg is not None and ffprobe_arg is not None:
        return ffmpeg_arg.resolve(strict=True), ffprobe_arg.resolve(strict=True)
    export_manifest = workspace / 'runtime-manifests' / 'export.json'
    if export_manifest.is_file():
        data = json.loads(export_manifest.read_text(encoding='utf8'))
        ff = Path(data['ffmpeg']['path']).resolve(strict=True)
        fp = Path(data['ffprobe']['path']).resolve(strict=True)
        return (ffmpeg_arg.resolve(strict=True) if ffmpeg_arg else ff,
                ffprobe_arg.resolve(strict=True) if ffprobe_arg else fp)
    return (Path(ffmpeg_arg or TOOLS.ffmpeg).resolve(strict=True),
            Path(ffprobe_arg or TOOLS.ffprobe).resolve(strict=True))


def build_caption_manifests(
    runtime_root: Path,
    workspace: Path,
    *,
    profiles: tuple[str, ...] = ('large-v3', 'small.en'),
    ffmpeg: Path | None = None,
    ffprobe: Path | None = None,
) -> list[Path]:
    venv = (runtime_root / 'venv').resolve(strict=True)
    ffmpeg_exe, ffprobe_exe = _resolve_ffmpeg_tools(workspace, ffmpeg, ffprobe)
    lock = load_lock()
    selected = [spec for spec in lock['profiles'] if spec['asr_model_name'] in profiles]
    if not selected:
        raise ValueError(f'No matching caption profiles for {profiles}')
    for shared in lock['shared']:
        target = runtime_root / shared['path']
        fetch(Download(shared['url'], shared['sha256'], shared['bytes'], target))
        if shared.get('extract'):
            with zipfile.ZipFile(target) as bundle:
                bundle.extractall(target.parent)
    for spec in selected:
        for item in spec['files']:
            fetch(Download(item['url'], item['sha256'], item['bytes'],
                           runtime_root / 'models' / spec['asr_model_name'] / item['path']))
    return write_caption_manifests(
        runtime_root=runtime_root,
        manifest_dir=workspace / 'runtime-manifests',
        python=venv / 'Scripts' / 'python.exe',
        site_packages=venv / 'Lib' / 'site-packages',
        worker_source=REPO_ROOT / 'native' / 'services' / 'caption_worker',
        ffmpeg=ffmpeg_exe,
        ffprobe=ffprobe_exe,
        profiles=sorted(selected, key=lambda spec: spec['manifest_name']),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Pin Clipline CUDA caption runtimes for a developer venv')
    parser.add_argument('--runtime-root', type=Path, default=DEFAULT_RUNTIME_ROOT)
    parser.add_argument('--workspace', type=Path, default=DEFAULT_WORKSPACE)
    parser.add_argument(
        '--profiles',
        nargs='+',
        choices=('large-v3', 'small.en'),
        default=['large-v3', 'small.en'],
    )
    parser.add_argument('--ffmpeg', type=Path, default=None)
    parser.add_argument('--ffprobe', type=Path, default=None)
    args = parser.parse_args(argv)

    written = build_caption_manifests(
        args.runtime_root,
        args.workspace,
        profiles=tuple(args.profiles),
        ffmpeg=args.ffmpeg,
        ffprobe=args.ffprobe,
    )
    print(json.dumps({'status': 'ok', 'manifests': [str(p) for p in written]}, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
