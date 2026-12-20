# Offline LTX-2.3 video in Shorts

## What this review adds

The existing Shorts workflow is unchanged by default. Set `VIDEO_GENERATION_URL` and `VIDEO_GENERATION_TOKEN` to show **AI Video** in the existing signed-in Studio. The private inference service runs ComfyUI on Intel XPU, one job at a time. The Studio does not send prompts to a public service or expose the inference token to the browser.

Both text-to-video profiles are 9:16, 288×512 at 24 fps with eight distilled steps and an optional fixed seed. `vertical-preview` gives 49 native frames (2.04 seconds); `vertical-10s` generates 241 native frames in a single run and trims the last frame to deliver 240 frames (10.00 seconds). The final trim is local media encoding, not CPU model inference. Audio on outputs the native model audio as AAC. Audio off omits audio decode and muxing, not joint denoising. Downloads retain native audio; when used as B-roll in a prepared Shorts media scene, the clip loops or trims to fit and is muted to retain the existing narration/music track. Image-to-video, negative prompts, higher resolutions and alternate step counts are not advertised as supported. Those require separate hardware verification.

## B70 prototype evidence, 20 December 2026

- Intel Arc Pro B70, PyTorch 2.14 XPU; no CUDA/HIP runtime and no container network. Exact 2.3 distilled v1.1 Q4 checkpoint and quantised Gemma 3 12B.
- Real H.264 MP4: 288×512, 49 frames at 24 fps, 2.041667 seconds, with non-silent stereo 48 kHz AAC. XPU tracing covered Gemma, the joint transformer, video/audio decoders and vocoder.
- 170.64 seconds cold end-to-end inference (~0.29 generated frames/sec), eight denoise steps in about 37 seconds. Peak candidate DRM residency 18,224 MiB; minimum sampled global free VRAM 4.70 GiB. These figures are observations from one run of the short profile, not advertised throughput.
- The follow-up 10-second native run generated 241 real frames and non-silent stereo 48 kHz audio in 199.71 seconds of cold graph time, including 71 seconds for eight denoise steps. The isolated wrapper recorded 216 seconds through output verification, and at least 4.90 GiB global free VRAM in its samples. The delivery trim verified exactly 240 frames and 10.000 seconds.
- Both smoke containers were removed and existing services were not stopped, restarted or repointed. The current wrapper, settings and UI still require a separately approved end-to-end, no-egress acceptance check before serving production.

## Connected setup, once per installation

1. Work in `inference/ltx23`. Choose a persistent model directory on a volume with at least 45 GiB free before model provisioning, plus space for the Intel container image on the Docker filesystem (allow at least another 20 GiB). Download/fetch only during installation, never while running a job. To reuse a previously staged directory, run the same check with `--verify-only`.

   ```sh
   python3 provision.py /absolute/model/volume
   python3 provision.py /absolute/model/volume --verify-only
   ```

   `assets.json` pins repositories, exact commits, byte counts and SHA-256 for the six selected files. Reference checkpoints, including both official full weights and the official spatial upscaler, are listed but not fetched by the default setup. Do not put weights into Git or a published image. LTX checkpoints, derivatives and companions are under LTX-2 Community License terms; Gemma weights have separate Gemma terms. See [LTX terms](https://github.com/Lightricks/LTX-2/blob/main/LICENSE-2) and [Gemma terms](https://gemma.ai/resources/terms/).

2. Verify the B70's PCI vendor/device ID (`8086:e223`) and resolve the corresponding render/card nodes by the host's `/dev/dri/by-path`. Make those two nodes available only to the inference container. Build the pinned Intel image with `docker build -t shorts-ltx23:local .`. The Dockerfile adds application files, not another model download or runtime dependency. Use the standalone `compose.example.yml` as an optional private-network example; it does not alter an existing Shorts project or publish ports. The single process uses a state volume for SQLite jobs and generated MP4s. Put a 32+ character shared `LTX_TOKEN` in the service environment, and set the same `VIDEO_GENERATION_TOKEN` plus `VIDEO_GENERATION_URL=http://ltx:8094` in the isolated Shorts environment. Keep the network internal, deny internet egress and never publish the port; do not attach this to a public proxy. Short workers must not share an unapproved GPU budget.

3. The service starts without loading weights. Each job gets its own loopback-only Comfy subprocess. It refuses CPU/NVIDIA fallback, requires at least 18 GiB current B70 headroom, caps the XPU allocator at up to 16 GiB, and checks a 4 GiB floor at model-stage boundaries. The admission number is a conservative starting gate, not a promise that a particular workload fits. The prototype independently sampled device-wide DRM/Level Zero headroom externally; use equivalent admission and resource monitoring when operating a shared card. Failed jobs don't retry automatically; cancellation cleans up only the individual Comfy process. Running jobs interrupted by a service restart become failed rather than launching again; queued and finished jobs remain in SQLite. Back up and scope/prune the state volume as operator work.

## Private worker API

Examples run inside the private network after setup. `LTX_TOKEN` stays in the server environment. Browser routes live under `/api/video-generation` and use the existing Studio login instead.

```sh
BASE=http://ltx:8094
curl -H "Authorization: Bearer $LTX_TOKEN" "$BASE/health"
curl -H "Authorization: Bearer $LTX_TOKEN" "$BASE/capabilities"
curl -H "Authorization: Bearer $LTX_TOKEN" "$BASE/models"
curl -H "Authorization: Bearer $LTX_TOKEN" -H 'Content-Type: application/json' \
  --data '{"prompt":"A yellow rubber duck bobbing on water with a soft splash","profile":"vertical-10s","seed":42,"audio":true}' "$BASE/jobs"
# Set JOB to the id returned by the previous request.
curl -H "Authorization: Bearer $LTX_TOKEN" "$BASE/jobs/$JOB"
curl -H "Authorization: Bearer $LTX_TOKEN" "$BASE/jobs/$JOB/result" -o clip.mp4
curl -X POST -H "Authorization: Bearer $LTX_TOKEN" "$BASE/jobs/$JOB/cancel"
```

For a safe retry of submission, send a unique 32-character lowercase hex `Idempotency-Key`; reuse it only for the identical request. Shorts sends one automatically. A finished clip can be previewed or downloaded without adding it to a project. **Save to Shorts** imports it into the existing media library, with optional selection of a prepared scene; render the existing project to update its export.

## Validation before enabling production

1. Test the built container without GPU and verify no CUDA packages or online attempts. Make a missing weight return an explicit health error without following any link or downloading anything.
2. Turn off internet egress. Validate create/status/cancel/result and retry behavior with the exact built worker and isolated Shorts. Confirm one job executes and any second waits. Exercise timeout and restart and verify cached weights are reused.
3. Run one real offline GPU job with the admitted headroom and inspect metrics and video/audio. Verify the preview and download in Shorts, save into a prepared project scene, check the result still moves in the rendered export, and verify the existing image workflow and image-only bulk cleanup are unchanged.
4. Rehearse any overlapping app changes against the exact serving tree before merge. This review does not authorise a merge, public route, deployment or production configuration change.
