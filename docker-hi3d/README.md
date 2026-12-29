# Hi3D Vast.ai GPU API image

Docker image that runs Hi3D refinement on a CUDA GPU and exposes the Modefy Hi3D API contract (`docs/hi3d-api.md`). The same image also runs as a one-shot Modal H200 worker through `modal_job.py`.

## What it runs

- Hi3D / SPARC3D refinement from `hi3d-official/Hi3Dv1.0`
- Hunyuan3D-2 mini turbo coarse stage for image -> coarse mesh -> refined GLB
- HTTP API on `HI3D_PORT` (default `8080`)
- One-shot Modal H200 job worker (`modal_job.py`); it runs no HTTP server and needs weights on the Modal Volume

## Baked models

For the Vast.ai image (`BAKE_WEIGHTS=1`, the Dockerfile default), `bake_weights.py`
fetches every model the server loads at build time, so a newly rented instance starts
working on its first job instead of downloading ~15 GB with the GPU idle. Nothing is
fetched from Hugging Face at runtime. The Modal image is built with `BAKE_WEIGHTS=0`
and reads the same files from the persistent Volume instead; see **Modal H200** below.

| Source | Path in image | Size | Loaded by |
| --- | --- | --- | --- |
| `hi3d-official/Hi3Dv1.0` (8 allowlisted files) | `/opt/hi3d-models/Hi3Dv1.0` | 7.7 GB | `HI3D_MODEL`, a local dir |
| `tencent/Hunyuan3D-2mini` `hunyuan3d-dit-v2-mini-turbo` | `/root/.cache/hy3dgen/tencent/Hunyuan3D-2mini/hunyuan3d-dit-v2-mini-turbo` | 3.8 GB | `hy3dgen` `smart_load_model` (`$HY3DGEN_MODELS`) |
| `facebook/dinov2-large` | `/root/.cache/hy3dgen/local/facebook/dinov2-large` | 1.2 GB | `HI3D_DINO_MODEL` |
| `openai/clip-vit-large-patch14` | `/root/.cache/hy3dgen/local/openai/clip-vit-large-patch14` | 1.7 GB | `HI3D_CLIP_MODEL` |
| rembg `u2net.onnx` | `/opt/u2net-models/u2net.onnx` | 0.2 GB | `U2NET_HOME` |

Two constraints shape the layout. SPARC3D's loader rejects any file it does not
allowlist and any symlink under its root, so `Hi3Dv1.0` is stored flat outside the
Hugging Face cache. And `/root/.cache/huggingface` is a `VOLUME` that Vast mounts
a volume over, so every baked file is written to its final path directly (never a
symlink into the cache) and kept outside `HF_HOME`. `bake_weights.py` records the
commit and sha256 of each file in `bake-manifest.json`, so the bake can be
re-checked with no network access:

```bash
docker run --rm <image> python3 /app/bake_weights.py --verify
```

## Triton cache

The GB10 (sm_121) JIT-compiles SPARC3D's Triton voxelizer on first use; a cold or
broken compile made jobs log "coarse done" and never start refinement. Now:

- `entrypoint.sh` sets `TRITON_CACHE_DIR` under the data volume
  (default `/data/hi3d-jobs/triton-cache`), symlinks `/root/.triton/cache` to it,
  and runs `warm_triton.py` once at startup so the kernels are compiled before any
  job (`HI3D_WARM_TRITON=0` skips it). The cache survives the container, so later
  instances on the same disk reuse it.
- `server.py` sets the same default defensively, so the cache is persisted even
  when the server is started without the entrypoint.
- `remote_start_hi3d.sh` does the same for Vast ai-dock/supervisor deployments
  (`/workspace/.triton_cache`), which start `server.py` directly.
- On Modal the persistent Volume holds `/data/hi3d-jobs/triton-cache`; the job
  environment sets `TRITON_CACHE_DIR` to it and `HI3D_WARM_TRITON=0`, so the cache
  compiles on first use and survives the Sandbox.

## Modal H200 (one-shot Sandbox)

