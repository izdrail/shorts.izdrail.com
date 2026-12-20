# LTX-2.3 native BF16 qualification on Intel Arc Pro B70

Status, 20 December 2026: the live Shorts engine is unchanged. It uses the validated LTX-2.3 distilled v1.1 Q4 weight storage with BF16 compute. This document and the lab graph cover a separate **non-quantized candidate**, not a new production default. Nothing in this draft changes a serving image, entrypoint, API, profile, config or installer. The candidate has not generated a clip. Do not market the candidate profiles as available until the real-model gates below pass. A later two-second production Q4 fixture reproduced an Intel Xe `-EBUSY` fault at transformer load and was cancelled without a clip. Treat driver recovery as a separate prerequisite, not as evidence against or for the native candidate.

## Assessment and first decision

| Finding | Evidence and consequence |
| --- | --- |
| Native XPU works with the pinned Intel runtime | PyTorch 2.14.0+xpu, one B70, no CUDA/HIP. The production lane already ran Gemma, transformer blocks, audio/video VAE and vocoder on XPU. A model-free BF16 SDPA/Inductor probe also ran on the B70. |
| The reference implementation isn't a validated streaming XPU backend | The inspected Lightricks `c3a7efb` source chooses CUDA, MPS, then CPU by default. An explicit XPU device is necessary but not sufficient: its streaming transport factory has CUDA/MPS/CPU cases and rejects XPU. The pinned Comfy `989d93d` runtime contains an XPU selection path, model-memory placement and XPU stream support. Use its built-in safetensors loaders as the first BF16 candidate without the GGUF plugin. Don't install CUDA accelerators and don't use the reference CLI's automatic device selection. |
| Full simultaneous residency is impossible | The pinned official safetensors header lists 42,000,547,328 BF16 transformer bytes plus 18,923,520 FP32 transformer bytes. That's 39.13 GiB for the transformer alone; B70 reports 31.89 GiB device memory, before activations, text encoder, video/audio VAE or other clients. Gemma's monolithic BF16 file is 22.70 GiB including packing/projector/tokenizer. A loader that simply moves the whole transformer to XPU after encoding won't fit. |
| Use partial weight residency, not CPU model compute | Start with eager XPU SDPA. Stage BF16 Gemma, send prompt embeddings to the XPU denoiser and free unused components. Keep the largest validated set of transformer blocks resident that meets the device and host memory gates; transfer the rest at block boundaries and run their operators on XPU. Page model weights, not inference. Start with synchronous transfers, then try one XPU offload stream against the same shapes/seeds if the pinned runtime actually supports it. Keep audio/video decode sequential or bounded and confirm vocoder dtype with an XPU hook. Weight-placement, host transfers and decoder tiling are still unmeasured for full BF16. |
| Exact 720×1280 is an export target, not a latent grid | The pinned single-stage graph requires both axes multiples of 32 and frames `8n+1`; 720 is not divisible by 32. Generate **736×1280 in portrait**, trim eight pixels off each horizontal edge; no landscape crop. At 24 FPS, 5/10 seconds request 120/240 frames, generate 121/241, then trim one. 576×1024 is the next lower exact native 9:16 grid, not yet a verified safe cap. |
| Optional 1080p isn't a direct 720→1080 latent upscale | The upstream compatible v1.1 latent upscaler is x2, not x1.5; 736×1280 would become 1472×2560 and need downscaling. A more economical 1080p experiment is 544×960 portrait → 1088×1920 latent refine → trim four pixels per side. Both stages must pass the model's 64-pixel output-grid requirement. The asset is pinned as optional, not wired to a user-facing profile or measured. |
| Quantized fallback is not the proposed default | The verified Q4 lane is unchanged. Don't retry a BF16 request with Q4 or CPU, and don't treat the Q4 smoke benchmark as BF16 evidence. |

## Measured kernel-only result, not LTX throughput

The model-free probe is `inference/ltx23/lab/benchmark_xpu_kernels.py`. It refuses a non-B70 runtime or less than 22 GiB of headroom. Run it only in an approved isolated `--network none` test container with exact B70 device selection and a separate production-headroom watcher. Do not start it as part of a service health check.

One guarded `--network none` run of random BF16 Q/K/V, batch 1, 16 heads × 128 elements per head. B70 device ID `8086:e223`, PCI `0000:0b:00.0`. No model checkpoint or VAE was loaded. One process, tests serial; alternate compile mode follows default and may reuse artefacts, so its first-call number is **not independent cold compile time**.

