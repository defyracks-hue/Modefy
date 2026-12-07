#!/usr/bin/env bash
set -euo pipefail

DATA_DIR="${HI3D_DATA_DIR:-/data/hi3d-jobs}"
mkdir -p "${DATA_DIR}"
mkdir -p "${HF_HOME:-/root/.cache/huggingface}"

# Persist the Triton JIT cache on the data volume (when it is one) and expose it
# at the default location too, so a cache written either way is the same store.
export TRITON_CACHE_DIR="${TRITON_CACHE_DIR:-${DATA_DIR}/triton-cache}"
mkdir -p "${TRITON_CACHE_DIR}"
mkdir -p /root/.triton
if [ ! -L /root/.triton/cache ] && [ ! -e /root/.triton/cache ]; then
  ln -s "${TRITON_CACHE_DIR}" /root/.triton/cache
fi
if [ -w "${TRITON_CACHE_DIR}" ]; then
  echo "[entrypoint] TRITON_CACHE_DIR=${TRITON_CACHE_DIR}"
else
  echo "[entrypoint] WARN: ${TRITON_CACHE_DIR} is not writable; Triton will recompile per container"
fi

# Optional SSH access (useful on Vast.ai). Starts sshd if installed.
if command -v sshd >/dev/null 2>&1; then
  mkdir -p /var/run/sshd /root/.ssh
  chmod 700 /root/.ssh || true
  # Vast.ai may inject a public key via env.
  if [ -n "${PUBLIC_KEY:-}" ]; then
    echo "$PUBLIC_KEY" >> /root/.ssh/authorized_keys
  fi
  if [ -n "${SSH_PUBLIC_KEY:-}" ]; then
    echo "$SSH_PUBLIC_KEY" >> /root/.ssh/authorized_keys
  fi
  if [ -f /root/.ssh/authorized_keys ]; then
    chmod 600 /root/.ssh/authorized_keys || true
  fi
  # Allow root login by key; password login can be enabled by setting ROOT_PASSWORD.
  sed -i 's/^#\?PermitRootLogin .*/PermitRootLogin prohibit-password/' /etc/ssh/sshd_config 2>/dev/null || true
  sed -i 's/^#\?PubkeyAuthentication .*/PubkeyAuthentication yes/' /etc/ssh/sshd_config 2>/dev/null || true
  if [ -n "${ROOT_PASSWORD:-}" ]; then
    set +x
    echo "root:${ROOT_PASSWORD}" | chpasswd
    set -x
    sed -i 's/^#\?PasswordAuthentication .*/PasswordAuthentication yes/' /etc/ssh/sshd_config 2>/dev/null || true
    sed -i 's/^#\?PermitRootLogin .*/PermitRootLogin yes/' /etc/ssh/sshd_config 2>/dev/null || true
  fi
  ssh-keygen -A >/dev/null 2>&1 || true
  /usr/sbin/sshd || service ssh start || true
  echo "[entrypoint] sshd started (port 22)"
fi

if [ "${HI3D_WARM_TRITON:-1}" != "0" ] && [ -f /app/warm_triton.py ]; then
  python3 /app/warm_triton.py || echo "[entrypoint] Triton warmup skipped"
fi

exec "$@"
