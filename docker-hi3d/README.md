# Hi3D Vast.ai GPU API image

Docker image that runs Hi3D refinement on a CUDA GPU and exposes the Modefy Hi3D API contract (`docs/hi3d-api.md`).

## What it runs

- Hi3D / SPARC3D refinement from `hi3d-official/Hi3Dv1.0`
- Hunyuan3D-2 mini turbo coarse stage for image -> coarse mesh -> refined GLB
- HTTP API on `HI3D_PORT` (default `8080`)

## Baked models

`bake_weights.py` fetches every model the server loads at build time, so a newly
rented instance starts working on its first job instead of downloading ~15 GB with
the GPU idle. Nothing is fetched from Hugging Face at runtime.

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
- `PIP_INDEX_URL`, `PIP_EXTRA_INDEX_URL`, `TORCH_INDEX_URL`

## Run

```bash
docker run --gpus all -p 8080:8080 \
  -v /data/hi3d-jobs:/data/hi3d-jobs \
  -v /data/hf-cache:/root/.cache/huggingface \
  modefy-hi3d:latest
```

Every model is in the image; the first request downloads nothing from Hugging
Face. Mount a volume at `/data/hi3d-jobs` if you want the Triton cache and job
logs to outlive the container.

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
rents no volume at all: every model is baked into this image, so there is nothing to keep
the cache for.
