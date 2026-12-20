# Shorts Editor

Open **Editor** from the Shorts header or go to `/editor`. Chat and Classic remain separate and still use their existing authoring and HyperFrames pipeline. The Editor is for independent, non-destructive timeline projects. Nothing here deploys an application or enables inference by itself.

## Create and finish an edit

1. Create a portrait, landscape or square project. Choose the sequence frame rate before importing, or change it in **Projects**. Existing positions and source offsets are rescaled to keep their times.
2. Import local video, image or audio with **Import**; search the shared bin or filter by class. Select an asset to inspect it, set source In/Out, build an optional browser-friendly proxy, or relink the selected timeline clip to another source. Assign bin folders from Media.
3. Drag assets to matching tracks or use **Add to timeline**. Use the trim handles, drag to move, or select Blade, Ripple, Roll, Slip or Slide. Roll and Slide require exactly adjoining clips and enough source handles. Clips may overlap; on the same track the later-starting clip renders above the earlier one. To cross-dissolve between clips, overlap them by the needed number of frames and add Dissolve to the incoming clip. A dissolve without overlap fades from the composited material below. Push also needs an overlapping prior clip on the same track.
4. Click or drag on the ruler to seek. Shift-click or Ctrl/Cmd-click adds a clip to the selection. Cut, Copy, Paste, Duplicate, and Undo/Redo are in **Edit**. Lock a track before fragile edits. Groups link clips at the same start for moves and share downstream ripple edits; a group is not a nested sequence. The playhead, timeline edges and markers participate in snapping. Hold Alt while dragging to bypass snapping.
5. Select a clip in **Effects** to edit its ordered stack, transitions and keyframes. Under **Titles**, add a title, lower third or caption, then set style and placement or import SRT. The Edit palette and keyframe UI operate on typed properties, not on arbitrary FFmpeg expressions. The Audio workspace has clip fades and effects, track gain, mute/solo, ducking, a master fader and measured playback peaks.
6. Select **Refresh preview** or press Space to build a program preview for changed edits. After rendering, it plays in real time with the composed soundtrack. The quality control selects Draft, Half or High; Fit/zoom and safe guides are monitor-only. Preferences can enable automatic refresh. Source playback is separate. The program preview explicitly marks when it is stale.
7. Save the edit or open **Projects** to inspect saved revisions and independent recovery snapshots. Saving checks the revision so a stale tab cannot overwrite another tab. Restore previews summaries and opens a new copy rather than overwriting the current edit. Download JSON exports the timeline document and its asset references, not the media files. If moved to another Shorts instance, import the originals and relink missing asset IDs.
8. **Export** uses the entire edit or its In/Out range. Choose a preset or set output dimensions, frame rate, container, compatible codecs and bitrates. The queue retains originals and completed outputs until removed from the Editor queue. Opt-in Auto attempts Intel QSV only if exposed to the app and falls back to software. Browser playback and exported compositions share the same filter compiler; proxy scale/bitrate can differ.

**Shortcuts:** Space play/pause; arrows step one frame; Shift + arrows step ten; I/O set range; B blade; V select; R ripple; N roll; Y slip; U slide; S split at playhead; M marker; Ctrl/Cmd + S save, Z undo, Shift + Z redo, C/X/V copy/cut/paste, D duplicate. Projects and typing fields keep their normal input behaviour. Dock separators resize by mouse or arrow keys. View can swap, hide or restore side docks and Settings stores compact toolbar and preview preferences.

## AI assets and classic projects

