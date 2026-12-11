# Modefy Technical Specification

## System Overview

Modefy is a photo-to-3D-model pipeline that converts a single 2D photograph into a print-ready 3D model (STL, OBJ, GLB, rigged GLB). It runs on a small CPU VPS with optional GPU acceleration via Kaggle T4 or a Hi3D Kaggle workspace.

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                           MODEFY SYSTEM                                      │
├─────────────────────────────────────────────────────────────────────────────┤
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────┐    ┌─────────────┐  │
│  │   Browser   │───▶│  Bun Server │───▶│   Pipeline  │───▶│  GPU/Cloud  │  │
│  │  (Three.js) │    │  (Bun/TS)   │    │  (Python)   │    │  (Kaggle/   │  │
│  │  Viewer     │    │  :7690      │    │  run_job.py │    │   Vast.ai)  │  │
│  └─────────────┘    └──────┬──────┘    └──────┬──────┘    └──────┬──────┘  │
│                            │                   │                   │         │
│                     ┌──────▼──────┐            │            ┌──────▼──────┐ │
│                     │  SQLite DB  │            │            │  GPU Pool   │ │
│                     │  (modefy.db)│            │            │  Daemon     │ │
│                     │  jobs,      │            │            │  :7691      │ │
│                     │  checkpoints│            │            │             │ │
│                     │  artifacts  │            │            └─────────────┘ │
│                     └─────────────┘            │                           │
└─────────────────────────────────────────────────────────────────────────────┘
```

## Core Components

### 1. Bun Server (`server.ts`)
- **Port**: 7690 (internal), exposed via Tailscale HTTPS
- **Framework**: Bun.serve, single process
- **Responsibilities**:
  - HTTP API (`/Modefy/*`)
  - Job queue management (in-memory + SQLite)
  - Static file serving (Three.js viewer)
  - Pipeline subprocess spawning
  - GPU pool client (via `gpu_client.py`)
  - Static asset serving with versioned bundles

### 2. Pipeline (`pipeline/run_job.py`)
- **Entry point**: `--dir`, `--image`, `--stage`, `--server-url`, `--job-id`
- **Stages**: `views` (FLUX), `render` (reconstruction), `restyle` (FLUX restyle)
- **Engines**: TripoSR (local CPU), Hunyuan3D 2.1 (Kaggle), Hi3D v1.0 (Kaggle workspace)
- **Output**: STL, OBJ, GLB, rigged GLB, view images, restyled image
- **Checkpointing**: `checkpoint.json` (local) + HTTP API (server)

### 3. SQLite Database (`/var/lib/modefy/modefy.db`)
```sql
jobs (
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  status TEXT NOT NULL,           -- queued|running|review|done|failed|cancelled
  name TEXT NOT NULL,
  engine TEXT NOT NULL,
  options TEXT NOT NULL,          -- JSON
  stats TEXT,                     -- JSON
  progress INTEGER DEFAULT 0,
  stage TEXT DEFAULT '',
  phase TEXT,                     -- views|render|review|restyle
  views TEXT,                     -- JSON
  files TEXT,                     -- JSON (artifact index)
  chat TEXT,                      -- JSON (last 80 messages)
  source TEXT,
  error TEXT,
  updated_at TEXT,
  resumable INTEGER DEFAULT 0
)

checkpoints (
  job_id TEXT NOT NULL,
  stage TEXT NOT NULL,            -- hunyuan-kaggle, hi3d-refine, views
  key TEXT NOT NULL,              -- fingerprint hash
  file_path TEXT NOT NULL,
  digest TEXT NOT NULL,           -- SHA256 of file
  meta_json TEXT,                 -- JSON (URL, prepare report, etc.)
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (job_id, stage, key),
  FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
)

artifacts (
  job_id TEXT NOT NULL,
  filename TEXT NOT NULL,
  rel_path TEXT NOT NULL,
  size_bytes INTEGER NOT NULL,
  mime TEXT NOT NULL,
  stage TEXT NOT NULL,
  created_at TEXT NOT NULL,
  PRIMARY KEY (job_id, filename),
  FOREIGN KEY (job_id) REFERENCES jobs(id) ON DELETE CASCADE
)
```

### 4. GPU Pool Daemon (`pipeline/gpu_daemon.py`, `modefy-gpu.service`)
- **Port**: 127.0.0.1:7691 (loopback only)
- **Responsibilities**:
  - Vast.ai rental lifecycle (single owner)
  - Lease management (acquire/heartbeat/release)
  - Instance state persistence (`/var/lib/modefy/hi3d-vast.sqlite3`)
- **API** (loopback only):
  - `GET /status` — assignments, instances
  - `POST /acquire` — `{jobId, gpu}` → `{url, apiToken}`
  - `POST /heartbeat` — `{jobId}`
  - `POST /release` — `{jobId}`
  - `POST /sweep` — `--queue-busy` flag
  - `POST /start|stop|destroy` — Vast actions

## Job Lifecycle

```
┌─────────┐     ┌─────────┐     ┌─────────┐     ┌─────────┐     ┌─────────┐
│ UPLOAD  │────▶│ REVIEW  │────▶│ QUEUED  │────▶│ RUNNING │────▶│  DONE   │
│ (POST   │     │ (views/ │     │         │     │ (GPU/   │     │ (STL,   │
│ /jobs)  │     │ restyle)│     │         │     │  local) │     │ OBJ,    │
└─────────┘     └─────────┘     └─────────┘     └─────────┘     │ GLB,    │
        ▲                                                          │ rigged) │
        │                   CANCEL/DELETE                          └────┬────┘
        └────────────────────────────────────────────────────────────┘
```

**Status Transitions**:
- `queued` → `running` (drain picks up job)
- `running` → `review` (views stage complete) / `done` / `failed`
- `review` → `queued` (confirm) / `running` (regenerate views)
- `running` → `cancelled` (DELETE) / `failed` (exception)
- `queued`/`running` → `failed` on server restart (`resumable=true`)

**Resume Logic**:
- Checkpoints stored in `checkpoints` table + `checkpoint.json` (local fallback)
- Key = SHA256(source + settings + views)
- Resume skips GPU stage, reuses cached GLB, re-runs local export only

## API Contract (`/Modefy/*`)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/healthz` | `{ok, active, queued}` |
| GET | `/api/config` | Provider status (FLUX, Hunyuan, Hi3D) |
| GET | `/api/jobs` | Last 60 jobs, newest first |
| POST | `/api/jobs` | Create job (multipart upload) |
| GET | `/api/jobs/:id` | Job record + progress + chat |
| DELETE | `/api/jobs/:id` | Cancel running / delete finished |
| GET | `/api/jobs/:id/image` | Source photo |
| GET | `/api/jobs/:id/views/:name` | Review view images |
| GET | `/api/jobs/:id/files/:name` | Model files (STL, OBJ, GLB, rigged) |
| POST | `/api/jobs/:id/progress` | Pipeline progress update |
| POST | `/api/jobs/:id/checkpoints/:stage` | GET/POST checkpoints |
| POST | `/api/jobs/:id/artifacts` | Register artifact |
| GET | `/api/jobs/:id/artifacts` | List artifacts |
| POST | `/api/jobs/:id/review` | Update review settings |
| POST | `/api/jobs/:id/regenerate` | Rerun FLUX views |
| POST | `/api/jobs/:id/confirm` | Queue reconstruction |
| POST | `/api/jobs/:id/chat` | Stage assistant chat |
| POST | `/api/client-error` | Browser error reports |

### Pipeline-to-Server Protocol
Pipeline reads from stdin at startup:
```json
{
  "id": "job-id",
  "createdAt": "...",
  "status": "queued",
  "name": "...",
  "engine": "hunyuan",
  "options": {...},
  "views": {...},
  "source": "input.png",
  "phase": "render",
  "requestedViews": ["left","right","back"],
  "viewProvider": "bfl",
  "restyled": {...},
  "resumable": false
}
```

Pipeline calls server HTTP API:
- `POST /api/jobs/:id/progress` — `{progress, stage, phase, message, error}`
- `GET/POST /api/jobs/:id/checkpoints/:stage` — checkpoint get/put
- `POST /api/jobs/:id/artifacts` — `{filename, rel_path, size_bytes, mime, stage}`

## Pipeline Engines

### TripoSR (Local CPU)
- **Weights**: `/opt/modefy/weights` (TripoSR checkpoint)
- **Resolution**: 96/128/160/256 (draft/balanced/fine/high)
- **Time**: 2–8 min, ~6 GB RSS at high
- **Output**: STL, OBJ, GLB, rigged GLB

### Hunyuan3D 2.1 (Kaggle T4)
- **Weights**: Private Kaggle dataset (`KAGGLE_WEIGHTS_DATASET`)
- **Local cache**: `/opt/modefy/weights-hunyuan` (17.8 GB)
- **Mode**: `direct` (single photo) or `multiview` (4 views)
- **Texture**: `on` (textured) / `off` (geometry only)
- **Time**: 15–30 min (textured), faster for geometry
- **Output**: `textured_mesh.glb` / `white_mesh.glb` → converted to STL/OBJ/GLB/rigged
- **Portrait mode**: Face prep (insightface) + ComfyUI post (UV bake + render)

### Hi3D v1.0 (Kaggle Workspace)
- **API**: `HI3D_API_URL` (Kaggle workspace HTTP API)
- **GPU**: T4/P100/A100 via Vast.ai (pool daemon manages)
- **Output**: Geometry-only GLB (refined mesh)
- **License**: Hi3D Open License v1.0 — "Powered by Hi3D 1.0" required

## FLUX Image Generation

| Provider | Model | Auth | Notes |
|----------|-------|------|-------|
| BFL | `flux-3.1-image` | `BFL_API_KEY` | Async, polling URL, aspect match |
| Cloudflare | `@cf/black-forest-labs/flux-2-klein-9b` | `CLOUDFLARE_*` | Free fallback, FLUX.2 only |

**Strength mapping (0–1)**:
- ≤0.2: Keep photo almost unchanged
- 0.2–0.45: Light restyle
- 0.45–0.7: Moderate restyle
- ≥0.75: Creative freedom

**Multiview**: Generates left, right, back; front = source photo. Review gate before Kaggle.

## Checkpointing & Resume

**Checkpoint Key** = SHA256(v1, stage, settings, inputs[])
- `hunyuan-kaggle`: `{engine, portrait, HUNYUAN_KEY_FIELDS, views}` + `[mesh_input, prepared]`
- `hi3d-refine`: `{engine: "hi3d", REFINE_KEY_FIELDS}` + `[mesh_input]`
- `views`: FLUX prompt + strength + source

**Storage**:
- Server: `checkpoints` table (authoritative)
- Local: `checkpoint.json` in job dir (fallback for offline resume)
- Legacy adoption: `hi3d_refined.glb` + `.json` sidecar

**Resume Flow**:
1. Pipeline starts with `--resume`
2. `_checkpoint_get(stage, keys)` → API → local fallback
3. If found: skip GPU, reuse GLB, run local export only
4. If not found: run GPU, `_checkpoint_put()` on success

## Artifact Management

**Registered Artifacts** (via `POST /api/jobs/:id/artifacts`):
| Stage | Filename | MIME |
|-------|----------|------|
| views | view-front.png, view-left.png, etc. | image/png |
| restyle | restyled.png | image/png |
| render | model.stl, model.obj, model.glb, model-rigged.glb | model/stl, model/obj, model/gltf-binary |
| render | face-restored.png | image/png |
| render | hi3d_refined.glb | model/gltf-binary |

**File Storage**:
- Binary blobs: `data/jobs/:id/` (job directory)
- Metadata: `artifacts` table + `jobs.files` JSON (backward compat)
- Served via `GET /api/jobs/:id/files/:name`

## Deployment

### Requirements
- **OS**: Ubuntu 22.04+ (systemd)
- **Runtime**: Bun 1.4+, Python 3.9 (CPU torch), `/opt/modefy/.venv`
- **Data**: `/var/lib/modefy` (jobs, SQLite, rembg weights)
- **Weights**: `/opt/modefy/weights` (TripoSR), `/opt/modefy/weights-hunyuan` (Hunyuan cache)

### Systemd Units
| Unit | Description | Port |
|------|-------------|------|
| `modefy.service` | Main server | 7690 |
| `modefy-gpu.service` | GPU pool daemon | 7691 |
| `modefy-edge.service` | Tailscale edge router | 443 |
| `modefy-weights.service` | Weight file server | 8111 |

### Environment File (`/etc/modefy/modefy.env`, mode 0600)
```bash
# FLUX
BFL_API_KEY=...
BFL_FLUX_MODEL=flux-3.1-image
CLOUDFLARE_ACCOUNT_ID=...
CLOUDFLARE_API_TOKEN=...
CF_FLUX_MODEL=@cf/black-forest-labs/flux-2-klein-9b
BFL_FLUX_RESOLUTION=2MP
BFL_FLUX_MODE=quality
FLUX_PROVIDER=auto
FLUX_SEED=...

# Hunyuan
KAGGLE_USERNAME=...
KAGGLE_API_TOKEN=...
KAGGLE_BIN=/opt/modefy/.venv-kaggle/bin/kaggle
KAGGLE_WEIGHTS_DATASET=owner/dataset
HY3D_WEIGHTS_DIR=/opt/modefy/weights-hunyuan

# Hi3D
HI3D_API_URL=https://...
HI3D_API_TOKEN=...
HI3D_STEPS=25
HI3D_SCHEDULER=heun
HI3D_UP_AXIS=z
HI3D_VAST_IMAGE=ghcr.io/you/modefy-hi3d:latest

# Vast GPU Pool
VAST_API_KEY=...
HI3D_GPU_DAEMON_PORT=7691
HI3D_GPU_DAEMON_AUTOSTART=0
```

### Install
```bash
sudo ./install.sh --check    # dry run
sudo ./install.sh            # install deps, units, env, dirs
./deploy.sh                  # move to /opt/modefy, install bun, restart units
```

### Health Checks
```bash
systemctl status modefy modefy-gpu
curl -s http://127.0.0.1:7690/Modefy/healthz
curl -s http://127.0.0.1:7691/status   # GPU pool
journalctl -u modefy -f
journalctl -u modefy-gpu -f
```

## URLs
- Tailnet: `http://8GB.defyracks.com/Modefy/`
- Tailscale HTTPS: `https://vps-thcu.taile9df55.ts.net/Modefy/`

## Repository Layout
```
server.ts                 # Bun server, queue, job store, static files
edge.ts                   # Tailscale edge router
public/                   # index.html, styles.css, app.js, dist/
pipeline/
  run_job.py              # Main pipeline orchestrator
  api.py                  # ModefyAPI HTTP client
  flux_views.py           # FLUX view/restyle generation
  visual_hull.py          # CPU silhouette hull constraint
  hunyuan_kaggle.py       # Kaggle kernel driver
  hunyuan_weights.py      # Weight cache builder/publisher
  hi3d_api.py             # Hi3D workspace HTTP client
  gpu_daemon.py           # GPU pool daemon
  gpu_client.py           # Pool client
  gpu_pool.py             # Pool logic
  gpu_manager.py          # Max parallel logic
  vast_hi3d.py            # Legacy Vast path
  face_prep.py            # Face detection/restoration
  portrait_post.py        # ComfyUI post-processing
  likeness_qa.py          # ArcFace scoring
  comfy_post.py           # ComfyUI client
  weights_server.py       # Token-guarded weight server
deploy/
  modefy-gpu.service      # GPU daemon unit
  deploy.sh               # Host install script
docs/
  topology.md             # Deployment topology, ports, data flow
  hi3d-api.md             # Hi3D workspace API contract
```

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| Progress stops at "Loading model" | Venv/weights missing | Check `pipeline.log` in job dir |
| Client fix looks dead | Old bundle | Bump `?v=` in `server.ts` + `index.html`, `bun run build` |
| `WebGL context` error | Browser GL issue | Viewer wrapped in try/catch; upload still works |
| Job failed after restart | Queue state in memory | Queued/running → failed "Interrupted"; press Resume |
| Pipeline OOM at export | 7 GB host limit | Voxel grid coarsens (`MODEFY_VOXEL_CELL_BUDGET`); checkpoint saves GLB |
| Hunyuan disabled | KAGGLE_* missing | Check `/api/config` |
| FLUX quota exhausted | Cloudflare 429 | `flux-quota.json` day exhausted; skips to BFL |
| Hi3D GPU unavailable | Vast quota/Vast down | Check GPU pool status `/status` |

## License
Modefy source code is MIT licensed. Engine outputs carry their respective licenses:
- TripoSR: MIT
- Hunyuan3D 2.1: Tencent Community License (excludes UK/EU/KR)
- Hi3D v1.0: Hi3D Open License v1.0 ("Powered by Hi3D 1.0" required)
- FLUX: BFL/Cloudflare terms