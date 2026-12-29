"""Build the Clipline Creator package: portable folder, portable zip and one-click installer.

    python scripts/packaging/build_package.py --native-bin <folder with the three native EXEs>
        --work <scratch folder> --out <output folder>

Stages (``--stage all`` runs both):
  assemble  freeze ``creator_desktop.py`` with PyInstaller and lay out ``<out>/Clipline/`` with the
            native editor, FFmpeg, the private worker Python, the worker source, licences and
            ``package-manifest.json`` (SHA-256 of every shipped file).
  pack      re-hash the folder into ``package-manifest.json``, then write the zip and the installer.

Code signing happens between the stages: sign the files in ``<out>/signing-files.txt`` with
signtool, run ``--stage pack``, then sign the installer. See ``RELEASE.md``.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO_ROOT))

from native.services.tools import BUNDLED_NAMES  # noqa: E402

NATIVE_EXES = ('filmcraft.exe', 'clipline-creator-kit.exe', 'clipline-export-snapshot.exe')
PYTHON_EMBED = ('python-3.12.10-embed-amd64.zip',
                'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip',
                '4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3')
PIP_WHEEL = ('pip-26.3-py3-none-any.whl',
             'https://files.pythonhosted.org/packages/py3/p/pip/pip-26.3-py3-none-any.whl',
             'f3b60b20ffaadd4415ed7957212a38ac63fa4c5fa375bd0f4a797777940fad13')
YTDLP_WHEEL = ('yt_dlp-2026.12.12-py3-none-any.whl',
               'https://files.pythonhosted.org/packages/c8/b0/648ddb4e9c0a03af66f85e363f8034def1ca281c48e73118238e00676299/yt_dlp-2026.12.12-py3-none-any.whl',
               '76b13e5485f34841bf10807be1103bb9d8e0551c0aef9aedbfd0e8eb69d9d974')
SIGNABLE = ('.exe', '.dll', '.pyd')
LAYOUT = {
    'editor': 'bin/filmcraft.exe',
    'creator_kit': 'bin/clipline-creator-kit.exe',
    'export_helper': 'bin/clipline-export-snapshot.exe',
    'dxcompiler': 'bin/dxcompiler.dll',
    'dxil': 'bin/dxil.dll',
    'ffmpeg': 'tools/' + BUNDLED_NAMES['ffmpeg'],
    'ffprobe': 'tools/' + BUNDLED_NAMES['ffprobe'],
    'python': 'python/python.exe',
    'pip_wheel': 'python/pip/' + PIP_WHEEL[0],
    'ytdlp_wheel': 'python/yt-dlp/' + YTDLP_WHEEL[0],
    'gate': 'code/native/services/caption_audio_gate.py',
    'caption_worker': 'code/native/services/caption_worker/worker.py',
    'native_source_pin': 'code/vendor/filmcraft/pin.json',
}


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def pinned_input(cache: Path, name: str, url: str, pin: str) -> Path:
    import urllib.request
    path = cache / name
    if not path.is_file():
        cache.mkdir(parents=True, exist_ok=True)
        print(f'downloading {url}')
        urllib.request.urlretrieve(url, path)
    if sha256(path) != pin:
        raise SystemExit(f'{path} does not match its pinned SHA-256 {pin}')
    return path


def real_ffmpeg_dir() -> Path | None:
    """Chocolatey puts a small shim on PATH; the package needs the real program."""
    found = shutil.which('ffmpeg')
    if not found:
        return None
    folder = Path(found).resolve().parent
    shimmed = folder.parent / 'lib' / 'ffmpeg-full' / 'tools' / 'ffmpeg' / 'bin'
    for candidate in (shimmed, folder.parent / 'lib' / 'ffmpeg' / 'tools' / 'ffmpeg' / 'bin'):
        if (candidate / 'ffmpeg.exe').is_file():
            return candidate
    return folder


def ffmpeg_identity(ffmpeg: Path) -> tuple[str, str]:
    lines = subprocess.run([str(ffmpeg), '-version'], capture_output=True, text=True, check=True).stdout.splitlines()
    version = lines[0].split()[2]
    configuration = next(line for line in lines if line.startswith('configuration:'))
    if '--enable-nonfree' in configuration:
        raise SystemExit('This FFmpeg build is non-free and cannot be redistributed.')
    licence = ('GPL-3.0-or-later' if '--enable-gpl' in configuration and '--enable-version3' in configuration
               else 'GPL-2.0-or-later' if '--enable-gpl' in configuration
               else 'LGPL-3.0-or-later' if '--enable-version3' in configuration else 'LGPL-2.1-or-later')
    return version, licence


def copy_into(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def assemble(args) -> dict:
    started = time.perf_counter()
    package = args.out / 'Clipline'
    for name in NATIVE_EXES + ('libunwind.dll',):
        if not (args.native_bin / name).is_file():
            raise SystemExit(f'Native binary missing: {args.native_bin / name}')
    for name in ('dxcompiler.dll', 'dxil.dll'):
        if not (args.dxc_dir / name).is_file():
            raise SystemExit(f'DXC library missing: {args.dxc_dir / name}')
    for name in ('ffmpeg.exe', 'ffprobe.exe'):
        if not (args.ffmpeg_dir / name).is_file():
            raise SystemExit(f'FFmpeg program missing: {args.ffmpeg_dir / name}')
        if (args.ffmpeg_dir / name).stat().st_size < 5_000_000:
            raise SystemExit(f'{args.ffmpeg_dir / name} looks like a launcher shim, not FFmpeg itself.')
    cache = args.work / 'inputs'
    renamed = {name: args.work / 'ffmpeg' / bundled for name, bundled in BUNDLED_NAMES.items()}
    for name, path in renamed.items():
        copy_into(args.ffmpeg_dir / f'{name}.exe', path)
    ffmpeg_version, ffmpeg_licence = ffmpeg_identity(renamed['ffmpeg'])
    embed = pinned_input(cache, *PYTHON_EMBED) if args.python_embed is None else args.python_embed
    pip_wheel = pinned_input(cache, *PIP_WHEEL) if args.pip_wheel is None else args.pip_wheel
    ytdlp_wheel = pinned_input(cache, *YTDLP_WHEEL)

    freeze_started = time.perf_counter()
    env = dict(os.environ, CLIPLINE_ACCEPTANCE_DRIVER='1' if args.acceptance_driver else '0')
    subprocess.run([sys.executable, '-m', 'PyInstaller', '--noconfirm', '--clean',
                    '--distpath', str(args.work / 'pyi-dist'), '--workpath', str(args.work / 'pyi-build'),
                    str(REPO_ROOT / 'CliplineCreator.spec')], check=True, cwd=REPO_ROOT, env=env)
    freeze_seconds = time.perf_counter() - freeze_started

    if package.exists():
        shutil.rmtree(package)
    shutil.copytree(args.work / 'pyi-dist' / 'Clipline', package)
    driver = package / 'clipline-acceptance.exe'
    if driver.is_file():
        # Acceptance tooling only: built against the same frozen folder, never shipped.
        (args.out / 'acceptance-driver').mkdir(parents=True, exist_ok=True)
        shutil.move(driver, args.out / 'acceptance-driver' / driver.name)

    for name in NATIVE_EXES + ('libunwind.dll',):
        copy_into(args.native_bin / name, package / 'bin' / name)
    for name in ('dxcompiler.dll', 'dxil.dll'):
        copy_into(args.dxc_dir / name, package / 'bin' / name)
    for name, path in renamed.items():
        copy_into(path, package / LAYOUT[name])

    with zipfile.ZipFile(embed) as bundle:
        bundle.extractall(package / 'python')
    copy_into(pip_wheel, package / LAYOUT['pip_wheel'])
    copy_into(ytdlp_wheel, package / LAYOUT['ytdlp_wheel'])
    # Extension modules of the caption tools need the C++ runtime; a new PC may not have it.
    for runtime_dll in sorted((package / '_internal').glob('msvcp140*.dll')):
        copy_into(runtime_dll, package / 'python' / runtime_dll.name)

    for path in sorted((REPO_ROOT / 'native').rglob('*')):
        if path.is_file() and '__pycache__' not in path.parts and path.suffix in ('.py', '.sql'):
            copy_into(path, package / 'code' / path.relative_to(REPO_ROOT))
    copy_into(REPO_ROOT / 'vendor' / 'filmcraft' / 'pin.json', package / LAYOUT['native_source_pin'])

    licenses = package / 'licenses'
    copy_into(REPO_ROOT / 'LICENSE', package / 'LICENSE.txt')
    for name in ('LICENSE-MIT', 'LICENSE-APACHE', 'NOTICE', 'ATTRIBUTION.md'):
        copy_into(REPO_ROOT / 'vendor' / 'filmcraft' / name, licenses / 'filmcraft' / name)
    ffmpeg_root = args.ffmpeg_dir.parent
    for name in ('LICENSE', 'README.txt'):
        if (ffmpeg_root / name).is_file():
            copy_into(ffmpeg_root / name, licenses / 'ffmpeg' / (name if '.' in name else name + '.txt'))
    dxc_root = args.dxc_dir.parents[1]
    for name in ('LICENSE-LLVM.txt', 'LICENCE-MIT.txt', 'LICENSE-MS.txt'):
        if (dxc_root / name).is_file():
            copy_into(dxc_root / name, licenses / 'dxc' / name)
    if args.libunwind_license and args.libunwind_license.is_file():
        copy_into(args.libunwind_license, licenses / 'llvm-mingw' / 'LICENSE.TXT')
    with zipfile.ZipFile(ytdlp_wheel) as bundle:
        (licenses / 'yt-dlp').mkdir(parents=True, exist_ok=True)
        (licenses / 'yt-dlp' / 'LICENSE.txt').write_bytes(
            bundle.read(YTDLP_WHEEL[0].split('-py3')[0] + '.dist-info/licenses/LICENSE'))
    copy_into(package / 'python' / 'LICENSE.txt', licenses / 'python' / 'LICENSE.txt')
    (package / 'python' / 'LICENSE.txt').unlink()
    notices = (REPO_ROOT / 'THIRD_PARTY_NOTICES.txt').read_text(encoding='utf8')
    notices += (HERE / 'BUNDLED_NOTICES.txt').read_text(encoding='utf8').format(
        ffmpeg_version=ffmpeg_version, python_version='3.12.10', ytdlp_version=YTDLP_WHEEL[0].split('-')[1])
    (package / 'THIRD_PARTY_NOTICES.txt').write_text(notices, encoding='utf8')

    pin = json.loads((REPO_ROOT / 'vendor' / 'filmcraft' / 'pin.json').read_text(encoding='utf8'))
    identity = {
        'schema': 1,
        'product': 'Clipline',
        'version': args.version,
        'engine_version': f"filmcraft-{pin['version']}-clipline",
        'versions': {'python': 'cpython-3.12.10-embed-amd64', 'ffmpeg': ffmpeg_version,
                     'ffmpeg_license': ffmpeg_licence},
        'layout': LAYOUT,
    }
    (args.out / 'package-identity.json').write_text(json.dumps(identity, indent=1) + '\n', encoding='utf8')
    write_manifest(args)
    return {'freeze_seconds': round(freeze_seconds, 1), 'assemble_seconds': round(time.perf_counter() - started, 1),
            'ffmpeg': {'version': ffmpeg_version, 'license': ffmpeg_licence, 'source': str(args.ffmpeg_dir)},
            'native_bin': str(args.native_bin)}


def write_manifest(args) -> dict:
    """Hash the folder as it is now. Run again after signing: signatures change the bytes."""
    package = args.out / 'Clipline'
    manifest_path = package / 'package-manifest.json'
    identity = json.loads((args.out / 'package-identity.json').read_text(encoding='utf8'))
    files = []
    for path in sorted(package.rglob('*')):
        if path.is_file() and path != manifest_path:
            files.append({'path': path.relative_to(package).as_posix(), 'sha256': sha256(path),
                          'bytes': path.stat().st_size})
    manifest = {**identity, 'built_utc': datetime.now(timezone.utc).replace(microsecond=0).isoformat(), 'files': files}
    manifest_path.write_text(json.dumps(manifest, indent=1) + '\n', encoding='utf8')
    signable = [item['path'].replace('/', '\\') for item in files if item['path'].lower().endswith(SIGNABLE)]
    (args.out / 'signing-files.txt').write_text('\n'.join(signable) + '\n', encoding='utf8')
    return manifest


def find_iscc() -> Path | None:
    found = shutil.which('iscc')
    candidates = [Path(found)] if found else []
    candidates += [Path(os.environ[name]) / tail / 'ISCC.exe'
                   for name, tail in (('LOCALAPPDATA', 'Programs/Inno Setup 6'),
                                      ('ProgramFiles(x86)', 'Inno Setup 6'), ('ProgramFiles', 'Inno Setup 6'))
                   if os.environ.get(name)]
    return next((path for path in candidates if path.is_file()), None)


def pack(args) -> dict:
    package = args.out / 'Clipline'
    manifest = write_manifest(args)
    result = {'folder_bytes': sum(item['bytes'] for item in manifest['files']), 'files': len(manifest['files'])}
    stem = f"Clipline-{args.version}-win64"

    started = time.perf_counter()
    zip_path = args.out / f'{stem}-portable.zip'
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=6) as bundle:
        for path in sorted(package.rglob('*')):
            if path.is_file():
                bundle.write(path, Path('Clipline') / path.relative_to(package))
    result.update(zip=str(zip_path), zip_bytes=zip_path.stat().st_size, zip_sha256=sha256(zip_path),
                  zip_seconds=round(time.perf_counter() - started, 1))

    iscc = args.iscc or find_iscc()
    if iscc is None:
        result['installer'] = None
        result['installer_note'] = 'Inno Setup (ISCC.exe) was not found; only the portable zip was built.'
    else:
        started = time.perf_counter()
        numeric = args.version.split('-')[0]
        subprocess.run([str(iscc), '/Qp', f'/DAppVersion={args.version}', f'/DAppNumericVersion={numeric}',
                        f'/DSourceDir={package}', f'/DOutputDir={args.out}', f'/DOutputName={stem}-setup',
                        f'/DRepoRoot={REPO_ROOT}', str(HERE / 'clipline.iss')], check=True)
        installer = args.out / f'{stem}-setup.exe'
        result.update(installer=str(installer), installer_bytes=installer.stat().st_size,
                      installer_sha256=sha256(installer), installer_seconds=round(time.perf_counter() - started, 1))
    sums = [f"{result['zip_sha256']} *{zip_path.name}"]
    if result.get('installer'):
        sums.append(f"{result['installer_sha256']} *{Path(result['installer']).name}")
    (args.out / 'SHA256SUMS').write_text('\n'.join(sums) + '\n', encoding='utf8')
    return result


def main(argv=None) -> int:
    local = Path(os.environ.get('LOCALAPPDATA', str(Path.home())))
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--stage', choices=('all', 'assemble', 'pack'), default='all')
    parser.add_argument('--native-bin', type=Path,
                        help='Folder with filmcraft.exe, clipline-creator-kit.exe, clipline-export-snapshot.exe, libunwind.dll')
    parser.add_argument('--dxc-dir', type=Path, default=local / 'clipline' / 'build-toolchain' / 'dxc' / 'bin' / 'x64')
    parser.add_argument('--ffmpeg-dir', type=Path, default=real_ffmpeg_dir(),
                        help='Folder with the real ffmpeg.exe and ffprobe.exe (not a launcher shim)')
    parser.add_argument('--python-embed', type=Path, help='python.org embeddable zip; downloaded and pinned by default')
    parser.add_argument('--pip-wheel', type=Path, help='pip wheel; downloaded and pinned by default')
    parser.add_argument('--libunwind-license', type=Path, default=next(
        iter(sorted((local / 'clipline' / 'build-toolchain' / 'llvm-mingw').glob('*/LICENSE.TXT'))), None))
    parser.add_argument('--work', type=Path, required=True, help='Scratch folder for PyInstaller and cached inputs')
    parser.add_argument('--out', type=Path, required=True, help='Receives Clipline/, the zip and the installer')
    parser.add_argument('--version', default='1.0.0-rc1')
    parser.add_argument('--iscc', type=Path, help='ISCC.exe; found automatically when Inno Setup 6 is installed')
    parser.add_argument('--acceptance-driver', action='store_true',
                        help='Also build clipline-acceptance.exe into <out>/acceptance-driver (not shipped)')
    args = parser.parse_args(argv)
    args.work, args.out = args.work.resolve(), args.out.resolve()
    args.out.mkdir(parents=True, exist_ok=True)
    report_path = args.out / 'build-report.json'
    report = json.loads(report_path.read_text(encoding='utf8')) if report_path.is_file() and args.stage == 'pack' else {}
    started = time.perf_counter()
    if args.stage in ('all', 'assemble'):
        if args.native_bin is None or args.ffmpeg_dir is None:
            parser.error('--native-bin and --ffmpeg-dir are required to assemble the package')
        report = {'version': args.version, 'assemble': assemble(args)}
    if args.stage in ('all', 'pack'):
        report['pack'] = pack(args)
    report[f'{args.stage}_total_seconds'] = round(time.perf_counter() - started, 1)
    report_path.write_text(json.dumps(report, indent=1) + '\n', encoding='utf8')
    print(json.dumps(report, indent=1))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