- Generators uses the already configured Shorts image service, default Piper narration voice and writing provider; local LTX video is shown only when the existing inference route is enabled. Generated image, video and audio become bin assets, not destructive edits. Generated scripts can be reviewed and sent to narration. Local Whisper can transcribe the selected source to editable cues; it transcribes the source audio rather than reconstructing a mixed program, up to the first 30 minutes. When configured, Edit suggestions send the goal and bounded structural timing/effect metadata to the configured writing provider, without media, filenames, title text or script content. Suggestions never change the project directly.
- Projects can **Open MP4** to bring a finished classic video in as one source, or **Convert storyboard** to make a separate edit with the prepared scene stills/clips, headline text, timed captions and existing local narration where available. Original project files are not changed. HyperFrames templates, effects, some media from old caches, and classic music/SFX cannot be recreated exactly by that conversion. Keep the original or open the finished MP4 for a pixel-preserving starting point.
- A new Short started by pasting a script into Chat (with sliding images or local LTX clips) opens **Edit** automatically after the original render succeeds. The generated scenes, title text, enabled captions, narration and available music bed become editable tracks. The Narration track gets a separate WAV file for each scene, split from the existing narration at the scene boundaries without generating new speech. Each clip can be moved, trimmed or replaced independently. In **Audio**, select a scene narration clip and choose **Edit & regenerate** to replace its voice in the same slot. The project uses the source Short’s voice, engine, language and speed. If the new line does not fit, shorten it or use a larger slot; the editor does not cut off words or shift nearby clips. **New narration** adds a new WAV at an empty playhead position, using the same voice settings (the Studio default for standalone edits). Save to keep those changes. Captions and the original Chat render are unchanged. The initial split applies to new editor imports; existing edits are not rewritten. Short B-roll loops to fill its scene. **Source Chat** links to the original, including its unchanged download, exact HyperFrames styling, transitions and sound effects. Reopening the source's editor resumes the same edit without overwriting saved changes. Failed or cancelled generation stays in Chat; old projects and the Classic workflow do not auto-open.


## Architecture

| Layer | Code | Contract |
| --- | --- | --- |
| Timeline UI and commands | `app/static/editor/{engine,app,views}.mjs` | Integer frame positions; source edits and overlap order, grouped tracks, bounded snapshots for undo/redo, viewport culling, keyboard and pointer operations |
| Validation and migrations | `app/services/editor/{model,migrate}.py` | Explicit `version` dispatch; bounded typed assets, clips, effect stacks, keyframes, markers and export options; classic-to-v1 conversion |
| Project storage | `app/services/editor/store.py` | SQLite WAL via the existing DB, checked revisions with transaction locking; 25 prior revisions and up to 12 tab recovery snapshots per project |
| Media | `app/services/editor/media.py` | Existing generated-media catalogue plus Editor uploads; original files, probed metadata, thumbnails, waveforms and optional h264 proxies; no user-selected file paths or network media fetches |
| Composition and export | `app/services/editor/render.py` | FFmpeg filters and Pillow text rasterisation with existing fonts. Video layer, audio mix, title/caption, transition and keyframe pipeline shared by preview and export. Job progress is based on timestamp; optional audio meters measure the track before ducking and master post mix |
| Auth/jobs/AI | `app/api/editor.py` | Same sign-in and JobManager. Renderer snapshots each submission; results use the submitting project and job ID. Long-running jobs include cancellation and restart recovery |

## Setup and API

Use the standard Shorts setup from the [README](../README.md). The existing Dockerfile supplies Chromium, FFmpeg and the bundled fonts; keep `DATA_DIR` mounted as usual. Editor media and exports live under `editor-media/` and `editor-renders/` inside that directory, with project metadata in `studio.db`. Back up these directories along with the shared library. No new service, frontend build step or model is required to edit without generation. JavaScript modules need a modern desktop browser.

Sign in to Short Studio first. With the session cookie in `$COOKIE_JAR`, all examples use `$SHORTS_URL` as the site's origin. Writes require `X-Shorts-Editor: 1` and reject cross-site requests.

```sh
curl -b "$COOKIE_JAR" "$SHORTS_URL/api/editor/capabilities"
curl -b "$COOKIE_JAR" "$SHORTS_URL/api/editor/projects"
curl -b "$COOKIE_JAR" -H 'X-Shorts-Editor: 1' -H 'Content-Type: application/json' \
  --data '{"title":"A Short edit","shape":"portrait","fps":30}' "$SHORTS_URL/api/editor/projects"
curl -b "$COOKIE_JAR" -H 'X-Shorts-Editor: 1' -F 'file=@clip.mp4' "$SHORTS_URL/api/editor/media"
curl -b "$COOKIE_JAR" "$SHORTS_URL/api/editor/media?kind=video&q=clip"
curl -b "$COOKIE_JAR" "$SHORTS_URL/api/editor/projects/$PROJECT_ID" > current-project.json
curl -b "$COOKIE_JAR" -X PUT -H 'X-Shorts-Editor: 1' -H 'Content-Type: application/json' \
  --data-binary @save-payload.json "$SHORTS_URL/api/editor/projects/$PROJECT_ID"
curl -b "$COOKIE_JAR" -H 'X-Shorts-Editor: 1' -H 'Content-Type: application/json' \
  --data-binary @export-payload.json "$SHORTS_URL/api/editor/projects/$PROJECT_ID/render"
curl -b "$COOKIE_JAR" "$SHORTS_URL/api/editor/projects/$PROJECT_ID/jobs"
curl -fb "$COOKIE_JAR" "$SHORTS_URL/api/editor/projects/$PROJECT_ID/jobs/$JOB_ID/result?download=true" -o export.mp4
```