Modefy's `modal` Hi3D backend builds this Dockerfile without baked weights and runs
`modal_job.py` as the only command in a one-shot H200 Sandbox. The helper is
`pipeline/modal_hi3d.py`; run it with `/opt/modefy/.venv-modal/bin/python` (Python
3.11-3.13, `modal==1.7.1`) and the Modal token variables in the environment.

```bash
/opt/modefy/.venv-modal/bin/python pipeline/modal_hi3d.py build-image
/opt/modefy/.venv-modal/bin/python pipeline/modal_hi3d.py seed
/opt/modefy/.venv-modal/bin/python pipeline/modal_hi3d.py doctor
```

- `build-image` builds `docker-hi3d/Dockerfile` from this directory for `linux/amd64`
  with `BAKE_WEIGHTS=0` and `FLASH_ATTN_MAX_JOBS=4`, then publishes the named image
  `modefy-hi3d-runtime` (`MODAL_IMAGE_NAME`). `BAKE_WEIGHTS` stays `1` by default for
  Vast and GHCR builds; with `0` the bake RUN and its `--verify` step are skipped. The
  lower `FLASH_ATTN_MAX_JOBS` is a Modal builder workaround: the default 64 OOM-killed
  the flash-attn compile across four CUDA architectures.
- `seed` creates or opens Volume v2 `modefy-hi3d-data` (`MODAL_VOLUME_NAME`) and runs
  `bake_weights.py` in a CPU Modal function. The function image is Python 3.11
  (`modal.Image.debian_slim(python_version="3.11")` plus `huggingface_hub` and
  `/app/bake_weights.py`), not this Dockerfile's Python 3.10 runtime, because Modal
  Functions do not support that runtime image. It sets `BAKE_ROOT`, `BAKE_SPARC3D_DIR`,
  `U2NET_HOME`, `HY3DGEN_MODELS`, `HI3D_MODEL`, `HI3D_DINO_MODEL`, `HI3D_CLIP_MODEL`
  and `HF_HOME` under `/data/hi3d-jobs/weights`, runs `/app/bake_weights.py`, verifies
  with `bake_weights.py --verify`, and commits the Volume. Re-running `seed` verifies a
  complete Volume and skips the download. The seeded payload is about 14.65 GB across
  five groups: Hi3Dv1.0 (8 files), Hunyuan3D-2 mini turbo (2), DINOv2-large (3), CLIP
  ViT-L/14 (3) and `u2net.onnx` (1).
- `doctor` checks the named image, the Volume,
  `/data/hi3d-jobs/weights/hy3dgen/bake-manifest.json`, the listed size of all five
  groups, runs `bake_weights.py --verify` in a Sandbox from the named image, checks
  that `/opt/hi3d-models/Hi3Dv1.0`, `/root/.cache/hy3dgen/bake-manifest.json` and
  `/opt/u2net-models/u2net.onnx` are absent (`baked_in_image: false`), checks that the
  one-shot worker `/app/modal_job.py` is present (`worker_present: true`), and checks
  that `rembg` and `onnxruntime` import in the image
  (`background_removal_present: true`). It prints JSON and exits nonzero with an error
  naming `build-image`, `seed` or a missing token when a check fails.

Volume v2 layout:

```
/data/hi3d-jobs/weights/hi3d                   hi3d-official/Hi3Dv1.0 (HI3D_MODEL, BAKE_SPARC3D_DIR)
/data/hi3d-jobs/weights/hy3dgen                HY3DGEN_MODELS and BAKE_ROOT
/data/hi3d-jobs/weights/hy3dgen/bake-manifest.json
/data/hi3d-jobs/weights/hy3dgen/tencent/Hunyuan3D-2mini/hunyuan3d-dit-v2-mini-turbo
/data/hi3d-jobs/weights/hy3dgen/local/facebook/dinov2-large
/data/hi3d-jobs/weights/hy3dgen/local/openai/clip-vit-large-patch14
/data/hi3d-jobs/weights/u2net                  U2NET_HOME (u2net.onnx)
/data/hi3d-jobs/weights/hf                    HF_HOME
/data/hi3d-jobs/triton-cache                   TRITON_CACHE_DIR
/data/hi3d-jobs/<job-id>/                      transient input.*, refined.glb, result.json, job.log
```

