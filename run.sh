#!/usr/bin/env bash
# prlminer launcher: reads /etc/prlminer.conf (or $PRLMINER_CONF), applies tuning, runs the miner.
# Any arguments are passed to the miner, e.g.:  prlminer --bench 60   |   prlminer --selftest
set -u
APP="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
PREFIX="$(dirname "$APP")"
PY="$PREFIX/venv/bin/python"
CONF=${PRLMINER_CONF:-/etc/prlminer.conf}
[[ -f "$CONF" ]] && . "$CONF"

export CUDA_DEVICE_ORDER=PCI_BUS_ID   # CUDA index == nvidia-smi index
# GPUs masked by minerops (AI ops) as persistently faulty
for EXCL in /hive-config/minerops-exclude-gpus /etc/minerops-exclude-gpus; do
  if [[ -s $EXCL ]] && command -v nvidia-smi >/dev/null; then
    ex=",$(tr -d ' \n' < "$EXCL"),"; keep=()
    [[ "${DEVICES:-all}" == all ]] && DEVICES=$(nvidia-smi --query-gpu=index --format=csv,noheader | paste -sd,)
    for d in ${DEVICES//,/ }; do [[ $ex == *",$d,"* ]] || keep+=("$d"); done
    (( ${#keep[@]} )) && DEVICES=$(IFS=,; echo "${keep[*]}") && echo "prlminer: minerops excluded GPUs ${ex//,/ }"
    break
  fi
done

cd "$APP"
if [[ $# -gt 0 ]]; then exec "$PY" -m prlminer --devices "${DEVICES:-all}" "$@"; fi

if [[ "${APPLY_OC:-1}" == 1 ]]; then
  "$APP/oc.sh" apply "${POWER_LIMIT:-}" "${CORE_LOCK:-}" "${DEVICES:-all}"
  trap '"$APP/oc.sh" reset "" "" "${DEVICES:-all}"' EXIT
fi

ARGS=(--devices "${DEVICES:-all}")
if [[ -n "${GATEWAY:-}" ]]; then
  ARGS+=(--gateway "$GATEWAY")
else
  [[ -n "${WALLET:-}" && "${WALLET}" != *YOUR* && "${WALLET}" != *账户名* ]] || { echo "set WALLET in $CONF (F2Pool account name, or prl1... address for other pools)"; exit 1; }
  ARGS+=(--pool "${POOL:?set POOL in $CONF}" --wallet "$WALLET" --worker "${WORKER:-$(hostname)}" --password "${PASSWORD:-x}")
fi
# shellcheck disable=SC2206
ARGS+=(${EXTRA_ARGS:-})
"$PY" -m prlminer "${ARGS[@]}"
