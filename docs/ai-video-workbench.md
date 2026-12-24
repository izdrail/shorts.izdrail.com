# AI Video workbench

Open `/video-generation` in a signed-in Studio. Use **Text to Video** for prompts or **Image to Video** to animate a still. Image inputs are JPG, PNG or WebP, up to 8 MB and 16 megapixels. Studio decodes and resizes the input, strips metadata, and sends a copy to its configured private LTX worker. It never fetches a URL supplied as an image. Portrait, landscape, and square use worker-advertised profiles. Image mode and extra aspects require the updated worker and are off by default.

**Improve Prompt** adds shot guidance without changing the original subject. With a private Ollama model configured, it can rewrite the shot; the page identifies whether the rewrite used that model or the built-in local guidance. Select a template to load a draft, review it, and then explicitly generate. Existing scene drafts still open in this workbench without generating, importing, or replacing anything. Completed videos play in Preview; save to the Media Library or explicitly attach to a prepared scene. Attachment keeps project narration and music; the imported clip is silent B-roll in the project.

**Ralph Loop** is a separate, real-job feature, not the fixture-only Ralph API. When enabled, **Preview First** runs the same export settings for one clip without starting a series. **Start Loop** waits for each clip to finish before it admits the next one. Interval is time after completion, is not a render deadline and does not reserve the GPU. Runs set to **Until stopped** stop within a 24-hour admission window. The scheduler stops on an individual render failure, accepts a Stop while work is running, and does not silently resume a series after a Studio restart. Stop is cooperative: it prevents further admissions, cancels any admitted clip, and waits for the worker to confirm. Existing projects, artifacts and library rows are not removed. Results appear under **My Creations**. Nothing posts to an external channel.

Local Piper voices only appear when the model and its config are already installed. A custom theme with narration or subtitles needs a short line. Narration that will not fit fails without clipping the words. The volume setting controls output audio; selected background music is a lower-volume bed from the existing Music library, with existing attribution metadata preserved when present. Subtitles are selectable in Studio and embedded as an MP4 subtitle track. 720p and 1080p are export upscales, not native LTX dimensions. Quality controls the MP4 encoder.

**Generation Queue** is the private LTX queue, separate from Studio's regular project queue. Active jobs take priority. The workbench shows the worker stage and measured progress when available; ETA is an estimate from at least three recent successful renders of the same profile and is hidden without evidence. Cancel and Retry are explicit; Retry creates a new ID with the original inputs. Retry of a failed loop output is a new run so its packaging options are reapplied. My Creations lists successful recent jobs from the worker; retained clips imported to the Media Library are accessible on the library page. Footer readings are blank/unavailable when the driver does not expose the sensor. Render fps is output frames divided by the last successful worker wall time, including startup and validation, not LLM tokens/second.

## Configuration and rollout

- Keep `VIDEO_GENERATION_URL`, token and optional Unix socket pointing at the existing private LTX service. The single Studio login still gates all routes. Old workers retain text-to-video and existing result playback. They do not report the new queue, poster or extended modes.
- Set worker `LTX_WORKBENCH_EXTENDED=1` **only after** qualifying image-to-video and extra aspect profiles on the actual pinned Comfy build and Intel XPU. Leaving it off retains the two vertical profiles. On the worker, an optional `LTX_DRM_DEVICE` path selects the exact card's readable sysfs directory for the fields actually supported by its driver.
- Studio `VIDEO_LOOP_ENABLED=false` by default. To enable, use one Studio worker for background scheduling and mount its existing `DATA_DIR` persistently. Finished loop MP4s and subtitle sidecars live under `DATA_DIR/ai-video-loops`; an additive SQLite table records runs and persisted clip intents. Do not delete the stored data on rollback. A separate loop worker lock prevents a second local scheduler from admitting jobs into the same loop. The process pauses the admission lane at restart and reconciles any active worker job before another run can start.
- Optional `VIDEO_WORKBENCH_OLLAMA_URL` is a private or loopback IP origin such as `http://127.0.0.1:11434`, plus `VIDEO_WORKBENCH_OLLAMA_MODEL` naming an already-staged model. No public hosts, redirects, remote fallbacks or model pulls. An AI-variation run saves a small set of model-written shots before admitting any GPU work, rotates through them and uses new seeds. The deterministic shot-variation options work without this configuration.
- Ship the UI with both feature switches off initially if the host owner has approved a Studio release but not a worker change. Before any later opt-in, check disk capacity on both sides, idle project and LTX queues, private status, exact worker image and model inventory, and an authenticated one-clip check. Stop all loop work and confirm the GPU queue is idle before a restart or rollback; keep both existing containers, configs and mounts. Disable the flags before returning the old serving target. An older Studio build preserves loop files but does not display their packaged variants in the old UI.