| Variant | Tokens | First call | Warm median (8 calls) | Peak Torch reserved |
| --- | ---: | ---: | ---: | ---: |
| Eager SDPA auto | 2,304 | 13.871 ms | 0.633 ms | 86 MiB |
| Inductor default | 2,304 | 25,735 ms compile + run | 0.986 ms | 116 MiB |
| Inductor reduce-overhead, later in the same process | 2,304 | 204.417 ms | 1.097 ms | 116 MiB |

At 256 tokens, forced native flash, efficient and math SDPA all returned finite matching BF16 outputs (max absolute error ≤0.0021 relative to the FP32 math reference). The warm medians were 0.125, 1.133 and 0.999 ms respectively; this limited shape is not evidence those kernels support all LTX masks, lengths and dtypes. GPU-wide free memory never went below 23,542,874,112 bytes in the probe; protected service state matched before/after. Keep compilation **off** until real transformer runs show an improvement. The lab comparator requires at least three matched completed warm runs, exact artifact verification and a minimum 10% speedup; failed or mismatched trials don't change the default. A rebuilt profile must requalify artefacts for the pinned runtime, shapes, model and device.

## Offline installation and test budget

Use a non-production cache. The official single checkpoint is 46,149,345,334 bytes / 42.98 GiB. Leave at least 20 GiB on each filesystem; the checkpoint filesystem therefore needs about 64 GiB free before download. Initial free space was under 50 GiB per volume. After a host cleanup, the checkpoint-only install completed on 20 December 2026: exact size 46,149,345,334 bytes, SHA-256 `b33b7fe4bbfe084f484be4aaf90b0f1d95dca20d403ac4c0e037eb8c4f0af7cc`, no partial left, 23,788,208,128 bytes free on the checkpoint filesystem at the first completion check. This does not imply the full cache is available. The independent text encoder can use a different local volume if it meets the same reserve, or a separately qualified shard-aware loader. Checkpoint-only mode neither fetches nor verifies Gemma; it is not an inference-readiness check.

```sh
cd inference/ltx23/lab
# Optional separate staging window when only the checkpoint filesystem has room:
python3 native_install.py /mnt/local-ltx --checkpoint-only \
  --checkpoint-dir /mnt/model-volume/ltx/checkpoints
# Install the complete pinned asset set or validate an existing checkpoint and add the text encoder:
python3 native_install.py /mnt/local-ltx \
  --checkpoint-dir /mnt/model-volume/ltx/checkpoints \
  --text-encoder-dir /mnt/text-volume/ltx/text_encoders
# In isolation, on the same mounted local volumes; no writes or downloads:
python3 native_install.py /mnt/local-ltx --verify-only \
  --checkpoint-dir /mnt/model-volume/ltx/checkpoints \
  --text-encoder-dir /mnt/text-volume/ltx/text_encoders
```

The optional compatibility audit reads only the installed index, shard headers and filesystem metadata and performs no network access or model load. Save a bounded header range of the separately pinned Comfy asset and pass it with the local pinned snapshot:

```sh
python3 gemma_metadata.py /models/hf/models--owner--model/snapshots/REVISION \
  /qualification/pinned-comfy-gemma.header
```

The pinned Intel image is the same verified PyTorch XPU container. The benchmark requires an externally launched, disposable Comfy child on its own loopback and refuses a network-connected namespace. Bind-mount this lab directory read-only in a separate pinned-runtime container. Mount `checkpoints` and `text_encoders` from the verified cache, read-only. Nothing is imported by the serving code. `LTXVImgToVideo` uses an internally staged PNG in the input directory; no URLs or arbitrary paths. Do not start a model or allow a test container to see the B70 until the host operator confirms the current budget; abort the test if production jobs appear, free VRAM falls below 4 GiB, or host available RAM drops below 12 GiB. Never pause the production planner or alter its pools to admit the test.

Test order: native loader/schema and small frames first, then 288×512 admission, 576×1024, then 736×1280 and the exact delivery trim. Run `native_benchmark.py --case … --output /out --seed 42 --warm-repeats 3` from the same `--network none` namespace as the one dedicated admitted Comfy child. Restart that child, not any serving component, for each cold case. Give every paired case the same seeds in the same order; successive warm runs use different seeds to prevent reusing sampler outputs. Compare 4/6/8 at **the same dimensions**, audio on/off and 5s/10s independently. The 4- and 6-step schedules here are experimental subsets. Published distilled usage specifies the full 8-step schedule and guidance of 1; don't promote a shortened schedule from timing alone.

