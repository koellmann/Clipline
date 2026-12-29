"""Regenerate vendor/filmcraft/clipline-native-edits.patch and pin.json from a modified source tree.

Compares a clean extraction of the pinned upstream archive against
a modified build-src tree using ``git diff --no-index`` so every changed file
and its exact SHA256 stays synchronized with ``prepare_filmcraft.py``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import zipfile


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def refresh_patch_and_pin(archive: Path, modified_root: Path, patch_path: Path, pin_path: Path) -> dict:
    pin = json.loads(pin_path.read_text(encoding='utf8'))
    archive_root = pin['archive_root']
    with tempfile.TemporaryDirectory() as tmp:
        clean_parent = Path(tmp) / 'clean'
        with zipfile.ZipFile(archive, 'r') as zf:
            zf.extractall(clean_parent)
        clean_root = clean_parent / archive_root
        if not clean_root.is_dir():
            raise FileNotFoundError(f'Missing archive_root {archive_root} in {archive}')

        # Find every file added or modified compared to clean upstream (ignoring target/ and .git/)
        changed_relpaths: list[str] = []
        for path in sorted(modified_root.rglob('*')):
            if not path.is_file():
                continue
            rel = path.relative_to(modified_root)
            if rel.parts[0] in ('target', '.git'):
                continue
            upstream_file = clean_root / rel
            if not upstream_file.is_file() or sha256_file(path) != sha256_file(upstream_file):
                changed_relpaths.append(rel.as_posix())

        # Stage a temporary git repo initialized at clean upstream, overlay changed files, and run git diff
        repo_dir = Path(tmp) / 'diffrepo'
        shutil.copytree(clean_root, repo_dir)
        subprocess.run(['git', 'init', '-q'], cwd=repo_dir, check=True)
        subprocess.run(['git', 'config', 'core.autocrlf', 'false'], cwd=repo_dir, check=True)
        subprocess.run(['git', 'config', 'user.email', 'clipline@local'], cwd=repo_dir, check=True)
        subprocess.run(['git', 'config', 'user.name', 'clipline'], cwd=repo_dir, check=True)
        subprocess.run(['git', 'add', '-A'], cwd=repo_dir, check=True)
        subprocess.run(['git', 'commit', '-q', '-m', 'upstream'], cwd=repo_dir, check=True)

        patched_hashes: dict[str, str] = {}
        for rel in changed_relpaths:
            src = modified_root / rel
            dst = repo_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            patched_hashes[rel] = sha256_file(src)

        subprocess.run(['git', 'add', '-N', '.'], cwd=repo_dir, check=True)
        diff = subprocess.run(
            ['git', 'diff', '--binary', '--no-ext-diff'],
            cwd=repo_dir,
            capture_output=True,
            check=True,
        )
        patch_path.write_bytes(diff.stdout)

    pin['patch_sha256'] = sha256_file(patch_path)
    pin['patched_files_sha256'] = dict(sorted(patched_hashes.items()))
    pin_path.write_text(json.dumps(pin, indent=2) + '\n', encoding='utf8')
    return {'patch_sha256': pin['patch_sha256'], 'changed_files': len(patched_hashes)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--modified-root', type=Path, required=True)
    parser.add_argument('--patch', type=Path, required=True)
    parser.add_argument('--pin', type=Path, required=True)
    args = parser.parse_args(argv)
    result = refresh_patch_and_pin(args.archive, args.modified_root, args.patch, args.pin)
    print(json.dumps(result, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
