# Modefy site topology

How a request reaches Modefy on `vps-thcu`, what runs where, and what the pipeline talks to.

Host: `vps-thcu.com` — AlmaLinux 9.9, KVM, 4 vCPU, 7.5 GiB RAM, 8 GiB swap, 142 GB disk.
Tailnet identity: `vps-thcu.taile9df55.ts.net`, address `100.119.15.125`.

## 1. Ingress

```
   tailnet device (laptop / phone)
            │
            │  http://8GB.defyracks.com/Modefy/
            │  DNS A 8GB.defyracks.com ─► 100.119.15.125  (private address, unreachable off-tailnet)
            ▼
 ┌──────────────────────────────────────────────────────────────┐
 │ modefy-edge.service   bun edge.ts   100.119.15.125:80        │
 │  • Host must be 8gb.defyracks.com, otherwise 308 -> https    │
 │  • /        -> 302 /Modefy/                                  │
 │  • /x       -> 302 /Modefy/x                                 │
 │  • /Modefy/* -> reverse proxy (adds x-forwarded-host/proto)  │
 └───────────────────────────┬──────────────────────────────────┘
                             │ http://127.0.0.1:7690/Modefy/*
                             ▼
   ┌───────────────────────────────────────────────────────────┐
   │ modefy.service   bun server.ts   127.0.0.1:7690           │
   │  UI  /Modefy/?v=11  -> index.html + inlined styles.css    │
   │  API /Modefy/api/*  -> jobs, config, health, files        │
   │  loopback only: no listener on a public interface         │
   └───────────────────────────────────────────────────────────┘
```

Second, independent path — same app, HTTPS certificates issued by Tailscale:

```
   tailnet device
        │ https://vps-thcu.taile9df55.ts.net/Modefy
        ▼
 ┌────────────────────────────────────────────────────────┐
 │ tailscaled  Serve  100.119.15.125:443                  │
 │   /          -> http://127.0.0.1:7681   (OMO chat UI)  │
 │   /Modefy    -> http://127.0.0.1:7690   (this app)     │
 └────────────────────────────────────────────────────────┘
```

`8GB.defyracks.com` has no HTTPS: Tailscale only issues certificates for `*.ts.net`, so the custom name is served by the plain-HTTP edge router inside the WireGuard mesh and redirects everything else to `https://<host>`.

## 2. Ports and listeners

| Bind | Port | Process | Purpose |
| --- | --- | --- | --- |
| `100.119.15.125` | 80 | `bun edge.ts` (`modefy-edge`) | custom-host router for `8gb.defyracks.com` |
| `127.0.0.1` | 7690 | `bun server.ts` (`modefy`) | UI and API |
| `127.0.0.1` | 7691 | `pipeline/gpu_daemon.py` (`modefy-gpu`) | GPU pool control plane (Vast rentals, leases, caps) |
| `127.0.0.1` | 8111 | `pipeline/weights_server.py` (`modefy-weights`) | token-guarded Hunyuan weight files |
| `100.119.15.125` | 443 | `tailscaled` | Tailscale Serve, TLS |
| `100.119.15.125` | 10000 | `tailscaled` | **Funnel (public internet)** |
| `100.119.15.125` | 10001 | `tailscaled` | tailnet-only Serve |
| `100.119.15.125` | 8443 | `tailscaled` | tailnet-only Serve |

Tailscale Serve/Funnel routes as currently configured:

| URL | Exposure | Target | What |
| --- | --- | --- | --- |
| `https://vps-thcu.taile9df55.ts.net/Modefy` | tailnet | `127.0.0.1:7690` | Modefy |
| `.../` on the same host | tailnet | `127.0.0.1:7681` | OMO chat UI |
| `https://...:10000/` | **public** | `127.0.0.1:8099` | OMO chat installer files |
| `https://...:10000/hy3d-weights/<token>/…` | **public** | `127.0.0.1:8111` | Hunyuan weights for Kaggle kernels |
| `https://...:10001/` | tailnet | `127.0.0.1:8100` | OMO chat private key |
| `https://...:8443/` | tailnet | `127.0.0.1:7683` | VDefy |

`modefy-gpu.service` runs the pool daemon (`pipeline/gpu_daemon.py`) with `Restart=always` and `EnvironmentFile=/etc/modefy/modefy.env`. It is the only process that makes Vast rental decisions, and it binds loopback only with no auth: `server.ts` and the pipeline reach it through `pipeline/gpu_client.py` at `http://127.0.0.1:7691`. Never put it behind the edge router or Tailscale Serve. The unit and env template set `HI3D_GPU_DAEMON_AUTOSTART=0`, so jobs cannot start a second, unmanaged daemon when the unit is down; for development without the unit, enable autostart and `gpu_client.ensure_daemon()` starts one on demand. Server-side boot checks and rental fallback behavior are owned by the server, not this unit.

Modal H200 is outbound only: no listener and no extra unit. `modefy.service` sets `Environment=MODAL_PY=/opt/modefy/.venv-modal/bin/python`; a confirmed Hi3D job spawns `pipeline/modal_hi3d.py` as a child, which calls Modal's API and terminates its Sandbox when the job ends.

