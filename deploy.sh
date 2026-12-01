#!/usr/bin/env bash
set -euo pipefail

SRC=/root/modefy
DST=/opt/modefy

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
systemctl daemon-reload
systemctl enable modefy modefy-edge
systemctl restart modefy modefy-edge
sleep 2
systemctl --no-pager --lines=0 status modefy modefy-edge
