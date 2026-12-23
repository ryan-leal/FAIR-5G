#!/usr/bin/env bash
# A2 calibration ramp (one environment): offered registration rate -> rate the
# AMF serves, CPU per container, and a few victim cycles per step.
#
#   bash scripts/a2/calibrate.sh OUT_DIR "60 120 240 480" [BATCH_S] [WINDOW_S]
#   (A2_VIA, A2_GENERATORS, A2_GEN_CPUS, A2_AMF_SACK_MS: see common.sh; every
#   step N must be a multiple of A2_GENERATORS)
#
# Per step N: seed N attackers, start `nr-ue -n N` in batches of BATCH_S
# (offered N/BATCH_S reg/s), 15 s warm-up, AMF counters, WINDOW_S window with
# two `docker stats` samples, AMF counters, 3 victim cycles on ue2_2, stop,
# 20 s cool-down. N = 0 is an idle step: the same window and victim cycles
# with no attacker. Every step also takes cgroup CPU snapshots of every
# container around the window (cg_N_a/b.json; cg_N.txt is the table,
# scripts/a2/cgroup_cpu.py): the amf_cpu and amf_thr columns are the AMF's
# exact CPU % of one CPU over the window and the % of CFS periods in which it
# was throttled (0 without a quota). Steps stop early when the AMF serves < 50 % of the offered
# rate or the victim or ue2_1 loses the radio. Always cleans up and `down`.
# A2_VIA=gnb2 (default): generators behind A2's second gNB; A2_VIA=gnb: the
# prototype (attackers on the victim's gNB).
set -u
export LC_ALL=C   # mawk prints numbers with the locale (pt_BR: "5,0")
OUT=${1:?OUT_DIR}; STEPS=${2:?"steps, e.g. \"50 100 200 500\""}; BATCH=${3:-10}; WINDOW=${4:-40}
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=${FAIR5G_REPO:-$(cd "$HERE/../.." && pwd)}
. "$HERE/common.sh"
# 0 = the idle step; every other step must split among the generators
a2_check_count $(for n in $STEPS; do [ "$n" = 0 ] || echo "$n"; done)
[ -e "$OUT" ] && { echo "$OUT exists"; exit 2; }
mkdir -p "$OUT"
exec > >(tee -a "$OUT/run.log") 2>&1 </dev/null
say() { echo "$(date -Iseconds) $*"; }
A2="python3 $HERE/attackers.py"
cleanup() {
  say "cleanup"
  a2_crash_log "$OUT/kernel_crashes.txt"
  # collect before anything is removed, also after an early exit (RLF)
  for g in $GNBS; do docker exec $g cat /proc/net/snmp > "$OUT/${g}_snmp.txt" 2>&1; done
  docker logs --tail 300 amf > "$OUT/amf_log_tail.txt" 2>&1
  $A2 stop; $A2 unseed
  (cd "$REPO" && sudo ./fair5g down >"$OUT/down.log" 2>&1)
  sudo chown -R "$(id -un):$(id -gn)" "$OUT"; say "done"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

reqs() { python3 -c "import json,sys; d=json.load(open(sys.argv[1])); print(sum(v for k,v in d.items() if k.startswith(sys.argv[2])))" "$1" "$2"; }
# grep -c prints 0 AND exits 1 on no match: do not add "|| echo 0" (gives "0\n0")
rlf() { n=$(docker exec mn.$1 sh -c "grep -ciE 'radio link failure|signal lost' /tmp/$1.log; true" 2>/dev/null); echo "${n:-0}"; }

cd "$REPO" || exit 1
{ echo "boot_id=$(cat /proc/sys/kernel/random/boot_id) uptime_s=$(cut -d' ' -f1 /proc/uptime) a2_commit=$(git -C "$HERE" rev-parse --short HEAD) a2_dirty=$(git -C "$HERE" status --porcelain -- . | wc -l) a2_diff_sha1=$(git -C "$HERE" diff HEAD -- . | sha1sum | cut -c1-12)"
  echo "steps=$STEPS batch_s=$BATCH window_s=$WINDOW"; a2_meta; } | tee "$OUT/meta.txt"
sudo ./fair5g down >/dev/null 2>&1
sudo ./fair5g up "${UP_ARGS[@]}" >"$OUT/up.log" 2>&1 || { say "up failed"; exit 3; }
why=$(a2_check_env "$OUT/meta.txt") || { say "environment check failed: $why"; exit 3; }
for c in ue1 ue2_1 ue2_2; do
  n=0; until docker exec mn.$c ip -4 -o addr show uesimtun0 2>/dev/null | grep -q inet; do
    n=$((n+1)); [ $n -gt 120 ] && { say "$c has no tunnel"; exit 3; }; sleep 2; done
done
say "settle 60 s"; sleep 60
# victim_pre: before any step (victim_0 is the idle step N = 0)
python3 "$HERE/victim_cycles.py" --ue ue2_2 --cycles 3 --interval 8 --out "$OUT/victim_pre.csv"
printf "%-6s %-8s %-9s %-9s %-7s %-7s %-6s %s\n" N offered served succ amf_cpu amf_thr gen_ok victim_t_reg_ms | tee "$OUT/ramp.txt"
for N in $STEPS; do
  say "== step N=$N (offered $(awk -v n=$N -v b=$BATCH 'BEGIN{printf "%.1f", n/b}') reg/s)"
  if [ "$N" != 0 ]; then
    $A2 seed --count "$N" || { say "seed failed"; exit 3; }
    $A2 start --count "$N" --batch-seconds "$BATCH" "${START_ARGS[@]}" || { say "start failed"; exit 3; }
  fi
  sleep 15
  python3 "$HERE/cgroup_cpu.py" snapshot > "$OUT/cg_${N}_a.json"
  $A2 amf-counters > "$OUT/amf_${N}_a.json"; ta=$(date +%s.%N)
  ( sleep 10; docker stats --no-stream --format '{{json .}}'; sleep 10; docker stats --no-stream --format '{{json .}}' ) > "$OUT/docker_stats_${N}.jsonl" 2>&1 &
  sp=$!
  sleep "$WINDOW"; wait $sp   # a bare `wait` would also wait for the >(tee) below exec: deadlock
  $A2 amf-counters > "$OUT/amf_${N}_b.json"; tb=$(date +%s.%N)
  python3 "$HERE/cgroup_cpu.py" snapshot > "$OUT/cg_${N}_b.json"
  python3 "$HERE/cgroup_cpu.py" diff "$OUT/cg_${N}_a.json" "$OUT/cg_${N}_b.json" > "$OUT/cg_${N}.txt"
  amf=$(python3 "$HERE/cgroup_cpu.py" diff --json --names amf "$OUT/cg_${N}_a.json" "$OUT/cg_${N}_b.json" \
        | python3 -c "import json,sys; a=json.load(sys.stdin)['containers'].get('amf'); print(f\"{a['cpu_pct']:.2f} {a['throttled_pct']:.1f}\" if a else '- -')")
  amf=${amf:-- -}   # a failed read must not shift the columns (unquoted below: two fields)
  python3 "$HERE/victim_cycles.py" --ue ue2_2 --cycles 3 --interval 8 --out "$OUT/victim_${N}.csv"
  gen_ok=yes
  if [ "$N" = 0 ]; then gen_ok=-; else $A2 check > "$OUT/atk_check_${N}.txt" 2>&1 || gen_ok=NO; fi
  dead=$(a2_gnbs_alive) || gen_ok="NO:${dead// /,}_down"
  if [ "$N" != 0 ]; then $A2 logs > "$OUT/atk_tail_${N}.txt" 2>&1; $A2 stop; fi
  req=$(awk -v a="$(reqs "$OUT/amf_${N}_a.json" fivegs_amffunction_rm_reginitreq)" -v b="$(reqs "$OUT/amf_${N}_b.json" fivegs_amffunction_rm_reginitreq)" -v ta=$ta -v tb=$tb 'BEGIN{printf "%.2f", (b-a)/(tb-ta)}')
  suc=$(awk -v a="$(reqs "$OUT/amf_${N}_a.json" fivegs_amffunction_rm_reginitsucc)" -v b="$(reqs "$OUT/amf_${N}_b.json" fivegs_amffunction_rm_reginitsucc)" -v ta=$ta -v tb=$tb 'BEGIN{printf "%.2f", (b-a)/(tb-ta)}')
  regs=$(awk -F, 'NR>1 && $3=="ok"{printf "%s ", $4} NR>1 && $3!="ok"{printf "%s ", $3}' "$OUT/victim_${N}.csv")
  printf "%-6s %-8s %-9s %-9s %-7s %-7s %-6s %s\n" "$N" "$(awk -v n=$N -v b=$BATCH 'BEGIN{printf "%.1f", n/b}')" "$req" "$suc" ${amf} "$gen_ok" "$regs" | tee -a "$OUT/ramp.txt"
  say "cool-down 20 s"; sleep 20
  # the victim logs to its cycle files: its RLF is the rlf column of victim_N.csv
  for c in ue1 ue2_1; do
    [ "$(rlf $c)" -gt 0 ] && { say "radio link failure on $c: stopping the ramp"; echo "stopped: RLF $c" >> "$OUT/ramp.txt"; exit 3; }
  done
  case "$gen_ok" in *_down) say "gNB down ($gen_ok): stopping the ramp"; echo "stopped: $gen_ok" >> "$OUT/ramp.txt"; exit 3;; esac
  awk -v r="$req" -v n=$N -v b=$BATCH 'BEGIN{exit !(r < 0.5*n/b)}' && { say "AMF serves < 50 % of the offered rate: stopping"; echo "stopped: served < 50 %" >> "$OUT/ramp.txt"; break; }
done
exit 0
