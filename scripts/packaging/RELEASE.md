# Making a release

Do these steps in this order. Nothing before step 7 is public.

## 1. Stop the old release workflow

`.github/workflows/release.yml` runs on every tag `v*`. It builds the older app from `Clipline.spec` and uploads
`clipline.exe` to that release. With a `v1.0.0` tag, people would download the wrong program.
Limit the workflow to the older versions before the tag exists, and commit that to the branch that gets the tag:

```yaml
    tags:
      - 'v0.*'
```

## 2. Set the version

- `native/__init__.py`: `__version__`.
- `CHANGELOG.md`: a new entry at the top. The text of that entry is also the release note.
- `README.md`: the status line and "There is no installer yet".

The package takes its version from `--version` in step 4.

## 3. Get the engine programs

Build them from the pinned source, as in the README ("Running it"). One folder must hold `filmcraft.exe`,
`clipline-creator-kit.exe`, `clipline-export-snapshot.exe` and `libunwind.dll`. They must come from the same
`vendor/filmcraft/clipline-native-edits.patch` as the release. If the patch did not change, the programs did not either.

## 4. Build

Needed on the PC: Python with `requirements.txt` and `pyinstaller`, Inno Setup 6, the DirectX shader compiler, and the
full FFmpeg build from gyan.dev. The first run downloads the pinned Python, pip and yt-dlp files.

```powershell
python scripts/packaging/build_package.py --stage all --version 1.0.0 --native-bin <engine folder> --work <scratch folder> --out <output folder> --dxc-dir <dxc folder> --ffmpeg-dir <ffmpeg folder>
```

This writes to the output folder:

- `Clipline-1.0.0-win64-portable.zip`
- `Clipline-1.0.0-win64-setup.exe`
- `SHA256SUMS`

Without Inno Setup there is no installer, and `build-report.json` says so.

## 5. Sign (only with a certificate)

Run `--stage assemble`, sign every file in `signing-files.txt` with signtool, run `--stage pack` with the same `--version`
and folders, then sign the installer and write its new SHA-256 to `SHA256SUMS`. Without a signature, Windows SmartScreen
warns at the first start; the release note must say that.

## 6. Try the files that people will get

On a PC or a Windows account without Python, FFmpeg or Clipline: install, open the app, make one clip, export both formats,
run `setup captions` once, uninstall. Do the same once with the zip. Use the files from step 4, not the source checkout.

## 7. Publish

```powershell
git push origin release/v1
# After the pull request is merged:
git tag v1.0.0 origin/main
git push origin v1.0.0
gh release create v1.0.0 --verify-tag --draft --title "Clipline 1.0.0" --notes-file <text of the changelog entry> Clipline-1.0.0-win64-setup.exe Clipline-1.0.0-win64-portable.zip SHA256SUMS
```

Look at the draft, download both files from it, compare them with `SHA256SUMS`, then publish it:

```powershell
gh release edit v1.0.0 --draft=false --latest
```

Then check that the release holds only these three files and that no workflow run started for the tag.
