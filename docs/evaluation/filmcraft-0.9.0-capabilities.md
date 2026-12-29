# FilmCraft v0.9.0 Capability Audit (Source-Confirmed)

Source root audited: pinned `filmcraft-0.9.0` (`4a69a038d32761f604b3c7e4845b21fb40b3cbe4`) + `vendor/filmcraft/clipline-native-edits.patch`.  
Project format: UTF-8 JSON envelope (`schema_version = 15`, `crates/format/src/lib.rs:54-66`).

## 1. Rounded-Corner Facecam & Crop
- **Effect `"rounded_crop"`** (`crates/project/src/effect/vfx.rs:438-452`): `left`, `top`, `right`, `bottom` (0–100%), `radius` (px), `feather` (px), `border` (px), `border_color`. CPU-evaluated per layer (`crates/render/src/vfx/distort.rs:434-460`).
- **Bezier mask on intrinsic `"opacity"`** (`crates/project/src/mask.rs:88-91`, `MaskPath::rounded_rect`, `masks.add` command with `"cornerRadius"`). CPU-evaluated per layer (`crates/render/src/plan.rs:174, 185-187`).
- **Effect `"crop"`** (`crates/project/src/effect.rs:593-604`): `left`, `top`, `right`, `bottom`, `zoom`, `feather`. GPU-accelerated (`crates/render/src/gpufx.rs:224, 369-386`); no corner radius.

## 2. Blurred Dimmed Backdrop (Layer 1)
- **`"gaussian_blur"`** (`crates/project/src/effect.rs:475-483`): `blurriness` (0–3000), `dimensions` (`0`=H+V), `repeat_edge` (`true` avoids dark edge bleed). **GPU-accelerated** (`crates/render/src/gpufx.rs:217, 336-341`).
- **Intrinsic `"opacity"`** (`effect.rs:284-293`): `opacity` (0–100%) dims over black canvas. **GPU-accelerated**.
- **`"brightness_contrast"`** (`effect.rs:344-348`) and **`"lumetri"` basic correction** (`gpufx.rs:504-577`): also **GPU-accelerated**.

## 3. Text & Captions
- **`"graphic_text"`** (`crates/project/src/graphic.rs:57-136`, rendered in `crates/render/src/graphic_clip.rs:38-427`):
  - Full typography: `font`, `font_style` (`"Bold"` etc., bundled Inter + Windows system fonts), `size`, `align` (`0`=Left, `1`=Center, `2`=Right), `box_width`, `box_height`, `caps`, `leading`, `tracking`.
  - Fill & Strokes: `fill`, `fill_color` (`[f32;4]`), `stroke`, `stroke_color`, `stroke_width`, `stroke_type` (`0`=Outer), plus `stroke2_*`.
  - Rounded Pill Background: `background`, `background_color`, `background_opacity` (0–100%), `background_size` (padding px), `background_radius` (corner radius px).
  - Drop Shadow: `shadow`, `shadow_color`, `shadow_opacity`, `shadow_angle`, `shadow_distance`, `shadow_size`, `shadow_blur`.
  - Supports per-character style runs (`LayerExtra.runs`, `crates/project/src/graphic_design.rs:33-111`).
- **`CaptionStyle`** (`crates/project/src/caption.rs:76-96`, rendered in `crates/captions/src/burn.rs:108-202`):
  - Supports `font`, `size` (scaled by `h / 1080.0`), `color`, `background`, `background_color`, `align` (`Center`), `anchor` (`Middle`), `margin`, `line_spacing`, `outline`, `outline_color`.
  - Hardcodes `"SemiBold"` weight (`burn.rs:55`) and lacks drop shadow / rounded pill / karaoke runs (fine for clean bold white outlined center captions; optional word-highlight runs can use `graphic_text` if ever needed).

## 4. Color Correction (CC) & `.cube` LUTs
- **`"lumetri"`** (`crates/project/src/effect.rs:399-473`): full Basic Correction (`temperature`, `tint`, `exposure`, `contrast`, `highlights`, `shadows`, `whites`, `blacks`, `saturation`, `input_lut`), Creative (`look`, `look_lut`, `look_intensity`, `sharpen`, `vibrance`), Curves, Color Wheels, HSL Secondary, Vignette.
- **Basic Correction sliders are GPU-accelerated** (`crates/render/src/gpufx.rs:532`); LUTs/curves/wheels/HSL/sharpen fall that clip layer back to CPU.
- **Critical `.cube` LUT storage fact**: `Project.luts: Vec<ProjectLut>` (`crates/project/src/lib.rs:1239, 1324-1334`) embeds the full `.cube`/`.3dl` text inside `.fcproj` and `"lumetri"` references it via `"lib:<id>"` (`crates/render/src/luts.rs:102-113`). `creator_kit.rs` must copy `template.luts` into every instantiated Moment project so embedded Kit LUTs work immediately without external path fragility.

## 5. Audio Effects & Loudness
- 53 native audio effects (`crates/project/src/effect/audio.rs`, live DSP in `crates/render/src/audio_fx.rs`): `"highpass"`, `"parametric_eq"`, `"single_band_compressor"`, `"dynamics_rack"`, `"hard_limiter"`, `"deesser"`, `"speech_enhance"`, `"vocal_enhancer"`, `"amplify"`, `"volume"`.
- Native export-stage two-pass ITU-R BS.1770-4 loudness normalization: `ExportSettings.effects.loudness: LoudnessNormalization { enabled, target_lufs, true_peak_dbtp }` (`crates/export/src/settings.rs:429-441`).

## 6. Export Parameters (4K 59.94fps NVENC Parity)
- `ExportSettings` (`crates/export/src/lib.rs:307-409`) and NVENC (`crates/platform/src/nvenc/session.rs`) already support:
  - `frame_size: Some((2160, 3840))`
  - `frame_rate: Some(FrameRate { num: 60000, den: 1001 })` (exact rational VUI + NVENC)
  - `h264_profile: H264Profile::Main`
  - `bitrate_kbps: 50_000` (`Vbr1Pass`)
  - BT.709 H.264 VUI (`primaries=1, transfer=1, matrix=1`, limited range)
  - `audio.bitrate_kbps: 320`, `sample_rate: 48000`, `channels: 2` (AAC LC)
  - `gpu_rendering: Auto`, `hardware_encoding: Auto`, `burn_captions: true`
- **Action needed in Phase 3**: Add `clipline.h264.4k-master.v1` recipe in `crates/engine/src/export_snapshot.rs` (which currently hardcodes `20_000` kbps / `H264Profile::High` for `clipline.h264.gpu-auto.v1`).
