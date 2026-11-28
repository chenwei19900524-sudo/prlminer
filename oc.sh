#!/usr/bin/env bash
# oc.sh apply|reset [POWER_LIMIT] [CORE_MIN,CORE_MAX] [DEVICES]
# pearlhash runs on the int8 tensor cores: core clock and power limit matter, memory clock barely does.
set -u
cmd=${1:-apply}; pl=${2-300}; lock=${3-1500,1800}; devs=${4:-all}   # empty value = leave unchanged
command -v nvidia-smi >/dev/null || exit 0
[[ $EUID -eq 0 ]] || { echo "oc.sh: not root, skipping clock/power settings"; exit 0; }
[[ "$devs" == all ]] && devs=$(nvidia-smi --query-gpu=index --format=csv,noheader | paste -sd,)
nvidia-smi -pm 1 >/dev/null 2>&1
for i in ${devs//,/ }; do
  if [[ "$cmd" == reset ]]; then
    nvidia-smi -i "$i" -rgc >/dev/null 2>&1 && echo "GPU$i: clocks reset"
  else
    [[ -n "$pl" ]] && nvidia-smi -i "$i" -pl "$pl" >/dev/null 2>&1 && echo "GPU$i: power limit ${pl} W"
    [[ -n "$lock" ]] && nvidia-smi -i "$i" -lgc "$lock" >/dev/null 2>&1 && echo "GPU$i: core clock locked to ${lock} MHz"
  fi
done
exit 0