The lab driver emits real wall time, node wall ranges, cache reuse, throughput and output proof for each run. Label node wall ranges as observed from Comfy callbacks, not kernel execution times. Use `collect_b70.py --pid HOST_PID --interval 3 --seconds 900` on the host, alongside an admitted lab process. It distinguishes whole-device activity from process CPU and DRM counters. Model allocation/staging peaks, PCIe and per-component load vs cold/warm compilation still need collection beside the admitted GPU runs. Don't infer them from elapsed time. Verify audio/video with a sample at multiple timestamps and listen to generated audio for sync and clipping. A timed failure is a failed row, not throughput. GPU failures remain separate from installer availability and do not authorize software fallback.

### What the offline audits did and did not prove

- The pinned CPU image `sha256:42798ba809c3c935b2a356150bbe56f03ed63dfbe9ab742679f3cc52d75847b0`, started with `--network none` and no devices, accepted the built-in node schemas for the 19-node native T2V graph and 21-node native I2V + optional-compile graph. Empty files were used only to populate filename enums. No checkpoint was read or graph submitted. This verifies the fixed graph contract, not model compatibility.
- In a separate B70 I2V smoke using already-installed Q4 weights with BF16 execution, the worker accepted a valid still and reached `LTXAVTEModel_` load. It did not proceed to the Gemma completion hook or image VAE encode. The experiment stopped after approximately five minutes with no clip; B70 still showed about 18.9 GiB free and there was no out-of-memory signal. It did not isolate an image operator or unambiguously distinguish slow text encoder placement from a runtime stall. It is not a BF16 weight or I2V capability result.
- The existing five-shard Hugging Face Gemma cache maps all 1,065 tensor keys to the pinned Comfy pack after stripping exactly `language_model.` or `vision_tower.`. The header-only comparison found zero dtype or shape mismatches. The Comfy pack has one additional `spiece_model` tensor; the local HF cache stores its tokenizer separately (both describe 4,689,074 bytes; contents not compared). The pinned built-in `LTXAVTextEncoderLoader` passes exactly one encoder file and one LTX checkpoint to `load_clip`; it does not follow a shard index or supply the separate tokenizer. A compatible adapter would need explicit key mapping, tokenizer parity, strict missing/unexpected tensor checks and offline XPU execution qualification. The metadata match does not prove weight-value equality or successful loading. Do not convert or duplicate the cache to try to fit the storage budget.
- The preview worker still has bounded per-job lifetime and releases device memory by ending the child. Independent load/unload and residency are not implemented; the lab samples host-side telemetry without modifying the private worker. The public Shorts selection and production backend are unchanged.

## Sources inspected

- [Lightricks model assets and recommendations](https://github.com/Lightricks/LTX-2/blob/main/MODELS-LTX-2.3.md), [pinned model repository](https://huggingface.co/Lightricks/LTX-2.3/tree/c1521179de480464f366a98a9d9b2acc4cc097b9), and individual official safetensors headers via bounded HTTP ranges.
- [Lightricks transport factory](https://github.com/Lightricks/LTX-2/blob/c3a7efb18256cba2d76cc32f5b47811d7c9ad642/packages/ltx-core/src/ltx_core/loader/streaming_transport.py) and [public pipeline](https://github.com/Lightricks/LTX-2/blob/main/packages/ltx-pipelines/src/ltx_pipelines/distilled.py).
- [Official Comfy integration guide](https://docs.comfy.org/tutorials/video/ltx/ltx-2-3), [Comfy Gemma assets](https://huggingface.co/Comfy-Org/ltx-2/tree/fe87ed9f17ed36882c5305af2679a4070659c236/split_files/text_encoders), [Intel runtime](https://github.com/intel/llm-scaler/blob/main/omni/README.md).
- [PyTorch XPU guide](https://docs.pytorch.org/docs/main/notes/xpu.html), [Intel telemetry](https://intel.github.io/xpumanager/2.0/xpu-smi/dump.html), [Diffusers format and 8-step schedule](https://huggingface.co/diffusers/LTX-2.3-Distilled-Diffusers). The Diffusers release is separately packaged and is not used by this candidate.
