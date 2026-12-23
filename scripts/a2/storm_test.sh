#!/usr/bin/env bash
# A2: repeated storms through gnb2, to count UERANSIM nr-gnb crashes and to
# profile the storm's CPU for the CPU control (decisions I and task 2/3 of
# 2026-12-23).
#
#   bash scripts/a2/storm_test.sh OUT_DIR STORMS COUNT BATCH_S [DURATION_S]
#
#   OUT_DIR   e.g. ~/dev/fair5g-dev/runs/a2storm40 (must not exist)
#   STORMS    storms to run, each in a fresh environment (down -> up)
#   COUNT     attacker UEs per batch, BATCH_S seconds per batch (offered rate
#             COUNT / BATCH_S reg/s); DURATION_S the storm's length (90)
#
# Per storm sNN/: up (with gnb2), environment check, settle 30 s, two idle
# `docker stats` samples, seed + start, every 5 s the gnb2's UE count
# (nr-cli ue-count), `docker stats` at +20/+40/+60 s, AMF counters at +20 s
# and at the end (served rate), then the graceful stop (the generators switch
# their UEs off), the gNBs checked after the storm AND after the stop, the
# kernel's nr-gnb lines since the storm started, down. Generators:
# A2_GENERATORS / A2_GEN_CPUS (common.sh); A2_TEARDOWN (dereg, default, or
# kill9). Writes OUT_DIR/storms.txt: one line per storm.
set -u
export LC_ALL=C
OUT=${1:?OUT_DIR}; STORMS=${2:?STORMS}; COUNT=${3:?COUNT}; BATCH=${4:?BATCH_S}
DURATION=${5:-90}
TEARDOWN=${A2_TEARDOWN:-dereg}
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=${FAIR5G_REPO:-$(cd "$HERE/../.." && pwd)}
. "$HERE/common.sh"
a2_check_count "$COUNT"
[ "$A2_VIA" = gnb2 ] || { echo "storm_test.sh is for A2_VIA=gnb2"; exit 2; }
case "$TEARDOWN" in dereg|kill9) ;; *) echo "A2_TEARDOWN must be dereg or kill9"; exit 2;; esac
[ "$DURATION" -ge 65 ] 2>/dev/null || { echo "DURATION_S must be >= 65"; exit 2; }
[ -e "$OUT" ] && { echo "$OUT exists"; exit 2; }
mkdir -p "$OUT"
exec > >(tee -a "$OUT/run.log") 2>&1 </dev/null
say() { echo "$(date -Iseconds) $*"; }
A2="python3 $HERE/attackers.py"
GNB2_NODE=UERANSIM-gnb-1-1-2       # gnb2's nr-cli node (NCI 0x20, gNB id 2)

{
  echo "date=$(date -Iseconds) storms=$STORMS count=$COUNT batch_s=$BATCH duration_s=$DURATION teardown=$TEARDOWN"
  echo "offered_reg_s=$(awk -v n=$COUNT -v b=$BATCH 'BEGIN{printf "%.2f", n/b}')"
  echo "boot_id=$(cat /proc/sys/kernel/random/boot_id) uptime_s=$(cut -d' ' -f1 /proc/uptime) kernel=$(uname -r)"
  a2_meta
} | tee "$OUT/meta.txt"
vmstat -n -t 5 > "$OUT/vmstat.txt" 2>&1 &
VMSTAT=$!
cleanup() {
  $A2 stop --force >/dev/null 2>&1; $A2 unseed >/dev/null 2>&1
  (cd "$REPO" && sudo ./fair5g down >/dev/null 2>&1)
  kill "$VMSTAT" 2>/dev/null
  sudo chown -R "$(id -un):$(id -gn)" "$OUT"
}
trap cleanup EXIT
trap 'exit 130' INT TERM
cd "$REPO" || exit 1
printf "%-4s %-12s %-8s %-22s %-8s %-8s %s\n" storm served/succ env crash crash_s phase \
  "failed_switchoffs sigterm_batches held_at_sigterm forced_generators" > "$OUT/storms.txt"

stats() { docker stats --no-stream --format '{{json .}}' >> "$1" 2>&1; }
served() {   # served reg/s between two counter files and their times
  python3 - "$@" <<'PY'
import json, sys
a, b = (json.load(open(f)) for f in sys.argv[1:3])
ta, tb = (float(open(f).read()) for f in sys.argv[3:5])
r = lambda k: (b.get(k, 0) - a.get(k, 0)) / (tb - ta)
print(f"{r('fivegs_amffunction_rm_reginitreq'):.2f}/{r('fivegs_amffunction_rm_reginitsucc'):.2f}")
PY
}

