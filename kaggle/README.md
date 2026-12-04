# Kaggle: build the Hi3D image and publish it to GHCR

`hi3d_image_build.ipynb` dispatches `.github/workflows/hi3d-image.yml`, follows the run,
verifies the GHCR manifest, and prints the Modefy wiring for the finished image.

## Import into Kaggle

1. Kaggle → **Create → Notebook → File → Import Notebook → GitHub**.
2. Paste the raw URL:
   `https://raw.githubusercontent.com/defyracks-hue/Modefy/main/kaggle/hi3d_image_build.ipynb`
3. Add your GitHub token as a Kaggle secret named **`GH_TOKEN`** (Add-ons → Secrets).
   A classic token with `repo` + `workflow` is enough; the image push itself uses the
   workflow's own `GITHUB_TOKEN` with `packages: write`, so no `write:packages` PAT is
   needed.
4. Run all cells. First build: roughly 10–20 minutes on a hosted runner.

## Why the build is not run inside the notebook

Kaggle kernels are unprivileged containers with no Docker daemon and ~20 GB of disk.
This image needs ~40 GB of scratch space (a 4.1 GB compressed CUDA base plus torch,
flash-attn, spconv and Hi3D/Hunyuan packages) and Docker's overlay storage, so an
in-kernel Docker or Kaniko build cannot complete. The notebook hands the build to a
GitHub Actions runner, which has Docker and a large `/mnt` volume, and that runner
pushes to GHCR with its built-in token.

## After the first push

Make the GHCR package public so Vast.ai can pull it without registry credentials:

`https://github.com/users/defyracks-hue/packages/container/modefy-hi3d/settings`
→ Danger Zone → Change visibility → Public.

Then set on the Modefy host (`/etc/modefy/modefy.env`):

```bash
HI3D_VAST_IMAGE=ghcr.io/defyracks-hue/modefy-hi3d:latest
VAST_API_KEY=...
```

or, for a static endpoint, `HI3D_API_URL=http://<host>:8080` (optionally
`HI3D_API_TOKEN`).
