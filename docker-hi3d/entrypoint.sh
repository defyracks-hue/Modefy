#!/usr/bin/env bash
set -euo pipefail

mkdir -p "${HI3D_DATA_DIR:-/data/hi3d-jobs}"
mkdir -p "${HF_HOME:-/root/.cache/huggingface}"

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

exec "$@"