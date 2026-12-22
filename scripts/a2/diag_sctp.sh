#!/usr/bin/env bash
# A2 diagnostic: capture the NGAP SCTP association (gNB <-> AMF) while the
# victim cycles without and with the storm, to see where the ~200 ms waits
# are (delayed SACK hypothesis, net.sctp.sack_timeout = 200). Passive: no
# parameter is changed. Always cleans up and `down`.
#
#   bash scripts/a2/diag_sctp.sh OUT_DIR [COUNT] [BATCH_S] [CYCLES]
set -u
export LC_ALL=C
OUT=${1:?OUT_DIR}; COUNT=${2:-200}; BATCH=${3:-10}; CYCLES=${4:-4}
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=${FAIR5G_REPO:-$(cd "$HERE/../.." && pwd)}
[ -e "$OUT" ] && { echo "$OUT exists"; exit 2; }
mkdir -p "$OUT"
exec > >(tee -a "$OUT/run.log") 2>&1 </dev/null
say() { echo "$(date -Iseconds) $*"; }
A2="python3 $HERE/attackers.py"
TCPDUMP_PID=
cleanup() {
  say "cleanup"
  [ -n "$TCPDUMP_PID" ] && sudo kill "$TCPDUMP_PID" 2>/dev/null && sleep 1
  $A2 stop; $A2 unseed
  (cd "$REPO" && sudo ./fair5g down >"$OUT/down.log" 2>&1)
  sudo chown -R "$(id -un):$(id -gn)" "$OUT"; say "done"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

echo "boot_id=$(cat /proc/sys/kernel/random/boot_id) a2_commit=$(git -C "$HERE" rev-parse --short HEAD) a2_dirty=$(git -C "$HERE" status --porcelain -- . | wc -l)" | tee "$OUT/meta.txt"
cd "$REPO" || exit 1
sudo ./fair5g down >/dev/null 2>&1
sudo ./fair5g up --detach --ues-per-slice 1,2 >"$OUT/up.log" 2>&1 || { say "up failed"; exit 3; }
for c in ue1 ue2_1 ue2_2; do
  n=0; until docker exec mn.$c ip -4 -o addr show uesimtun0 2>/dev/null | grep -q inet; do
    n=$((n+1)); [ $n -gt 120 ] && { say "$c has no tunnel"; exit 3; }; sleep 2; done
done
say "settle 30 s"; sleep 30
GNB_PID=$(docker inspect -f '{{.State.Pid}}' gnb)
AMF_PID=$(docker inspect -f '{{.State.Pid}}' amf)
for p in gnb:$GNB_PID amf:$AMF_PID; do
  echo "${p%%:*} sack_timeout=$(sudo nsenter -t ${p#*:} -n cat /proc/sys/net/sctp/sack_timeout)" | tee -a "$OUT/meta.txt"
done
docker exec gnb sh -c 'cat /proc/net/sctp/assocs' > "$OUT/gnb_sctp_assocs.txt" 2>&1
sudo nsenter -t "$GNB_PID" -n tcpdump -i any -n -s 256 -w "$OUT/ngap.pcap" sctp > "$OUT/tcpdump.log" 2>&1 &
TCPDUMP_PID=$!
sleep 2
say "== i0: $CYCLES victim cycles"
date +%s.%N > "$OUT/i0_start.t"
python3 "$HERE/victim_cycles.py" --ue ue2_2 --cycles "$CYCLES" --interval 6 --out "$OUT/victim_i0.csv"
date +%s.%N > "$OUT/i0_end.t"
say "== storm: $COUNT / $BATCH s"
$A2 seed --count "$COUNT" || exit 3
$A2 start --count "$COUNT" --batch-seconds "$BATCH" || exit 3
sleep 20
date +%s.%N > "$OUT/storm_start.t"
python3 "$HERE/victim_cycles.py" --ue ue2_2 --cycles "$CYCLES" --interval 6 --out "$OUT/victim_storm.csv"
date +%s.%N > "$OUT/storm_end.t"
docker exec a2-atk ip route > "$OUT/atk_routes.txt" 2>&1
exit 0
