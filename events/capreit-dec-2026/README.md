# CAPREIT December 2026: event highlights and photo galleries

This toolkit makes four deliverables:
- a **1:30 Managers' Meeting highlight**;
- a **1:30 Holiday Celebration highlight**;
- a **cohesive photo gallery** for each event.

Each highlight comes in **16:9** and **9:16**, as an archival master, upload copies, and a DaVinci Resolve timeline.

Everything runs on the PC that has the original files. **Originals are never modified.** Outputs go into new folders inside each event folder:
- `Edits\` holds the videos;
- `Gallery\` holds the photos;
- `_analysis\` holds the footage logs.

| Tool | What it does |
|---|---|
| `check_setup.py` | Checks Python, the packages, ffmpeg, the fonts, the logo and the event folders. It says exactly what to fix. |
| `ingest.py` | Logs every clip and photo:<ul><li>inventory and a flag on compressed copies;</li><li>per-second scores for sharpness, camera shake, action (people moving), exposure, faces, smiles, blurred background (bokeh), colourfulness and loud moments;</li><li>`summary.md` lists the best shots for blurred backgrounds, colourful lighting, action and smiles, each with its steadiest second;</li><li>shots split at camera cuts, with an auto rating;</li><li>contact sheets at one frame per second;</li><li>photo burst groups;</li><li>optional speech transcripts.</li></ul> |
| `reference_style.py` | Measures the reference videos (cuts per minute, pacing curve, transitions, colour, music tempo, cuts on the beat) and writes target numbers. |
| `render_event.py` | Renders a highlight from an edit list (JSON), described in full below. |
| `motion.py` | The stabiliser, the optical-flow slow motion and the speed ramps (used by `render_event.py`). |
| `gallery.py` | Builds the gallery, described in full below. |

**What `render_event.py` does, per shot and for the whole edit:**
- **Stabilisation, on by default:** every handheld clip is measured and, if it shakes, put on a new, smooth camera path: still like a tripod where the crop allows, otherwise steady glides like a gimbal. This is the L1-optimal path method used by YouTube's stabiliser, with a crop of up to 15% that adapts to the shake. It is folded into the same single warp as the camera move, so the picture is resampled only once.
- **Camera moves:** push, pull and pan, steered by faces. An optional small push on the beat (`pulse`).
- **Vertical clips in 16:9:** shown sharp over a soft, blurred backdrop.
- **Fixes:** tone-maps iPhone HDR and denoises dark clips.
- **Colour:** per-shot exposure and white-balance match, then one subtle look per event. `punch` adds clarity, vibrance that spares skin, and stronger warm/cool colour contrast.
- **Speed:** slow motion and speed ramps (normal → slow → normal). Frames that fall between two real frames are built from optical flow, so even 24/30 fps clips slow down smoothly instead of stuttering. 60/120 fps clips are still the best source.
- **Transitions:** dissolve, dip, flash, plus three with motion on both sides of the cut: whip (a fast blurred pan), zoom (a punch-in) and blur.
- **Branding:** a small one-colour logo above the opening title, and a logo end card: navy, or the last shot blurred behind the logo.
- **Timing:** cuts snap to the music's beats.
- **Sound:** natural-sound soundbites with the music ducked underneath; mixed to −14 LUFS with true peak at or below −1 dBTP.
- **Checks and extras:** a QA report, plus an FCPXML timeline. The report also covers pacing per quarter, repeated moments (a hard check), look-alike shots, slow-motion share and how much shake was removed.

**What `gallery.py` does:**
- **Cull:** keeps the best frame of each burst and sets aside badly blurred shots, into a folder you can rescue them from.
- **Straighten:** corrects tilted phone shots using the vertical vanishing point.
- **Recompose:** trims only where it can't cut anyone out.
- **Match:** pulls every photo toward one shared colour and brightness target.
- **Clean up:** recovers shadows and highlights gently and removes colour noise.
- **Export:** full resolution, web copies, and review sheets.

## 1. One-time setup on Windows

1. Open **PowerShell** and run:
   ```powershell
   winget install Gyan.FFmpeg
   winget install Python.Python.3.12
   winget install Git.Git
   ```
   Close PowerShell and open it again, so the new commands are found.
2. Get the toolkit with a sparse clone. The repository also holds other large projects, and the sparse clone downloads only this folder, the fonts and the bundled music:
   ```powershell
   cd $HOME\Desktop\CAPREIT
   git clone --depth 1 --filter=blob:none --sparse -b claude/ekabo-video-editing-styles-wrs455 https://github.com/Praisemartin2/media-hub-connect toolkit
   cd toolkit
   git sparse-checkout set events/capreit-dec-2026 bday/assets/fonts gala/assets/music
   ```
3. Install the Python packages:
   ```powershell
   py -3.12 -m pip install pillow numpy scipy "opencv-python<5" librosa soundfile pillow-heif rawpy faster-whisper yt-dlp
   ```
4. Save the CAPREIT logo (the PNG with white lettering, made for dark backgrounds) as `Desktop\CAPREIT\capreit_logo.png`.
5. Check everything:
   ```powershell
   cd $HOME\Desktop\CAPREIT\toolkit\events\capreit-dec-2026
   py -3.12 check_setup.py "$HOME\Desktop\CAPREIT\MANAGERS MEETING 12.18.26" "$HOME\Desktop\CAPREIT\HOLIDAY CELEBRATION 2026" --logo "$HOME\Desktop\CAPREIT\capreit_logo.png"
   ```
   It should end with `READY`.

**Quality starts with the sources.**
- **Use originals only.** Copy them by USB cable, AirDrop, or iCloud for Windows with "Download and keep originals" turned on.
- **Avoid compressed copies.** WhatsApp, text-message, Messenger and email copies are compressed to roughly a tenth of the quality. `ingest.py` flags files that look like such copies; replace them before editing.

## 2. The workflow (with two check-ins with the user)

1. **Log both events.** Add `--whisper` to find soundbites in speeches.
   ```powershell
   py -3.12 ingest.py "$HOME\Desktop\CAPREIT\MANAGERS MEETING 12.18.26" --whisper
   py -3.12 ingest.py "$HOME\Desktop\CAPREIT\HOLIDAY CELEBRATION 2026" --whisper
   ```
   Read `_analysis\summary.md` and look at every contact sheet in `_analysis\sheets\`. Fill in the `tags`, `rating` and `note` columns of `shotlog.csv`.
   - Tags: decor, arrival, greeting, speaker, listening, reaction, laughter, applause, group, candid, dance, food, venue.
   - Never use a frame that shows sensitive information on a screen or document.
2. **References.** Downloading YouTube videos may go against YouTube's terms unless the owner allows it, so ask the user first. These copies are for analysis only: never reuse the footage, and delete it afterwards.
   - **If the user agrees:**
     ```powershell
     yt-dlp -f "bv*[height<=720]+ba/b" -o "$HOME\Desktop\CAPREIT\refs\%(id)s.%(ext)s" URL
     py -3.12 reference_style.py "$HOME\Desktop\CAPREIT\refs"
     ```
   - **Otherwise:** put 8–12 screenshots per video into `refs\<name>\` and run the same analysis (colour only).
3. **Check-in 1: shot list and story outline.** Before rendering anything, show the user:
   - the shot list per section;
   - the soundbite;
   - the opening and closing shots;
   - the music choice.

   Wait for their OK.
4. **Write the edit list** (see section 4). Then run a draft render:
   ```powershell
   py -3.12 render_event.py managers_meeting.edl.json --draft
   ```
   It runs in a few minutes at 540p. Review every check:
   - `Edits\_qa\*_qa.txt` must say `all checks passed`;
   - `*_shots.jpg` shows one frame per shot, in both formats;
   - pull frames at every section change and look at them.

   Fix and re-render. The cache only re-renders shots that changed.
5. **Final render:**
   ```powershell
   py -3.12 render_event.py managers_meeting.edl.json
   ```
   This makes 4K when most clips are 4K, otherwise 1080p. Force a resolution with `--res 1080` or `--res 4k`.
6. **Galleries:**
   ```powershell
   py -3.12 gallery.py "...\MANAGERS MEETING 12.18.26" --name "Managers Meeting 2026" --look neutral
   py -3.12 gallery.py "...\HOLIDAY CELEBRATION 2026" --name "Holiday Celebration 2026" --look warm
   ```
   Look at these in `Gallery\_review\`:
   - `faces_N.jpg`: check every face for closed eyes or mid-chew. Detectors are unreliable at this, so it's done by eye.
   - `set_aside.jpg`: what was left out.
   - `before_after_N.jpg`: original next to edited.
   - `check_these.jpg`, if present.

   To change the selection, re-run with `--drop IMG_1234,IMG_1250` or `--keep IMG_1301`.
7. **Check-in 2: deliver.** Send the user:
   - the masters and upload copies;
   - the contact sheets;
   - a short note on the choices made;
   - the music credit line.

   Then do a revision round.

## 3. Creative brief

**Shared principles for both edits:**
- **Restraint:** professional, modern and cinematic, with no excessive graphics. The only graphics are a small title with the logo at the open and a logo end card. The title text doesn't repeat the company name: the logo carries it.
- **Energy:** corporate, but lively. Vary every few shots: wide / close, people / detail, warm / cool light, still / moving. No two shots of the same moment, and no look-alike shots back to back.
- **Arc:** details first, then people, then energy.
- **Cutting:** cut on the beat and on action. Use match cuts on motion and shape.
- **Natural sound:** one or two moments, with the music ducked underneath.
- **Transitions:** mostly hard cuts on the beat. Use a whip, zoom or blur a few times at energy changes (about one every 15–20 s), and a dip or dissolve only at section changes.
- **Slow motion:** at emotional and action beats: laughs, hugs, cheers, a bowling ball's release and the strike reaction. Use speed ramps (`ramp_in`, `ramp_dip`) for energy. Prefer 60/120 fps clips; 24/30 fps clips may go down to 0.5x with optical flow. Check those frames for warping around fast hands, and use `"interp": "nearest"` or another clip if you see any.
- **Flattering:** everyone looks their best; no mid-chew, no eyes closed, no unflattering angles.

**Managers' Meeting:** purposeful and warm, with light, modern music (about 95–110 bpm) and the `neutral` look.

| Time | Section | What's on screen |
|---|---|---|
| 0:00–0:08 | Open | Venue and decor details: signage, badges, agenda, coffee, room set-up. Slow push-ins. Title fades in. |
| 0:08–0:22 | Arrivals | Handshakes, hugs, first smiles. |
| 0:22–0:52 | The work | Speakers and one soundbite, listening faces, nodding, note-taking, breakouts. |
| 0:52–1:12 | Energy | Laughter, applause, Q&A, team moments, beat-matched. |
| 1:12–1:24 | Closing | Group photo or team moment, slowing down. |
| 1:24–1:30 | End card | CAPREIT logo, event name and date. |

**Holiday Celebration:** joyful and cinematic, with uplifting music that builds (about 115–125 bpm) and the `warm` look.

| Time | Section | What's on screen |
|---|---|---|
| 0:00–0:10 | Open | Decor in ambient light: centrepieces, lights, table settings, signage. |
| 0:10–0:28 | Arrivals | Arrivals, outfits, hugs, cheers. |
| 0:28–0:48 | Program | Toast, award or speech soundbite, applause and reactions. |
| 0:48–1:12 | Party peak | Dancing, laughter, photo booth, food. Quicker cuts on the beat. |
| 1:12–1:24 | Emotional beat | Slow-motion hug or laugh, then the group shot. |
| 1:24–1:30 | End card | CAPREIT logo, event name and date. |

**Pacing:** measure it from `refs\_style\reference_style.md`. Typical values for an energetic corporate recap:
- an average shot of about 1.3–1.8 s in calm sections;
- about 0.6–1.0 s at the peak (on the beat or every second beat).

**Music:** royalty-free with a credit line.
- **Already bundled** in `gala\assets\music\` (Kevin MacLeod, incompetech.com, CC BY 4.0): Cool Vibes, Backed Vibes Clean, Lobby Time and Life of Riley suit the meeting; George Street Shuffle, Smooth Lovin and Bossa Antigua suit the celebration.
- **More tracks** are on incompetech.com (search by feel and tempo; it also has holiday arrangements). Confirm the licence on the track's page.
- **Measure the tempo:** `render_event.py` prints it.
- **Credit line:** `"Track Name" Kevin MacLeod (incompetech.com), licensed under Creative Commons: By Attribution 4.0, http://creativecommons.org/licenses/by/4.0/`

