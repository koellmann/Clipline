"""Developer tool: resolve the pinned caption runtime into exact download URLs and SHA-256 pins.

Reads ``caption-runtime-pins.txt`` (name==version, taken from the qualified developer
runtime) and asks PyPI for the Windows x64 / CPython 3.12 wheel of each. The result is the
``wheels`` list of ``native/services/caption_runtime_lock.json``; the app downloads exactly
those files on first use and refuses anything whose hash differs.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import urllib.request

HERE = Path(__file__).resolve().parent
LOCK = HERE.parents[1] / 'native' / 'services' / 'caption_runtime_lock.json'


def _rank(filename: str) -> int | None:
    """Lower is better; None means the wheel cannot run on CPython 3.12 Windows x64."""
    match = re.fullmatch(r'.+?-[^-]+?(?:-\d[^-]*)?-([^-]+)-([^-]+)-([^-]+)\.whl', filename)
    if match is None:
        return None
    pythons, abis, platforms = (part.split('.') for part in match.groups())
    if 'win_amd64' in platforms:
        if 'cp312' in pythons and 'cp312' in abis:
            return 0
        if 'abi3' in abis and any(re.fullmatch(r'cp3(\d+)', p) and int(p[3:]) <= 12 for p in pythons):
            return 1
        if 'none' in abis and any(p in ('py3', 'cp312') for p in pythons):
            return 2
        return None
    if 'any' in platforms and 'none' in abis and any(p in ('py3', 'py2', 'cp312') for p in pythons):
        return 3
    return None


def resolve(name: str, version: str) -> dict:
    with urllib.request.urlopen(f'https://pypi.org/pypi/{name}/{version}/json', timeout=60) as response:
        data = json.load(response)
    best = None
    for item in data['urls']:
        if item['packagetype'] != 'bdist_wheel' or item.get('yanked'):
            continue
        rank = _rank(item['filename'])
        if rank is not None and (best is None or rank < best[0]):
            best = (rank, item)
    if best is None:
        raise LookupError(f'{name}=={version} has no CPython 3.12 Windows x64 wheel on PyPI')
    item = best[1]
    return {'name': data['info']['name'], 'version': version, 'filename': item['filename'],
            'url': item['url'], 'sha256': item['digests']['sha256'], 'bytes': item['size']}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pins', type=Path, default=HERE / 'caption-runtime-pins.txt')
    parser.add_argument('--lock', type=Path, default=LOCK)
    args = parser.parse_args(argv)
    wheels, missing = [], []
    for line in args.pins.read_text(encoding='utf8').split():
        name, version = line.split('==')
        try:
            wheels.append(resolve(name, version))
        except LookupError as error:
            missing.append(str(error))
    if missing:
        print('\n'.join(missing), file=sys.stderr)
        return 1
    lock = json.loads(args.lock.read_text(encoding='utf8')) if args.lock.is_file() else {'schema': 1}
    lock['wheels'] = wheels
    args.lock.write_text(json.dumps(lock, indent=1) + '\n', encoding='utf8')
    print(json.dumps({'wheels': len(wheels), 'bytes': sum(w['bytes'] for w in wheels)}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
