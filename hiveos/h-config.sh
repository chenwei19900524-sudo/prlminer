#!/usr/bin/env bash
# Builds the miner config from the Flight Sheet:
#   Pool URL      -> CUSTOM_URL        e.g. stratum+tcp://prl.suprnova.cc:3373
#   Wallet/worker -> CUSTOM_TEMPLATE   e.g. %WAL%.%WORKER_NAME%
#   Pass          -> CUSTOM_PASS       e.g. x
#   Extra config  -> CUSTOM_USER_CONFIG  any prlminer options, plus optional
#                    POWER_LIMIT=300 CORE_LOCK=1500,1800 APPLY_OC=1  (default: use the Hive OC profile)
[[ -z ${CUSTOM_NAME:-} ]] && . "$(dirname "${BASH_SOURCE[0]}")/h-manifest.conf"

url=${CUSTOM_URL%% *}
tmpl=${CUSTOM_TEMPLATE:-}
wallet=${tmpl%%.*}
worker=${tmpl#*.}
[[ "$worker" == "$tmpl" ]] && worker=${WORKER_NAME:-$(hostname)}
pass=${CUSTOM_PASS:-x}

apply_oc=0; power=""; lock=""; extra=""
for tok in ${CUSTOM_USER_CONFIG:-}; do
  case "$tok" in
    POWER_LIMIT=*) power=${tok#*=}; apply_oc=1 ;;
    CORE_LOCK=*)   lock=${tok#*=};  apply_oc=1 ;;
    APPLY_OC=*)    apply_oc=${tok#*=} ;;
    *)             extra+=" $tok" ;;
  esac
done

# GPUs masked by minerops (AI ops) as persistently faulty: comma separated nvidia-smi indices.
devices=all
if [[ -s /hive-config/minerops-exclude-gpus ]] && command -v nvidia-smi >/dev/null; then
  excl=",$(tr -d ' \n' < /hive-config/minerops-exclude-gpus),"
  keep=()
  for d in $(nvidia-smi --query-gpu=index --format=csv,noheader); do [[ $excl == *",$d,"* ]] || keep+=("$d"); done
  (( ${#keep[@]} )) && devices=$(IFS=,; echo "${keep[*]}") && echo "prlminer: minerops excluded GPUs ${excl//,/ }"
fi

cat > "$CUSTOM_CONFIG_FILENAME" <<EOF
WALLET="$wallet"
WORKER="$worker"
POOL="$url"
PASSWORD="$pass"
GATEWAY=""
DEVICES="$devices"
EXTRA_ARGS="--stats-file /run/prlminer-stats.json$extra"
POWER_LIMIT="$power"
CORE_LOCK="$lock"
APPLY_OC=$apply_oc
EOF
echo "prlminer config written to $CUSTOM_CONFIG_FILENAME"
