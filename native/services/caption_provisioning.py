"""First-use download and pinning of the local caption runtime.

The installer ships no speech models and no torch/CUDA libraries. This service
downloads exactly the files named in ``caption_runtime_lock.json`` into the
user's own runtime folder, checks every file against its SHA-256 pin, installs
the wheels offline with the app's private Python, and writes the caption
runtime manifests the editor loads. Nothing here needs administrator rights.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
import zipfile

from native.services.caption_runtime import load_caption_runtimes
from native.services.caption_worker.evidence import hash_file

LOCK_PATH = Path(__file__).with_name('caption_runtime_lock.json')
WORKER_FILES = ('__init__.py', 'backend.py', 'evidence.py', 'worker.py')
ALIGNMENT_NAME = 'wav2vec2_fairseq_base_ls960_asr_ls960.pth'
REQUIRED_PACKAGES = ('torch', 'torchaudio', 'numpy', 'nltk', 'whisperx', 'faster-whisper', 'ctranslate2')
VIRAL_PROJECTION_PROFILE = {
    'id': 'clipline-viral-center-v1',
    'rules': {
        'maxChars': 24,
        'lines': 1,
        'minDurationUs': 150000,
        'maxDurationUs': 2500000,
        'gapFrames': 0,
        'breakPauseUs': 250000,
        'maxWords': 4,
    },
    'defaultSettings': 'line:52% align:center',
}
CHUNK = 1 << 20
_NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class ProvisioningError(Exception):
    """The message is shown to the user as written."""


class Offline(ProvisioningError):
    pass


class Cancelled(ProvisioningError):
    pass


@dataclass(frozen=True)
class Download:
    url: str
    sha256: str
    bytes: int
    target: Path


def load_lock(path: Path = LOCK_PATH) -> dict:
    lock = json.loads(Path(path).read_text(encoding='utf8'))
    if lock.get('schema') != 1:
        raise ValueError('Unsupported caption runtime lock')
    return lock


NO_CARD = ('Clipline cannot use an NVIDIA graphics card on this PC. The Quick and Best caption models need one with a '
           'current driver. Use the slower Processor model instead: it works on any PC.')
PROCESSOR_TIME = ('On the processor, captions for one minute of sound take about one to two minutes. '
                  'The first run and a slow PC take longer.')


def nvidia_card_ready() -> bool:
    """Whether the driver offers a card to this process, which the Quick and Best profiles need."""
    system_root = os.environ.get('SystemRoot', r'C:\Windows')
    try:
        cuda = ctypes.WinDLL(str(Path(system_root) / 'System32' / 'nvcuda.dll'))
    except OSError:
        return False
    count = ctypes.c_int()
    return cuda.cuInit(0) == 0 and cuda.cuDeviceGetCount(ctypes.byref(count)) == 0 and count.value > 0


def _complete(download: Download) -> bool:
    target = download.target
    return target.is_file() and target.stat().st_size == download.bytes and hash_file(target) == download.sha256


def fetch(download: Download, *, progress=lambda count: None, cancel: threading.Event | None = None,
          attempts: int = 5, retry_seconds: float = 3.0, opener=urllib.request.urlopen) -> None:
    """Download one pinned file, resuming a partial file and retrying dropped connections.

    ``progress`` receives byte deltas; a discarded partial file reports a negative delta.
    """
    cancel = cancel or threading.Event()
    target = download.target
    if target.is_file():
        if _complete(download):
            progress(download.bytes)
            return
        target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + '.part')
    counted = 0
    last_error: Exception | None = None
    for attempt in range(attempts):
        if cancel.is_set():
            raise Cancelled('The download was stopped. The files already downloaded are kept.')
        offset = part.stat().st_size if part.is_file() else 0
        if offset > download.bytes:
            part.unlink()
            offset = 0
        progress(offset - counted)
        counted = offset
        try:
            if offset < download.bytes:
                request = urllib.request.Request(download.url, headers={
                    'Range': f'bytes={offset}-', 'User-Agent': 'Clipline'})
                with opener(request, timeout=30) as response:
                    resumed = getattr(response, 'status', 200) == 206
                    if not resumed and offset:
                        progress(-counted)
                        counted = 0
                    with part.open('ab' if resumed else 'wb') as stream:
                        while True:
                            if cancel.is_set():
                                raise Cancelled('The download was stopped. The files already downloaded are kept.')
                            block = response.read(CHUNK)
                            if not block:
                                break
                            stream.write(block)
                            counted += len(block)
                            progress(len(block))
            if part.stat().st_size < download.bytes:
                # The server closed early; the next attempt continues from these bytes.
                raise ConnectionError('The download ended early')
            if part.stat().st_size != download.bytes or hash_file(part) != download.sha256:
                # A wrong file is never kept or resumed.
                part.unlink()
                progress(-counted)
                counted = 0
                last_error = ProvisioningError(
                    f'{target.name} did not match its expected checksum, so Clipline discarded it. Try again.')
            else:
                os.replace(part, target)
                return
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as error:
            if isinstance(error, urllib.error.HTTPError) and error.code in (401, 403, 404, 410):
                raise ProvisioningError(
                    f'The download server no longer offers {target.name}. Update Clipline, then try again.') from error
            last_error = Offline(
                'Clipline could not reach the download servers. Check your internet connection, then try again. '
                'The files already downloaded are kept.')
            last_error.__cause__ = error
        if attempt + 1 < attempts and cancel.wait(retry_seconds * (attempt + 1)):
            raise Cancelled('The download was stopped. The files already downloaded are kept.')
    raise last_error


def _program_record(path: Path) -> dict[str, str]:
    resolved = Path(path).resolve(strict=True)
    return {'path': str(resolved), 'sha256': hash_file(resolved)}


def _profile_asset(role: str, path: Path) -> dict[str, str]:
    return {'role': role, **_program_record(path)}


def _asset_record(role: str, path: Path) -> dict[str, object]:
    resolved = Path(path).resolve(strict=True)
    return {'role': role, 'path': str(resolved), 'sha256': hash_file(resolved), 'bytes': resolved.stat().st_size}


def discover_cuda_dlls(site_packages: Path) -> list[dict[str, str]]:
    nvidia_root = site_packages / 'nvidia'
    if not nvidia_root.is_dir():
        raise FileNotFoundError(f'Missing nvidia CUDA packages under {site_packages}')
    by_lower: dict[str, Path] = {}
    for dll in sorted(nvidia_root.rglob('*.dll')):
        name = dll.name.lower()
        if name.startswith(('cublas64_12', 'cublaslt64_12', 'cudnn')):
            by_lower.setdefault(name, dll.resolve(strict=True))
    required = {'cublas64_12.dll', 'cublaslt64_12.dll', 'cudnn64_9.dll'}
    missing = required - set(by_lower)
    if missing:
        raise FileNotFoundError(f'Missing required CUDA 12 / cuDNN 9 DLLs: {sorted(missing)}')
    ordered = ['cublaslt64_12.dll', 'cublas64_12.dll', 'cudnn64_9.dll']
    rest = sorted(k for k in by_lower if k not in ordered)
    return [_profile_asset(f'cuda_dll_{idx:02d}_{by_lower[key].stem.lower()}', by_lower[key])
            for idx, key in enumerate([*ordered, *rest])]


def observe_python_and_versions(python: Path, site_packages: Path) -> tuple[Path, dict[str, str]]:
    code = (
        'import importlib.metadata, json, sys; '
        'dists = {d.metadata["Name"].lower(): d.version for d in importlib.metadata.distributions(path=[sys.argv[1]])}; '
        'print(json.dumps({"executable": sys.executable, "version": list(sys.version_info[:2]), "dists": dists}))'
    )
    proc = subprocess.run([str(python), '-u', '-B', '-S', '-c', code, str(site_packages)],
                          capture_output=True, text=True, check=True, creationflags=_NO_WINDOW)
    info = json.loads(proc.stdout)
    if info['version'] != [3, 12]:
        raise RuntimeError(f"Expected Python 3.12, got {info['version']}")
    dists = info['dists']
    missing = [pkg for pkg in REQUIRED_PACKAGES if pkg not in dists]
    if missing:
        raise RuntimeError(f'Missing required caption packages: {missing}')
    return Path(info['executable']).resolve(strict=True), {pkg: dists[pkg] for pkg in REQUIRED_PACKAGES}


def stage_worker_closure(source_dir: Path, dest_dir: Path) -> Path:
    """Copy the caption worker into its own folder so no sibling service module can shadow an import."""
    target_pkg = dest_dir / 'caption_worker'
    if target_pkg.exists():
        shutil.rmtree(target_pkg)
    target_pkg.mkdir(parents=True)
    for py_file in sorted(Path(source_dir).glob('*.py')):
        shutil.copy2(py_file, target_pkg / py_file.name)
    return (target_pkg / 'worker.py').resolve(strict=True)


def write_caption_manifests(
    *,
    runtime_root: Path,
    manifest_dir: Path,
    python: Path,
    site_packages: Path,
    worker_source: Path,
    ffmpeg: Path,
    ffprobe: Path,
    profiles: list[dict],
) -> list[Path]:
    """Hash every runtime input and write one profile plus one schema-3 manifest per caption profile.

    ``profiles`` are lock entries (``manifest_name``, ``profile_id``, ``display_name``,
    ``asr_model_name``); their model files must already be under ``runtime_root/models``.
    """
    runtime_root = Path(runtime_root)
    site_packages = Path(site_packages).resolve(strict=True)
    ffmpeg_exe, ffprobe_exe = Path(ffmpeg).resolve(strict=True), Path(ffprobe).resolve(strict=True)
    alignment_dir = (runtime_root / 'alignment').resolve(strict=True)
    nltk_dir = (runtime_root / 'nltk_data').resolve(strict=True)
    if not (nltk_dir / 'tokenizers' / 'punkt_tab' / 'english').is_dir():
        raise FileNotFoundError(f'NLTK punkt_tab/english missing under {nltk_dir}')
    hf_home, torch_home = runtime_root / 'cache' / 'hf', runtime_root / 'cache' / 'torch'
    hf_home.mkdir(parents=True, exist_ok=True)
    torch_home.mkdir(parents=True, exist_ok=True)

    observed_python, versions = observe_python_and_versions(Path(python), site_packages)
    card_dlls = discover_cuda_dlls(site_packages) if any(needs_card(spec) for spec in profiles) else []
    worker_py = stage_worker_closure(worker_source, runtime_root / 'worker-closure')
    vad_onnx = site_packages / 'faster_whisper' / 'assets' / 'silero_vad_v6.onnx'
    align_pth = alignment_dir / ALIGNMENT_NAME

    profiles_dir = runtime_root / 'profiles'
    profiles_dir.mkdir(parents=True, exist_ok=True)
    manifest_dir = Path(manifest_dir)
    manifest_dir.mkdir(parents=True, exist_ok=True)
    observed_utc = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    written: list[Path] = []
    for spec in profiles:
        large = spec['asr_model_name'] == 'large-v3'
        cuda_dlls = card_dlls if needs_card(spec) else []
        model_dir = (runtime_root / 'models' / spec['asr_model_name']).resolve(strict=True)
        profile_assets = [
            _profile_asset('asr_model', model_dir / 'model.bin'),
            _profile_asset('asr_config', model_dir / 'config.json'),
            _profile_asset('asr_tokenizer', model_dir / 'tokenizer.json'),
            _profile_asset('asr_vocabulary', model_dir / ('vocabulary.json' if large else 'vocabulary.txt')),
        ]
        if large:
            profile_assets.append(_profile_asset('asr_preprocessor', model_dir / 'preprocessor_config.json'))
        profile_assets.extend([
            _profile_asset('alignment_model', align_pth),
            _profile_asset('vad_model', vad_onnx),
            _profile_asset('ffmpeg', ffmpeg_exe),
            _profile_asset('python', observed_python),
            *cuda_dlls,
        ])
        profile_payload = {
            'schema_version': 1,
            'id': spec['profile_id'],
            'asr_model_name': spec['asr_model_name'],
            'asr_model': str(model_dir),
            'alignment_dir': str(alignment_dir),
            'packages': str(site_packages),
            'ffmpeg': str(ffmpeg_exe),
            'hf_home': str(hf_home.resolve(strict=True)),
            'torch_home': str(torch_home.resolve(strict=True)),
            'nltk_data': str(nltk_dir),
            'versions': versions,
            'assets': profile_assets,
        }
        if cuda_dlls:
            profile_payload['cuda_runtime'] = cuda_dlls
        profile_path = profiles_dir / f"{spec['profile_id']}.json"
        profile_path.write_text(json.dumps(profile_payload, indent=2) + '\n', encoding='utf8')

        manifest_payload = {
            'schema': 3,
            'purpose': f"Pinned local {'CUDA float16' if cuda_dlls else 'CPU int8'} WhisperX caption runtime (offline, no auto-download)",
            'display_name': spec['display_name'],
            'vocabulary_hints': 'faster-whisper.hotwords.v1',
            'profile': _program_record(profile_path),
            'python': _program_record(observed_python),
            'worker': _program_record(worker_py),
            'ffmpeg': _program_record(ffmpeg_exe),
            'ffprobe': _program_record(ffprobe_exe),
            'caption_projection_profile': VIRAL_PROJECTION_PROFILE,
            'assets_verified': [
                _asset_record('worker_entrypoint', worker_py),
                _asset_record('worker_backend', worker_py.with_name('backend.py')),
                _asset_record('worker_evidence', worker_py.with_name('evidence.py')),
                *(_asset_record(item['role'], Path(item['path'])) for item in profile_assets),
            ],
            'observed_utc': observed_utc,
            'limits': [
                'English speech transcription up to 120s range / 180s prepared mono 16 kHz PCM.',
                f"Explicit {'CUDA float16' if cuda_dlls else 'CPU int8'} ASR with CPU wav2vec2 forced alignment; no silent fallback.",
                'Offline execution only; never downloads weights or uploads media at runtime.',
            ],
        }
        manifest_path = manifest_dir / spec['manifest_name']
        manifest_path.write_text(json.dumps(manifest_payload, indent=2) + '\n', encoding='utf8')
        written.append(manifest_path)

    load_caption_runtimes(written)
    return written


def needs_card(profile: dict) -> bool:
    return profile['device'] == 'cuda'


class CaptionProvisioner:
    """Owns ``runtime_root``: downloads, the installed packages, models and their manifests."""

    def __init__(self, *, runtime_root: Path, manifest_dir: Path, python: Path, pip_wheel: Path,
                 worker_source: Path, ffmpeg: Path, ffprobe: Path, lock: dict | None = None,
                 opener=urllib.request.urlopen, attempts: int = 5, retry_seconds: float = 3.0):
        self.runtime_root, self.manifest_dir = Path(runtime_root), Path(manifest_dir)
        self.python, self.pip_wheel, self.worker_source = Path(python), Path(pip_wheel), Path(worker_source)
        self.ffmpeg, self.ffprobe = Path(ffmpeg), Path(ffprobe)
        self.lock = lock or load_lock()
        self.opener, self.attempts, self.retry_seconds = opener, attempts, retry_seconds
        self.packages = self.runtime_root / 'packages'
        self.wheels_dir = self.runtime_root / 'downloads' / 'wheels'
        self.state_path = self.runtime_root / 'installed.json'

    def _wheels(self, card: bool) -> list[dict]:
        return [wheel for wheel in self.lock['wheels'] if card or not wheel['name'].startswith('nvidia-')]

    def _wheels_digest(self, card: bool) -> str:
        pins = sorted((wheel['filename'], wheel['sha256']) for wheel in self._wheels(card))
        return hashlib.sha256(json.dumps(pins).encode('utf8')).hexdigest()

    def _state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding='utf8'))
        except (OSError, ValueError):
            return {}

    def packages_installed(self, keys: list[str]) -> bool:
        installed = self._state().get('wheels')
        return self.packages.is_dir() and (installed == self._wheels_digest(True) or
                                           installed == self._wheels_digest(False) and not self._card(keys))

    def _card(self, keys: list[str]) -> bool:
        return any(needs_card(self._profile(key)) for key in keys)

    def _profile(self, key: str) -> dict:
        return next(profile for profile in self.lock['profiles'] if profile['key'] == key)

    def installed_profiles(self) -> list[str]:
        return [key for key in self._state().get('profiles', [])
                if self.packages_installed([key]) and (self.runtime_root / 'models' / self._profile(key)['asr_model_name'] / 'model.bin').is_file()]

    def downloads(self, keys: list[str]) -> list[Download]:
        items = []
        if not self.packages_installed(keys):
            items += [Download(w['url'], w['sha256'], w['bytes'], self.wheels_dir / w['filename'])
                      for w in self._wheels(self._card(keys))]
        items += [Download(f['url'], f['sha256'], f['bytes'], self.runtime_root / f['path'])
                  for f in self.lock['shared']]
        for key in keys:
            spec = self._profile(key)
            items += [Download(f['url'], f['sha256'], f['bytes'],
                               self.runtime_root / 'models' / spec['asr_model_name'] / f['path'])
                      for f in spec['files']]
        return list({item.target: item for item in items}.values())

    def remaining_bytes(self, keys: list[str]) -> int:
        """Bytes still to fetch, counting finished files by size only (they are re-hashed on run)."""
        total = 0
        for item in self.downloads(keys):
            if item.target.is_file() and item.target.stat().st_size == item.bytes:
                continue
            part = item.target.with_name(item.target.name + '.part')
            total += item.bytes - (min(part.stat().st_size, item.bytes) if part.is_file() else 0)
        return total

    def run(self, keys: list[str], *, progress=lambda stage, done, total: None,
            cancel: threading.Event | None = None) -> list[Path]:
        """Download, verify, install and pin. Safe to call again after any failure."""
        cancel = cancel or threading.Event()
        installed = set(self.installed_profiles())
        if self._card(set(keys) - installed) and not nvidia_card_ready():
            raise ProvisioningError(NO_CARD)
        keys = sorted(set(keys) | installed)
        items = self.downloads(keys)
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        need_packages = not self.packages_installed(keys)
        wheels = self._wheels(self._card(keys))
        # Wheels unpack to roughly three times their download size.
        wanted = self.remaining_bytes(keys) + (3 * sum(w['bytes'] for w in wheels) if need_packages else 0)
        free = shutil.disk_usage(self.runtime_root).free
        if free < wanted:
            raise ProvisioningError(f'Captions need {wanted / 1e9:.1f} GB of free disk space. '
                                    f'This drive has {free / 1e9:.1f} GB free.')
        total = sum(item.bytes for item in items)
        done = 0

        def advance(count):
            nonlocal done
            done += count
            progress('download', done, total)

        for item in items:
            fetch(item, progress=advance, cancel=cancel, attempts=self.attempts,
                  retry_seconds=self.retry_seconds, opener=self.opener)
        for shared in self.lock['shared']:
            if shared.get('extract'):
                archive = self.runtime_root / shared['path']
                with zipfile.ZipFile(archive) as bundle:
                    bundle.extractall(archive.parent)
        if need_packages:
            self._install(wheels, progress, cancel)
            installed_wheels = self._wheels_digest(self._card(keys))
        else:
            installed_wheels = self._state()['wheels']
        progress('verify', 0, 0)
        specs = [self._profile(key) for key in keys]
        written = write_caption_manifests(
            runtime_root=self.runtime_root, manifest_dir=self.manifest_dir, python=self.python,
            site_packages=self.packages, worker_source=self.worker_source,
            ffmpeg=self.ffmpeg, ffprobe=self.ffprobe, profiles=specs)
        self.state_path.write_text(json.dumps({'wheels': installed_wheels, 'profiles': keys}) + '\n',
                                   encoding='utf8')
        shutil.rmtree(self.wheels_dir, ignore_errors=True)
        return written

    def _install(self, wheels, progress, cancel) -> None:
        requirements = self.runtime_root / 'downloads' / 'requirements.txt'
        requirements.write_text(''.join(f"{w['name']}=={w['version']} --hash=sha256:{w['sha256']}\n" for w in wheels),
                                encoding='utf8')
        staging = self.runtime_root / 'packages.new'
        shutil.rmtree(staging, ignore_errors=True)
        command = [str(self.python), '-u', str(self.pip_wheel / 'pip'), 'install', '--no-index', '--no-deps',
                   '--require-hashes', '--find-links', str(self.wheels_dir), '--target', str(staging),
                   '--disable-pip-version-check', '--no-cache-dir', '--no-warn-script-location', '--no-compile',
                   '--no-input', '-r', str(requirements)]
        log_path = self.runtime_root / 'install.log'
        with log_path.open('w', encoding='utf8', errors='replace') as log:
            process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                       errors='replace', creationflags=_NO_WINDOW)
            seen = 0
            progress('install', 0, len(wheels))
            for line in process.stdout:
                log.write(line)
                log.flush()
                if cancel.is_set():
                    process.kill()
                if line.startswith('Processing '):
                    seen += 1
                    progress('install', min(seen, len(wheels)), len(wheels))
            code = process.wait()
        if cancel.is_set():
            shutil.rmtree(staging, ignore_errors=True)
            raise Cancelled('Setup was stopped. The downloaded files are kept.')
        if code:
            shutil.rmtree(staging, ignore_errors=True)
            raise ProvisioningError('Clipline could not install the caption tools. '
                                    f'Details are in {log_path}.')
        self.state_path.unlink(missing_ok=True)
        shutil.rmtree(self.packages, ignore_errors=True)
        os.replace(staging, self.packages)

    def refresh_manifests(self) -> list[Path]:
        """Re-pin an installed runtime, for example after Clipline moved to another folder."""
        keys = self.installed_profiles()
        if not keys:
            return []
        return write_caption_manifests(
            runtime_root=self.runtime_root, manifest_dir=self.manifest_dir, python=self.python,
            site_packages=self.packages, worker_source=self.worker_source,
            ffmpeg=self.ffmpeg, ffprobe=self.ffprobe, profiles=[self._profile(key) for key in keys])