Modefy itself is never behind the Funnel. The one public surface it depends on is the token-in-path weights URL, which serves model files only.

## 3. Job execution

```
 POST /Modefy/api/jobs  (multipart, <= 20 MB)
        │
        ▼
 server.ts  ── writes upload ──► /var/lib/modefy/jobs/<id>/input.<ext>
            ── job.json {status: queued} ──► SQLite index modefy.db
            ── queue.push(id) ──► drain()  (single worker, in-process)
                                          │
                                          ▼
                            Bun.spawn(.venv/bin/python pipeline/run_job.py --dir … --image …)
                                          │
              ┌───────────────────────────┴───────────────────────────┐
              │ stdout @@PROGRESS pct stage  -> job.json, job.progress │
              │ stdout @@RESULT  {stats, files, engine}               │
              │ stdout @@ERROR   message                               │
              │ stderr -> pipeline.log                                │
              └───────────────────────────┬───────────────────────────┘
                                          ▼
                status done | failed | cancelled + stats + files
```

Inside `run_job.py`:

```
input.(png|jpg|webp|heic|heif|avif|gif|bmp|tiff)
   │  Pillow: flatten, downscale to 1400 px -> source.png
   ├─ (optional) FLUX views ─────────────► BFL FLUX 3.1  ──────────┐
   │                                        Cloudflare fallback     │ front/left/right/back.png
   │                                                               ▼
   ├─ engine=triposr                                    engine=hunyuan
   │   rembg u2netp                                       Kaggle API
   │   TripoSR (CPU, weights/)                             ├─ push input as private dataset
   │   trimesh repair                                      ├─ start vendored notebook (T4)
   │   scale to heightMm, centre, min Z = 0                ├─ attach weights dataset
   │   optional flat-base boolean cut (manifold3d)         └─ poll, download textured_mesh.glb
   │   optional visual-hull intersect (FLUX views)               │
   │   High: Humphrey smoothing + colour bake                    │
   │   export model.stl, model.obj, model.glb                    │
   │   export model-rigged.glb (20-bone humanoid | prop)         │
   │                                                             │
   └─────────────────────────────┬───────────────────────────────┘
                                 ▼
                  /var/lib/modefy/jobs/<id>/
                    input.*  source.png  job.json  pipeline.log
                    model.stl  model.obj  model.glb  model-rigged.glb
                    view-front.png view-left.png view-right.png view-back.png
```

Downloads are served by the same server (`/api/jobs/:id/files/:name`), not by the edge router.

When the resolved Hi3D backend is `modal` (`HI3D_GPU_BACKEND=modal`), a confirmed Hi3D job does not use the Vast pool or `HI3D_API_URL`. `run_job.py` invokes `pipeline/modal_hi3d.py run`, which uploads the photo to the Modal Volume at `hi3d-jobs/<job-id>/input.*`, creates one H200 Sandbox (`gpu="H200"`, `runtime="gvisor"`, Volume at `/data`) running `docker-hi3d/modal_job.py`, reads `result.json`, copies and verifies `refined.glb` into `/var/lib/modefy/jobs/<id>/hi3d_refined.glb` and writes `hi3d_refined.glb.json` and `hi3d_remote.json`, then deletes `hi3d-jobs/<job-id>` on the Volume. Jobs in `review`, FLUX view jobs, Hunyuan, TripoSR and jobs whose result is reused from a checkpoint never create a Sandbox. The job directory records the lifecycle in `modal-sandbox.json` (`creating`, `running`, `terminated`) and may hold a `modal-cancel` marker.

## 4. Storage and state

| Path | Contents | Backed up |
| --- | --- | --- |
| `/opt/modefy` | code, bundles, Python venvs, TripoSR checkout, TripoSR weights | repo where possible, else re-clone |
| `/opt/modefy/weights-hunyuan` | 17.8 GB Hunyuan3D 2.1 cache | rebuild with `hunyuan_weights.py` |
| `/var/lib/modefy/jobs/<id>/` | per-job inputs, exports, logs | not backed up |
| `/var/lib/modefy/modefy.db` | SQLite job index | rebuildable from `job.json` |
| `/var/lib/modefy/.u2net` | rembg `u2netp` weights | re-download |
| `/var/lib/modefy/.kaggle` | Kaggle CLI credentials | not backed up |
| `/var/lib/modefy/flux-quota.json` | date Cloudflare quota was exhausted | expendable |
| `/var/lib/modefy/hi3d-vast.sqlite3` | GPU pool instances, leases, settings and actions | rebuildable from Vast, settings re-entered |
| Modal Volume `modefy-hi3d-data` (v2) | Hi3D weights (~14.65 GB), Triton cache, transient per-job `hi3d-jobs/<id>/` folders | remote; re-seed with `.venv-modal/bin/python pipeline/modal_hi3d.py seed`; per-job folders deleted after copy |
| `/etc/modefy/modefy.env` | provider credentials, mode 0600 | not in git |
| `/etc/modefy/hy3d-weights.token`, `.url` | weights server token and its funnel URL | not in git |

