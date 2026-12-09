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

Base URL: `HI3D_API_URL`. `HI3D_API_TOKEN` is sent as `Authorization: Bearer <token>`, and the GPU server rejects every request except `/health` without it: Modefy generates one token per rental, stores it with the contract and passes it to the container, so a published Vast port is not an open door. Before every start Modefy rewrites the container template with the tracked token; when that token or the image changed it re-creates the container (`PUT /instances/recycle/{id}/`), because a plain stop/start resumes the old container and keeps the old environment. An instance started without a token refuses requests unless `HI3D_ALLOW_NO_TOKEN=1` is set.
Only `multipart/form-data` and JSON are used; responses are JSON unless noted.

### `POST {base}/jobs` — submit

Body: `image` (file), `resolution` (`512`|`1024`|`1536`, default `1024`),
`num_inference_steps` (default `25`), optional `seed` (int), and these optional
tuning fields (all default to the values the image ran with before they existed):

| Field | Range | Default | Effect |
| --- | --- | --- | --- |
| `coarse_steps` | 1–80 | 30 | Hunyuan3D-2 mini coarse-stage sampler steps. More shapes the silhouette the refinement grows from. |
| `coarse_octree` | 64–512 | 256 | Coarse-stage octree resolution. Higher keeps more coarse structure for complex shapes; lower is faster. |
| `remove_bg` | `1`/`0` | container `HI3D_REMOVE_BACKGROUND` | Whether to run background removal on the input before the coarse stage. |
| `target_faces` | 0–5,000,000 | 0 | Simplify the refined mesh toward this triangle count before export. `0` keeps Hi3D's own per-resolution face target (1M at 512³/1024³, 2M at 1536³). |
| `scheduler` | `heun`/`euler` | `heun` | Integrator for refinement. `euler` is first-order and roughly halves the forward passes (Heun evaluates two slopes per step), at an unmeasured geometry cost. |
| `prepare` | `1`/`0` | `1` | Run print preparation on the GPU box: drop flat full-footprint components and sub-0.5% specks, clean, repair pinched edges and cap holes in place, orient the face winding, smooth only a measurably faceted surface, then decimate and re-fill/re-orient the decimated surface. The surface is never voxel-remeshed unless it still cannot be closed; a `voxel` entry in the report is what says that happened. Decimation runs only when the image carries `fast-simplification` (the GPU images pin 0.2.0). |
| `prepare_faces` | 0–5,000,000 | 0 | Face target for the GPU-side decimation; `0` falls back to `target_faces`. Modefy sends its print cap (95% of 300,000, leaving headroom for the base cut) so the host's own `_cap_faces` stays a no-op. |
| `target_mm` | 20–300 | 225 | Print height the preparation works in. Hi3D's GLB is unit-normalized, so a pitch or a defect threshold is only meaningful after scaling to this height. |

