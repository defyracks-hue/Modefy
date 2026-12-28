# Modefy

Turn one photo into a print-ready 3D model. Upload a PNG, JPG, WebP or HEIC, pick a height and a detail level, and get a watertight, millimetre-scaled mesh as **STL** (print), **OBJ**, **GLB** (Three.js / Blender) and a **rigged GLB** with a humanoid armature.

Modefy runs on a small CPU VPS and exposes a single-page Three.js viewer: solid, wireframe and normals modes, snapshot rendering, job history, and a lightbox for the generated reference views.

```
photo ──► background removal ──► reconstruction ──► repair ──► scale + flat base ──► STL / OBJ / GLB / rigged GLB
```

## What it does

- **Three engines.** TripoSR on local CPU (about 3 minutes per model), Hunyuan3D 2.1 on Kaggle T4 GPUs for textured output (about 15-30 minutes), and Hi3D v1.0 high-resolution geometry sent to a configured workspace API, a Vast.ai GPU, or a one-shot Modal H200 Sandbox.
- **Print-first geometry.** Uniform scale to the requested height (20–300 mm), optional flat-base boolean cut, watertight check, winding consistency, volume and triangle count in a printability report.
- **Rig for Blender.** A 20-bone humanoid armature with four-weight skin when the shape is humanoid, otherwise a single prop bone. Imports directly as a skinned mesh plus armature.
- **Two creation paths, with a review gate.** Send the uploaded photo straight to Hunyuan (no FLUX), or generate left/right/back FLUX views for multiview. Both pause on a review screen showing every image, the prompt and the change strength; nothing goes to Kaggle until you confirm, and views or settings can be regenerated there.
- **Stage assistant.** A job-aware chat guides the flow and can change the prompt, strength, height or path, regenerate named views and confirm the build.
- **Phone-friendly uploads.** The browser decodes and downscales to 1600 px JPEG where it can; HEIC that the browser cannot read is converted server-side with pillow-heif.
- **One job at a time.** Jobs queue in-process, report progress through `job.json` and a SQLite index, and can be cancelled or deleted.

## Stack

| Layer | Choice |
| --- | --- |
| Server | Bun + TypeScript, `Bun.serve`, one process |
| Job store | **SQL-authoritative** (`modefy.db`): jobs, checkpoints, artifacts tables; `job.json` on disk for backward compat |
| Viewer | Three.js (solid / wireframe / normals, snapshot), classic IIFE bundle |
| Reconstruction | TripoSR (CPU, local weights) and Hunyuan3D 2.1 via Kaggle |
| Imaging | rembg `u2netp`, Pillow, pillow-heif |
| Mesh | trimesh 4.12, manifold3d, PyMCubes (torchmcubes shim) |
| Imaging models | Black Forest Labs FLUX 3.1, Cloudflare Workers AI FLUX 2 Klein fallback |
| Ingress | Tailscale Serve (HTTPS) and a small Bun edge router for the custom host |

Deployment topology, ports, units and data flow are in **[docs/topology.md](docs/topology.md)**.

## Run locally

```bash
bun install
bun run build            # public/app.js -> public/dist/app.vN.js
PORT=7690 MODEFY_DATA=/var/lib/modefy bun run server.ts
```

Python 3.9 virtualenv with torch 2.1 CPU:

```bash
/opt/modefy/.venv/bin/python -V          # Python 3.9.25
```

The venv carries torch 2.1 CPU, torchvision, trimesh 4.12, numpy 1.26, rembg, Pillow and pillow-heif. numpy must stay below 2 for torch 2.1, and new pipeline modules need `from __future__ import annotations` because Python 3.9 evaluates PEP 604 annotations at import time.

The Modal H200 backend lives in a separate `/opt/modefy/.venv-modal` (Python 3.11-3.13, `modal==1.7.1`), because the Modal SDK requires Python 3.11 or newer. `install.sh` creates it; see **Hi3D v1.0** below for the setup checks and commands.

Model weights live in `/opt/modefy/weights` (TripoSR), the TripoSR checkout in `/opt/modefy/TripoSR`, and job data plus rembg weights in `/var/lib/modefy`.

After any client change, rebuild the bundle and bump the `?v=` value in `server.ts` and `public/index.html`, then confirm the served HTML points at the new file:

```bash
bun run build
curl -s http://127.0.0.1:7690/Modefy/?v=11 | grep 'dist/app'
```