## API examples

Use the base URL for your Studio and a local, protected cookie jar from its authenticated session. These examples do not use the private LTX token. Mutation bodies are JSON unless noted. Generate a new 32-character hex request ID for each deliberate operation and reuse it only when retrying the same network request.

```sh
api="$SHORTS_URL/api/video-generation"
key=$(python -c 'import secrets; print(secrets.token_hex(16))')

curl -fsS --cookie shorts.cookies "$api/workbench"
curl -fsS --cookie shorts.cookies "$api/health"
curl -fsS --cookie shorts.cookies "$api/capabilities"
curl -fsS --cookie shorts.cookies "$api/models"
curl -fsS --cookie shorts.cookies "$api/telemetry"
curl -fsS --cookie shorts.cookies "$api/jobs?limit=20"
curl -fsS --cookie shorts.cookies --json '{"prompt":"A fox crosses a quiet clearing","style":"documentary","image":false}' "$api/improve"

curl -fsS --cookie shorts.cookies --json \
  "{\"request_id\":\"$key\",\"prompt\":\"A fox crosses a quiet clearing\",\"profile\":\"vertical-preview\",\"audio\":false}" "$api/jobs"

image_key=$(python -c 'import secrets; print(secrets.token_hex(16))')
curl -fsS --cookie shorts.cookies \
  --form-string "settings={\"request_id\":\"$image_key\",\"prompt\":\"The camera slowly moves closer\",\"profile\":\"vertical-preview\"}" \
  --form 'image=@still.jpg;type=image/jpeg' "$api/jobs/image"

# Assign job_id from the prior response.
curl -fsS --cookie shorts.cookies "$api/jobs/$job_id"
curl -fsS --cookie shorts.cookies "$api/jobs/$job_id/result?download=true" --output clip.mp4
curl -fsS --cookie shorts.cookies "$api/jobs/$job_id/poster" --output poster.jpg  # when has_poster is true
curl -fsS --cookie shorts.cookies "$api/jobs/$job_id/subtitles" --output subtitles.vtt  # loop clips with subtitles
curl -fsS --cookie shorts.cookies --json '{"title":"Quiet clearing"}' "$api/jobs/$job_id/import"
curl -fsS --cookie shorts.cookies "$api/project-scenes/$project_id"
curl -fsS --cookie shorts.cookies --json '{}' "$api/jobs/$job_id/cancel"  # queued or running only
retry_key=$(python -c 'import secrets; print(secrets.token_hex(16))')
curl -fsS --cookie shorts.cookies --json "{\"request_id\":\"$retry_key\"}" "$api/jobs/$job_id/retry"  # failed or cancelled only

loop_key=$(python -c 'import secrets; print(secrets.token_hex(16))')
curl -fsS --cookie shorts.cookies --json \
  "{\"request_id\":\"$loop_key\",\"theme\":\"adventure\",\"variation\":\"camera\",\"subtitles\":true,\"resolution\":\"720\"}" "$api/loops?preview=true"
# For a real series, use a different request ID and ?preview=false, with max_clips and interval as needed.
curl -fsS --cookie shorts.cookies "$api/loops/current"
curl -fsS --cookie shorts.cookies --json '{}' "$api/loops/$loop_key/stop"
```
