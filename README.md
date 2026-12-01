# Modefy

Image → 3D print studio. Upload a photo (PNG, JPG, WebP or HEIC), get a watertight, millimetre-scaled mesh with STL, OBJ, GLB and a rigged GLB for Blender.

Phone photos are decoded and downscaled in the browser where possible; HEIC files that the browser cannot decode are converted server-side with pillow-heif.

## Stack

- Bun + TypeScript server, SQLite job index, filesystem job store.
- TripoSR (CPU, local weights) for single-image reconstruction.
- trimesh + manifold3d for repair, flat-base cut and print exports.
- Three.js viewer with solid, wireframe and normal modes.
- Tailscale Serve for the tailnet, with a small host router for `8GB.defyracks.com`.

## Run

```bash
cd /opt/modefy
bun install
bun run build
PORT=7690 MODEFY_DATA=/var/lib/modefy bun run server.ts
```

Python environment: `/opt/modefy/.venv`, model weights: `/opt/modefy/weights`, TripoSR checkout: `/opt/modefy/TripoSR`.
Job data and rembg weights live in `/var/lib/modefy`.

## Services

- `modefy.service` — app on `127.0.0.1:7690`.
- `modefy-edge.service` — port 80 on the Tailscale address, routes `8GB.defyracks.com/Modefy` to the app and redirects other hosts to HTTPS.

```bash
systemctl status modefy modefy-edge
journalctl -u modefy -f
```

## URL

- `http://8GB.defyracks.com/Modefy/` — the requested tailnet name, served over WireGuard-encrypted HTTP.
- `https://vps-thcu.taile9df55.ts.net/Modefy` — the same app over HTTPS via Tailscale certificates.

HTTPS is not available on the custom `8GB.defyracks.com` name because Tailscale only issues certificates for `*.ts.net` and the custom DNS record points at the private tailnet IP.

## Pipeline

1. Background removal with rembg (`u2netp`).
2. TripoSR reconstruction at 96/128/160 marching-cubes resolution.
3. Vertex merge, degenerate/duplicate face removal, normal repair, hole fill.
4. Uniform scale to the requested height on TripoSR's Z-up axis, optional flat-base boolean cut.
5. Exports: binary STL and OBJ in millimetres; GLB in metres; rigged GLB with a 20-bone humanoid armature and four-weight skin (or a single prop bone).
6. Printability report: watertight, winding consistency, volume, triangle count and dimensions.

## Style prompt and FLUX three-view pass

`/etc/modefy/modefy.env` configures the FLUX provider chain. Cloudflare Workers AI is tried first; if it is unavailable or its free allocation is exhausted, the pipeline falls back to BFL.

```bash
CLOUDFLARE_ACCOUNT_ID=...
CLOUDFLARE_API_TOKEN=...
CF_FLUX_MODEL=@cf/black-forest-labs/flux-2-klein-9b
BFL_API_KEY=...
BFL_FLUX_MODEL=flux-2-klein-9b
```

Keep the file at mode `0600`. `FLUX_PROVIDER=auto` uses Cloudflare then BFL. Set it to `cloudflare` or `bfl` to force a single provider. `FLUX_SEED` controls reproducibility.

Cloudflare uses the Workers AI Run API with multipart input (`prompt`, `input_image_0`). BFL uses the async `/v1/<model>` API and polls the returned `polling_url`. If both fail, the job falls back to the original photo and records the reason in the job stats.

When enabled in the UI, the pipeline generates front/left/right/back views, uses the front view for TripoSR, builds a CPU visual hull from the silhouettes, and intersects it with the front reconstruction before print exports.

### Quality presets

- Draft / Balanced / Fine: 96 / 128 / 160 extraction.
- **High**: 256 extraction, four FLUX views, extra smoothing, and a projected colour bake. It takes roughly 5–8 minutes on this CPU and produced ~75k triangles on the test chair.

## Blender

`model-rigged.glb` imports as a skinned mesh plus an armature. In Blender use **File → Import → glTF 2.0**, select the armature, and enter Pose Mode. `model.glb` is the unrigged version; `model.stl` and `model.obj` are millimetre-scale, Z-up print exports.

## Notes

- One generation runs at a time on 4 CPU cores; the rest queue.
- The app is tailnet-only. Do not expose it through Funnel without adding authentication.
- Jobs are stored under `/var/lib/modefy/jobs/<id>/` with the source image, `job.json`, exports and `pipeline.log`.
