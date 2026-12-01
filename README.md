# Modefy

Turn one photo into a print-ready 3D model. Upload a PNG, JPG, WebP or HEIC, pick a height and a detail level, and get a watertight, millimetre-scaled mesh as **STL** (print), **OBJ**, **GLB** (Three.js / Blender) and a **rigged GLB** with a humanoid armature.

Modefy runs on a small CPU VPS and exposes a single-page Three.js viewer: solid, wireframe and normals modes, snapshot rendering, job history, and a lightbox for the generated reference views.

```
photo ──► background removal ──► reconstruction ──► repair ──► scale + flat base ──► STL / OBJ / GLB / rigged GLB
```

## What it does

- **Two engines.** TripoSR on local CPU (about 3 minutes per model) and Hunyuan3D 2.1 on Kaggle T4 GPUs for textured output (about 15–30 minutes).
- **Print-first geometry.** Uniform scale to the requested height (20–300 mm), optional flat-base boolean cut, watertight check, winding consistency, volume and triangle count in a printability report.
- **Rig for Blender.** A 20-bone humanoid armature with four-weight skin when the shape is humanoid, otherwise a single prop bone. Imports directly as a skinned mesh plus armature.
- **Optional FLUX pass.** A style prompt drives front/left/right/back views through Cloudflare Workers AI (BFL fallback); the front view feeds reconstruction and a CPU visual hull constrains the result.
- **Phone-friendly uploads.** The browser decodes and downscales to 1600 px JPEG where it can; HEIC that the browser cannot read is converted server-side with pillow-heif.
- **One job at a time.** Jobs queue in-process, report progress through `job.json` and a SQLite index, and can be cancelled or deleted.

## Stack

| Layer | Choice |
| --- | --- |
| Server | Bun + TypeScript, `Bun.serve`, one process |
| Job store | `job.json` per job plus SQLite index at `/var/lib/modefy/modefy.db` |
| Viewer | Three.js (solid / wireframe / normals, snapshot), classic IIFE bundle |
| Reconstruction | TripoSR (CPU, local weights) and Hunyuan3D 2.1 via Kaggle |
| Imaging | rembg `u2netp`, Pillow, pillow-heif |
| Mesh | trimesh 4.12, manifold3d, PyMCubes (torchmcubes shim) |
| Imaging models | Cloudflare Workers AI FLUX 2 Klein, Black Forest Labs fallback |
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
# FLUX image generation: Cloudflare Workers AI first, BFL fallback
CLOUDFLARE_ACCOUNT_ID=...
CLOUDFLARE_API_TOKEN=...
CF_FLUX_MODEL=@cf/black-forest-labs/flux-2-klein-9b
BFL_API_KEY=...
BFL_FLUX_MODEL=flux-2-klein-9b
FLUX_PROVIDER=auto          # auto | cloudflare | bfl
FLUX_SEED=...               # optional reproducibility

# Hunyuan3D 2.1 engine on Kaggle GPUs
KAGGLE_USERNAME=...
KAGGLE_API_TOKEN=...
KAGGLE_BIN=/opt/modefy/.venv-kaggle/bin/kaggle
KAGGLE_ACCELERATOR=NvidiaTeslaT4
KAGGLE_WEIGHTS_DATASET=owner/dataset
HY3D_WEIGHTS_DIR=/opt/modefy/weights-hunyuan
```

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

**Hunyuan3D 2.1 (Kaggle GPU)** — the FLUX front view (or the source photo) is uploaded as a temporary private Kaggle dataset, a vendored Hunyuan3D 2.1 notebook runs on a T4 with the cached weights dataset attached, and the returned `textured_mesh.glb` is converted into the same scaled print exports. Expect 15–30 minutes and one weekly GPU quota per run.

```bash
# build/refresh the 17.8 GB local weight cache and publish it as a private Kaggle dataset
/opt/modefy/.venv/bin/python pipeline/hunyuan_weights.py --dir /opt/modefy/weights-hunyuan \
  --publish --dataset-id defyracks/hunyuan3d-2-1-weights