Static assets are served `no-cache`, and the HTML is rendered with `styles.css` inlined, so a rebuild needs no service restart and a stale bundle cannot mask a fix.

## Configure

All runtime configuration is read by the systemd unit from `/etc/modefy/modefy.env` (mode `0600`).

```bash
# FLUX image generation: Black Forest Labs FLUX 3.1 first, Cloudflare Workers AI fallback
BFL_API_KEY=...
BFL_FLUX_MODEL=flux-3.1-image # any /v1/<model> on api.bfl.ai; flux-2-* keeps the old request shape
BFL_FLUX_RESOLUTION=2MP    # 1MP | 2MP | 4MP | ... (FLUX 3.1 only)
BFL_FLUX_MODE=quality      # quality | fast
CLOUDFLARE_ACCOUNT_ID=...  # optional free fallback
CLOUDFLARE_API_TOKEN=...
CF_FLUX_MODEL=@cf/black-forest-labs/flux-2-klein-9b
FLUX_PROVIDER=auto         # auto | bfl | cloudflare
FLUX_SEED=...              # FLUX.2 only; FLUX 3.1 has no seed input

# Hunyuan3D 2.1 engine on Kaggle GPUs
KAGGLE_USERNAME=...
KAGGLE_API_TOKEN=...
KAGGLE_BIN=/opt/modefy/.venv-kaggle/bin/kaggle
KAGGLE_ACCELERATOR=NvidiaTeslaT4
KAGGLE_WEIGHTS_DATASET=owner/dataset
HY3D_WEIGHTS_DIR=/opt/modefy/weights-hunyuan

# Hi3D v1.0 workspace API (static backend)
HI3D_API_URL=https://...       # enables the static backend when HI3D_GPU_BACKEND is unset
HI3D_API_TOKEN=...             # Bearer token the GPU server requires (per-rental)
HI3D_STEPS=25                  # num_inference_steps sent to the workspace
HI3D_SCHEDULER=heun            # heun (default) or euler; euler is ~2x faster on refinement
HI3D_UP_AXIS=z                 # z (default) or y: Hi3D's GLB measures Y-up (see docs/hi3d-api.md)
HI3D_TIMEOUT_SECONDS=5400
HI3D_POLL_SECONDS=20

# Hi3D GPU provider: static, vast or modal (unset = static when HI3D_API_URL is set, else vast)
# HI3D_GPU_BACKEND=modal
# MODAL_TOKEN_ID=...           # Modal API token; set here or in the Modal H200 settings panel
# MODAL_TOKEN_SECRET=...
MODAL_PY=/opt/modefy/.venv-modal/bin/python
MODAL_APP_NAME=modefy-hi3d
MODAL_IMAGE_NAME=modefy-hi3d-runtime
MODAL_VOLUME_NAME=modefy-hi3d-data
MODAL_MAX_CONCURRENT_JOBS=1    # Modal-only cap, clamped 1-8; Vast pool capacity is ignored
# MODAL_SANDBOX_TIMEOUT=1800   # seconds; the live validation is capped at 1200 (20 minutes)
# MODAL_POLL_SECONDS=2

# Vast.ai GPU pool daemon (modefy-gpu.service, loopback 127.0.0.1:7691)
VAST_API_KEY=...               # the daemon is the single owner of Vast rentals
HI3D_GPU_DAEMON_PORT=7691      # loopback only; the server proxies it
HI3D_GPU_DAEMON_AUTOSTART=0    # never spawn a second, unmanaged daemon
# HI3D_VAST_STATE_PATH=/var/lib/modefy/hi3d-vast.sqlite3
```

The `modefy-gpu.service` unit reads the same EnvironmentFile. Its daemon owns every Vast rental and lease decision; `server.ts` and the pipeline talk to it at `http://127.0.0.1:7691` and never call Vast for pool lifecycle themselves. The daemon is unauthenticated on purpose and must stay on loopback. The unit and env template set `HI3D_GPU_DAEMON_AUTOSTART=0`, so a job cannot start a second unmanaged daemon when the unit is down. For development without the unit, enable autostart and `pipeline/gpu_client.ensure_daemon()` starts one on demand (`HI3D_GPU_DAEMON_LOG` sets its log path).

