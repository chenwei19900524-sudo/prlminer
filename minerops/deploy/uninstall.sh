#!/usr/bin/env bash
# Removes the minerops service and code. Keeps /etc/minerops and /var/lib/minerops unless --purge.
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run as root"; exit 1; }
systemctl disable --now minerops.service minerops-healthcheck.timer 2>/dev/null || true
rm -f /etc/systemd/system/minerops.service /etc/systemd/system/minerops-healthcheck.{service,timer} /usr/local/bin/minerops
systemctl daemon-reload 2>/dev/null || true
rm -rf /opt/minerops
if [[ "${1:-}" == "--purge" ]]; then rm -rf /etc/minerops /var/lib/minerops /var/log/minerops; fi
echo "minerops removed${1:+ (purged)}"
