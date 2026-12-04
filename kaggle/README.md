# Kaggle: build Hi3D images and publish them to GHCR

Two notebooks dispatch the GitHub Actions builds, follow the run, verify the GHCR
manifest, and print the Modefy wiring for the finished image:

- `hi3d_image_build.ipynb` — `linux/amd64` image (Ampere+, CUDA 12.4), tags
  `latest`, `cu124`, `sha-<short>`.
- `hi3d_arm64_image_build.ipynb` — `linux/arm64` image for the NVIDIA GB10
  (sm_121, CUDA 13), tags `arm64`, `gb10`, `sha-<short>-arm64`.

## Import into Kaggle

1. Kaggle → **Create → Notebook → File → Import Notebook → GitHub**.
2. Paste the raw URL of the notebook you need:
   - `https://raw.githubusercontent.com/defyracks-hue/Modefy/main/kaggle/hi3d_image_build.ipynb`
   - `https://raw.githubusercontent.com/defyracks-hue/Modefy/main/kaggle/hi3d_arm64_image_build.ipynb`
3. Add your GitHub token as a Kaggle secret named **`GH_TOKEN`** (Add-ons → Secrets).
   A classic token with `repo` + `workflow` is enough; the image push itself uses the
   workflow's own `GITHUB_TOKEN` with `packages: write`, so no `write:packages` PAT is
   needed.
4. Run all cells. First build: roughly 10–20 minutes on a hosted runner (the arm64
   image is pip-only, with no CUDA compilation).

## Why the build is not run inside the notebook

Kaggle kernels are unprivileged x86_64 containers with no Docker daemon and ~20 GB of
disk. The amd64 image needs ~40 GB of scratch space (a 4.1 GB compressed CUDA base plus
torch, flash-attn, spconv and Hi3D/Hunyuan packages), and an arm64 image cannot be
produced on x86 at all without slow QEMU. The notebooks hand the build to GitHub
Actions — `ubuntu-24.04` for amd64 and the native `ubuntu-24.04-arm` runner for
arm64 — which has Docker and a large `/mnt` volume, and that runner pushes to GHCR
with its built-in token.

## After the first push

Make the GHCR package public so Vast.ai can pull it without registry credentials:

`https://github.com/users/defyracks-hue/packages/container/modefy-hi3d/settings`
→ Danger Zone → Change visibility → Public.

Then set on the Modefy host (`/etc/modefy/modefy.env`), or use a static endpoint
`HI3D_API_URL=http://<host>:8080` (optionally `HI3D_API_TOKEN`).

For an amd64 GPU:

```bash
HI3D_VAST_IMAGE=ghcr.io/defyracks-hue/modefy-hi3d:latest
VAST_API_KEY=...
```

For a GB10 (arm64, sm_121):

```bash
HI3D_VAST_IMAGE=ghcr.io/defyracks-hue/modefy-hi3d:arm64
HI3D_VAST_GPU_QUERY=gpu_name=GB10 num_gpus=1 rentable=true verified=true
VAST_API_KEY=...
```

The default `HI3D_VAST_GPU_QUERY` (`gpu_ram>=24 ...`) can match amd64 GPUs; pin
`gpu_name=GB10` for the arm64 image.
