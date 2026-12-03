#!/usr/bin/env bash
set -euo pipefail

mkdir -p "${HI3D_DATA_DIR:-/data/hi3d-jobs}"
mkdir -p "${HF_HOME:-/root/.cache/huggingface}"

exec "$@"
