# Premiere Pro Replacement Parity — Acceptance Receipt

This receipt records the verified build, runtime, test, and live 4K NVENC render evidence for the `feat/premiere-replacement` worktree (branched from `origin/main` `faa87ad`).

## 1. Source & Native Toolchain Identity

- **Worktree**: `clipline-premiere` (branch `feat/premiere-replacement`)
- **Upstream FilmCraft archive**: `filmcraft-0.9.0.zip` (SHA256 `851a166241377875964251523594bb85c14171c740aa0d32b476ddeeb78d27e3`, commit `4a69a038d32761f604b3c7e4845b21fb40b3cbe4`)
- **Pinned patch (`vendor/filmcraft/clipline-native-edits.patch`)**: SHA256 `078eed1eec8f2e352705bd46af0c7c9e6f5381e5c8c12a07360cb79ec36b78c0` (35 patched files)
- **Pin file (`vendor/filmcraft/pin.json`)**: SHA256 `24bd9980108bc7d21fa81baa7584e8db7941958522faa6d1cbddf5f8def30872`
- **Clean reconstruction check (`scripts/engine/prepare_filmcraft.py`)**: `"status": "prepared"` (verified exact SHA256 match on archive, patch, and all 35 patched files)
- **Native Windows build toolchain**: Isolated Rust `1.95.0-x86_64-pc-windows-gnullvm` + `llvm-mingw-20261202-ucrt-x86_64` + Microsoft DirectXShaderCompiler (`dxcompiler.dll`, `dxil.dll`) under `%LOCALAPPDATA%\clipline\build-toolchain\`

## 2. Installed Local Runtime & SHA256-Pinned Manifests

Generated via `python scripts/engine/build_local_runtime.py`:

- **Binaries (`%LOCALAPPDATA%\clipline\runtime\filmcraft\bin\`)**:
  - `filmcraft.exe` — SHA256 `c9fa212618b62c63d73b8efa7f8dd24df5e1ee8469056d183e958247c6011fa7` (`--help` exits `0`)
  - `clipline-creator-kit.exe` — SHA256 `55a25bd04352e6f5f4968ef6f67cdf5fcdf59e770c788ebab4a5b5220ebf4642`
  - `clipline-export-snapshot.exe` — SHA256 `1eec9860f37575500b8c2494f3740c2487a106ba5ebb7bf888bfe5bd47e4d025`
  - Runtime DLLs: `libunwind.dll`, `dxcompiler.dll` (`518cca724267f5d89e1ab5610b70cdcb29311ed65bb9f20ce956f451e7245238`), `dxil.dll` (`5f85c590a2580c261c8969d1667b8ffeb9bd4bb4e983e067ec880ae4e7039b85`)
- **Workspace manifests (`%LOCALAPPDATA%\clipline\creator\runtime-manifests\`)**:
  - `editor.json`, `export.json` (default recipe `clipline.h264.4k-master.v1`, `native_source_pin_sha256` matches `vendor/filmcraft/pin.json`), `intake.json` (clean staged `intake-closure`)
  - `caption-01-cuda-large-v3.json` (`Best (Whisper Large-v3 CUDA)`, schema 3, `faster-whisper.hotwords.v1`, viral `maxWords: 4`, `line:52% align:center`)
  - `caption-02-cuda-small-en.json` (`Quick (Whisper Small.en CUDA)`, schema 3, `faster-whisper.hotwords.v1`, viral `maxWords: 4`, `line:52% align:center`)
- **Turnkey desktop startup smoke check (`creator_desktop.main([])`, `QT_QPA_PLATFORM=offscreen`)**:
  - Exit `0`, auto-loaded all 5 pinned manifests (`editor`, `export`, `intake`, and both CUDA caption profiles), opened `CreatorLibraryWindow ('Clipline · Creator Library')` with `editor_binding`, `creative_binding`, `intake_binding`, and `controller._captions` (`['Best (Whisper Large-v3 CUDA)', 'Quick (Whisper Small.en CUDA)']`) active.

## 2b. Live Local CUDA WhisperX Transcription & Forced Alignment (Test-Confirmed)

Provisioned via `python scripts/engine/setup_caption_runtime.py` using an isolated Python `3.12.10` venv (`%LOCALAPPDATA%\clipline\runtime\caption-cuda\venv`) with `torch==2.8.0`, `torchaudio==2.8.0`, `whisperx==3.8.6`, `faster-whisper==1.2.1`, `ctranslate2==4.8.3`, `nltk==3.10.3`, pinned `nvidia-cublas-cu12==12.9.2.10`, pinned `nvidia-cudnn-cu12==9.29.0.40`, cached `wav2vec2_fairseq_base_ls960_asr_ls960.pth`, cached NLTK `punkt_tab`, and a staged immutable `caption_worker` closure.

Executed end-to-end (`CaptionRuntime.verify()` -> `CaptionAudioPreparer.prepare()` -> offline `CaptionClient.run()` with `deny_network()`) on the first 10 seconds of the first Premiere reference export on NVIDIA GeForce RTX 4070 Ti SUPER (16 GB):

| Profile | Device / Compute | Model Load | ASR Inference (10s clip) | Aligned Words | Sample Output |
| --- | --- | --- | --- | --- | --- |
| `Best (Whisper Large-v3 CUDA)` (`clipline-best-cuda-large-v3-v1`) | `cuda` / `float16` (0 CPU fallback) | `4.29s` | `0.76s` | `12 / 12` | `"I need to see, I need to see, I need to see!"` |
| `Quick (Whisper Small.en CUDA)` (`clipline-quick-cuda-small-en-v1`) | `cuda` / `float16` (0 CPU fallback) | `0.70s` | `0.38s` | `1 / 1` | `"Mm-hmm"` |

## 3. Live 4K `2160x3840` @ `59.94 fps` NVENC Export Parity (Render-Observed)

Executed `scripts/evaluation/verify_premiere_parity.py` end-to-end (`clipline-creator-kit init-signature` -> `capture` -> `instantiate` -> `clipline-export-snapshot` with `clipline.h264.4k-master.v1`) against both signature layout modes, matching the reference exports (one per layout):

| Metric | Premiere Reference (one export per layout) | Clipline 4K Square `1:1` (`export_4k_square.mp4`) | Clipline 4K Tall `4:5` (`export_4k_tall.mp4`) |
| --- | --- | --- | --- |
| Resolution | `2160x3840` | `2160x3840` | `2160x3840` |
| Frame rate | `60000/1001` (`59.94 fps`) | `60000/1001` (`59.94 fps`) | `60000/1001` (`59.94 fps`) |
| Video codec / profile | `h264` Main, `yuv420p`, `bt709` | `h264` Main, `yuv420p`, `bt709` | `h264` Main, `yuv420p`, `bt709` |
| Video bitrate | `~50 Mbps` | `51.74 Mbps` | `50.37 Mbps` |
| Audio | `aac` LC `48000 Hz` stereo `~317 kbps` | `aac` LC `48000 Hz` stereo `320 kbps` | `aac` LC `48000 Hz` stereo `320 kbps` |
| GPU compositing | — | `119/119` GPU frames, `0` fallbacks | `119/119` GPU frames, `0` fallbacks |
| Hardware encoder | — | `119` NVENC frames, `0` declined | `119` NVENC frames, `0` declined |
| Wall time (2s 4K60) | — | `16.12s` | `12.49s` |
| Visual frame check | Blurred backdrop + `50.5%` rounded top facecam + `1:1` or `4:5` gameplay | Verified visually on `preview_4k_square.png` | Verified visually on `preview_4k_tall.png` |

## 4. Automated Test Evidence

### Python Suite (Test-Confirmed)
Command: `python -m pytest -p no:xonsh tests/test_runtime_manifests.py tests/test_vod_and_obs_intake.py tests/test_caption_audition.py tests/test_premiere_parity_unit.py tests/test_export_recipes.py tests/test_workspace_exports.py tests/test_workspace_creative.py tests/test_workspace_editor.py tests/test_workspace_captions.py tests/test_caption_runtime.py tests/test_caption_repair.py tests/test_creator_library.py tests/test_creator_kit_setup.py tests/test_twitch_api.py tests/test_twitch_auth.py tests/test_twitch_intake_client.py`
- **Result**: `203 passed, 16 subtests passed` in `12.01s`.
- Includes real FFmpeg multi-track OBS `.mkv` slicing verified to exact zero-origin (`start_time == 0`) with all audio tracks preserved.

### Rust Native Engine Suite (`1.95.0-x86_64-pc-windows-gnullvm`, Release, Locked)
Command: `cargo +1.95.0-x86_64-pc-windows-gnullvm test --release --locked -p filmcraft-engine --test clipline_caption_inventory --test clipline_caption_projection --test clipline_creative_titles --test clipline_export_snapshot --test clipline_managed_exit`
- **Result**: `58 passed, 0 failed`:
  - `clipline_caption_inventory`: `3 passed`
  - `clipline_caption_projection`: `21 passed`
  - `clipline_creative_titles`: `6 passed`
  - `clipline_export_snapshot`: `7 passed`
  - `clipline_managed_exit`: `21 passed`

## 5. Pre-Existing Issues & Open Follow-Ups (Honest Disclosure)

- **Not yet implemented in this worktree (follow-up items from Phase 6)**:
  1. Expanded linked-edit timeline commands in `crates/engine/src/linked_edits.rs` beyond linked split/trim/delete and `clipline.addFacecamPunch` (specifically linked `move`, `ripple`, `reorder`, `speed`, and linked dissolve/zoom transitions). Complex timeline rearrangements can still be performed directly inside native `filmcraft.exe`.
  2. Live-account Twitch OAuth (`user:read:broadcast`) and remote VOD download against a real Twitch account require interactive browser sign-in and were verified via unit/contract tests rather than live Twitch credentials.
- **Pre-existing stale tests on `origin/main` (untouched by this branch)**:
  - `tests/test_packaged_probe_interpreter.py::test_runtime_entrypoint_passes...` references removed module `native.ui.workspace_transitions`.
  - 4 tests in `tests/test_workspace_intake_ui.py` use outdated `SimpleNamespace` mocks (`editor_state` missing `.state`, fake `controller` missing `**kwargs`).
