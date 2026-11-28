#!/usr/bin/env bash
# Builds prlminer-<ver>.tar.gz in the layout HiveOS expects for custom miners (top dir = miner name).
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VER=$(grep CUSTOM_VERSION "$ROOT/hiveos/h-manifest.conf" | cut -d= -f2)
OUT=${1:-$ROOT/dist}
STAGE=$(mktemp -d)
mkdir -p "$STAGE/prlminer/pkg" "$OUT"
cp "$ROOT"/hiveos/h-*.sh "$ROOT/hiveos/h-manifest.conf" "$STAGE/prlminer/"
cp -r "$ROOT/prlminer" "$ROOT/native" "$ROOT/install.sh" "$ROOT/run.sh" "$ROOT/oc.sh" "$ROOT/prlminer.conf.example" "$STAGE/prlminer/pkg/"
mkdir -p "$STAGE/prlminer/pkg/hiveos" && cp "$ROOT"/hiveos/h-* "$STAGE/prlminer/pkg/hiveos/"
find "$STAGE" -name __pycache__ -prune -exec rm -rf {} + ; rm -rf "$STAGE/prlminer/pkg/native/build"
chmod +x "$STAGE"/prlminer/*.sh "$STAGE"/prlminer/pkg/*.sh
tar -C "$STAGE" -czf "$OUT/prlminer-$VER.tar.gz" prlminer
rm -rf "$STAGE"
echo "$OUT/prlminer-$VER.tar.gz"