`modal_job.py` accepts `--job-id`, `--input`, `--output`, `--result` and
`--settings-json`. It calls `server.job_from_settings` and `server.run_one_job`, so it
runs the same coarse, refine and print-prep code as the HTTP server, writes the GLB plus
`result.json` (with `ok`, input/settings hashes, GLB size and sha256, `prepare` report and
scheduler), runs `sync /data` before exit, and exits 1 on failure. The Sandbox is created
by `pipeline/modal_hi3d.py` with `gpu="H200"`, `runtime="gvisor"`, the Volume at `/data`,
an explicit timeout and `python3 /app/modal_job.py ...`; the HTTP server is not started.
The job environment sets `HI3D_DATA_DIR=/data/hi3d-jobs`,
`TRITON_CACHE_DIR=/data/hi3d-jobs/triton-cache`, `HI3D_WARM_TRITON=0`,
`HI3D_LOCAL_FILES_ONLY=1`, `HI3D_WEIGHTS_REQUIRED=1` and the
`/data/hi3d-jobs/weights/...` model paths. `HI3D_WEIGHTS_REQUIRED=1` makes
`server._ensure_weights` raise before any download when the manifest is missing.

Retention and cleanup: `pipeline/modal_hi3d.py` downloads and verifies `refined.glb`, reads
`result.json`, writes the local metadata (`hi3d_refined.glb.json` and `hi3d_remote.json`),
then deletes `hi3d-jobs/<job-id>/` on the Volume and verifies it is gone; when a started
job fails, the runner writes `hi3d_modal_failure.log` locally and deletes the remote
folder once that log is written (failures before start record the error in
`modal-sandbox.json` instead). The weights and Triton cache persist.
The runner terminates the Sandbox in `finally`; DELETE, the stall handler and boot
reconciliation call the helper's `terminate` from `modal-sandbox.json` when a Sandbox ID
is recorded, or write `modal-cancel` while the Sandbox is still being created. No
container is kept warm. The default timeout is 1800 seconds
(`MODAL_SANDBOX_TIMEOUT`); the authorized live validation is capped at 1200 seconds (20 minutes).
`MODAL_MAX_CONCURRENT_JOBS` defaults to 1, clamped to 1-8. Modal bills H200 GPU time per
second (H200 SXM list rate $0.001386/second, about $4.99/hour, plus active CPU and memory
at the time of writing; see modal.com/pricing).

## Prebuilt images (GHCR)

Two workflows build this directory and push to `ghcr.io/defyracks-hue/modefy-hi3d`:

| Workflow | Platform | Tags | GPU |
| --- | --- | --- | --- |
| `.github/workflows/hi3d-image.yml` | `linux/amd64` | `latest`, `cu124`, `sha-<short>` | Ampere (8.0) and newer, CUDA 12.4 |
| `.github/workflows/hi3d-image-arm64.yml` | `linux/arm64` | `arm64`, `gb10`, `sha-<short>-arm64` | NVIDIA GB10 (sm_121), CUDA 13 |

The amd64 image is ~15 GB plus ~15 GB of baked models. The arm64 image is smaller
because it compiles no CUDA extensions and uses the PyPI CUDA 13 aarch64 PyTorch
wheel.

Trigger either from **Actions â†’ Run workflow**, or from a notebook with a `repo` +
`workflow` token:

- amd64: `kaggle/hi3d_image_build.ipynb`
- arm64 / GB10: `kaggle/hi3d_arm64_image_build.ipynb`

Both notebooks dispatch, poll, and verify the registry manifest.

The GHCR package starts private: make it public under **Package settings â†’ Change
visibility â†’ Public** so Vast.ai can pull it without registry credentials, then run it
with

```bash
docker run --gpus all -p 8080:8080 \
  -v /data/hi3d-jobs:/data/hi3d-jobs \
  -v /data/hf-cache:/root/.cache/huggingface \
  ghcr.io/defyracks-hue/modefy-hi3d:latest
```

## arm64 / NVIDIA GB10 (sm_121)

The GB10 (DGX Spark) that Vast.ai rents as a `GB10` offer is **arm64** with compute
capability **12.1**, 119-128 GB unified memory, CUDA 13.x and driver 580+. The amd64
image cannot run there: it is `linux/amd64` and its kernels stop at sm_90.

