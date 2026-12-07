#!/usr/bin/env bash
# Start the Hi3D API on Vast ai-dock / supervisor deployments.
#
# Those images run their own supervisor and never execute /app/entrypoint.sh, so
# the Triton cache persistence and voxelizer warmup have to happen here instead.
# Everything is best-effort: a warmup failure must not keep the API down.
#
# Usage:  ./remote_start_hi3d.sh [extra server.py args...]
# Env:    HI3D_DATA_DIR (default /workspace/hi3d-jobs)
#         HI3D_WARM_TRITON=0 to skip the warmup
set -euo pipefail

DATA_DIR="${HI3D_DATA_DIR:-/workspace/hi3d-jobs}"
WORKSPACE_CACHE="/workspace/.triton_cache"

if [ -d /workspace ] && [ -w /workspace ]; then
  export TRITON_CACHE_DIR="${TRITON_CACHE_DIR:-${WORKSPACE_CACHE}}"
else
  export TRITON_CACHE_DIR="${TRITON_CACHE_DIR:-${DATA_DIR}/triton-cache}"
fi
export HI3D_DATA_DIR="${DATA_DIR}"
mkdir -p "${HI3D_DATA_DIR}" "${TRITON_CACHE_DIR}"
mkdir -p /root/.triton
if [ ! -L /root/.triton/cache ] && [ ! -e /root/.triton/cache ]; then
  ln -s "${TRITON_CACHE_DIR}" /root/.triton/cache
fi
echo "[remote_start_hi3d] TRITON_CACHE_DIR=${TRITON_CACHE_DIR} data=${HI3D_DATA_DIR}"

if [ "${HI3D_WARM_TRITON:-1}" != "0" ] && [ -f /app/warm_triton.py ]; then
  python3 /app/warm_triton.py || echo "[remote_start_hi3d] Triton warmup skipped"
fi

exec python3 /app/server.py "$@"
