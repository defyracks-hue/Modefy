# Hi3D v1.0 via a Kaggle workspace's HTTP API

Hi3D v1.0 ([hi3d-official/Hi3Dv1.0](https://github.com/hi3d-official/Hi3Dv1.0)) refines a
coarse mesh into high-resolution, geometry-only output, conditioned on a reference
image. A Modefy job can send its reviewed photo to a Kaggle workspace that hosts Hi3D
and exposes the HTTP API below, instead of running local TripoSR or the Hunyuan3D boards.

Modefy ships a client-only integration. The workspace that actually runs Hi3D is a
separate deployment; this page is the contract it must implement so Modefy can talk to it.

## GPU note

Hi3D v1.0 requires an NVIDIA GPU with compute capability **8.0 or newer** (the README's
measured stack used a 96 GB H20). Kaggle's free T4 (7.5) and P100 (6.0) are below that
floor, so the workspace needs a supported card. Modefy is geometry-only for this engine
(Hi3D produces no texture).

## HTTP API

Base URL: `HI3D_API_URL`. Optional `HI3D_API_TOKEN` is sent as `Authorization: Bearer <token>`.
Only `multipart/form-data` and JSON are used; responses are JSON unless noted.

### `POST {base}/jobs` — submit

Body: `image` (file), `resolution` (`512`|`1024`|`1536`, default `1024`),
`num_inference_steps` (default `25`), optional `seed` (int).

`201`:

```json
{ "id": "job-1" }
```

### `GET {base}/jobs/{id}` — poll

`200`:

```json
{
  "id": "job-1",
  "status": "queued | running | done | failed",
  "progress": 42,
  "error": "optional message",
  "glb_url": "https://.../refined.glb"
}
```

- `progress` is 0–100.
- `glb_url` is optional; if present it is the direct download link for the refined GLB
  when `status` is `done`.

### `GET {base}/jobs/{id}/output` — download

When `status` is `done` and no `glb_url` was given, Modefy fetches the binary
`refined.glb` here (`200`, `application/octet-stream`).

### Guarantees Modefy relies on

- The workspace generates its own coarse mesh internally (Hi3D's
  `demo/image_to_mesh.py` paths Hunyuan3D-2 mini coarse, then refinement). Modefy sends
  only the image and the resolution/steps/seed settings.
- The returned GLB is a single geometry mesh (or a scene of meshes), **Z-up** (height
  along `+Z`), recentered and unit-normalized. Hi3D's native output is recentered and
  normalized to unit maximum radius, so Modefy scales it to the requested millimetre
  height.
- Modefy's `HI3D_UP_AXIS=y` env flips a Y-up GLB to Z-up before the print pipeline.

## Environment

All configuration lives in `/etc/modefy/modefy.env` (mode `0600`).

| Variable | Purpose |
| --- | --- |
| `HI3D_API_URL` | base URL of the workspace API (required; enables the engine) |
| `HI3D_API_TOKEN` | optional Bearer token |
| `HI3D_STEPS` | `num_inference_steps` sent to the workspace (default 25) |
| `HI3D_SEED` | optional fixed seed |
| `HI3D_UP_AXIS` | `z` (default) or `y` to flip meshes to Z-up |
| `HI3D_TIMEOUT_SECONDS` | abandon a job after this many seconds (default 5400) |
| `HI3D_POLL_SECONDS` | status poll interval (default 20) |

With no `HI3D_API_URL` and no Vast on-demand config, `/api/config` reports
`hi3d.configured=false` and the client shows the engine as "not configured".

## Vast.ai on-demand deployment

Modefy can create/reuse a Vast.ai GPU instance running the Hi3D Docker image
(`docker-hi3d/`) at job start. The instance is kept open for `HI3D_VAST_IDLE_SECONDS`
(default 300, 5 minutes) after the last job completes; while a job is active the idle
timer is not allowed to reap the instance. The Modefy server runs a sweeper every minute.

Set in `/etc/modefy/modefy.env`:

| Variable | Purpose |
| --- | --- |
| `VAST_API_KEY` | Vast.ai API key used by `pipeline/vast_hi3d.py` |
| `HI3D_VAST_IMAGE` | Docker image ref pushed to a registry reachable by Vast (e.g. `ghcr.io/you/modefy-hi3d:latest`) |
| `HI3D_VAST_GPU_QUERY` | Vast offer search query (default `gpu_ram>=24 num_gpus=1 rentable=true verified=true`) |
| `HI3D_VAST_DISK_GB` | instance disk GB (default 80) |
| `HI3D_VAST_IDLE_SECONDS` | destroy instance after this many idle seconds (default 300) |
| `HI3D_VAST_STATE_PATH` | lifecycle state file (default `/var/lib/modefy/hi3d-vast.json`) |
| `HI3D_VAST_PORT` | container API port (default 8080) |
| `HI3D_VAST_SWEEP_MS` | server sweeper interval ms (default 60000) |

Lifecycle commands:

```bash
.venv/bin/python pipeline/vast_hi3d.py --status
.venv/bin/python pipeline/vast_hi3d.py --ensure
.venv/bin/python pipeline/vast_hi3d.py --sweep
.venv/bin/python pipeline/vast_hi3d.py --destroy
```

`vastai` Python SDK is required on the Modefy host: `pip install -r pipeline/requirements-hi3d-vast.txt`.

## Docker image

`docker-hi3d/` contains the GPU image that implements this API contract. It runs a
stdlib Python HTTP server (`server.py`) that loads Hi3D/Sparc3D + Hunyuan3D-2 mini
coarse pipelines lazily, keeps them warm, and exposes `/jobs`, `/jobs/{id}`,
`/jobs/{id}/output`, `/health`. See `docker-hi3d/README.md` for build/run details.

## Pipeline

`pipeline/hi3d_api.py` is a stdlib-only HTTP client (the Modefy venv has no
`requests`/`flask`): upload → poll → download `hi3d_refined.glb` into the job directory.
`pipeline/run_job.py`'s `engine == "hi3d"` branch loads that GLB, and routes it through
the same `_finalize_export` geometry → repair → flat-base → STL/OBJ/GLB/rigged exporter
used by the TripoSR path, so a Hi3D result gets the same print-ready exports and stats.

Quality maps to refinement resolution via `HI3D_PRESETS`: draft → 512, balanced → 1024,
fine → 1536, high → 1536, portrait → 1024 (resolution is not exposed as a slider).