```bash
docker pull ghcr.io/defyracks-hue/modefy-hi3d:arm64

docker run --gpus all -p 8080:8080 \
  -v /data/hi3d-jobs:/data/hi3d-jobs \
  -v /data/hf-cache:/root/.cache/huggingface \
  ghcr.io/defyracks-hue/modefy-hi3d:arm64
```

Why the arm64 image looks different inside:

- Base is `python:3.10-slim-bookworm` with `torch 2.14.1` from PyPI, the newest
  aarch64 wheel with a cp310 build. It is a CUDA 13.0 build whose sm_120 kernels run
  on the GB10's sm_121 (CUDA binary compatibility across one minor revision).
- Nothing is compiled: no CUDA toolkit, no `flash-attn` source build. Triton 3.8 JIT
  compiles SPARC3D's voxelization kernels for sm_121 the first time a job runs.
- `spconv` and `flash-attn` publish **no aarch64 wheels**, and their CUDA sources
  predate sm_121. `docker-hi3d/shims/` provides pure-PyTorch replacements for the exact
  APIs SPARC3D calls (submanifold 3x3x3 convolution with spconv's kernel/pair layout,
  and varlen attention backed by `torch.nn.functional.scaled_dot_product_attention`).
  The released Hi3D weights load unchanged because the shim reproduces spconv's weight
  layout `[out, kx, ky, kz, in]` and C-order kernel offsets.
- The build runs the CPU smoke test (`arm64_smoke_test.py`) inside the image before
  pushing, so a broken wheel or shim fails the Actions run.

Run the same smoke test on a GB10 host:

```bash
docker run --rm ghcr.io/defyracks-hue/modefy-hi3d:arm64 python3 /app/arm64_smoke_test.py
```

Build it locally on an arm64 host (or with `--platform linux/arm64` on a builder with
QEMU; slow but it only needs pip):

```bash
docker build -f docker-hi3d/Dockerfile.arm64 -t modefy-hi3d:arm64 docker-hi3d
```

## Build (amd64)

Build on a CUDA-capable host with Docker/NVIDIA container toolkit:

```bash
docker build -t modefy-hi3d:latest docker-hi3d
```

Useful build args:

- `TORCH_CUDA_ARCH_LIST` - narrow to your GPU for faster flash-attn build
- `FLASH_ATTENTION_FORCE_BUILD=TRUE|FALSE`
- `BAKE_WEIGHTS=0` - skip the weight bake and verify (Modal builds with this; the default is `1`)
- `FLASH_ATTN_MAX_JOBS=4` - cap the flash-attn compile parallelism (Modal builds with this; the default is `64`)
- `PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL`, `TORCH_INDEX_URL`

## Run

```bash
docker run --gpus all -p 8080:8080 \
  -v /data/hi3d-jobs:/data/hi3d-jobs \
  -v /data/hf-cache:/root/.cache/huggingface \
  modefy-hi3d:latest
```

With the default `BAKE_WEIGHTS=1`, every model is in the image; the first request
downloads nothing from Hugging Face (a `BAKE_WEIGHTS=0` image needs the weights on the
`/data/hi3d-jobs/weights` Volume, as Modal does). Mount a volume at `/data/hi3d-jobs` if
you want the Triton cache and job logs to outlive the container.

## API

Implements the contract in `../docs/hi3d-api.md`:

- `POST /jobs` multipart/form-data: `image`, optional `resolution`, `num_inference_steps`, `seed`
- `GET /jobs/{id}` returns `{id,status,progress,error,glb_url}`
- `GET /jobs/{id}/output` returns `model/gltf-binary`
- `GET /health` returns `{ok:true}`

## Environment