`GET /api/config` reports which providers are live, the resolved Hi3D backend (`hi3d.backend`) and the masked Modal settings (`hi3d.modal`); the UI disables the FLUX toggle or the Hunyuan engine when credentials are missing, and an empty `KEY=` line in the EnvironmentFile overrides any `Environment=` value in a drop-in.

## Engines and quality

**TripoSR (local CPU)** — background removal with rembg, TripoSR at a marching-cubes resolution chosen by the detail slider:

| Detail | Resolution | Typical time |
| --- | --- | --- |
| Draft | 96³ | ~2 min |
| Balanced | 128³ | ~3 min |
| Fine | 160³ | ~4 min |
| High | 256³ | 5–8 min, ~6 GB RSS |

High also runs four-view FLUX generation, Humphrey smoothing and a front-view colour bake, and produces a coloured GLB (`COLOR_0`). Keep one High job at a time — it uses swap on this host.

**Hunyuan3D 2.1 (Kaggle GPU)** — the FLUX front view (or the source photo) is uploaded as a temporary private Kaggle dataset, a vendored Hunyuan3D 2.1 notebook runs on a T4 with the cached weights dataset attached, and the returned `textured_mesh.glb` is converted into the same scaled print exports. Set **Output → Geometry only** to skip the paint worker entirely: the run returns `white_mesh.glb`, finishes much faster, and uses less VRAM. Expect 15–30 minutes textured, less for geometry only, and one weekly GPU quota per run.

```bash
# build/refresh the 17.8 GB local weight cache and publish it as a private Kaggle dataset
/opt/modefy/.venv/bin/python pipeline/hunyuan_weights.py --dir /opt/modefy/weights-hunyuan \
  --publish --dataset-id defyracks/hunyuan3d-2-1-weights
```

`modefy-weights.service` serves that cache on `127.0.0.1:8111` behind a token so a GPU worker can fetch it instead of re-downloading; the same path is reachable by Kaggle kernels through the public funnel URL recorded in `/etc/modefy/hy3d-weights.url`.

> Hunyuan3D 2.1 and its outputs fall under the Tencent Hunyuan 3D 2.1 Community License, which excludes the UK, EU and South Korea. Review it before commercial use. Kaggle GPUs and internet also require a phone-verified Kaggle account; an unverified account runs with `torch 2.11.0+cpu` and no DNS.

### Hi3D v1.0

Pick **Hi3D v1.0** as the engine and choose the GPU provider explicitly with `HI3D_GPU_BACKEND`:

