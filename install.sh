#!/usr/bin/env bash
# prlminer installer — Ubuntu 20.04 / 22.04 / 24.04 and HiveOS (run as root)
#
#   sudo ./install.sh                 pool mining (default)
#   sudo ./install.sh --with-gateway  also install the official pearl-gateway (for solo mining on your own pearld)
#
# What it does: build tools -> CUDA compiler (nvcc only, the driver is not touched) -> uv + Python 3.12 ->
# Rust -> official Pearl sources (pinned commit) -> official pearl_mining bindings -> GPU engine -> self test.
set -euo pipefail

PREFIX=${PREFIX:-/opt/prlminer}
PEARL_REPO=${PEARL_REPO:-https://github.com/pearl-research-labs/pearl.git}
PEARL_REF=${PEARL_REF:-adbfbbac351311859f7f662060f40ef6e57fe109}   # master 2026-11-26 (cert v3, FP8 fork not scheduled)
WITH_GATEWAY=0
[[ "${1:-}" == "--with-gateway" ]] && WITH_GATEWAY=1
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
say(){ echo -e "\n==> $*"; }
die(){ echo "ERROR: $*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "run as root (sudo ./install.sh)"
command -v nvidia-smi >/dev/null || die "NVIDIA driver not found (nvidia-smi missing)"
DRV=$(nvidia-smi --query-gpu=driver_version --format=csv,noheader | head -1)
DRV_MAJOR=${DRV%%.*}
say "NVIDIA driver $DRV"
nvidia-smi --query-gpu=index,name --format=csv,noheader
FREE_GB=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
(( FREE_GB >= 6 )) || echo "WARNING: only ${FREE_GB} GB free on /; the build needs about 6 GB (Rust + CUDA compiler)."

say "system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq build-essential git curl ca-certificates pkg-config wget >/dev/null

# ---------------------------------------------------------------- CUDA compiler
find_nvcc(){
  for c in "${NVCC:-}" "$(command -v nvcc 2>/dev/null || true)" /usr/local/cuda/bin/nvcc /usr/local/cuda-*/bin/nvcc; do
    [[ -n "$c" && -x "$c" ]] && { echo "$c"; return 0; }
  done
  return 1
}
if ! NVCC_BIN=$(find_nvcc); then
  say "installing the CUDA compiler (nvcc) from NVIDIA's repository"
  . /etc/os-release
  DIST="ubuntu${VERSION_ID//./}"
  # CUDA 12.x needs driver >= 525; older drivers get CUDA 11.8 (sm_86 is supported by both)
  if (( DRV_MAJOR >= 525 )); then CV=12-6; else CV=11-8; fi
  wget -q "https://developer.download.nvidia.com/compute/cuda/repos/${DIST}/x86_64/cuda-keyring_1.1-1_all.deb" -O /tmp/cuda-keyring.deb \
    || die "no NVIDIA CUDA repository for ${DIST}; install nvcc manually and rerun with NVCC=/path/to/nvcc"
  dpkg -i /tmp/cuda-keyring.deb >/dev/null
  apt-get update -qq
  apt-get install -y -qq --no-install-recommends "cuda-nvcc-${CV}" "cuda-cudart-dev-${CV}" >/dev/null
  # keep the repo from ever offering driver upgrades (important on HiveOS)
  rm -f /etc/apt/sources.list.d/cuda-*.list
  apt-get update -qq || true
  NVCC_BIN=$(find_nvcc) || die "nvcc installation failed"
fi
say "nvcc: $NVCC_BIN ($("$NVCC_BIN" --version | grep -o 'release [0-9.]*'))"

# ---------------------------------------------------------------- uv + Rust
export PATH="/usr/local/bin:$HOME/.cargo/bin:$PATH"
if ! command -v uv >/dev/null; then
  say "installing uv"
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin INSTALLER_NO_MODIFY_PATH=1 sh >/dev/null
fi
if ! command -v cargo >/dev/null; then
  say "installing Rust (needed to build the official pearl_mining bindings)"
  curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal >/dev/null
  . "$HOME/.cargo/env"
fi

# ---------------------------------------------------------------- sources
say "installing to $PREFIX"
mkdir -p "$PREFIX/src"
if [[ ! -d "$PREFIX/src/pearl/.git" ]]; then
  git clone -q "$PEARL_REPO" "$PREFIX/src/pearl"
fi
git -C "$PREFIX/src/pearl" fetch -q origin "$PEARL_REF" 2>/dev/null || git -C "$PREFIX/src/pearl" fetch -q origin
git -C "$PREFIX/src/pearl" checkout -q "$PEARL_REF"
rm -rf "$PREFIX/app"
mkdir -p "$PREFIX/app"
cp -r "$HERE/prlminer" "$HERE/native" "$HERE/run.sh" "$HERE/oc.sh" "$PREFIX/app/"
[[ -d "$HERE/hiveos" ]] && cp -r "$HERE/hiveos" "$PREFIX/app/"

# ---------------------------------------------------------------- GPU engine
say "building the GPU engine (sm_86 tensor-core kernels)"
make -s -C "$PREFIX/app/native" clean
make -C "$PREFIX/app/native" NVCC="$NVCC_BIN"
cp "$PREFIX/app/native/build/libprlminer.so" "$PREFIX/app/prlminer/"

# ---------------------------------------------------------------- Python env
say "Python 3.12 environment + official pearl_mining bindings (Rust build, takes a few minutes)"
uv venv -q --python 3.12 --seed "$PREFIX/venv"
PY="$PREFIX/venv/bin/python"
uv pip install -q --python "$PY" numpy blake3
uv pip install --python "$PY" "$PREFIX/src/pearl/py-pearl-mining"
if (( WITH_GATEWAY )); then
  say "official pearl-gateway (CPU-only torch)"
  uv pip install --python "$PY" --index-strategy unsafe-best-match \
    --extra-index-url https://download.pytorch.org/whl/cpu \
    "torch==2.11.0" "$PREFIX/src/pearl/miner/miner-utils" "$PREFIX/src/pearl/miner/pearl-gateway"
fi
ln -sf "$PREFIX/app/run.sh" /usr/local/bin/prlminer

# ---------------------------------------------------------------- config + service
if [[ ! -f /etc/prlminer.conf ]]; then
  cp "$HERE/prlminer.conf.example" /etc/prlminer.conf
  echo "created /etc/prlminer.conf - put your wallet and pool in it"
fi
cat > /etc/systemd/system/prlminer.service <<EOF
[Unit]
Description=prlminer (Pearl PRL GPU miner, no dev fee)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=$PREFIX/app/run.sh
Restart=always
RestartSec=10
KillSignal=SIGINT
TimeoutStopSec=40

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload 2>/dev/null || true

say "GPU self test (kernels vs CPU reference)"
cd "$PREFIX/app" && "$PY" -m prlminer --selftest

cat <<EOF

Done.
  1) edit /etc/prlminer.conf (WALLET, POOL)
  2) benchmark:   prlminer --bench 60
  3) mine:        prlminer                 (foreground)
     or service:  systemctl enable --now prlminer && journalctl -u prlminer -f
EOF
