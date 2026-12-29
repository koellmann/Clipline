"""Clean-state acceptance run for the Clipline installer on a machine without a VM.

This is not a clean Windows install. It is the strongest isolation available in-process:
the installer puts Clipline in a new folder, then every program runs with USERPROFILE,
LOCALAPPDATA, APPDATA and TEMP redirected to an empty folder and PATH cut down to
``C:\\Windows\\System32``, so no system Python, FFmpeg, Rust, pip cache or developer Clipline
data can be found by name. Each step is a separate process of the frozen acceptance driver.

    python scripts/packaging/run_acceptance.py --installer <setup.exe> --driver <clipline-acceptance.exe>
        --clip <local.mp4> --run-dir <new folder> [--steps install,launch,...]

Results: ``<run-dir>/records/*.json`` per step and ``<run-dir>/acceptance.json`` overall.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time

STEPS = ('install', 'launch', 'tools', 'moment', 'vod', 'caption-no-card', 'caption-offline', 'caption-interrupt', 'caption-setup', 'captions',
         'relaunch', 'edit', 'reopen', 'kill', 'recover', 'recording', 'batch', 'integrity', 'uninstall')
user32 = ctypes.windll.user32


def sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def clean_environment(profile: Path) -> dict:
    system_root = os.environ.get('SystemRoot', r'C:\Windows')
    local = profile / 'AppData' / 'Local'
    for folder in (local / 'Temp', profile / 'AppData' / 'Roaming', profile / 'Videos'):
        folder.mkdir(parents=True, exist_ok=True)
    return {
        'SystemRoot': system_root, 'windir': system_root, 'SystemDrive': os.environ.get('SystemDrive', 'C:'),
        'ComSpec': str(Path(system_root) / 'System32' / 'cmd.exe'),
        'PATH': str(Path(system_root) / 'System32'),
        'PATHEXT': '.COM;.EXE;.BAT;.CMD',
        'USERPROFILE': str(profile), 'HOMEDRIVE': profile.drive, 'HOMEPATH': str(profile)[len(profile.drive):],
        'LOCALAPPDATA': str(local), 'APPDATA': str(profile / 'AppData' / 'Roaming'),
        'TEMP': str(local / 'Temp'), 'TMP': str(local / 'Temp'),
        'ProgramData': os.environ.get('ProgramData', r'C:\ProgramData'),
        'NUMBER_OF_PROCESSORS': os.environ.get('NUMBER_OF_PROCESSORS', '1'),
        'PROCESSOR_ARCHITECTURE': os.environ.get('PROCESSOR_ARCHITECTURE', 'AMD64'),
        'OS': 'Windows_NT', 'USERNAME': 'clipline-acceptance',
        **{name: os.environ[name] for name in ('CLIPLINE_SOFTWARE_VIDEO', 'CUDA_VISIBLE_DEVICES') if name in os.environ},
    }


def visible_window(pid: int) -> str | None:
    found = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd):
            text = ctypes.create_unicode_buffer(512)
            user32.GetWindowTextW(hwnd, text, 512)
            if 'Creator Library' in text.value:  # Qt shows short-lived helper windows while the app starts
                found.append((hwnd, text.value))
        return True

    user32.EnumWindows(visit, 0)
    return found[0] if found else None


def launch_and_close(exe: Path, env: dict, wait_seconds: float = 120) -> dict:
    """Start the real GUI, time until its main window is visible, then close it like a user."""
    started = time.perf_counter()
    process = subprocess.Popen([str(exe)], env=env, cwd=str(exe.parent))
    window = None
    while time.perf_counter() - started < wait_seconds and process.poll() is None:
        window = visible_window(process.pid)
        if window:
            break
        time.sleep(0.02)
    shown = time.perf_counter() - started
    result = {'pid': process.pid, 'window_title': window[1] if window else None,
              'seconds_to_visible_window': round(shown, 2) if window else None}
    if window:
        time.sleep(3)  # let the first library page load before asking it to close
        result['still_running_after_3s'] = process.poll() is None
        user32.PostMessageW(window[0], 0x0010, 0, 0)  # WM_CLOSE
        try:
            result['exit_code'] = process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            result['exit_code'] = 'killed after close timeout'
    else:
        result['exit_code'] = process.poll()
        if process.poll() is None:
            process.kill()
    return result


def folder_matches_manifest(install: Path, allowed_extra=()) -> dict:
    manifest = json.loads((install / 'package-manifest.json').read_text(encoding='utf8'))
    listed = {item['path']: item['sha256'] for item in manifest['files']}
    present = {path.relative_to(install).as_posix() for path in install.rglob('*') if path.is_file()}
    changed = [name for name, pin in listed.items()
               if not (install / name).is_file() or sha256(install / name) != pin]
    extra = sorted(present - set(listed) - {'package-manifest.json', *allowed_extra})
    return {'files_listed': len(listed), 'changed_or_missing': changed, 'unlisted_files': extra}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--installer', type=Path, required=True)
    parser.add_argument('--driver', type=Path, required=True)
    parser.add_argument('--clip', type=Path, required=True)
    parser.add_argument('--run-dir', type=Path, required=True)
    parser.add_argument('--steps', default=','.join(STEPS))
    parser.add_argument('--interrupt-after-bytes', type=int, default=200_000_000)
    parser.add_argument('--without-captions', action='store_true', help='edit and export without captions')
    parser.add_argument('--without-exit-stop', action='store_true', help='edit: see whether the editor ends by itself')
    parser.add_argument('--recording', type=Path, help='long local recording for the recording step')
    parser.add_argument('--recording-start', type=float)
    parser.add_argument('--recording-end', type=float)
    parser.add_argument('--recording-track', type=int)
    args = parser.parse_args(argv)
    run_dir = args.run_dir.resolve()
    install, profile, records = run_dir / 'install', run_dir / 'profile', run_dir / 'records'
    records.mkdir(parents=True, exist_ok=True)
    env = clean_environment(profile)
    driver = install / args.driver.name
    exports = profile / 'Videos' / 'Clipline'
    uninstall_extras = ('unins000.exe', 'unins000.dat', 'unins000.msg')

    def save(name, value):
        (records / f'{name}.json').write_text(json.dumps(value, indent=1), encoding='utf8')
        print(json.dumps({'step': name, 'passed': value.get('passed')}), flush=True)
        return value.get('passed', False)

    def drive(name, step, *extra, extra_env=None):
        record = records / f'{name}.json'
        record.unlink(missing_ok=True)
        started = time.perf_counter()
        process = subprocess.run([str(driver), step, '--record', str(record), *extra],
                                 env={**env, **(extra_env or {})}, cwd=str(install),
                                 capture_output=True, text=True, errors='replace')
        (records / f'{name}.log').write_text(process.stdout + '\n--- stderr ---\n' + process.stderr, encoding='utf8')
        if not record.is_file():
            return save(name, {'step': step, 'passed': False, 'exit_code': process.returncode,
                               'failure': 'The driver wrote no record', 'stderr_tail': process.stderr[-2000:]})
        value = json.loads(record.read_text(encoding='utf8'))
        value['wall_seconds'] = round(time.perf_counter() - started, 1)
        value['exit_code'] = process.returncode
        return save(name, value)

    for step in args.steps.split(','):
        if step == 'install':
            if install.exists() or profile.exists() and any(profile.rglob('*.sqlite')):
                raise SystemExit(f'{run_dir} already holds a run; use a new --run-dir for install.')
            started = time.perf_counter()
            code = subprocess.run([str(args.installer), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART', '/CURRENTUSER',
                                   '/MERGETASKS=!desktopicon', f'/DIR={install}',
                                   f'/LOG={records / "install-setup.log"}']).returncode
            seconds = round(time.perf_counter() - started, 1)
            check = folder_matches_manifest(install, uninstall_extras) if code == 0 else {}
            shutil.copy2(args.driver, driver)
            ok = save('install', {
                'installer': str(args.installer), 'installer_sha256': sha256(args.installer),
                'installer_bytes': args.installer.stat().st_size, 'exit_code': code, 'seconds': seconds,
                'install_dir': str(install), 'manifest_check': check,
                'acceptance_driver_added_after_install': {'path': str(driver), 'sha256': sha256(driver)},
                'environment_for_all_later_steps': env,
                'host': {'platform': platform.platform(), 'vm_tools_on_path': {
                    name: shutil.which(name) for name in ('VBoxManage', 'vmrun', 'WindowsSandbox')}},
                'passed': code == 0 and not check.get('changed_or_missing') and not check.get('unlisted_files')})
        elif step in ('launch', 'relaunch'):
            manifests = profile / 'AppData' / 'Local' / 'clipline' / 'runtime' / 'package' / 'manifests'
            before = sorted(path.name for path in manifests.glob('*.json')) if manifests.is_dir() else []
            first = launch_and_close(install / 'Clipline.exe', env)
            second = launch_and_close(install / 'Clipline.exe', env)
            after = sorted(path.name for path in manifests.glob('*.json')) if manifests.is_dir() else []
            log = profile / 'AppData' / 'Local' / 'clipline' / 'creator.log'
            ok = save(step, {
                'first_start': first, 'second_start': second, 'manifests_before': before, 'manifests_after': after,
                'app_log': log.read_text(encoding='utf8', errors='replace')[-2000:] if log.is_file() else '',
                'note': 'Time from process creation to the first visible titled window. The first start verifies '
                        'every bundled tool by SHA-256; disk cache state after installation is not controlled.',
                'passed': bool(first['window_title'] and second['window_title'] and first.get('exit_code') == 0
                               and second.get('exit_code') == 0 and {'editor.json', 'export.json', 'intake.json'} <= set(after))})
        elif step == 'tools':
            ok = drive('tools', 'tools')
        elif step == 'moment':
            ok = drive('moment', 'moment', '--clip', str(args.clip))
        elif step == 'caption-offline':
            # A dead local proxy makes every HTTPS request fail the way an unplugged network does.
            ok = drive('caption-offline', 'caption-offline',
                       extra_env={'HTTPS_PROXY': 'http://127.0.0.1:9', 'HTTP_PROXY': 'http://127.0.0.1:9'})
        elif step == 'caption-interrupt':
            ok = drive('caption-interrupt', 'caption-setup', '--stop-after-bytes', str(args.interrupt_after_bytes))
        elif step == 'caption-setup':
            ok = drive('caption-setup', 'caption-setup')
        elif step == 'edit':
            exports.mkdir(parents=True, exist_ok=True)
            ok = drive('edit', 'edit', '--out', str(exports), *(['--without-captions'] if args.without_captions else []),
                       *(['--without-exit-stop'] if args.without_exit_stop else []))
        elif step == 'vod':
            ok = drive('vod', 'vod', '--clip', str(args.clip), '--start', '8', '--end', '12')
        elif step in ('captions', 'caption-no-card', 'reopen', 'kill', 'recover'):
            ok = drive(step, step)
        elif step == 'recording':
            ok = drive('recording', 'recording', '--clip', str(args.recording), '--start', str(args.recording_start),
                       '--end', str(args.recording_end),
                       *(['--track', str(args.recording_track)] if args.recording_track is not None else []))
        elif step == 'batch':
            ok = drive('batch', 'batch', '--out', str(exports))
        elif step == 'integrity':
            check = folder_matches_manifest(install, (*uninstall_extras, driver.name))
            written = {}
            for path in profile.rglob('*'):
                if path.is_file():
                    top = path.relative_to(profile).parts[:5]
                    written['/'.join(top[:-1]) or '.'] = written.get('/'.join(top[:-1]) or '.', 0) + path.stat().st_size
            ok = save('integrity', {'install_folder': check, 'bytes_written_under_profile': written,
                                    'passed': not check['changed_or_missing'] and not check['unlisted_files']})
        elif step == 'uninstall':
            driver.unlink(missing_ok=True)
            code = subprocess.run([str(install / 'unins000.exe'), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART']).returncode
            time.sleep(3)
            left = [str(path.relative_to(install)) for path in install.rglob('*') if path.is_file()] if install.exists() else []
            ok = save('uninstall', {'exit_code': code, 'files_left_in_install_dir': left,
                                    'user_data_kept': (profile / 'AppData' / 'Local' / 'clipline' / 'creator' / 'library.sqlite').is_file(),
                                    'passed': code == 0 and not left})
        else:
            raise SystemExit(f'Unknown step {step}')
        if not ok and step in ('install', 'tools', 'moment', 'caption-setup', 'edit'):
            print(f'Stopping: {step} failed and later steps depend on it.', flush=True)
            break

    summary = {'run_dir': str(run_dir), 'kind': 'redirected-profile, stripped-PATH run on the build machine (not a clean VM)',
               'steps': {}}
    for step in STEPS:
        path = records / f'{step}.json'
        if path.is_file():
            summary['steps'][step] = json.loads(path.read_text(encoding='utf8'))
    summary['passed'] = {name: value.get('passed') for name, value in summary['steps'].items()}
    (run_dir / 'acceptance.json').write_text(json.dumps(summary, indent=1), encoding='utf8')
    print(json.dumps(summary['passed'], indent=1))
    return 0 if all(summary['passed'].values()) and len(summary['passed']) == len(STEPS) else 1


if __name__ == '__main__':
    raise SystemExit(main())