- `static`: send the reviewed photo to a configured Hi3D workspace that hosts [Hi3Dv1.0](https://github.com/hi3d-official/Hi3Dv1.0) and exposes an HTTP API (`HI3D_API_URL`, optional `HI3D_API_TOKEN`).
- `vast`: run the same HTTP API contract in the `docker-hi3d` image on a Vast.ai GPU from the pool daemon or the legacy Vast path.
- `modal`: run one one-shot Modal H200 Sandbox per confirmed job (below).

When `HI3D_GPU_BACKEND` is unset or empty, Modefy keeps the historic precedence: `static` when `HI3D_API_URL` is set, otherwise `vast`. An explicit value wins, invalid values fail with a clear error, and saving Modal tokens never switches an existing Vast or static backend. `server.ts` and `pipeline/run_job.py` share this resolver, and `GET /api/config` reports the resolved value as `hi3d.backend`. To roll back from Modal, set the backend to `vast` or `static` (or clear it) in the Modal H200 settings panel or `modefy.env`; the Vast and static paths are unchanged.

The static workspace generates the coarse mesh internally (Hi3D's `image_to_mesh` uses Hunyuan3D-2 mini) and returns a refined, geometry-only GLB, which Modefy converts to the same millimetre-scaled STL/OBJ/GLB and rigged exports as the other engines. Hi3D has no texture pass.

```bash
# config only; the pipeline needs no local model weights for this engine
HI3D_API_URL=https://<workspace-api>/
```

Hi3D requires an NVIDIA GPU with compute capability 8.0+ (Kaggle's free T4/P100 are below that floor) and its results carry the Hi3D Open License Agreement v1.0; commercial integrations must display "Powered by Hi3D 1.0". The wire contract the static and Vast backends implement is **docs/hi3d-api.md**.

#### Modal H200

Set `HI3D_GPU_BACKEND=modal` in `/etc/modefy/modefy.env`, or choose **Modal H200** in the left panel's **Modal H200** section. A direct Hi3D upload pauses in `review` and starts no GPU; only `POST /api/jobs/:id/confirm` (the review **Confirm** button or the assistant) queues the job and starts at most one H200 Sandbox. The review screen shows `Hi3D v1.0 · Modal H200`, hides the Vast GB10/RTX 5090D radios and shows the Sandbox timeout note. FLUX view jobs, Hunyuan, TripoSR and unconfirmed jobs never start a Sandbox. A resumed job with a valid `hi3d-refine` checkpoint (or a matching local `hi3d_refined.glb` or remote `result.json`) reuses the result and starts no Sandbox. The photo is sent to Modal for third-party processing on an H200.

Install once per host:

```bash
# install.sh creates .venv-modal from Python 3.11-3.13, installs modal==1.7.1,
# and sets MODAL_PY on modefy.service (and in a newly written modefy.env).
sudo ./install.sh
# Export MODAL_TOKEN_ID and MODAL_TOKEN_SECRET (and any MODAL_* overrides from
# /etc/modefy/modefy.env) in this shell first, then run with .venv-modal:
/opt/modefy/.venv-modal/bin/python pipeline/modal_hi3d.py build-image
/opt/modefy/.venv-modal/bin/python pipeline/modal_hi3d.py seed
/opt/modefy/.venv-modal/bin/python pipeline/modal_hi3d.py doctor
```

`./install.sh --skip-modal` skips `.venv-modal`; `./install.sh --check` reports the Modal interpreter and exits nonzero when no Python 3.11-3.13 is found unless `--skip-modal` is passed. `MODEFY_MODAL_PYTHON_BIN` selects a specific interpreter for the installer.

- `build-image` builds `docker-hi3d/Dockerfile` from the `docker-hi3d` context for `linux/amd64` with `BAKE_WEIGHTS=0` and `FLASH_ATTN_MAX_JOBS=4`, then publishes the named image `modefy-hi3d-runtime`. `BAKE_WEIGHTS` still defaults to `1` for Vast and GHCR builds.
- `seed` runs a Python 3.11 CPU Modal function (not the Python 3.10 runtime image used by Sandboxes, because Modal Functions do not support it) that runs `/app/bake_weights.py` against the persistent Volume v2 `modefy-hi3d-data`, verifies `bake-manifest.json` and commits the Volume. Re-running `seed` verifies a complete Volume and skips the download.
- `doctor` prints a JSON report and exits nonzero unless the named image, the Volume, the manifest and all five weight groups pass, `bake_weights.py --verify` passes in a Sandbox, `baked_in_image` is `false` (the image must not contain `/opt/hi3d-models/Hi3Dv1.0`, `/root/.cache/hy3dgen/bake-manifest.json` or `/opt/u2net-models/u2net.onnx`), the one-shot worker `/app/modal_job.py` is present (`worker_present: true`), and `rembg` and `onnxruntime` import in the image (`background_removal_present: true`).

Volume v2 layout (mounted at `/data` in the Sandbox):

- `hi3d-jobs/weights/hi3d`: `hi3d-official/Hi3Dv1.0` (8 files).
- `hi3d-jobs/weights/hy3dgen`: root for `HY3DGEN_MODELS`; holds `bake-manifest.json`, `tencent/Hunyuan3D-2mini/hunyuan3d-dit-v2-mini-turbo`, and `local/facebook/dinov2-large` plus `local/openai/clip-vit-large-patch14`.
- `hi3d-jobs/weights/u2net`: `u2net.onnx`.
- `hi3d-jobs/weights/hf`: `HF_HOME`.
- `hi3d-jobs/triton-cache`: persistent Triton JIT cache (`TRITON_CACHE_DIR`).
- `hi3d-jobs/<job-id>/`: transient `input.*`, `refined.glb`, `result.json` and `job.log` for one job.

The Sandbox is created with `gpu="H200"`, `runtime="gvisor"`, the named image, the Volume at `/data`, an explicit timeout and `python3 /app/modal_job.py` (the HTTP server is not started). The job environment sets `HI3D_WEIGHTS_REQUIRED=1`, `HI3D_LOCAL_FILES_ONLY=1`, `HI3D_WARM_TRITON=0` and the `/data/hi3d-jobs/weights/...` model paths. The default timeout is 1800 seconds (30 minutes), settable with `MODAL_SANDBOX_TIMEOUT`; the authorized live validation is capped at 1200 seconds (20 minutes). `MODAL_MAX_CONCURRENT_JOBS` defaults to `1` (clamped to 1-8) and is independent of the Vast pool. The worker exits when its job finishes and the runner terminates the Sandbox in `finally`; DELETE, the stall handler and boot reconciliation terminate it through `modal-sandbox.json` (or write `modal-cancel` while it is still creating). No warm container is kept. Modal bills H200 GPU time per second: Modal's published H200 SXM list rate was $0.001386/second (about $4.99/hour) at the time of writing, plus active CPU and memory; check modal.com/pricing.

Per-job input and output are deleted from Modal: the runner deletes the remote `hi3d-jobs/<job-id>/` folder and verifies it is gone after the host has verified the copied GLB and written the local result (`hi3d_refined.glb`, `hi3d_refined.glb.json`, `hi3d_remote.json`), or after a local `hi3d_modal_failure.log` is written when a started job fails. Failures before the Sandbox starts (for example missing tokens or seed) record the error in `modal-sandbox.json` and the job error instead. The weights and Triton cache are not per-job and persist.

The **Modal H200** settings panel saves `hi3dBackend`, `modalTokenId` and `modalTokenSecret` through `PUT /api/settings` to `$MODEFY_DATA/settings.json` (mode 0600), applied to the next pipeline spawn without a restart. Tokens must be 8-256 visible characters with no spaces; `GET /api/settings` and `GET /api/config` return only `••••` plus the last four characters, a `set` flag and a `source` (`settings` or `env`), never the raw value. Clearing a saved value falls back to `modefy.env`. `GET /api/config` adds `hi3d.backend` and `hi3d.modal` (`configured`, masked hints, `gpu: "H200"`, app/image/volume names, `maxConcurrent`, `timeoutSeconds`) while keeping `hi3d.apiUrl`, `hi3d.vast` and `hi3d.licenseNote`.

### Portrait likeness mode

Turn on **Portrait likeness** to make the result match the face in the photo instead of genericising it. The chain is:

1. `pipeline/face_prep.py` detects the largest face (insightface buffalo_l), crops it square with a 25% margin, restores and upscales it to 1024 px (RealESRGAN via spandrel, CodeFormer/GFPGAN when installed), and writes an ArcFace embedding (`identity.npy`).
2. `pipeline/flux_views.py` switches to an identity-preserving profile: change strength 0.20 (clamped to 0.10–0.35) and a prompt that forbids restyling the face.
3. `pipeline/run_job.py` uses the `portrait` quality preset: octree 384, 50 steps, 200k faces, 8 texture views at 1024 px, 4096 atlas kept.
4. With **ComfyUI finish** on, `pipeline/portrait_post.py` drives a ComfyUI instance through `comfyui/workflows/portrait-post.json` (photo-to-UV bake with `Fitting_Mesh_With_Multiview_Images`, remesh, export) and `portrait-render.json` (front render). Select **Local** (`COMFY_URL`, default `http://127.0.0.1:8188`) or **Vast.ai GPU** (`MODEFY_VAST_COMFY_URL`, no default — set it in the Vast.ai settings panel or through `modefy.env`; the Vast option is hidden until it is set) in the UI.
5. `pipeline/likeness_qa.py` scores the render against the source embedding (ArcFace cosine, default bar 0.60, `MODEFY_LIKENESS_BUDGET` attempts) and the best attempt is reported as `stats.likeness`.

Kaggle still generates every mesh; ComfyUI only post-processes. The face wheels and weights ship as a private dataset (`vendor/hunyuan-kaggle/env-dataset`, built by `build.sh`, attached through `MODEFY_FACE_ENV_REF`) because Kaggle has no custom Docker images.

## FLUX review pass

Multiview mode generates three angled views (left, right, back) and keeps the uploaded photo as the front reference. The review screen shows all four images, the prompt and the change strength; regenerate any view, edit the prompt or strength, or switch back to the single-image path before confirming.

- **Black Forest Labs** — async `POST /v1/flux-3.1-image` with `images` and `polling_url` polling, tried first.
- **Cloudflare Workers AI** — multipart call with `prompt` and `input_image_0`, the free fallback. Cloudflare has no FLUX 3.1, only FLUX.2.

**Nothing asks the model to build a figure.** The earlier prompt ended with "Full body, centered, neutral standing pose, feet visible" and defaulted the style to "clean stylized 3D-printable figurine"; on a cropped photo or an object those words make FLUX invent legs and feet to fill the frame. The prompt now keeps the photo's own subject, scale and crop, and forbids adding limbs or completing hidden parts. Both providers also keep the photo's aspect ratio instead of forcing a 1024 square (`BFL_FLUX_RESOLUTION` with `aspect_ratio: match_first_image`; Cloudflare gets a multiple-of-16 size at the photo's ratio).

FLUX has no numeric denoise/strength input, so **change from original** (0–1) is expressed through prompt directives: `≤0.2` keeps the photo almost unchanged, `0.5` is a light restyle, `≥0.75` takes creative freedom. The prompt and strength only affect the FLUX views — Hunyuan reconstructs from the images.

After confirmation, the three views plus the source are staged as a private Kaggle input dataset with `multiview=True`, and the notebook loads the Hunyuan3D-2mv checkpoint (falling back to single-view on any MV failure). The single-image path skips all of this and sends the photo directly. A Cloudflare 429/quota/neuron error marks the day exhausted in `/var/lib/modefy/flux-quota.json`, and requests then skip Cloudflare until BFL also fails.

## API

All routes are under `/Modefy`.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/healthz` | `{ok, active, queued}` |
| `GET` | `/api/config` | FLUX, Hunyuan and Hi3D provider status, including `hi3d.backend` and masked `hi3d.modal` |
| `GET` | `/api/settings` | masked provider settings, including Modal tokens and the Hi3D backend |
| `PUT` | `/api/settings` | save or clear provider settings (`hi3dBackend`, `modalTokenId`, `modalTokenSecret`, ...) |
| `GET` | `/api/jobs` | last 60 jobs, newest first |
| `POST` | `/api/jobs` | multipart upload: `image` (≤20 MB), `name`, `heightMm`, `quality`, `rig`, `base`, `detail`, `stylePrompt`, `changeStrength`, `path` (`direct`/`multiview`), `texture` (`on`/`off`), `engine` (`triposr`/`hunyuan`/`hi3d`) |
| `GET` | `/api/jobs/:id` | job record, progress, review views, chat and stats |
| `DELETE` | `/api/jobs/:id` | cancel a running job, delete a queued or finished one |
| `GET` | `/api/jobs/:id/image` | source photo |
| `GET` | `/api/jobs/:id/views/:name` | `front`, `left`, `right`, `back` review image |
| `GET` | `/api/jobs/:id/files/:name` | `model.stl`, `model.obj`, `model.glb`, `model-rigged.glb`, `view-*.png` |
| `POST` | `/api/jobs/:id/review` | update prompt, change strength, path, texture or height while in review |
| `POST` | `/api/jobs/:id/regenerate` | `{views?: ["left"], stylePrompt?, changeStrength?}` — rerun FLUX and return to review |
| `POST` | `/api/jobs/:id/confirm` | queue reconstruction from the reviewed images |
| `POST` | `/api/jobs/:id/chat` | `{message}` → stage assistant reply and any applied action |
| `POST` | `/api/client-error` | browser error reports, logged to the journal |

`DELETE` on a running job only marks it cancelled and leaves it in history; a second `DELETE` after the pipeline exits removes the directory. A direct API upload with no option fields defaults to `heightMm 100`, `quality balanced`, `detail 0.6`.

## SQL-Authoritative Job Tracking (v2)

Modefy v2 moves all job state to SQLite as the single source of truth. The server's `modefy.db` now contains three tables:

- **`jobs`** — all job metadata (status, progress, stage, phase, views, files index, chat, options, stats, timestamps, resumable flag)
- **`checkpoints`** — GPU stage checkpoints (stage, key, file_path, digest, meta_json) for resume
- **`artifacts`** — output file index (filename, rel_path, size_bytes, mime, stage) for fast listing

**Pipeline integration**: When the server spawns a pipeline subprocess, it passes `--server-url`, `--job-id`, and the full job metadata via stdin JSON. The pipeline initializes a `ModefyAPI` client and reports:
- **Progress**: `POST /api/jobs/:id/progress` with `{progress, stage, phase, message}` (also prints `@@PROGRESS` for backward compat)
- **Checkpoints**: `GET/POST /api/jobs/:id/checkpoints/:stage` for GPU stage resume
- **Artifacts**: `POST /api/jobs/:id/artifacts` registers each output file (model files, views, restyled image)

**Server reads**: `GET /api/jobs`, `GET /api/jobs/:id`, and all action handlers now read purely from SQLite — no filesystem glob/parse. `listJobs()` is a single `ORDER BY created_at DESC LIMIT 60` query. Startup stale-job recovery uses SQL only.

**Disk usage**: Binary blobs (GLB, STL, OBJ, PNG) stay on disk in `data/jobs/<id>/`. The `job.json` file is still written for backward compatibility but is no longer read by the API. The `checkpoint.json` file remains as a local fallback for the pipeline.

**Resume**: Pipeline passes `--resume`; `_checkpoint_get()` queries the server first, falls back to local `checkpoint.json`. Resume skips the GPU rental and re-runs only the local export stage.


## Deploy

For a fresh host, `install.sh` installs the OS tools, Bun dependencies, the Python 3.9 CPU environment, the Python 3.11 `.venv-modal` Modal client unless `--skip-modal` is passed, data/env directories and the `modefy` and `modefy-gpu` units. Run `sudo ./install.sh --check` first, then `sudo ./install.sh`; `./install.sh --help` lists the optional TripoSR, Kaggle, edge and weights-server pieces.

`deploy.sh` moves the tree to `/opt/modefy`, dereferences the weights symlink, installs Bun as `/usr/local/bin/bun-modefy`, refreshes SELinux labels and restarts the units. The app cannot live under `/root`, which is labelled `admin_home_t` for system units.

`modefy-gpu.service` runs `pipeline/gpu_daemon.py` with the venv Python, `Restart=always`, `EnvironmentFile=/etc/modefy/modefy.env` and `WorkingDirectory=/opt/modefy`. It binds `127.0.0.1:7691` only. The unit and env template set `HI3D_GPU_DAEMON_AUTOSTART=0`, so a job cannot spawn a second unmanaged daemon when the unit is down. `deploy.sh` reinstalls the unit from `deploy/modefy-gpu.service` before restarting it.

```bash
systemctl status modefy modefy-gpu modefy-edge modefy-weights
curl -s http://127.0.0.1:7691/health
curl -s http://127.0.0.1:7691/status
journalctl -u modefy -f
journalctl -u modefy-gpu -f
```

Restarting `modefy.service` kills a running pipeline job. Restart only when `/api/jobs` shows nothing running, and bump the client `?v=` when the bundle changes.

URLs: `http://8GB.defyracks.com/Modefy/` on the tailnet and `https://vps-thcu.taile9df55.ts.net/Modefy` over Tailscale HTTPS. Neither leaves the tailnet.

## Repository layout

```
server.ts                 Bun HTTP server, queue, job store, static files
edge.ts                   tailnet edge router for 8GB.defyracks.com
public/                   index.html, styles.css, app.js (source), dist/ (built bundles)
pipeline/run_job.py       reconstruction, repair, scaling, exports, rigging
pipeline/flux_views.py    Cloudflare/BFL view generation
pipeline/visual_hull.py   CPU silhouette hull constraint
pipeline/hunyuan_kaggle.py    Kaggle kernel driver
pipeline/hunyuan_weights.py   weight cache builder/publisher
pipeline/hi3d_api.py          Hi3D Kaggle-workspace HTTP client
pipeline/gpu_daemon.py        loopback GPU pool daemon (modefy-gpu.service)
pipeline/modal_hi3d.py        Modal H200 image/Volume setup, runner and lifecycle helper
pipeline/weights_server.py    token-guarded weight file server
deploy/modefy-gpu.service     production unit for the GPU pool daemon
deploy.sh                 host install/move script
docs/topology.md          deployment topology, ports and data flow
docs/hi3d-api.md          Hi3D workspace HTTP API contract
```

Not in the repository: the Python virtualenvs, `node_modules`, the TripoSR checkout, and every model weight directory — a fresh clone needs those set up separately.

## Troubleshooting

- **Progress stops at "Loading model"** — the venv or weights are missing; check `pipeline.log` in the job directory.
- **Client fix looks dead** — the browser is on an old bundle; bump `?v=` in `server.ts` and `index.html`, rebuild, then confirm the served script URL.
- **`WebGL context` error** — viewer creation is wrapped in try/catch and the upload flow still works; the stage shows "3D preview unavailable".
- **Job marked failed after a restart** — queue state is in memory only, so queued and running jobs are failed on boot with an "Interrupted" note. Interrupted render jobs are flagged `resumable`: press **Resume** (or say "resume" in the chat) to continue. The pipeline keeps a `checkpoint.json` in the job directory recording the finished Hi3D refine or Hunyuan/Kaggle GLB, keyed by a hash of the source photo and the generation settings, so a resume skips the GPU stage and only redoes the local export. Files already written (for example the raw `hi3d_refined.glb`) stay downloadable from an interrupted job.
- **Pipeline OOM-killed at export** — the host has 7 GB, so the non-watertight-mesh voxel repair coarsens its grid to stay under `MODEFY_VOXEL_CELL_BUDGET` (12M cells by default) and face capping falls back to `fast_simplification` when `pymeshlab` is absent. The refine GLB is checkpointed before the export runs, so the OOM costs only a local re-run, never a second GPU rental.
- **Hunyuan engine disabled** — `KAGGLE_USERNAME`/`KAGGLE_API_TOKEN` missing, or `/api/config` says the account is not verified for GPU/internet.
- **Hi3D not configured**: `/api/config` shows the resolved `hi3d.backend`; for `modal`, check `hi3d.modal.configured` (both tokens set), the named image and the seeded Volume with `doctor`. For `vast`, check `VAST_API_KEY` and `HI3D_VAST_IMAGE`; for `static`, check `HI3D_API_URL`.
- **Modal H200 setup or job failure**: run `/opt/modefy/.venv-modal/bin/python pipeline/modal_hi3d.py doctor` and read its JSON `errors` and stderr. Each message names the fix:
  1. ``the Modal image 'modefy-hi3d-runtime' does not exist; build it with `python pipeline/modal_hi3d.py build-image` ``: run `build-image`.
  2. ``the Modal Volume 'modefy-hi3d-data' does not exist; seed it with `python pipeline/modal_hi3d.py seed` ``: run `seed`.
  3. ``the Modal Volume 'modefy-hi3d-data' has no weight manifest at /data/hi3d-jobs/weights/hy3dgen/bake-manifest.json; seed it with `python pipeline/modal_hi3d.py seed` ``: run `seed`.
  4. ``the weight manifest on Volume 'modefy-hi3d-data' is missing weight group(s) ...; seed it with `python pipeline/modal_hi3d.py seed` ``: run `seed` again.
  5. ``the image 'modefy-hi3d-runtime' contains baked weights (/opt/hi3d-models/Hi3Dv1.0); rebuild it with `python pipeline/modal_hi3d.py build-image` ``: rebuild the no-bake image.
  6. `Modal authentication failed: set MODAL_TOKEN_ID and MODAL_TOKEN_SECRET (or configure them in Modefy settings).` (followed by the Modal SDK error): save both tokens in the Modal H200 settings panel or `modefy.env`.
  7. `the Modal SDK is not installed for this interpreter; run this helper with .venv-modal/bin/python (modal==1.7.1, Python 3.11+)`: run `install.sh` or call the helper with `.venv-modal/bin/python`.
  8. `Hi3D_GPU_BACKEND=modal requires MODAL_PY to point at an executable Python 3.11+ interpreter for the Modal SDK (got '...'). Run install.sh to create .venv-modal or set MODAL_PY in /etc/modefy/modefy.env.`: fix `MODAL_PY` or run `install.sh`.
  9. `HI3D_WEIGHTS_REQUIRED=1 and weight manifest ... is missing; seed the persistent volume before running a job (no weight download on the GPU)`: run `seed` before starting a job.
  10. `the image 'modefy-hi3d-runtime' has no /app/bake_weights.py; rebuild it`: rebuild with `build-image`.
  11. ``bake_weights.py --verify failed in the doctor Sandbox (exit 1); seed the Volume with `python pipeline/modal_hi3d.py seed` ``: run `seed`.
  12. `the doctor Sandbox exited 1 without confirming the weights`: rerun `doctor` after `seed`; check the image and Volume names.
  13. A job-time guard before Sandbox creation reports ``the Modal Volume 'modefy-hi3d-data' has no weight manifest at hi3d-jobs/weights/hy3dgen/bake-manifest.json; seed it with `python pipeline/modal_hi3d.py seed` before creating an H200 Sandbox``. If DELETE cannot terminate the Sandbox, the API answers 502 with the `Modal terminate helper failed:` or `Could not start Modal terminate with MODAL_PY` error and keeps the job cancelled.
