# FilmCraft 0.9.0 → 0.21.1

Clipline pins FilmCraft v0.21.1 (`b2853f13f27f3bafdaf96666f9c5f121bf98f7df`). The upgrade covers 2,404 upstream commits. `vendor/filmcraft/pin.json` holds the archive hash, the patch hash and the hash of each changed or added file.

## Contracts that changed

| Upstream change | Effect on Clipline | What Clipline does |
| --- | --- | --- |
| The control port needs a session token (0.13) | Every request without `token` is refused | `NativeSession` makes a new 256-bit token for each launch, passes it in `FILMCRAFT_CONTROL_TOKEN`, and every bridge sends it |
| The port opens before the interface is ready and answers "still starting" | The first request could fail a launch | The bridge raises `EditorStarting` and the launch waits until its readiness deadline |
| `CommandSpec` names its target keys (0.19) | The patch did not compile | `project.saveSnapshot` declares none |
| `timeline.delete` is a new command | It could edit one composition of a linked Moment | It calls `edit.clear` or `edit.rippleDelete`, and both edit all linked compositions |
| Ripple delete also removes the captions under the deleted clips | Accepted captions could not be rebuilt after a linked ripple delete | Regeneration accepts captions that the delete removed |
| Crash recovery confirms its new journal inside the recovery command | The patch delays autosave until a command ends, so recovery reported an error | Recovery writes its journal at once |
| `FrameRenderer` reports its capabilities and can return RGBA8 frames | The export helper did not compile | The helper forwards both, so it also gets the faster NVENC path |
| Project schema 15 → 19, media stored as a relative path with an absolute fallback | Older projects are migrated when opened | No Clipline change. A project saved by 0.21.1 does not open in 0.9.0 |
| The editor looks for a new upstream release at start and offers to install it | It would replace the patched editor | The patch turns the updater off when Clipline opens the editor |
| Codecs come from `craft-libs` Git dependencies | The first build downloads more source | `Cargo.lock` pins each revision, and the build uses `--locked` |

The replies that Clipline reads from the control port only gained fields.

## What Clipline gets

Available in the editor with no Clipline change:

- NVENC export of GPU-rendered SDR video that upstream measured at 1.6 times the earlier speed.
- Maintain Audio Pitch in Speed/Duration.
- `colr` tags on SDR exports, so players show the intended colours.
- Media lookup next to a copied project file (0.21.1). Creator Kit templates are copied project files.
- A child-process graphics test at start, so a hanging driver is reported and does not block the editor.
- Strikethrough text, a hex colour field, and one text change applied to all selected text clips.
- Fixes for crashes and malformed media in the decoders.

Not used in the linked Moment workflow:

- Speed, slip, slide, roll, lift and extract stay refused on linked sequences. Razor, trim, move, delete, ripple delete and linked transitions keep the compositions equal. A partial version of the others would let landscape and portrait drift apart.
- Upstream Scene Edit Detection and Remix edit one sequence, so they have the same limit.
- Upstream text-to-speech, the web build, and AAF, OMF and FCPXML exchange are outside the clip workflow.

## Defects this upgrade exposed in Clipline

- The default 4K recipe could not export. The helper always reported the `gpu-auto` recipe, and Clipline refused the mismatch. Clipline now passes the recipe id to the helper.
- Captions could not be applied to a generated Creator Kit. The kit builder gives the caption track the same id in each of the three sequences, and caption acceptance refused equal ids. Acceptance now identifies a track by its sequence and id.
- A launch that failed left the Moment locked with no way to open it again. An abandoned launch is now released when its owner is gone and no edit exists outside the library. If an edit does exist, the lock stays and the message names the retained file.
- A caption job or an export that ended with its process kept the workspace's render slot, so no later caption job or export could start. Any such claim is now released when its exact owner process has ended.
- A captioned Moment of about a minute could not close or open again, because the exit receipt was limited to 256 KiB and holds every caption word. The bound is now 17 MiB, which covers the 180-second caption limit many times over.
- Short captions broke in the middle of phrases and left single words alone for a few frames. Phrases now split at pauses and sentence ends, and each phrase is divided evenly.
- Readiness calls had half a second to answer, which an editor that draws without a graphics card cannot do. They now have five seconds inside the same total limit.
- The README did not mention the DirectX shader compiler that Clipline's export is tested with. The install script now warns when it is missing.
- A virus scanner that held a new launch file for a moment stopped the launch. The read is now repeated until the readiness deadline.
