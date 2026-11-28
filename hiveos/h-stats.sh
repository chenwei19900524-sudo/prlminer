#!/usr/bin/env bash
# Sourced by the Hive agent: must set $khs (total kH/s) and $stats (JSON).
# prlminer reports multiply-accumulates per second; Hive shows them in its own units (1 TH/s = 1e9 kH/s).
STATS_FILE=/run/prlminer-stats.json
khs=0
stats='{"hs":[],"hs_units":"khs","temp":[],"fan":[],"uptime":0,"ar":[0,0],"algo":"pearlhash","ver":"0.1.1"}'

if [[ -f $STATS_FILE ]] && (( $(date +%s) - $(stat -c %Y "$STATS_FILE") < 60 )); then
  doc=$(< "$STATS_FILE")
  khs=$(jq '[.hs[]] | add / 1000 | floor' <<< "$doc" 2>/dev/null)
  # temperature / fan / PCI bus for the devices the miner uses (plain bash + jq, no gawk needed)
  declare -A T F B
  while IFS=',' read -r idx t f bus; do
    idx=${idx// /}; t=${t//[^0-9]/}; f=${f//[^0-9]/}; bus=${bus// /}; bus=${bus#0x}
    T[$idx]=${t:-0}; F[$idx]=${f:-0}; B[$idx]=$((16#${bus:-0}))
  done < <(nvidia-smi --query-gpu=index,temperature.gpu,fan.speed,pci.bus --format=csv,noheader,nounits 2>/dev/null)
  temps=(); fans=(); buses=()
  for d in $(jq -r '.devices[]' <<< "$doc"); do
    temps+=("${T[$d]:-0}"); fans+=("${F[$d]:-0}"); buses+=("${B[$d]:-0}")
  done
  j(){ local IFS=,; echo "[$*]"; }
  stats=$(jq -c --argjson t "$(j "${temps[@]}")" --argjson f "$(j "${fans[@]}")" --argjson b "$(j "${buses[@]}")" '{
      hs: [.hs[] | ./1000 | floor], hs_units: "khs", temp: $t, fan: $f, bus_numbers: $b,
      uptime: .uptime, ar: [(.accepted // .submitted // 0), ((.rejected // 0) + (.invalid // 0))],
      algo: "pearlhash", ver: .ver }' <<< "$doc" 2>/dev/null) || stats='{"hs":[]}'
fi
[[ -z $khs || $khs == null ]] && khs=0