## 4. Edit list reference (`*.edl.json`)

See `examples\managers_meeting.example.edl.json`. Write paths with forward slashes (`C:/Users/...`). Keys starting with `_` are ignored, so use them for notes.

**Top level**

| Key | Meaning |
|---|---|
| `out` | Base name for the outputs. |
| `source_dir` | The event folder. Each shot's `src` is relative to it. |
| `output_dir` | Optional. Default: `<source_dir>\Edits`. |
| `duration` | Total length in seconds (90). The end card stretches or shrinks to hit it exactly. |
| `fit_duration` | Default `true`. Set `false` to use `endcard.dur` as given. |
| `look` | `neutral` (meeting) or `warm` (celebration). |
| `music` | Path to the track. |
| `music_start_s` | Where in the track the edit starts. |
| `music_fade_s` | Fade-out length at the end (default 3). |
| `logo` | Path to the logo PNG, for the opening title and the end card. |
| `brand_color` | End-card colour as RGB (default `[7, 26, 82]`, navy). |
| `title` | Opening title. See the next table. |
| `endcard` | `{"text", "sub", "dur", "style", "logo_style", "logo_size", "transition_in", "trans"}`. Text appears under the logo. `style`: `card` (navy, default) or `blur` (the last shot's final frame blurs and darkens behind the logo; joins with a cut). `logo_style`: `original` (default) or `white`. |
| `stabilize` | Default for every clip: `auto` (default: only clips that shake), `smooth`, `lock` (tripod-still when the crop allows) or `false`. |
| `stab_crop` | Most the stabiliser may crop, as a zoom factor (default `1.15` = 15%). |
| `punch` | 0–1 (default 0). Clarity, vibrance and colour contrast on top of the look. About 0.3–0.5 is lively but still natural. |
| `pulse_amount` | Size of the beat push for shots with `pulse: true` (default 0.02 = 2%). |

**Title fields**

| Field | Meaning |
|---|---|
| `text` | The title. |
| `sub` | Small subline, shown in spaced capitals. |
| `shot` | Index of the shot it sits on. |
| `at` | When it appears, in seconds into that shot. |
| `hold` | How long it stays. |
| `logo` | Default `true` when a `logo` is set: a small logo above the title. |
| `logo_style` | `white` (default: one colour, sits quietly on footage) or `original`. |
| `logo_size` | Scale of the opening logo (default 1.0). |

**Per shot**

| Key | Meaning |
|---|---|
| `src` | Clip or photo, relative to `source_dir`. |
| `in` | Source in-point in seconds (clips). |
| `dur` | Length on the timeline, before beat snapping. |
| `speed` | A number (`0.5` = half speed), a ramp preset (`ramp_in`: normal then slow; `ramp_out`: slow then normal; `ramp_dip`: normal, slow at the key moment, normal), or keypoints `[[0, 1.0], [0.4, 0.35], [1, 1.0]]` (position in the shot 0–1, speed). |
| `slow` | The slow speed the presets use (default 0.3 for 120 fps, 0.4 for 60 fps, 0.5 for 24/30 fps clips). |
| `interp` | `flow` (default: in-between frames from optical flow) or `nearest` (repeat the nearest real frame). |
| `move` / `move_v` | `push`, `pull`, `hold`, `pan_left`, `pan_right` or `none`. The `_v` version applies to the 9:16 version. |
| `zoom` | Move amount (default 0.06 for clips, 0.09 for photos). |
| `focus` / `focus_v` | `[x, y]` from 0 to 1: where the crop centres. Default: the detected faces. |
| `fit` / `fit_v` | `auto`, `fill` or `blurfill`. Auto uses `blurfill` for vertical clips in 16:9. |
| `transition_in` | `cut` (default), `dissolve`, `dip`, `flash`, `whip`, `zoom` or `blur`. |
| `trans` | Transition length in seconds (defaults: whip 0.3, flash 0.3, zoom 0.4, dissolve and blur 0.5, dip 0.6). |
| `pulse` | `true` (or an amount such as `0.03`): a quick small push on each music beat. For a few peak-energy shots. |
| `punch` | Per-shot override of the top-level `punch`. |
| `nat` | `true` plays this clip's own sound, with the music ducked. Ignored on slowed shots. |
| `nat_window` | `[a, b]` in source seconds: the exact soundbite range. |
| `nat_gain_db` | Natural-sound gain adjustment. |
| `end_track_s` | Pins this shot's end to that moment in the music track, for a big hit. |
| `nosnap` | `true` keeps `dur` exact, with no beat snapping. |
| `stabilize` | Overrides the top-level default: `auto`, `smooth`, `lock`, `false`. |
| `stab_crop` | Per-shot crop limit (see top level). |
| `denoise` | Clean up a dark, noisy clip. |
| `exposure` | EV adjustment, on top of the automatic match. |
| `temp` | Warmer (+) or cooler (−), about ±1. |
| `sat` | Saturation override. |
| `auto_correct` | `false` turns off the automatic exposure and white-balance match. |

**Outputs, in `Edits\`**
- `<out>_16x9_master.mp4` and `<out>_9x16_master.mp4`: archival masters.
- `upload\<out>_YouTube_LinkedIn.mp4` and `upload\<out>_Instagram_TikTok.mp4`.
- `<out>.fcpxml`: in DaVinci Resolve, File → Import → Timeline.
- `_qa\`: the report, shot sheet and waveform.
- `_work\`: a cache that is safe to delete.

## 5. If something goes wrong

| Message | Fix |
|---|---|
| `ffmpeg not found` | Close and reopen PowerShell after `winget install Gyan.FFmpeg`. |
| QA note `very shaky (used the full crop)` | The clip shakes more than a 15% crop can absorb. Pick its steadiest second (`steadiest_sec` in `shotlog.csv`), shorten it, or allow `"stab_crop": 1.2` on that shot. |
| Warping around hands or arms in slow motion | The clip moves too fast for its frame rate. Use a 60/120 fps clip, a milder `speed` (0.6–0.7) or `"interp": "nearest"`. |
| `HEIC photos found` | Run `py -3.12 -m pip install pillow-heif`. |
| `clip too short … will hold its last frame` | Choose an earlier `in`, a shorter `dur`, or a different clip. |
| QA says `frozen stretch` | A source clip froze or ended. Check that shot. |
| QA says `true peak above -1 dBTP` | Lower `nat_gain_db` on the loud soundbite. |