Queue state is memory only. On boot, any job left `queued` or `running` is rewritten to `failed` with stage `Interrupted` and `resumable: true`; the Python child is killed with the service. Boot reconciliation also scans job directories for `modal-sandbox.json` and terminates any recorded Modal Sandbox, or leaves `modal-cancel` for a runner still creating one; an unreadable or corrupt sidecar is reported as an error. Resume re-runs the child with `--resume`, and the pipeline's `checkpoint.json` (a finished Hi3D refine or Hunyuan/Kaggle GLB, keyed by a hash of the source image and settings) lets it skip the paid GPU stage and repeat only the local export.

The Modal Volume `modefy-hi3d-data` (v2) is laid out as `hi3d-jobs/weights/hi3d`, `hi3d-jobs/weights/hy3dgen` (coarse DiT, DINOv2, CLIP and `bake-manifest.json`), `hi3d-jobs/weights/u2net`, `hi3d-jobs/weights/hf`, `hi3d-jobs/triton-cache`, and per-job `hi3d-jobs/<job-id>/` folders that the runner deletes after a verified copy or failure log.

## 5. Outbound dependencies

| Dependency | Used by | Failure behaviour |
| --- | --- | --- |
| Black Forest Labs FLUX 3.1 (`flux-3.1-image`) | `flux_views.py` | tried first; on error the job falls back to Cloudflare |
| Cloudflare Workers AI FLUX 2 Klein | `flux_views.py` | 429/quota -> mark exhausted for the day; both providers down -> job continues without views, reason in stats |
| Kaggle API | `hunyuan_kaggle.py` | job fails with the Kaggle error in `pipeline.log` |
| Modal API (image builder, Volume, H200 Sandboxes) | `pipeline/modal_hi3d.py` via `pipeline/run_job.py` | missing token, image or seed fails with an actionable error; Modal mode never falls back to Vast or static; every Sandbox has an explicit timeout and is terminated on exit, cancel, stall or boot reconciliation |
| Tailscale | ingress, weights URL | edge router dies without the tailnet address |
| Local CPU/GPU | TripoSR, hull, exports | one job at a time; High mode swaps |

## 6. Failure modes worth knowing

- **`modefy` down, edge up** — the edge router returns `503 Modefy is starting. Refresh in a moment.`
- **`modefy-edge` cannot bind :80** — `tailscale serve --http=80` may own port 80; the unit's `ExecStartPre` turns Serve off on that port first, and is prefixed with `-` so the non-zero exit when it is already off does not fail the unit.
- **Restart during a job** — the pipeline child is killed (`KillMode=mixed`), the job ends `failed/Interrupted` and `resumable`, and its directory is kept. Press Resume to continue from the last checkpointed stage.
- **Export runs out of memory** — the host has 7 GB and the refine GLB can carry 2M faces. Voxel repair coarsens its pitch to `MODEFY_VOXEL_CELL_BUDGET` (12M cells) and face capping falls back to `fast_simplification`; the refine GLB is checkpointed first, so an export OOM never strands a finished GPU run.
- **Stale client** — `server.ts` redirects `/Modefy/` to `?v=N`; the bundle is `public/dist/app.vN.js` and must match. Static files are `no-cache`, the HTML is generated with CSS inlined.
- **High mode memory** — 256³ extraction reaches ~6.4 GB RSS on a 7.5 GiB host and leans on the 8 GiB swap; concurrent High jobs will thrash.
- **Modal job after cancel, stall or restart**: the job directory holds `modal-sandbox.json` (`creating`, `running`, `terminated`); DELETE, the stall handler and boot reconciliation call the helper's `terminate` when a Sandbox ID is recorded, or write `modal-cancel` themselves while the runner is still creating. A failed termination is returned as a 502 on DELETE and the job stays cancelled. Modal mode never calls Vast or the static API; a validated `hi3d_refined.glb` and checkpoint lets Resume skip the GPU stage.

## 7. Checking it

```bash
systemctl status modefy modefy-gpu modefy-edge modefy-weights --no-pager
curl -s http://127.0.0.1:7690/Modefy/healthz
curl -s http://127.0.0.1:7691/health
curl -s http://127.0.0.1:7691/status
curl -s http://127.0.0.1:7690/Modefy/api/config
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: 8GB.defyracks.com' http://100.119.15.125/Modefy/
tailscale serve status
journalctl -u modefy -n 50 --no-pager
```

`curl /api/config` reports the resolved `hi3d.backend` and the masked `hi3d.modal` fields. When Modal is active, `cd /opt/modefy && .venv-modal/bin/python pipeline/modal_hi3d.py doctor` (with the Modal tokens in the environment) checks the named image, Volume and weight manifest.

Tailnet HTTPS cannot be checked from `vps-thcu` itself: the host runs with `--accept-dns=false`, so its own `*.ts.net` name resolves through public DNS to Funnel ingress addresses instead of `100.119.15.125`. Verify from another tailnet device, or force the mapping:

```bash
curl --resolve vps-thcu.taile9df55.ts.net:443:100.119.15.125 https://vps-thcu.taile9df55.ts.net/Modefy/healthz
```
