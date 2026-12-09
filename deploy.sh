#!/usr/bin/env bash
set -euo pipefail

SRC=/root/modefy
DST=/opt/modefy
ENV_FILE=${MODEFY_ENV_FILE:-/etc/modefy/modefy.env}

if [ -L "$SRC/weights/model.ckpt" ]; then
  cp -L "$SRC/weights/model.ckpt" "$SRC/weights/model.ckpt.real"
  mv -f "$SRC/weights/model.ckpt.real" "$SRC/weights/model.ckpt"
fi

if [ -d "$SRC" ] && [ ! -d "$DST" ]; then
  mv "$SRC" "$DST"
fi

install -m 0755 /root/.bun/bin/bun /usr/local/bin/bun-modefy

mkdir -p /var/lib/modefy/.u2net
if [ -f /root/.u2net/u2netp.onnx ]; then
  cp -f /root/.u2net/u2netp.onnx /var/lib/modefy/.u2net/
fi

if [ -d /opt/modefy/.venv/bin ]; then
  grep -rl '/root/modefy' /opt/modefy/.venv/bin 2>/dev/null | xargs -r sed -i 's|/root/modefy|/opt/modefy|g'
  sed -i 's|/root/modefy|/opt/modefy|g' /opt/modefy/.venv/pyvenv.cfg 2>/dev/null || true
fi

restorecon -R /opt/modefy /var/lib/modefy /usr/local/bin/bun-modefy 2>/dev/null || true

# install.sh generates units with substituted paths; deploy.sh assumes the
# default install and (re)installs the shipped GPU unit before restarting it.
if [ ! -f "$DST/deploy/modefy-gpu.service" ]; then
  echo "ERROR: $DST/deploy/modefy-gpu.service is missing; run install.sh first" >&2
  exit 1
fi
install -m 0644 "$DST/deploy/modefy-gpu.service" /etc/systemd/system/modefy-gpu.service

# Same guard as install.sh: an existing env file without these keys must not
# leave modefy.service jobs free to auto-spawn a second daemon.
ensure_env_key() {
  local key=$1 value=$2
  [ -f "$ENV_FILE" ] || return 0
  grep -q "^[[:space:]]*$key=" "$ENV_FILE" && return 0
  [ -n "$(tail -c 1 "$ENV_FILE")" ] && printf '\n' >>"$ENV_FILE"
  printf '%s=%s\n' "$key" "$value" >>"$ENV_FILE"
}
ensure_env_key HI3D_GPU_DAEMON_AUTOSTART 0
ensure_env_key HI3D_GPU_DAEMON_PORT 7691

systemctl daemon-reload
systemctl enable modefy modefy-gpu modefy-edge
systemctl restart modefy-gpu modefy modefy-edge
sleep 2
systemctl --no-pager --lines=0 status modefy-gpu modefy modefy-edge
