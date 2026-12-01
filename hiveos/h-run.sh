#!/usr/bin/env bash
# HiveOS entry point. First start installs prlminer into /opt/prlminer (10-20 min: CUDA compiler,
# Rust build of the official pearl_mining bindings); later starts are instant.
cd "$(dirname "${BASH_SOURCE[0]}")"
[[ -z ${CUSTOM_NAME:-} ]] && . h-manifest.conf
mkdir -p "$(dirname "$CUSTOM_LOG_BASENAME")"

if [[ ! -x /opt/prlminer/venv/bin/python || ! -f /opt/prlminer/app/prlminer/libprlminer.so ]]; then
  echo "prlminer: first run, installing (see ${CUSTOM_LOG_BASENAME}.install.log)"
  bash ./pkg/install.sh 2>&1 | tee "${CUSTOM_LOG_BASENAME}.install.log"
  [[ ${PIPESTATUS[0]} -eq 0 ]] || { echo "prlminer: install failed"; sleep 60; exit 1; }
fi

export PRLMINER_CONF="$CUSTOM_CONFIG_FILENAME"
export CUDA_DEVICE_ORDER=PCI_BUS_ID   # CUDA index == nvidia-smi index (h-stats and minerops rely on it)
/opt/prlminer/app/run.sh 2>&1 | tee -a "${CUSTOM_LOG_BASENAME}.log"
