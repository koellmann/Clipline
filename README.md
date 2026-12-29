# Clipline

**A local desktop video editor built around Twitch moments.** Pick a clip your community already made, edit it once on a real timeline, and export a landscape and a portrait version from the same edit.

<p align="center">
  <img src="https://img.shields.io/badge/editor-FilmCraft_(Rust)-b7410e">
  <img src="https://img.shields.io/badge/shell-PySide6-41cd52?logo=qt&logoColor=white">
  <img src="https://img.shields.io/badge/captions-WhisperX_%2B_faster--whisper-5fb0c8">
  <img src="https://img.shields.io/badge/License-AGPL_v3-blue">
</p>

> **Status: Clipline 1.0.0 is packaged for Windows and has not been published.** The [Releases](https://github.com/koellmann/Clipline/releases) page still offers the classic app through v0.2.6.

---

## What changed

Clipline used to be a smaller "cut a vertical short" tool that took a clip through five steps, from opening a video to rendering. It has been rebuilt into a full editor with a Premiere-style timeline, and the Twitch side now feeds that editor directly.

Instead of writing a video editor from scratch, Clipline is built on top of [FilmCraft](https://github.com/storytold/filmcraft), an open-source, clean-room reimplementation of a Premiere-style editor written in Rust. FilmCraft does the editing, playback, compositing and rendering. Clipline adds everything around it that is specific to streamers: getting clips in, linking two formats to one edit, captions, creator presets and delivery.

## What it does

**Twitch & OBS in**
- Connect Twitch, browse your channel's clips, VODs, and VOD markers, and pull clips or range-only VOD slices without downloading a full broadcast.
- Slice long multi-track local OBS recordings (`.mkv`, `.mp4`, `.mov`) into zero-origin Moment clips while picking your speech track and keeping all audio tracks.
- Clips download in a background worker you can cancel, resume or stop, so a failed download never leaves a half-imported project.

**Creator Library**
- Every clip becomes a *Moment* with its own saved edit, version history and checkpoints.
- Open any Moment in the editor, save a checkpoint, close, and come back later. Interrupted edits can be recovered.

**One edit, two formats (4K Vertical Premiere Parity)**
- Each Moment has a landscape (16:9) and a portrait (9:16, up to 4K `2160x3840` at the recording's frame rate, `50 Mbps` H.264 Main + `320 kbps` AAC) composition that share the same cuts and timing.
- Cut, trim, move, delete, ripple delete or add a transition in one format, and the other format follows. Speed, slip, slide and roll edits are not linked yet, so the editor refuses them on linked clips.
- Built-in Signature 4K Vertical Creator Kits match stacked portrait layouts: blurred dimmed backdrop, Square (`1:1`) or Tall (`4:5`) gameplay window, centered rounded top facecam with editable reaction punch-ins, and native Lumetri CC / `.cube` LUT slots.
- Choose Portrait, Landscape, or both formats in the Export dialog, rendered with DX12 GPU compositing and NVIDIA NVENC. On a PC without a usable graphics card, set `CLIPLINE_SOFTWARE_VIDEO=1`: the editor and the export then use only the processor, and a 20-second Moment takes about five minutes for both formats. With an RTX 4070 Ti SUPER the same Moment takes about three.
- The export sets the sound to about -14 LUFS and limits its peaks. One checkbox switches this off. The picture is not encoded a second time.

**Captions**
- Generate captions locally. Nothing is uploaded.
- Choose a model: Quick (NVIDIA card), Best (NVIDIA card, Whisper large-v3) or Processor, which is slower and works on any PC, with optional 1–4 word viral chunking.
- Short captions follow the speaker: lines break at pauses and sentence ends, and no single word is left alone on screen.
- Review a proposal before accepting it. Audition individual words inline, edit text, fix timing, split, merge and delete words, and replace a repeated misspelling everywhere it occurs.
- Accepted captions land in the editor as normal, editable caption tracks (including Center Bold White styling) in both formats.

**Creator Kits & Color Correction (CC)**
- Save your channel's vocabulary (names, in-jokes, game terms), OBS layouts, and native FilmCraft Lumetri CC / embedded `.cube` LUTs once.
- Click **Edit Kit Look (CC & LUTs) in FilmCraft** to dial in separate Facecam CC and Gameplay CC live on scopes, then save a new Kit version applied automatically to future Moments.

**Hooks and CTAs**
- Add an opening hook (including Yellow Pill and Clean Yellow styles at upper-middle) or closing call-to-action title to either composition. Titles are real editor graphics, so you can still edit, undo and move them.

**Still here from the classic app**
- Facecam guide and stacked vertical layout, waveform trimming, karaoke captions with per-speaker colours, offline speaker separation, ASS/SRT export and burn-in. The classic app (`desktop.py`) stays in the repo during the transition.

## How much comes from other open-source projects

A lot, on purpose. The rebuild's rule was: do not write codecs or a timeline engine that already exists.

| Part | Comes from | Size | What Clipline adds |
| --- | --- | --- | --- |
| Editor, timeline, playback, compositing, rendering, codecs | [FilmCraft](https://github.com/storytold/filmcraft) 0.21.1 (MIT or Apache-2.0) | ~372,000 lines of Rust in ~940 files, plus its shared [craft-libs](https://github.com/storytold/craft-libs) codecs | A ~7,600-line patch: linked landscape/portrait edits, caption tracks, hook/CTA titles, Creator Kit helper, export snapshot helper, autosave and managed close |
| App shell, Creator Library, Twitch, workers, captions UI | Clipline (this repo) | ~24,000 lines of Python | All of it, plus ~18,000 lines of tests |
| Speech-to-text | [faster-whisper](https://github.com/SYSTRAN/faster-whisper), [CTranslate2](https://github.com/OpenNMT/CTranslate2), OpenAI Whisper models | | Profiles, vocabulary hints, review and correction |
| Word alignment | [WhisperX](https://github.com/m-bain/whisperX) | | Accepted-word history and timing correction |
| Speaker separation | [pyannote.audio](https://github.com/pyannote/pyannote-audio), [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx), [ONNX Runtime](https://github.com/microsoft/onnxruntime) | | Speaker colours and positions |
| ML runtime | [PyTorch](https://pytorch.org/), [Hugging Face Transformers](https://github.com/huggingface/transformers) | | |
| Desktop UI toolkit | [Qt](https://www.qt.io/) via [PySide6](https://doc.qt.io/qtforpython/) (LGPL-3.0) | | |
| Media tools | [FFmpeg](https://ffmpeg.org/), [yt-dlp](https://github.com/yt-dlp/yt-dlp) | | Probing, source checks, downloads |

By line count, roughly nine of every ten lines that run when you edit a clip are FilmCraft's. Clipline's own code is the streamer workflow around that engine.

The FilmCraft source is not copied into this repo. `vendor/filmcraft/pin.json` pins the exact upstream release archive and its SHA-256, and `vendor/filmcraft/clipline-native-edits.patch` holds every Clipline change to it. `scripts/engine/prepare_filmcraft.py` verifies a downloaded archive and the patch against that pin, extracts the archive, and applies the patch.

GPU captioning uses NVIDIA CUDA libraries (cuBLAS, cuDNN), which are free to redistribute but not open source.

Full attributions and licenses: [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt).

## Running it

The local 1.0.0 build provides a Windows x64 installer and a portable ZIP. Both packages are unsigned. Windows SmartScreen may show a warning when you first open the installer or the portable app.

Running from source on Windows needs Python 3.10+, FFmpeg on `PATH`, Git, and Rust 1.95+ with a C++ linker: either the Visual Studio C++ Build Tools, or the `x86_64-pc-windows-gnullvm` toolchain with [llvm-mingw](https://github.com/mstorsjo/llvm-mingw) on `PATH` (this project is built and tested with the second one). The first build needs about 2 GB for source and takes 10 to 20 minutes.

```bash
git clone https://github.com/koellmann/Clipline.git
cd Clipline
pip install -r requirements.txt

# Get the pinned engine source, check it, and apply Clipline's patch
curl -L -o filmcraft-0.21.1.zip https://github.com/storytold/filmcraft/archive/refs/tags/v0.21.1.zip
python scripts/engine/prepare_filmcraft.py --archive filmcraft-0.21.1.zip --patch vendor/filmcraft/clipline-native-edits.patch --pin vendor/filmcraft/pin.json --destination build/filmcraft

# Build the editor and Clipline's two helpers
cargo build --release --locked --manifest-path build/filmcraft/filmcraft-0.21.1/Cargo.toml -p filmcraft -p clipline-creator-kit -p clipline-export-snapshot

# Get Microsoft's DirectX shader compiler, which Clipline's export is tested with
curl -L -o dxc.zip https://github.com/microsoft/DirectXShaderCompiler/releases/download/v1.10.2611/dxc_2026_11_26.zip
python -m zipfile -e dxc.zip build/dxc

# Install the binaries and write their checksums, then start Clipline
python scripts/engine/build_local_runtime.py --release-dir build/filmcraft/filmcraft-0.21.1/target/release --dxc-dir build/dxc/bin/x64
python creator_desktop.py
```

`build_local_runtime.py` installs the compiled binaries and Microsoft DXC libraries and writes SHA256-pinned manifests into `%LOCALAPPDATA%\clipline\creator\runtime-manifests\`, so `python creator_desktop.py` launches turnkey with zero CLI flags. Explicit `--*-runtime-manifest` overrides and `--no-default-manifests` remain supported.

### Captions

Captions need their own Python 3.12 environment and about 6 GB for packages and speech models. The Quick and Best models need an NVIDIA graphics card. The Processor model does not: it takes about one to two minutes for one minute of sound.

```powershell
py -3.12 -m venv "$env:LOCALAPPDATA\clipline\runtime\caption-cuda\venv"
& "$env:LOCALAPPDATA\clipline\runtime\caption-cuda\venv\Scripts\python" -m pip install -r scripts/packaging/caption-runtime-pins.txt
python scripts/engine/setup_caption_runtime.py
```

The last command downloads the models, checks each file against its SHA-256 and turns on the **Captions** button at the next start.

### AI agents

An agent can do every step from a recording to finished clips with `clipline-agent`, on the command line or over MCP. See [docs/agent.md](docs/agent.md).

### The older app

The older five-step app still runs with `python desktop.py`.

## Where things are stored

- Windows: `%LOCALAPPDATA%\clipline\` (settings, Creator Library workspace, downloaded engines and models).
- Everything stays on your machine. Connecting Twitch and downloading models are the only network operations.

## Roadmap

- Installer and a tagged release.
- Linked speed, slip, slide and roll edits.
- Title styling from Creator Kits.
- A short demo video.

---

## deutschmark's other apps

<table>
<tr><td align="center" width="56"><img src=".github/apps/pathos.svg" width="44" alt=""></td><td><a href="https://yourpathos.app"><b>Pathos</b></a><br>Worker-side job search with source-linked roles, evidence-checked resumes, and application tracking.</td></tr>
<tr><td align="center" width="56"><img src=".github/apps/markskill.svg" width="44" alt=""></td><td><a href="https://github.com/koellmann/markskill"><b>Markskill</b></a><br>A product-engineering skill for AI agents: trace behavior to its owner, fix root causes, shape interfaces around real tasks, and verify claims with evidence.</td></tr>
<tr><td align="center" width="56"><img src=".github/apps/alert-alert.svg" width="39" alt=""></td><td><a href="https://github.com/koellmann/alert-alert"><b>Alert! Alert!</b></a><br>Turn a video URL or local file into a cropped, trimmed stream alert.</td></tr>
<tr><td align="center" width="56"><img src=".github/apps/auto-iphone-uploader.svg" width="39" alt=""></td><td><a href="https://github.com/koellmann/auto-iphone-uploader"><b>Auto iPhone Uploader</b></a><br>Write a video's title and captions once on your PC, then post it from the real apps on your iPhone. Early preview.</td></tr>
<tr><td align="center" width="56"><img src=".github/apps/streamer-online.png" width="44" alt=""></td><td><a href="https://streamer.deutschmark.online"><b>Streamer Online</b></a><br>Build OBS scenes and browser-source overlays with connected streamer tools.</td></tr>
<tr><td align="center" width="56"><img src=".github/apps/forgetmenot.png" width="32" alt=""></td><td><a href="https://github.com/koellmann/forgetmenot"><b>ForgetMeNot</b></a><br>A local-first Twitch bot that remembers regulars, callbacks, and stream lore.</td></tr>
</table>

<sub>All projects → <a href="https://github.com/koellmann">github.com/koellmann</a></sub>

## License

AGPL-3.0 — see [LICENSE](LICENSE). FilmCraft is MIT or Apache-2.0; the Clipline patch to it is distributed under AGPL-3.0 as part of this project.