```

`modefy-weights.service` serves that cache on `127.0.0.1:8111` behind a token so a GPU worker can fetch it instead of re-downloading; the same path is reachable by Kaggle kernels through the public funnel URL recorded in `/etc/modefy/hy3d-weights.url`.

> Hunyuan3D 2.1 and its outputs fall under the Tencent Hunyuan 3D 2.1 Community License, which excludes the UK, EU and South Korea. Review it before commercial use. Kaggle GPUs and internet also require a phone-verified Kaggle account; an unverified account runs with `torch 2.11.0+cpu` and no DNS.

## FLUX view pass

When enabled, the pipeline generates front, left, right and back views:

- **Cloudflare Workers AI** — multipart call with `prompt` and `input_image_0`.
- **Black Forest Labs** — async `/v1/<model>` with `polling_url` polling.

A Cloudflare 429, quota or neuron error writes the day's date to `/var/lib/modefy/flux-quota.json`, and later jobs go straight to BFL for the rest of the day. If both providers fail, the job continues from the original photo and records the reason in its stats. The CPU visual hull intersects the front-view reconstruction with the side silhouettes; it constrains the result but does not add real surface detail beyond TripoSR's native 256³.

## API

All routes are under `/Modefy`.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/healthz` | `{ok, active, queued}` |
| `GET` | `/api/config` | FLUX and Hunyuan provider status |
| `GET` | `/api/jobs` | last 60 jobs, newest first |
| `POST` | `/api/jobs` | multipart upload: `image` (≤20 MB), `name`, `heightMm`, `quality`, `rig`, `base`, `detail`, `stylePrompt`, `useFlux`, `engine` |
| `GET` | `/api/jobs/:id` | job record, progress and stats |
| `DELETE` | `/api/jobs/:id` | cancel a running job, delete a queued or finished one |
| `GET` | `/api/jobs/:id/image` | source photo |
| `GET` | `/api/jobs/:id/files/:name` | `model.stl`, `model.obj`, `model.glb`, `model-rigged.glb`, `view-*.png` |
| `POST` | `/api/client-error` | browser error reports, logged to the journal |

`DELETE` on a running job only marks it cancelled and leaves it in history; a second `DELETE` after the pipeline exits removes the directory. A direct API upload with no option fields defaults to `heightMm 100`, `quality balanced`, `detail 0.6`.

## Deploy

`deploy.sh` moves the tree to `/opt/modefy`, dereferences the weights symlink, installs Bun as `/usr/local/bin/bun-modefy`, refreshes SELinux labels and restarts the units. The app cannot live under `/root`, which is labelled `admin_home_t` for system units.

```bash
systemctl status modefy modefy-edge modefy-weights
journalctl -u modefy -f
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
pipeline/weights_server.py    token-guarded weight file server
deploy.sh                 host install/move script
docs/topology.md          deployment topology, ports and data flow
```

Not in the repository: the Python virtualenvs, `node_modules`, the TripoSR checkout, and every model weight directory — a fresh clone needs those set up separately.

## Troubleshooting

- **Progress stops at "Loading model"** — the venv or weights are missing; check `pipeline.log` in the job directory.
- **Client fix looks dead** — the browser is on an old bundle; bump `?v=` in `server.ts` and `index.html`, rebuild, then confirm the served script URL.
- **`WebGL context` error** — viewer creation is wrapped in try/catch and the upload flow still works; the stage shows "3D preview unavailable".
- **Job marked failed after a restart** — queue state is in memory only; queued and running jobs are failed on boot with an "Interrupted" note.
- **Hunyuan engine disabled** — `KAGGLE_USERNAME`/`KAGGLE_API_TOKEN` missing, or `/api/config` says the account is not verified for GPU/internet.
