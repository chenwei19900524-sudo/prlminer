#!/usr/bin/env bash
# minerops installer (run as root on the server that already runs your mining monitor).
#
#   sudo ./deploy/install.sh [--user USER] [--import-env FILE[,FILE]] [--inject-ui FILE.html] [--listen IP:PORT] [--no-start]
#
# Idempotent: re-running upgrades the code and keeps /etc/minerops/minerops.conf and the database.
# It never touches HiveOS rigs, wallets, SSH, Tailscale or network configuration. After installing it runs
# a read-only discovery and starts the service in "observe" (read-only) mode.
set -euo pipefail

PREFIX=/opt/minerops
CONF_DIR=/etc/minerops
CONF=$CONF_DIR/minerops.conf
STATE=/var/lib/minerops
LOGD=/var/log/minerops
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUN_USER=${SUDO_USER:-root}
IMPORT_ENV=""
INJECT_UI=""
LISTEN=""
START=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) RUN_USER=$2; shift 2 ;;
    --import-env) IMPORT_ENV=$2; shift 2 ;;
    --inject-ui) INJECT_UI=$2; shift 2 ;;
    --listen) LISTEN=$2; shift 2 ;;
    --no-start) START=0; shift ;;
    -h|--help) sed -n 2,9p "$0"; exit 0 ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
done

say(){ echo -e "\n==> $*"; }
die(){ echo "ERROR: $*" >&2; exit 1; }
[[ $EUID -eq 0 ]] || die "run as root (sudo $0)"
command -v python3 >/dev/null || die "python3 not found"
python3 - <<'EOF' || die "python3 >= 3.8 required"
import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)
EOF
id "$RUN_USER" >/dev/null 2>&1 || die "user $RUN_USER does not exist"
RUN_HOME=$(getent passwd "$RUN_USER" | cut -d: -f6)

say "installing code to $PREFIX (service user: $RUN_USER)"
mkdir -p "$PREFIX/lib" "$PREFIX/bin"
rm -rf "$PREFIX/lib/minerops.new"
cp -r "$HERE/minerops" "$PREFIX/lib/minerops.new"
find "$PREFIX/lib/minerops.new" -name __pycache__ -prune -exec rm -rf {} +
rm -rf "$PREFIX/lib/minerops.old"
[[ -d "$PREFIX/lib/minerops" ]] && mv "$PREFIX/lib/minerops" "$PREFIX/lib/minerops.old"
mv "$PREFIX/lib/minerops.new" "$PREFIX/lib/minerops"
cp "$HERE/README.md" "$PREFIX/README.md" 2>/dev/null || true
cat > "$PREFIX/bin/minerops" <<EOF
#!/bin/sh
PYTHONPATH="$PREFIX/lib\${PYTHONPATH:+:\$PYTHONPATH}" exec python3 -m minerops "\$@"
EOF
chmod 755 "$PREFIX/bin/minerops"
ln -sf "$PREFIX/bin/minerops" /usr/local/bin/minerops

say "state, logs, config"
mkdir -p "$STATE/backups" "$STATE/reports" "$LOGD" "$CONF_DIR"
chown -R "$RUN_USER" "$STATE" "$LOGD"
chmod 750 "$STATE" "$LOGD"

