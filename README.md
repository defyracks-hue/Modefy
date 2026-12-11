# Modefy

Turn one photo into a print-ready 3D model. Upload a PNG, JPG, WebP or HEIC, pick a height and a detail level, and get a watertight, millimetre-scaled mesh as **STL** (print), **OBJ**, **GLB** (Three.js / Blender) and a **rigged GLB** with a humanoid armature.

Modefy runs on a small CPU VPS and exposes a single-page Three.js viewer: solid, wireframe and normals modes, snapshot rendering, job history, and a lightbox for the generated reference views.

```
photo ──► background removal ──► reconstruction ──► repair ──► scale + flat base ──► STL / OBJ / GLB / rigged GLB
```

## What it does

- **Three engines.** TripoSR on local CPU (about 3 minutes per model), Hunyuan3D 2.1 on Kaggle T4 GPUs for textured output (about 15–30 minutes), and Hi3D v1.0 high-resolution geometry sent to a Kaggle workspace's HTTP API.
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

# Hi3D v1.0 engine via a Kaggle workspace's HTTP API
HI3D_API_URL=https://...       # enables the Hi3D engine
HI3D_API_TOKEN=...             # Bearer token the GPU server requires (per-rental)
HI3D_STEPS=25                  # num_inference_steps sent to the workspace
HI3D_SCHEDULER=heun            # heun (default) or euler; euler is ~2x faster on refinement
HI3D_UP_AXIS=z                 # z (default) or y: Hi3D's GLB measures Y-up (see docs/hi3d-api.md)
HI3D_TIMEOUT_SECONDS=5400
HI3D_POLL_SECONDS=20

# Vast.ai GPU pool daemon (modefy-gpu.service, loopback 127.0.0.1:7691)
VAST_API_KEY=...               # the daemon is the single owner of Vast rentals
HI3D_GPU_DAEMON_PORT=7691      # loopback only; the server proxies it
HI3D_GPU_DAEMON_AUTOSTART=0    # never spawn a second, unmanaged daemon
# HI3D_VAST_STATE_PATH=/var/lib/modefy/hi3d-vast.sqlite3
```

The `modefy-gpu.service` unit reads the same EnvironmentFile. Its daemon owns every Vast rental and lease decision; `server.ts` and the pipeline talk to it at `http://127.0.0.1:7691` and never call Vast for pool lifecycle themselves. The daemon is unauthenticated on purpose and must stay on loopback. The unit and env template set `HI3D_GPU_DAEMON_AUTOSTART=0`, so a job cannot start a second unmanaged daemon when the unit is down. For development without the unit, enable autostart and `pipeline/gpu_client.ensure_daemon()` starts one on demand (`HI3D_GPU_DAEMON_LOG` sets its log path).

`GET /api/config` reports which providers are live; the UI disables the FLUX toggle or the Hunyuan engine when credentials are missing, and an empty `KEY=` line in the EnvironmentFile overrides any `Environment=` value in a drop-in.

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

### Hi3D v1.0 (Kaggle workspace API)

Pick **Hi3D v1.0** as the engine to send the reviewed photo to a Kaggle workspace that hosts [Hi3Dv1.0](https://github.com/hi3d-official/Hi3Dv1.0) and exposes an HTTP API. The workspace generates the coarse mesh internally (Hi3D's `image_to_mesh` uses Hunyuan3D-2 mini) and returns a refined, geometry-only GLB, which Modefy converts to the same millimetre-scaled STL/OBJ/GLB and rigged exports as the other engines. Hi3D has no texture pass.

```bash
# config only; the pipeline needs no local model weights for this engine
HI3D_API_URL=https://<workspace-api>/
```

Hi3D requires an NVIDIA GPU with compute capability 8.0+ (Kaggle's free T4/P100 are below that floor) and its results carry the Hi3D Open License Agreement v1.0 — commercial integrations must display "Powered by Hi3D 1.0". The wire contract the workspace must implement is **docs/hi3d-api.md**.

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
| `GET` | `/api/config` | FLUX and Hunyuan provider status |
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

For a fresh host, `install.sh` installs the OS tools, Bun dependencies, the Python 3.9 CPU environment, data/env directories and the `modefy` and `modefy-gpu` units. Run `sudo ./install.sh --check` first, then `sudo ./install.sh`; `./install.sh --help` lists the optional TripoSR, Kaggle, edge and weights-server pieces.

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
