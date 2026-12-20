#!/usr/bin/env bash
set -euo pipefail

LOG=/var/log/modefy-healthcheck.log
ALERT_WEBHOOK="${MODEFY_ALERT_WEBHOOK:-}"
if [[ -z "$ALERT_WEBHOOK" ]] && [[ -f /etc/modefy/modefy.env ]]; then
  ALERT_WEBHOOK=$(grep -E '^MODEFY_ALERT_WEBHOOK=' /etc/modefy/modefy.env | tail -1 | cut -d= -f2- || true)
fi

log() { echo "$(date -Is) $*" >> "$LOG"; }
alert() {
  local msg="$1"
  log "ALERT: $msg"
  if [[ -n "$ALERT_WEBHOOK" ]]; then
    curl -sf -X POST -H 'Content-Type: application/json' \
      -d "{\"text\":\"[Modefy watchdog] $msg\"}" "$ALERT_WEBHOOK" >/dev/null || true
  fi
}

fail=0

if ! curl -sf --max-time 5 http://127.0.0.1:7690/Modefy/healthz >/dev/null; then
  alert "ModefySQL health check failed (port 7690)"
  systemctl restart modefy || true
  fail=1
fi

if ! curl -sf --max-time 5 http://127.0.0.1:7691/status | jq -e '.settings.max_parallel_jobs >= 1' >/dev/null 2>&1; then
  alert "ModefyGPU health check failed (port 7691)"
  systemctl restart modefy-gpu || true
  fail=1
fi

usage=$(df -P /var/lib/modefy | awk 'NR==2 {gsub(/%/,"",$5); print $5}')
if [[ "${usage:-0}" -gt 90 ]]; then
  alert "Disk usage high on /var/lib/modefy: ${usage}%"
  fail=1
fi

if [[ "$fail" -eq 0 ]]; then
  log "ok"
fi

