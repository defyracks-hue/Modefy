# Hi3D Vast.ai GPU API image

Docker image that runs Hi3D refinement on a CUDA GPU and exposes the Modefy Hi3D API contract (`docs/hi3d-api.md`).

## What it runs

- Hi3D / SPARC3D refinement from `hi3d-official/Hi3Dv1.0`
- Hunyuan3D-2 mini turbo coarse stage for image -> coarse mesh -> refined GLB
- HTTP API on `HI3D_PORT` (default `8080`)

## Prebuilt images (GHCR)

Two workflows build this directory and push to `ghcr.io/defyracks-hue/modefy-hi3d`:

| Workflow | Platform | Tags | GPU |
| --- | --- | --- | --- |
| `.github/workflows/hi3d-image.yml` | `linux/amd64` | `latest`, `cu124`, `sha-<short>` | Ampere (8.0) and newer, CUDA 12.4 |
| `.github/workflows/hi3d-image-arm64.yml` | `linux/arm64` | `arm64`, `gb10`, `sha-<short>-arm64` | NVIDIA GB10 (sm_121), CUDA 13 |

The amd64 image is ~15 GB. The arm64 image is smaller because it compiles no CUDA
extensions and uses the PyPI CUDA 13 aarch64 PyTorch wheel.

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

The first request downloads model weights from Hugging Face unless they are already present in the mounted HF cache.

## API

Implements the contract in `../docs/hi3d-api.md`:

- `POST /jobs` multipart/form-data: `image`, optional `resolution`, `num_inference_steps`, `seed`
- `GET /jobs/{id}` returns `{id,status,progress,error,glb_url}`
- `GET /jobs/{id}/output` returns `model/gltf-binary`
- `GET /health` returns `{ok:true}`

## Environment

- `HI3D_MODEL` default `hi3d-official/Hi3Dv1.0`
- `HI3D_COARSE_MODEL` default `tencent/Hunyuan3D-2mini`
- `HI3D_COARSE_SUBFOLDER` default `hunyuan3d-dit-v2-mini-turbo`
- `HI3D_DEVICE` default `cuda`
- `HI3D_PORT` default `8080`
- `HI3D_DATA_DIR` default `/data/hi3d-jobs`
- `HI3D_REMOVE_BACKGROUND=1` removes image background before generation
- `HI3D_LOCAL_FILES_ONLY=1` disables HF network fetches
- `HI3D_SEQUENTIAL_CPU_OFFLOAD=1` reduces VRAM at cost of speed

## Vast.ai

Run this image as a Vast.ai on-demand instance. Modefy's `pipeline/vast_hi3d.py` can create/reuse/destroy instances through the `vastai` Python SDK. Configure:

- `VAST_API_KEY`
- `HI3D_VAST_IMAGE` (this image, pushed to a registry reachable by Vast)
- `HI3D_VAST_GPU_QUERY` (default searches for >=24GB rentable verified GPU)
- `HI3D_VAST_DISK_GB` (default 80)
- `HI3D_VAST_IDLE_SECONDS` (default 300)
- `HI3D_VAST_STATE_PATH` (default `/var/lib/modefy/hi3d-vast.json`)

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
Modefy destroys idle instances, so no volume or snapshot is left behind; do not add
`HI3D_VAST_*` volume settings for this image. The Hugging Face cache volume in the
`docker run` line only helps while one instance is alive (the first job downloads
several GB of Hi3D and Hunyuan3D-2 mini weights).