- Save payload: `{ "revision": <last-read revision>, "client": "my_editor_tab", "document": <v1 document> }`. POST the same payload to `/projects/{pid}/autosave` for a recovery snapshot. GET `/projects/{pid}/snapshots` or `/snapshots/{recovery|revisions}/{key}` under that project for an older document. POST the document to `/projects/import` to restore as a new edit. `409` on save means the revision is stale. Re-read the latest document and inspect the difference before saving again.
- Render payload: `{ "document": <v1 document>, "preview": true, "quality": "half" }` for preview, or use `preview: false` and optional validated `options` for export. POST `/projects/{pid}/jobs/{jid}/cancel` with `{}` to cancel. GET `/result?meters=true` for program track peaks. DELETE `/projects/{pid}/jobs/{jid}` for a finished history item and its output. Classic queue clear ignores Editor jobs.
- GET `/media/{aid}` for metadata, `/file` (optionally `?proxy=true`), `/thumb` or `/waveform` under that asset. POST `/projects/{pid}/proxy/{aid}` with `{}`. POST `/subtitles/parse` with `{"srt": "...", "fps": 30}`; download from `/projects/{pid}/captions.srt` after save.
- GET `/legacy` for prepared and finished classic projects. POST `/legacy/{pid}` for a flattened render, or `/legacy/{pid}/storyboard` for editable conversion. POST `/from-script/{pid}` to open or create the linked edit of a completed Chat script Short. POST `/projects/{pid}/generate` with `{ "kind": "image", "text": "..." }`, or `voice`, `script`, `captions` (asset and optional frame offset), or `advice` (goal and document). Read the job result when done. Local LTX continues to use `/api/video-generation` with the same runtime configuration and profile validation.

## Tested scope and limitations

- This is a functional browser NLE, not feature-for-feature Kdenlive parity. There is currently one sequence per project, no nested timelines, no third-party or programmable transition plug-ins, no professional grading scopes, and no multi-cam tools. Built-in scopes include additive tracks, the fixed effect catalogue and safe transform ranges. Stabilisation is FFmpeg Deshake, not a tracked multi-pass stabiliser. Equaliser is a fixed broad mid-band gain, not an unlimited parametric EQ. Audio and visual transform channels, plus five colour channels, can be keyframed; not every effect parameter is animatable.
- Changed playback needs a new proxy encode before it can reflect the edit. Do not interpret it as immediate GPU timeline compositing. High preview is capped at maximum dimension 1920 and not the final export. Codec choice depends on installed FFmpeg encoders. Intel hardware, LTX, Whisper and other inference need their own working services/models; the local browser smoke uses file fixtures without contacting production or inference.
- Guardrails: 64 tracks, 640 clips, 40 keys per property, 212 sources in one encode and a two-hour render timeout. Reverse allows up to 20 seconds of source per clip. Imports use the existing `MAX_UPLOAD_MB` config (default 50 MiB). The FFmpeg graph is CPU-bound for large layered edits; use smaller proxies and split/consolidate exceptionally large edits. Plain-FPS formats, not timecode drop-frame, are supported.
- Currently there is no per-bin delete action or packaged project containing media. Removing an export removes just its result and queue row. Original shared-library assets removed separately become offline in the editor and can be relinked.

## Verification commands

```sh
python -m pytest -q tests/test_editor.py tests/test_auth.py tests/test_queue.py tests/test_video_generation_integration.py
node --test tests/editor_engine.test.mjs
# Optional isolated full Chromium flow (requires Playwright and a system Chrome/Chromium):
PYTHONPATH=. python scripts/editor_browser_smoke.py --chrome /usr/bin/google-chrome-stable --out /tmp/shorts-editor-proof
```

The FFmpeg tests inspect rendered pixels through a dissolve, a visible title and caption, verify playback-proxy parity at a checked pixel, read measured track peaks, inspect audio fade levels and verify H.264/AAC and VP9/Opus outputs, durations and range handling. The Chromium run uses an isolated SQLite store and uploads local fixture video, still and audio before editing, saving, reloading, playing and exporting. Run the Docker build separately in a cleared build window; no container or production run happens during the browser smoke.