for i in $(seq -f %02g 1 "$STORMS"); do
  D=$OUT/s$i; mkdir -p "$D"
  say "== storm $i/$STORMS"
  sudo ./fair5g down >/dev/null 2>&1
  if ! sudo ./fair5g up "${UP_ARGS[@]}" >"$D/up.log" 2>&1 || ! why=$(a2_check_env "$D/meta.txt"); then
    say "storm $i: environment failed (${why:-up})"
    printf "%-4s %-8s %-8s\n" "$i" - "${why:-up_failed}" >> "$OUT/storms.txt"; continue
  fi
  sleep 30
  stats "$D/stats_idle.jsonl"; sleep 5; stats "$D/stats_idle.jsonl"
  $A2 seed --count "$COUNT" --teardown "$TEARDOWN" > "$D/seed.txt" 2>&1 \
    || { say "seed failed"; cat "$D/seed.txt"; exit 3; }
  T0=$(date +%s.%N); T0ISO=$(date '+%F %T')
  $A2 start --count "$COUNT" --batch-seconds "$BATCH" --teardown "$TEARDOWN" "${START_ARGS[@]}" \
    > "$D/start.txt" 2>&1 || { say "start failed"; cat "$D/start.txt"; exit 3; }
  ( while :; do
      echo "$(date +%s.%N) $(docker exec gnb2 timeout 3 /UERANSIM/nr-cli "$GNB2_NODE" -e ue-count 2>&1 | tr -d '\n')"
      sleep 5
    done ) > "$D/gnb2_ue_count.txt" 2>&1 &
  CNT=$!
  sleep 20; $A2 amf-counters > "$D/amf_a.json"; date +%s.%N > "$D/amf_a.t"; stats "$D/stats_storm.jsonl"
  sleep 20; stats "$D/stats_storm.jsonl"
  sleep 20; stats "$D/stats_storm.jsonl"
  sleep $((DURATION - 60 - 3))
  $A2 amf-counters > "$D/amf_b.json"; date +%s.%N > "$D/amf_b.t"
  rate=$(served "$D/amf_a.json" "$D/amf_b.json" "$D/amf_a.t" "$D/amf_b.t")
  alive_storm=yes; dead_storm=$(a2_gnbs_alive) || alive_storm=no
  $A2 logs > "$D/atk_logs.txt" 2>&1
  TS=$(date +%s.%N)                  # the graceful stop starts
  $A2 stop > "$D/stop.txt" 2>&1
  kill "$CNT" 2>/dev/null; wait "$CNT" 2>/dev/null
  alive_stop=yes; dead_stop=$(a2_gnbs_alive) || alive_stop=no
  echo "dead_after_storm=${dead_storm:-} dead_after_stop=${dead_stop:-}" >> "$D/meta.txt"
  $A2 unseed > /dev/null
  [ -z "$(docker ps -a --format '{{.Names}}' | grep -E '^a2-atk')" ] || { say "generators left after stop"; exit 3; }
  sudo journalctl -k --since "$T0ISO" -o short-unix 2>/dev/null | grep -E "nr-gnb|segfault|general protection" \
    > "$D/kernel_crashes.txt" || true
  crash=none crash_s=- phase=-
  if grep -q nr-gnb "$D/kernel_crashes.txt"; then
    first=$(grep nr-gnb "$D/kernel_crashes.txt" | awk 'NR==1{print $1}')
    crash=$(grep -c nr-gnb "$D/kernel_crashes.txt")x_nr-gnb
    crash_s=$(awk -v a="$T0" -v b="$first" 'BEGIN{printf "%.1f", b-a}')
    phase=storm; awk -v b="$first" -v s="$TS" 'BEGIN{exit !(b >= s)}' && phase=stop
  elif [ "$alive_storm$alive_stop" != yesyes ]; then
    crash=gnb_down_no_kernel_line
  fi
  failed=$(grep -o "failed switch-offs [0-9]*" "$D/stop.txt" | awk '{s+=$3} END{print s+0}')
  terms=$(grep -o "ended by SIGTERM [0-9]*" "$D/stop.txt" | awk '{s+=$4} END{print s+0}')
  held=$(grep -o "held at a SIGTERM [0-9]*" "$D/stop.txt" | awk '{s+=$5} END{print s+0}')
  forced=$(grep -c "removed by force" "$D/stop.txt")
  printf "%-4s %-12s %-8s %-22s %-8s %-8s %s\n" "$i" "$rate" ok "$crash" "$crash_s" "$phase" \
    "$failed $terms $held $forced" | tee -a "$OUT/storms.txt"
  for g in $GNBS; do docker logs --tail 300 "$g" > "$D/${g}_log_tail.txt" 2>&1; done
  sudo ./fair5g down > "$D/down.log" 2>&1
done
say "done"
cat "$OUT/storms.txt"
