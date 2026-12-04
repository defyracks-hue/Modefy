# Hi3D Vast.ai GPU API image

Docker image that runs Hi3D refinement on a CUDA GPU and exposes the Modefy Hi3D API contract (`docs/hi3d-api.md`).

## What it runs

- Hi3D / SPARC3D refinement from `hi3d-official/Hi3Dv1.0`
- Hunyuan3D-2 mini turbo coarse stage for image -> coarse mesh -> refined GLB
- HTTP API on `HI3D_PORT` (default `8080`)

## Prebuilt image (GHCR)

`.github/workflows/hi3d-image.yml` builds this directory on an Ubuntu runner and pushes:

```
ghcr.io/defyracks-hue/modefy-hi3d:latest
ghcr.io/defyracks-hue/modefy-hi3d:sha-<short>
```

Trigger it from **Actions → Build Hi3D GPU image (GHCR) → Run workflow**, or from a
notebook with a `repo` + `workflow` token (`kaggle/hi3d_image_build.ipynb` does the
dispatch, polling, and manifest verification). The image is ~15 GB and needs Ampere
(8.0+) or newer.

The GHCR package starts private: make it public under **Package settings → Change
visibility → Public** so Vast.ai can pull it without registry credentials, then run it
with

```bash
docker run --gpus all -p 8080:8080 \
  -v /data/hi3d-jobs:/data/hi3d-jobs \
  -v /data/hf-cache:/root/.cache/huggingface \
  ghcr.io/defyracks-hue/modefy-hi3d:latest
```

## Build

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