- `HI3D_MODEL` default `/opt/hi3d-models/Hi3Dv1.0` (baked local directory)
- `HI3D_DINO_MODEL` / `HI3D_CLIP_MODEL` baked encoder directories (empty = download from the Hub)
- `HI3D_COARSE_MODEL` default `tencent/Hunyuan3D-2mini`
- `HI3D_COARSE_SUBFOLDER` default `hunyuan3d-dit-v2-mini-turbo`
- `HI3D_DEVICE` default `cuda`
- `HI3D_PORT` default `8080`
- `HI3D_HOST` default `0.0.0.0`; set `127.0.0.1` when the API is reached over an SSH tunnel
- `HI3D_API_TOKEN` shared secret required as `Authorization: Bearer …` on every route except `/health`; no token means all requests are rejected
- `HI3D_ALLOW_NO_TOKEN=1` accepts unauthenticated requests (local runs only)
- `HI3D_MAX_ACTIVE_JOBS` default `4` queued+running jobs before `POST /jobs` answers 429
- `HI3D_MAX_DATA_GB` default `64` data volume budget before `POST /jobs` answers 507
- `HI3D_RATE_PER_MIN` default `30` submissions per minute per caller
- `HI3D_KEEP_JOBS` / `HI3D_JOB_TTL_H` default `20` / `72` job dirs kept, never the Triton cache
- `HI3D_DATA_DIR` default `/data/hi3d-jobs`
- `HI3D_REMOVE_BACKGROUND=1` removes image background before generation
- `HY3DGEN_MODELS` default `/root/.cache/hy3dgen` (baked coarse weights live here)
- `U2NET_HOME` default `/opt/u2net-models` (baked rembg model)
- `TRITON_CACHE_DIR` default `/data/hi3d-jobs/triton-cache` (persisted JIT cache)
- `HI3D_WARM_TRITON=0` skips the startup voxelizer warmup
- `HI3D_LOCAL_FILES_ONLY=1` disables HF network fetches
- `HI3D_WEIGHTS_REQUIRED=1` fails before downloading when `BAKE_ROOT/bake-manifest.json` is missing (Modal sets this)
- `HI3D_SEQUENTIAL_CPU_OFFLOAD=1` reduces VRAM at cost of speed

## Vast.ai

Run this image as a Vast.ai on-demand instance. Modefy's `pipeline/vast_hi3d.py` can create/reuse/destroy instances through the Vast.ai REST API (stdlib client; no `vastai` package needed). Configure:

- `VAST_API_KEY`
- `HI3D_VAST_IMAGE` (this image, pushed to a registry reachable by Vast)
- `HI3D_VAST_GPU_QUERY` (default searches for >=24GB rentable verified GPU)
- `HI3D_VAST_DISK_GB` (default 80)
- `HI3D_VAST_IDLE_SECONDS` (default 300)
- `HI3D_VAST_STATE_PATH` (default `/var/lib/modefy/hi3d-vast.sqlite3`; a legacy `hi3d-vast.json` is imported once)

The Modefy server sweeps idle Vast Hi3D instances every minute and destroys them after the idle timeout when no job is active.

### GB10 (arm64) offers

Vast lists the GB10 as an arm64 machine; use the arm64 image and pin the query:

```bash
HI3D_VAST_IMAGE=ghcr.io/defyracks-hue/modefy-hi3d:arm64
HI3D_VAST_GPU_QUERY=gpu_name=GB10 num_gpus=1 rentable=true verified=true
HI3D_VAST_DISK_GB=80
```

The default query (`gpu_ram>=24 num_gpus=1 ...`) can match amd64 GPUs, which cannot
run the arm64 image. To keep an amd64 pool apart from GB10 machines, add
`compute_cap<=900` to the amd64 query.

Vast bills disk for as long as an instance exists, **including stopped instances**.
Modefy destroys idle instances, so no instance disk or snapshot is left behind. Modefy
rents no volume at all: Vast builds use the default `BAKE_WEIGHTS=1`, so every model is
baked into this image and there is nothing to keep the cache for.


### B300 (sm_103) speed options

The B300 image (`ghcr.io/defyracks-hue/modefy-hi3d:b300`) adds quality-preserving staging options, all overridable by environment:

