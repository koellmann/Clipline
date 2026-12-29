# Clipline for AI agents

An agent can take a recording to finished clips without the Clipline window. The commands call the same services as the
app and use the same library, so a Moment made here shows in the app, and the other way round. Clipline never uploads
or publishes anything.

- Installed package: `clipline-agent.exe`, beside `Clipline.exe`.
- Source checkout: `python clipline_agent.py`.

Each command prints one JSON object (indented when you read it in a terminal). Long work runs as a job in its own process.
The command waits for the job and prints its progress as JSON lines on standard error; `--no-wait` returns the job id at once.

## All in one

```
clipline-agent status
clipline-agent make-clips "stream.mkv" --count 3 --folder "Clips"
```

The result has for each clip: the files, why it was chosen, the decisions (`start`, `end`, `title`, `hook`, ...) and two
separate reports:

- `quality` is about the files: length, size, sound level, black or frozen picture. It sets the state: `ready`,
  `needs a look` (the report names the fault) or `problem`.
- `content` is about the clip. `strong` is false and `notes` says why when the score is low, a sentence is cut, nobody
  speaks, the picture hardly moves, or the facecam box does not show a face. A clip can be `ready` and weak, so read both.

To change one decision and make only what follows from it again:

```
clipline-agent change-clip run-0a1b2c3d4e 2 --hook "i opened the wrong door" --cut 3.2-5.1
clipline-agent make-clips --run run-0a1b2c3d4e
```

## Step by step

| Command | What it does |
| --- | --- |
| `status` | What is installed and ready, and the next step for what is not |
| `import FILE` or `import --vod ID --start 1:02:00 --end 1:03:30` | Returns a source id. Only that part of the VOD is downloaded. A VOD must be from your own channel |
| `clips [--period month] [--with-vod]` | Your Twitch clips by views, with a link that plays the VOD from one minute before. No sign-in: save your channel once with `preferences --channel NAME` |
| `import --clip LINK --before 2:00 --after 1:00 [--preview]` | The clip with the footage around it. `--preview` is small and fast. If Twitch has deleted the VOD, you get only the clip |
| `vods [ID]` | VODs of your channel, or the stream markers of one VOD (markers need the Twitch connection) |
| `transcript SOURCE [--start] [--end] [--words]` | Timed words, English. Kept, so the second call is instant |
| `find-moments SOURCE --count 10 [--chat chat.json]` | Best parts with score, title, hook and reasons |
| `create-moment SOURCE --start 62.5 --end 95 --title "..."` | A Moment with its first saved edit. Up to 170 s |
| `create-kit SOURCE --name "..." --facecam x,y,w,h [--game x,y,w,h] [--layout reel]` | Saves a look. The newest kit for a picture size is the default |
| `preferences [--title-style reel] [--title-seconds 6.3] [--forget NAME]` | What the creator always wants: title look, formats, folder, export setting |
| `show-moment MOMENT` | Range, kept parts, titles, caption words with ids |
| `edit-moment MOMENT --cut 3.2-5.1 --trim-end 1 --hook "..." --captions --correct wrong=right` | All changes in one save |
| `captions MOMENT [--again]` | Makes the captions and puts them in every format |
| `export MOMENT... --folder DIR [--formats portrait] [--preset gpu]` | Landscape and portrait files |
| `check-export --moment MOMENT` | Checks the newest export: length, size, sound level, silence, black or frozen picture |
| `show-run RUN`, `change-clip RUN N ...` | Read and change a `make-clips` run |
| `library [--kind moments\|sources\|kits\|clips\|runs]` | What is there |
| `job state\|cancel\|resume ID`, `job list` | Jobs |
| `setup transcript`, `setup captions` | Downloads a missing part |

`clipline-agent COMMAND --help` shows every option. A source is a file path or a source id. Times are seconds, `m:ss` or
`h:mm:ss`. Cut times count from the start of the clip as it is at that moment, not from the recording.

## MCP

`clipline-agent mcp` serves the same commands as tools over standard input and output.

```
claude mcp add clipline -- "C:/path/to/Clipline/clipline-agent.exe" mcp
codex mcp add clipline -- "C:/path/to/Clipline/clipline-agent.exe" mcp
```

A tool waits 25 seconds for its job (`wait_seconds` changes this) and then returns the job id. Call `job` with that id and
`wait_seconds` until the state is `completed` or `failed`.

## Talk to it

With the MCP server connected, say what you want in your own words: "make a clip of the part where I jump out of the car,
with the title ... in two lines, and leave out the pause". When a wish is for every clip ("titles always stay six seconds"),
the agent saves it with `preferences`, or as a new kit with `create-kit`, and later clips start from it.

## Errors, cancel and resume

```json
{"error": {"code": "MOMENT_OPEN", "message": "This Moment is open in the editor, or it was not closed cleanly.",
           "next": "Save and close it in the app, then run the command again."}}
```

The exit code is 0 for success, 1 for a failed command and 2 for wrong options. `job cancel` stops a job and leaves the last
saved edit as it was. `job resume` runs the same command again and keeps the finished steps, also after a restart of the PC.
A render cannot continue in the middle: one that was stopped starts again from its beginning, and the job says so.
One heavy job runs at a time in a workspace; the others wait.

## Good to know

- An agent cannot change a Moment that is open in the editor, and the app cannot open one that a job edits at that time.
- A new layout, facecam position or Creator Kit makes a new Moment of the same range. The services set these when a Moment is made.
- The facecam is found by itself: a face that stays in one box while the picture changes. Without a face in the clip the
  layout has no facecam box, and the game picture is cut to 4:5 from the middle of the recording. `--facecam x,y,w,h` sets
  the position, `--facecam none` leaves the box out. The search uses the face detector of Windows, on this computer only.
- A clip from `find-moments` starts and ends at a sentence, or at a pause when no sentence fits `--min-seconds` and
  `--max-seconds`. `signals.edges` and the reasons say which. Your own times are never moved; the result says when they
  cut a sentence.
- An edit needs the FilmCraft editor. It runs with its window hidden.
- If the editor stopped before its last save reached the library, the next edit saves that version and stops with
  `EDIT_RECOVERED`. Read the Moment, then give only the changes that are still missing.
- Exports are set to about -14 LUFS, and `check-export` expects that level.
- `CLIPLINE_SOFTWARE_VIDEO=1` keeps the editor and the export off the graphics card. This is much slower.
- `--workspace DIR` uses another library. In a source checkout it needs its own `runtime-manifests` folder.