Unknown fields are ignored; every field is clamped to its range rather than rejected.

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
  "glb_url": "https://.../refined.glb",
  "scheduler": "FlowMatchHeunScheduler",
  "prepare": {"facesBefore": 1000000, "specksRemoved": 72, "defectsBefore": {"boundaryEdges": 129, "pinchedEdges": 0}, "repairRounds": 3, "defectsAfter": {"boundaryEdges": 0, "pinchedEdges": 7}, "orient": {"flipped": 2671, "seconds": 5.7}, "roughness": {"axisAlignedFraction": 0.0052, "medianAdjacentAngleDeg": 7.28}, "smoothing": "skipped: surface already smooth", "closure": {"boundaryEdges": 0, "pinchedEdges": 7, "edgeLimit": 1500}, "inPlaceRepair": true, "decimator": "fast_simplification", "orientAfterDecimate": {"flipped": 0}, "printReady": true, "hostClean": false, "facesAfter": 285000, "watertight": true, "windingConsistent": true, "seconds": 74.1}
}
```

- `progress` is 0–100.
- `glb_url` is optional; if present it is the direct download link for the refined GLB
  when `status` is `done`.
- `prepare` reports what the GPU-side print preparation did. `inPlaceRepair: true` means the
  surface was repaired without being resampled - the normal case, and what makes the print
  smooth. `watertight` can still be `false` there because a few pinched edges survive, so the
  host skips its own coarser voxel repair on `printReady` (or `watertight`). `windingConsistent`
  says whether every shared edge runs in opposite directions; the client re-orients a mesh that
  comes back `false`, but it costs roughly 0.4 ms per face in trimesh, so the GPU does it here
  (the `orient` entry) and the host only pays seconds instead of minutes. When it is `true` the
  client also skips its own clean pass, so the GPU's output is what ships; `hostClean: false`
  says the same thing explicitly, and is set whenever the GPU ran the print prep. `orientAfterDecimate`
  covers the decimated surface, and a `skipped` entry there means the decimator's own winding had
  fewer bad edges than any consistent orientation, so it was kept. A `voxel` entry means the mesh
  could not be closed in place and was re-surfaced at a millimetre pitch, which is visibly blocky.

### `GET {base}/jobs/{id}/output` — download

When `status` is `done` and no `glb_url` was given, Modefy fetches the binary
`refined.glb` here (`200`, `application/octet-stream`).

### Guarantees Modefy relies on

- The workspace generates its own coarse mesh internally (Hi3D's
  `demo/image_to_mesh.py` paths Hunyuan3D-2 mini coarse, then refinement). Modefy sends
  only the image and the resolution/steps/seed settings.
- The returned GLB is a single geometry mesh (or a scene of meshes), recentered and
  normalized to unit maximum radius, so Modefy scales it to the requested millimetre
  height. **Axis note:** measured width profiles of real Hi3D refinements show the
  legs→waist→shoulders→head layering along **Y** (glTF's up axis), so the default
  `HI3D_UP_AXIS=z` treats the depth as height and produces a flat, over-wide model.
  The default is left unchanged for compatibility; set `HI3D_UP_AXIS=y` to correct it.
- Modefy's `HI3D_UP_AXIS` env (or the `hi3dUpAxis` job option) selects the up axis.

## Environment

All configuration lives in `/etc/modefy/modefy.env` (mode `0600`).

| Variable | Purpose |
| --- | --- |
| `HI3D_API_URL` | base URL of the workspace API (required; enables the engine) |
| `HI3D_API_TOKEN` | Bearer token; the GPU server requires it (generated per rental) |
| `HI3D_STEPS` | default `num_inference_steps` when the job does not set the slider (default 25) |
| `HI3D_SEED` | fallback fixed seed when the job does not set one |
| `HI3D_UP_AXIS` | `z` (default) or `y` to flip meshes to Z-up |
| `HI3D_TIMEOUT_SECONDS` | abandon a job after this many seconds (default 5400) |
| `HI3D_POLL_SECONDS` | status poll interval (default 20) |

With no `HI3D_API_URL` and no Vast on-demand config, `/api/config` reports
`hi3d.configured=false` and the client shows the engine as "not configured".

## Settings panel

The left panel's **Vast.ai** section writes the common values to
`$MODEFY_DATA/settings.json` (mode `0600`) instead of `modefy.env`, so they can be changed
without a root edit or a service restart:

| Field | Variable | Notes |
| --- | --- | --- |
| API key | `VAST_API_KEY` | Masked input; only the last 4 characters are ever shown back. |
| Vast ComfyUI URL | `MODEFY_VAST_COMFY_URL` | The remote ComfyUI server; the "Vast.ai GPU" finish option is hidden until this is set. |
| Hi3D API URL | `HI3D_API_URL` | Optional; a ready workspace API instead of a rented instance. |
| Hi3D Docker image | `HI3D_VAST_IMAGE` | GPU image Vast runs; with the key it enables on-demand instances. |

A value saved here overrides the one `modefy.env` set at boot; clearing it falls back to that
value. Saving takes effect on the next pipeline spawn (and the sweeper checks each tick),
so no restart is needed. The key is inherited by `pipeline/vast_hi3d.py` through the
environment, exactly as an env-file value would be.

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
| `HI3D_VAST_START_TIMEOUT_S` | wait this long for a new rental to pull its image and answer `/health` (default 1800) |
| `HI3D_VAST_STATE_PATH` | GPU-manager SQLite state file (default `/var/lib/modefy/hi3d-vast.sqlite3`; a legacy `hi3d-vast.json` is imported once) |
| `HI3D_VAST_PORT` | container API port (default 8080) |
| `HI3D_VAST_LABEL` | label every rental carries, and the label the reuse check looks for (default `modefy-hi3d`) |
| `HI3D_VAST_MIN_DOWN_MBPS` | skip offers slower than this on download (default 1500; `0` disables) |
| `HI3D_VAST_SWEEP_MS` | server sweeper interval ms (default 60000) |

Modefy rents no Vast volume and never sends one on the create request; instance disk is
ephemeral and destroyed with the instance.

Before renting, `ensure_ready` always lists the account's instances and reuses a live
Modefy one (`label=modefy-hi3d` or the configured `HI3D_VAST_IMAGE`) instead of creating
a second GPU, even when the state file is empty. It refuses to rent while that listing
fails, and it refuses to rent alongside an instance it cannot reach: destroy that one
first with `--destroy`. `HI3D_VAST_LABEL` (default `modefy-hi3d`) sets the label every
rental carries and therefore the label the reuse check looks for.

The image is ~17 GB and one baked-weights layer is 13 GB, so offer selection prefers
hosts with `inet_down >= HI3D_VAST_MIN_DOWN_MBPS` (default 1500); hosts at ~500 Mbps
retry that layer for many minutes and can fail the pull outright. If no fast host
exists the cheapest one is still used rather than failing the job.

A cold start is slow even on a fast host: the image pull plus container start and the
Triton warmup measured ~20 minutes on a GB10, and Vast publishes the mapped ports only
once the container is up. `ensure_ready` therefore waits `HI3D_VAST_START_TIMEOUT_S`
(default 1800 s) for a fresh or still-loading instance before failing the job, so a
job is not lost while the rental it is already paying for is still coming up. A
`running` instance that stops answering is still retried briefly and then reported as
unreachable instead of being replaced by a second rental.

Lifecycle commands:

```bash
.venv/bin/python pipeline/vast_hi3d.py --status
.venv/bin/python pipeline/vast_hi3d.py --ensure
.venv/bin/python pipeline/vast_hi3d.py --sweep
.venv/bin/python pipeline/vast_hi3d.py --destroy
```

`pipeline/vast_hi3d.py` talks to the Vast.ai REST API with the Python standard library, so no third-party `vastai` package is installed on the Modefy host.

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