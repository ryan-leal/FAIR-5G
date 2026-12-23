#!/usr/bin/env bash
# A2 diagnostic: capture the N2 SCTP association of every gNB (gnb, and gnb2
# with A2_VIA=gnb2) while the victim cycles without and with the storm, and
# count the stalls ended by a late SACK per gNB (sctp_windows.py). Passive:
# no parameter is changed (A2_AMF_SACK_MS changes the AMF at `up`, on
# request). Always cleans up and `down`.
#
#   bash scripts/a2/diag_sctp.sh OUT_DIR [COUNT] [BATCH_S] [CYCLES]
#   (A2_VIA, A2_GENERATORS, A2_GEN_CPUS, A2_AMF_SACK_MS: see common.sh)
set -u
export LC_ALL=C
OUT=${1:?OUT_DIR}; COUNT=${2:-200}; BATCH=${3:-10}; CYCLES=${4:-4}
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=${FAIR5G_REPO:-$(cd "$HERE/../.." && pwd)}
. "$HERE/common.sh"
a2_check_count "$COUNT"
[ -e "$OUT" ] && { echo "$OUT exists"; exit 2; }
mkdir -p "$OUT"
exec > >(tee -a "$OUT/run.log") 2>&1 </dev/null
say() { echo "$(date -Iseconds) $*"; }
A2="python3 $HERE/attackers.py"
TCPDUMP_PIDS=
cleanup() {
  say "cleanup"
  a2_crash_log "$OUT/kernel_crashes.txt"
  for p in $TCPDUMP_PIDS; do sudo kill "$p" 2>/dev/null; done; [ -n "$TCPDUMP_PIDS" ] && sleep 1
  $A2 stop; $A2 unseed
  (cd "$REPO" && sudo ./fair5g down >"$OUT/down.log" 2>&1)
  sudo chown -R "$(id -un):$(id -gn)" "$OUT"; say "done"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

{ echo "boot_id=$(cat /proc/sys/kernel/random/boot_id) a2_commit=$(git -C "$HERE" rev-parse --short HEAD) a2_dirty=$(git -C "$HERE" status --porcelain -- . | wc -l)"
  echo "count=$COUNT batch_s=$BATCH cycles=$CYCLES"; a2_meta; } | tee "$OUT/meta.txt"
cd "$REPO" || exit 1
sudo ./fair5g down >/dev/null 2>&1
sudo ./fair5g up "${UP_ARGS[@]}" >"$OUT/up.log" 2>&1 || { say "up failed"; exit 3; }
why=$(a2_check_env "$OUT/meta.txt") || { say "environment check failed: $why"; exit 3; }
for c in ue1 ue2_1 ue2_2; do
  n=0; until docker exec mn.$c ip -4 -o addr show uesimtun0 2>/dev/null | grep -q inet; do
    n=$((n+1)); [ $n -gt 120 ] && { say "$c has no tunnel"; exit 3; }; sleep 2; done
done
say "settle 30 s"; sleep 30
for c in $GNBS amf; do
  pid=$(docker inspect -f '{{.State.Pid}}' $c)
  echo "sack_timeout_$c=$(sudo nsenter -t $pid -n cat /proc/sys/net/sctp/sack_timeout)" | tee -a "$OUT/meta.txt"
done
for g in $GNBS; do
  docker exec $g sh -c 'cat /proc/net/sctp/assocs' > "$OUT/${g}_sctp_assocs.txt" 2>&1
  pid=$(docker inspect -f '{{.State.Pid}}' $g)
  # one capture per gNB, in its own netns: ngap_gnb.pcap, ngap_gnb2.pcap
  sudo nsenter -t "$pid" -n tcpdump -i any -n -s 256 -w "$OUT/ngap_$g.pcap" sctp > "$OUT/tcpdump_$g.log" 2>&1 &
  TCPDUMP_PIDS="$TCPDUMP_PIDS $!"
done
sleep 2
say "== i0: $CYCLES victim cycles"
date +%s.%N > "$OUT/i0_start.t"
python3 "$HERE/victim_cycles.py" --ue ue2_2 --cycles "$CYCLES" --interval 6 --out "$OUT/victim_i0.csv"
date +%s.%N > "$OUT/i0_end.t"
say "== storm: $COUNT / $BATCH s"
$A2 seed --count "$COUNT" || exit 3
$A2 start --count "$COUNT" --batch-seconds "$BATCH" "${START_ARGS[@]}" || exit 3
sleep 20
$A2 amf-counters > "$OUT/amf_storm_start.json"; date +%s.%N > "$OUT/amf_storm_start.t"
date +%s.%N > "$OUT/storm_start.t"
python3 "$HERE/victim_cycles.py" --ue ue2_2 --cycles "$CYCLES" --interval 6 --out "$OUT/victim_storm.csv"
date +%s.%N > "$OUT/storm_end.t"
dead=$(a2_gnbs_alive) || { say "gNB down during the storm: $dead"; echo "gnb_crashed=$dead" >> "$OUT/meta.txt"; echo "invalid:gnb_crashed" > "$OUT/status"; exit 3; }
$A2 check > "$OUT/atk_check.txt" 2>&1 || { say "a generator stopped"; echo "invalid:attacker_not_running" > "$OUT/status"; exit 3; }
echo valid > "$OUT/status"
for n in $(docker ps --filter name=^a2-atk --format '{{.Names}}'); do
  echo "== $n"; docker exec $n ip route
done > "$OUT/atk_routes.txt" 2>&1
$A2 amf-counters > "$OUT/amf_storm_end.json"; date +%s.%N > "$OUT/amf_storm_end.t"
exit 0