# reuse credentials of the existing monitoring system: look for env files that define a HiveOS token
if [[ -z "$IMPORT_ENV" ]]; then
  found=$(grep -lsE '^(export )?(HIVE_TOKEN|HIVEOS_TOKEN|HIVE_API_TOKEN|HIVEOS_API_TOKEN|F2POOL_API_SECRET|F2POOL_TOKEN)=' \
          /etc/*.env /etc/default/* /opt/*/.env /opt/*/*.env /root/.env /root/*/.env /home/*/.env /home/*/*/.env /srv/*/.env 2>/dev/null \
          | grep -v "^$CONF_DIR" | head -5 | paste -sd, || true)
  if [[ -n "$found" ]]; then IMPORT_ENV=$found; echo "found existing credentials in: $found (referenced, not copied)"; fi
fi
TS_IP=$(command -v tailscale >/dev/null && tailscale ip -4 2>/dev/null | head -1 || true)

if [[ ! -f "$CONF" ]]; then
  TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')
  cp "$HERE/deploy/minerops.conf.example" "$CONF"
  python3 - "$CONF" "$TOKEN" "$IMPORT_ENV" "$TS_IP" "$LISTEN" <<'EOF'
import re, sys
p, tok, imp, ts, listen = sys.argv[1:6]
s = open(p).read()
s = re.sub(r"(?m)^admin_token =.*$", f"admin_token = {tok}", s)
if imp:
    s = re.sub(r"(?m)^import_env =.*$", f"import_env = {imp}", s)
if ts:
    s = re.sub(r"(?m)^extra_listen =.*$", f"extra_listen = {ts}:8787", s)
if listen:
    s = re.sub(r"(?m)^listen = .*$", f"listen = {listen}", s)
open(p, "w").write(s)
EOF
  echo "created $CONF (admin token: $TOKEN)"
else
  echo "keeping existing $CONF"
  [[ -n "$IMPORT_ENV" ]] && grep -qE '^import_env =\s*$' "$CONF" && sed -i "s#^import_env =.*#import_env = $IMPORT_ENV#" "$CONF"
fi
chown root:"$(id -gn "$RUN_USER")" "$CONF"; chmod 640 "$CONF"
# env files referenced by import_env must be readable by the service user
IFS=',' read -ra ENVF <<< "$(sed -n 's/^import_env = //p' "$CONF")"
for f in "${ENVF[@]}"; do
  f=$(echo "$f" | xargs); [[ -z "$f" ]] && continue
  sudo -u "$RUN_USER" test -r "$f" || echo "WARNING: $RUN_USER cannot read $f - run the service as its owner (--user) or grant read access"
done
if [[ -d "$RUN_HOME/.ssh" ]]; then
  ls "$RUN_HOME"/.ssh/id_* >/dev/null 2>&1 && echo "SSH keys of $RUN_USER will be reused for rig access" || echo "NOTE: no SSH key in $RUN_HOME/.ssh (SSH deep checks / tuning will be skipped)"
fi

if [[ -n "$INJECT_UI" ]]; then
  say "adding the AI-ops widget to $INJECT_UI"
  HOSTPORT=$(sed -n 's/^extra_listen = \([^,]*\).*/\1/p' "$CONF"); [[ -z "$HOSTPORT" ]] && HOSTPORT=$(sed -n 's/^listen = //p' "$CONF")
  if grep -q "minerops-embed" "$INJECT_UI"; then echo "already present"
  else
    cp -a "$INJECT_UI" "$INJECT_UI.bak-minerops-$(date +%Y%m%d%H%M%S)"
    python3 - "$INJECT_UI" "http://$HOSTPORT/embed.js" <<'EOF'
import sys
p, src = sys.argv[1:3]
s = open(p, encoding="utf-8").read()
tag = f'<script id="minerops-embed" src="{src}"></script>'
s = s.replace("</body>", tag + "\n</body>", 1) if "</body>" in s else s + "\n" + tag + "\n"
open(p, "w", encoding="utf-8").write(s)
EOF
    echo "widget added (backup kept next to the file)"
  fi
fi

if [[ -d /run/systemd/system ]]; then
  say "systemd units"
  sed "s/@RUN_USER@/$RUN_USER/" "$HERE/deploy/minerops.service" > /etc/systemd/system/minerops.service
  cp "$HERE/deploy/minerops-healthcheck.service" "$HERE/deploy/minerops-healthcheck.timer" /etc/systemd/system/
  # keep the journal across reboots as well (our own rotating log is in $LOGD)
  mkdir -p /var/log/journal && systemd-tmpfiles --create --prefix /var/log/journal >/dev/null 2>&1 || true
  systemctl daemon-reload
  systemctl enable minerops.service minerops-healthcheck.timer >/dev/null
else
  echo "WARNING: systemd not running here; start manually with: $PREFIX/bin/minerops run"
  START=0
fi

say "read-only discovery"
sudo -u "$RUN_USER" "$PREFIX/bin/minerops" -c "$CONF" discover --json "$STATE/discover-$(date +%Y%m%d-%H%M%S).json" || true

if [[ $START -eq 1 ]]; then
  say "starting"
  systemctl restart minerops.service
  systemctl start minerops-healthcheck.timer
  sleep 5
  systemctl --no-pager --lines=5 status minerops.service || true
fi

L=$(sed -n 's/^listen = //p' "$CONF"); X=$(sed -n 's/^extra_listen = //p' "$CONF")
cat <<EOF

minerops installed.
  dashboard : http://$L/ ${X:+ and http://$X/}
  admin token: sudo grep admin_token $CONF
  status    : minerops status        logs: journalctl -u minerops -f   or  $LOGD/minerops.log
  stop all automatic actions immediately: minerops estop on
It starts in read-only "observe" mode and promotes itself (canary -> 25% -> 50% -> all rigs) only
after each stage proves stable. Configure notifications in $CONF ([notify]) and run: minerops test-notify
EOF