- `HI3D_SDPA_BACKENDS=cudnn,flash,efficient,math` — cuDNN attention first; on B300 it measured ~2.9x faster than flash attention at SPARC3D shapes (44.7 ms vs 130.1 ms at 80k tokens).
- `HI3D_CFG_BATCH=1` — positive and negative CFG guidance share one batch-2 forward (the patch falls back to the original two calls on any error).
- `HI3D_SPARSE_BACKEND=auto` — uses the native Triton submanifold convolution kernel in `native_sparse.py` (dense neighbor index built once per spatial lineage, fused gather/GEMM/accumulate, fp16/bf16 on CUDA). `triton` or `dense` force a backend, `shim` restores the pure-PyTorch path. `HI3D_SPARSE_MAX_CIN` (default 2048) keeps very wide channels on the PyTorch fallback where cuBLAS is faster.
- `HI3D_FP8=0` — the image default is off. `HI3D_FP8=1` enables the true row-wise FP8 path: Triton row quantization writes `float8_e4m3fn` activations with per-row scales, weights are quantized once per parameter version with per-output-channel scales, and `torch._scaled_mm` runs with FP16 output and bias. Only large linear layers (`HI3D_FP8_MIN_DIM=512`, `HI3D_FP8_MIN_PARAMS=8000000`) are wrapped; anything unsupported falls back to eager. On B300 this measured 1.1x-1.3x on the largest transformer linears and neutral or slower on small ones.
- `HI3D_TORCH_COMPILE=0` — opt-in compile wrapper (`HI3D_TORCH_COMPILE_MODE=max-autotune-no-cudagraphs`, `HI3D_TORCH_COMPILE_DYNAMIC=1`). On the first call it compares the compiled output against eager and disables itself on a parity mismatch (relative max difference above 5%) or on any error. B300 tests showed SPARC3D's sparse Python graphs compile slower than eager, so the default stays off.
- `HI3D_FAST_LOAD=1` — constructs the SPARC3D transformers, the Hunyuan3D coarse model and conditioner on the meta device and loads weights directly to CUDA, then uses `load_state_dict(assign=True)`. The SPARC3D conditioners load with `low_cpu_mem_usage=True`. Fast-start jobs at 1024 or 1536 skip loading the unused `transformer_512`. Set `HI3D_FAST_LOAD=0` to use the original CPU construct-and-load path.
- `HI3D_JOB_OVERLAP=1` (default) — starts image conditioning as soon as the pipeline is loaded, while the coarse model is still loading or generating, and caches the condition for refinement. Set `0` to compute it inside refinement.
- `HI3D_JOB_WARMUP=1` (Modal B300 default) — runs the Triton voxelizer, native sparse kernel and FP8 quantization warmup concurrently with model loading, so tooling and kernels are ready when refinement starts. On the benchmark job this removed about 3 s from first-use voxelization while adding no wait. Set `0` to skip it.
- `HI3D_GPU_PREPARE=1` (B300 image, default on) — runs the print-prep clean and repair stages in `gpu_prepare.py` on CUDA: vertex merging, null and duplicate face removal, non-manifold edge splitting, boundary cycle detection and hole capping share one topology pass and hand the final counts to the closure check. The CPU `pymeshlab` path remains the fallback when CUDA is unavailable or `HI3D_GPU_PREPARE=0`. On a 1M-face B300 mesh this cut prepare from 10.43 s to 3.77 s and made the mesh watertight.
- `HI3D_PROFILE=1` — records per-method timings (`profile_s`, `profile_calls` for sampling, decode, mesh extraction, voxelize and postprocess) alongside `weights_s`, `matte_s`, `coarse_s`, `coarse_load_s`, `coarse_gen_s`, `prefetch_wait_s`, `pipeline_load_s`, `refine_s`, `passes_s`, `prepare_s`, `export_s`. GPU print prep also records per-substep timings in its report.
- `HI3D_KEEP_COARSE_RESIDENT=auto` — on GPUs with at least 48 GB (B300, H200, GB10) keeps the coarse model on the GPU during refinement instead of parking it on CPU. `modal_job.py` marks one-shot workers with `HI3D_ONE_SHOT=1`, so they skip the pointless coarse-model restore before exit.

Background removal lazily imports pymatting (used only for alpha matting), which removes a 30-45 s import stall from every job. Coarse and refinement model loading run in parallel during matte; the worker logs each model load separately so the bottleneck is visible. `python pipeline/modal_hi3d.py prewarm` pulls the image into Modal, warms the Triton cache, compiles the native sparse and FP8 kernels and runs the GPU self-test. Modefy runs the one-shot worker with 16 CPU cores and 32 GB RAM; there is no warm worker pool.
