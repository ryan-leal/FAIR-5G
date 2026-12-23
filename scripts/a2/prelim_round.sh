#!/usr/bin/env bash
# A2 preliminary round: victim timing on slice 2 without and with a
# registration storm from slice 1, in ONE environment (paired blocks).
#
#   bash scripts/a2/prelim_round.sh OUT_DIR ORDER COUNT BATCH_S [CYCLES] [INTERVAL_S]
#
#   OUT_DIR   e.g. ~/dev/fair5g-dev/runs/a2prelim/r001 (must not exist)
#   ORDER     the blocks, comma-separated, each once: i0 (no attack), storm,
#             cpu (the CPU control: the storm's CPU load without any
#             registration, needs A2_CPU_PCTS); e.g. i0,storm or cpu,i0,storm;
#             i0q and stormq: i0 and storm with the AMF capped at
#             A2_AMF_QUOTA_PCT % of one CPU (CFS period A2_AMF_QUOTA_PERIOD_MS,
#             default 100), the feasibility test of 2026-12-23
#   COUNT     attacker UEs per batch (nr-ue -n COUNT), BATCH_S seconds per batch:
#             offered rate = COUNT / BATCH_S registrations/s
#   CYCLES    victim cycles per block (default 8), INTERVAL_S between starts (8)
#
# Needs: the repo with this branch at $FAIR5G_REPO (default: two levels up),
# passwordless sudo, docker. It runs `down` first and ALWAYS `down` at the end,
# removes the attacker container and deletes the attacker subscribers.
#
# Round: down -> up --ues-per-slice 1,2 -> tunnels -> settle -> idle ping on
# ue2_1 (30 s, judged against 3.0 ms like campaign.py) -> the two blocks in
# ORDER -> radio check -> collect -> cleanup. Each block: AMF counters, a
# negative control on the ESTABLISHED slice-2 session (ue2_1: iperf3 TCP DL
# + ping through the tunnel) for the whole block, CYCLES victim cycles on
# ue2_2 (deregister, restart nr-ue, time registration and PDU session), AMF
# counters. The storm block seeds COUNT attackers and starts them 20 s before
# the victim cycles; after it the attackers stop (gracefully: they switch
# their UEs off) and the AMF gets 30 s. The cpu block starts the burners of
# `attackers.py burn --pcts "$A2_CPU_PCTS"` 20 s before the victim cycles and
# removes them after, with the same 30 s. No block may start with an a2-atk*
# or a2-cpu* container left over (leftover_containers), so the cpu block runs
# with no attacker at all; every block records the AMF's registrations beyond
# the victim's cycles (extra_registrations_<block> in meta.txt: information,
# not a validity rule, since the victim's own retries count there too).
# Every block starts with the gNBs checked, and the storm's stop is checked
# too (a gnb2 that dies during the stop would leave the next block without
# it). Block times: block_<name>.t; VM CPU: vmstat.txt (1 s, with
# timestamps), summarized over the victim's window (amf_<block>_*.t).
#
# AMF CPU quota (i0q, stormq): `attackers.py amf-quota` caps only the amf
# container right before the block (before the attackers start) and removes
# the cap right after the victim's window, so the attackers' stop and the
# cool-down run uncapped as after storm. The period (default 100 ms, Docker's
# and Kubernetes' default) is part of the condition: the AMF runs its quota
# and then waits for the next period. Every block records the AMF's cpu.max
# at the end of its victim window (amf_cpu_max_<block> in meta.txt): a capped
# block without the cap, or an uncapped block with one, is invalid
# (amf_quota_mismatch), and so is a round whose AMF starts capped. The served
# rate of stormq is recorded (attack_rate_stormq.txt) but not judged: a
# capped AMF that serves less is the point of the test. Every block also
# takes cgroup CPU snapshots of every container around the victim window
# (cg_<block>_before/after.json, scripts/a2/cgroup_cpu.py: decision L, the
# CPU profile measured inside the round).
#
# Generators: A2_VIA / A2_GENERATORS / A2_GEN_CPUS / A2_AMF_SACK_MS, see
# common.sh. Default A2_VIA=gnb2: the attackers register through A2's second
# gNB (`up --a2-gnb2`) and share only the core with the victim. A2_VIA=gnb is
# the prototype of 2026-12-22 (attackers on the victim's gNB).
set -u
export LC_ALL=C   # mawk reads and prints numbers with the locale (pt_BR: "3,5")
OUT=${1:?OUT_DIR}; ORDER=${2:?ORDER}; COUNT=${3:?COUNT}; BATCH=${4:?BATCH_S}
CYCLES=${5:-8}; INTERVAL=${6:-8}
A2_CPU_PCTS=${A2_CPU_PCTS:-}
A2_AMF_QUOTA_PCT=${A2_AMF_QUOTA_PCT:-}
A2_AMF_QUOTA_PERIOD_MS=${A2_AMF_QUOTA_PERIOD_MS:-100}
AMF_CPU_MAX=   # the cpu.max a capped block must show: "<quota us> <period us>"
SETTLE=${A2_SETTLE:-60}
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=${FAIR5G_REPO:-$(cd "$HERE/../.." && pwd)}
. "$HERE/common.sh"
a2_check_count "$COUNT"
seen=","
for b in ${ORDER//,/ }; do
  case "$b" in i0|storm|cpu|i0q|stormq) ;; *) echo "ORDER: unknown block $b (i0, storm, cpu, i0q, stormq)"; exit 2;; esac
  case "$seen" in *",$b,"*) echo "ORDER: $b twice"; exit 2;; esac
  seen="$seen$b,"
done
[ "$(echo "${ORDER//,/ }" | wc -w)" -ge 2 ] || { echo "ORDER needs at least two blocks"; exit 2; }
case ",$ORDER," in *,cpu,*) [ -n "$A2_CPU_PCTS" ] || { echo "the cpu block needs A2_CPU_PCTS"; exit 2; };; esac
case ",$ORDER," in *,i0q,*|*,stormq,*)
  awk -v c="$A2_AMF_QUOTA_PCT" 'BEGIN{exit !(c ~ /^[0-9]+(\.[0-9]+)?$/ && c > 0)}' \
    || { echo "the i0q/stormq blocks need A2_AMF_QUOTA_PCT (a number > 0)"; exit 2; }
  case "$A2_AMF_QUOTA_PERIOD_MS" in ''|*[!0-9]*) echo "A2_AMF_QUOTA_PERIOD_MS must be an integer (ms)"; exit 2;; esac
  # attackers.py amf_quota_cmd itself: every range check before `up`
  AMF_CPU_MAX=$(python3 -c "
import sys
sys.path.insert(0, sys.argv[1])
from attackers import amf_quota_cmd
try:
    print(amf_quota_cmd(float(sys.argv[2]), int(sys.argv[3]))[1])
except ValueError as e:
    print(e); sys.exit(1)
" "$HERE" "$A2_AMF_QUOTA_PCT" "$A2_AMF_QUOTA_PERIOD_MS" 2>&1) \
    || { echo "A2_AMF_QUOTA_PCT/A2_AMF_QUOTA_PERIOD_MS refused: $AMF_CPU_MAX"; exit 2; }
  ;;
esac
[ -e "$OUT" ] && { echo "$OUT exists"; exit 2; }
mkdir -p "$OUT"
exec > >(tee -a "$OUT/run.log") 2>&1 </dev/null
say() { echo "$(date -Iseconds) $*"; }
A2="python3 $HERE/attackers.py"
STATUS=running

cleanup() {
  say "cleanup"
  a2_crash_log "$OUT/kernel_crashes.txt"
  [ -n "${NEG_PID:-}" ] && kill "$NEG_PID" 2>/dev/null
  [ -n "${PING_PID:-}" ] && kill "$PING_PID" 2>/dev/null
  [ -n "${VMSTAT_PID:-}" ] && kill "$VMSTAT_PID" 2>/dev/null
  [ -n "${STATS_PID:-}" ] && kill "$STATS_PID" 2>/dev/null
  # before anything is removed (down deletes the containers and their logs),
  # also after an early exit: a dead AMF's abort message is only here
  docker inspect -f '{{.Name}} running={{.State.Running}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}} finished={{.State.FinishedAt}}' \
    amf $GNBS > "$OUT/core_state_cleanup.txt" 2>&1
  docker logs --timestamps --tail 20000 amf > "$OUT/amf_log_cleanup.txt" 2>&1
  for g in $GNBS; do docker logs --timestamps --tail 300 "$g" > "$OUT/${g}_log_cleanup.txt" 2>&1; done
  $A2 stop
  $A2 unseed
  $A2 burn-stop
  $A2 amf-quota --clear >/dev/null 2>&1   # down recreates the amf container anyway
  (cd "$REPO" && sudo ./fair5g down >"$OUT/down.log" 2>&1)
  sudo chown -R "$(id -un):$(id -gn)" "$OUT"
  echo "$STATUS" > "$OUT/status"
  say "round finished: $STATUS"
}
trap cleanup EXIT
trap 'STATUS=interrupted; exit 130' INT TERM

{
  echo "date=$(date -Iseconds)"
  echo "order=$ORDER count=$COUNT batch_s=$BATCH offered_reg_s=$(awk -v n=$COUNT -v b=$BATCH 'BEGIN{printf "%.2f", n/b}')"
  echo "cycles=$CYCLES interval_s=$INTERVAL settle_s=$SETTLE"
  echo "boot_id=$(cat /proc/sys/kernel/random/boot_id) uptime_s=$(cut -d' ' -f1 /proc/uptime) kernel=$(uname -r)"
  echo "clocksource=$(cat /sys/devices/system/clocksource/clocksource0/current_clocksource)"
  # pathspec "." = scripts/a2 (git -C runs from $HERE)
  echo "a2_commit=$(git -C "$HERE" rev-parse --short HEAD) a2_dirty=$(git -C "$HERE" status --porcelain -- . | wc -l) a2_diff_sha1=$(git -C "$HERE" diff HEAD -- . | sha1sum | cut -c1-12)"
  a2_meta
  echo "attacker_cpus=$A2_GEN_CPUS attacker_tempo_ms=$(( 1000 * BATCH * A2_GENERATORS / COUNT )) teardown=dereg"
  echo "cpu_pcts=${A2_CPU_PCTS:-none}"
  # only a round with capped blocks records a quota (MIX_KEYS pools by it)
  if [ -n "$AMF_CPU_MAX" ]; then
    echo "amf_quota_pct=$A2_AMF_QUOTA_PCT amf_quota_period_ms=$A2_AMF_QUOTA_PERIOD_MS amf_quota_cpu_max=${AMF_CPU_MAX/ //}"
  else
    echo "amf_quota_pct=none amf_quota_period_ms=none"
  fi
} | tee "$OUT/meta.txt"

cd "$REPO" || exit 1
vmstat -n -t 1 > "$OUT/vmstat.txt" 2>&1 &
VMSTAT_PID=$!
sudo ./fair5g down >/dev/null 2>&1
say "up ${UP_ARGS[*]}"
if ! sudo ./fair5g up "${UP_ARGS[@]}" >"$OUT/up.log" 2>&1; then
  STATUS=invalid:up_failed; exit 3
fi
if ! why=$(a2_check_env "$OUT/meta.txt"); then
  say "environment check failed: $why"; STATUS=invalid:$why; exit 3
fi
# meta values have no spaces (meta() splits on them): cpu.max "5000 100000" -> 5000/100000
if ! cm=$($A2 amf-quota --show 2>&1); then
  say "cannot read the AMF's cpu.max: $cm"; STATUS=invalid:amf_quota_show_failed; exit 3
fi
cm=${cm##*cpu.max }; echo "amf_cpu_max_at_up=${cm/ //}" >> "$OUT/meta.txt"
case "$cm" in "max "*) ;; *) say "AMF capped before any block: $cm"; STATUS=invalid:amf_quota_left_over; exit 3;; esac
for c in ue1 ue2_1 ue2_2; do
  n=0
  until docker exec mn.$c ip -4 -o addr show uesimtun0 2>/dev/null | grep -q inet; do
    n=$((n+1)); [ $n -gt 120 ] && { say "$c has no tunnel"; STATUS=invalid:no_tunnel:$c; exit 3; }
    sleep 2
  done
done
say "all UEs have tunnels; settle $SETTLE s"; sleep "$SETTLE"
T21=$(docker exec mn.ue2_1 ip -4 -o addr show uesimtun0 | awk '{print $4}' | cut -d/ -f1)
echo "ue2_1_tun=$T21" >> "$OUT/meta.txt"
docker exec upf2 sh -c 'iperf3 -s -D -p 5301'; sleep 1

say "idle ping ue2_1 (30 s)"
docker exec mn.ue2_1 ping -I uesimtun0 -i 0.2 -c 150 10.46.0.1 > "$OUT/ping_idle.txt" 2>&1
IDLE=$(grep -o 'time=[0-9.]*' "$OUT/ping_idle.txt" | cut -d= -f2 | sort -n | awk '{a[NR]=$1} END{if(NR) print (NR%2 ? a[(NR+1)/2] : (a[NR/2]+a[NR/2+1])/2)}')
say "idle ping median ${IDLE:-none} ms"
echo "idle_ping_median_ms=${IDLE:-}" >> "$OUT/meta.txt"
if [ -z "$IDLE" ] || awk -v v="$IDLE" 'BEGIN{exit !(v>3.0)}'; then
  STATUS=invalid:host_degraded_or_no_replies; exit 3
fi

# served registration rate over the block (AMF counters) / offered >= 0.8?
rate_ok() {
  python3 - "$OUT" "$1" "$(awk -v n=$COUNT -v b=$BATCH 'BEGIN{print n/b}')" <<'PY'
import json, sys
out, block, offered = sys.argv[1], sys.argv[2], float(sys.argv[3])
f = lambda k: sum(v for n, v in json.load(open(f"{out}/amf_{block}_{k}.json")).items()
                  if n == "fivegs_amffunction_rm_reginitreq" or n.startswith("fivegs_amffunction_rm_reginitreq{"))
t = lambda k: float(open(f"{out}/amf_{block}_{k}.t").read())
rate = (f("after") - f("before")) / (t("after") - t("before"))
print(f"served {rate:.2f} reg/s of {offered:.2f} offered")
sys.exit(0 if rate >= 0.8 * offered else 4)   # 4 = shortfall; other codes = no reading
PY
}

# registrations the AMF counted in a block (initial registration requests)
reg_delta() {
  python3 - "$OUT/amf_$1_before.json" "$OUT/amf_$1_after.json" <<'PY'
import json, sys
a, b = (json.load(open(f)) for f in sys.argv[1:])
k = "fivegs_amffunction_rm_reginitreq"
print(int(b.get(k, 0) - a.get(k, 0)))
PY
}

block() {
  local name=$1 dur rc n cm
  # base: what runs (i0, storm, cpu); capped: the AMF quota is on; sfx keeps
  # the storm files of storm and stormq apart
  local base=${name%q} capped= sfx=
  [ "$base" != "$name" ] && { capped=1; sfx=_$name; }
  say "== block $name"
  dead=$(a2_gnbs_alive) || { say "gNB down before block $name: $dead"; STATUS=invalid:gnb_crashed:${dead// /,}; exit 3; }
  left=$(docker ps -a --format '{{.Names}}' | grep -E '^a2-(atk|cpu)' | tr '\n' ' ')
  [ -z "$left" ] || { say "left over before block $name: $left"; STATUS=invalid:leftover_containers; exit 3; }
  date +%s.%N > "$OUT/block_${name}.t"
  if [ -n "$capped" ]; then
    $A2 amf-quota --pct "$A2_AMF_QUOTA_PCT" --period-ms "$A2_AMF_QUOTA_PERIOD_MS" \
      || { STATUS=invalid:amf_quota_failed; exit 3; }
  fi
  if [ "$base" = cpu ]; then
    $A2 burn --pcts "$A2_CPU_PCTS" || { STATUS=invalid:cpu_control_start_failed; exit 3; }
    sleep 20
  fi
  if [ "$base" = storm ]; then
    $A2 seed --count "$COUNT" || { STATUS=invalid:attack_seed_failed; exit 3; }
    $A2 start --count "$COUNT" --batch-seconds "$BATCH" "${START_ARGS[@]}" || { STATUS=invalid:attack_start_failed; exit 3; }
    sleep 20
  fi
  python3 "$HERE/cgroup_cpu.py" snapshot > "$OUT/cg_${name}_before.json"
  $A2 amf-counters > "$OUT/amf_${name}_before.json"; date +%s.%N > "$OUT/amf_${name}_before.t"
  dur=$(( CYCLES * INTERVAL + 10 ))
  timeout $((dur + 40)) docker exec mn.ue2_1 iperf3 -c 10.46.0.1 -B "$T21" -p 5301 -t $dur -O 2 -R -J \
    > "$OUT/negctl_${name}.json" 2>&1 &
  NEG_PID=$!
  docker exec mn.ue2_1 ping -I uesimtun0 -i 0.2 -c $(( dur * 5 )) 10.46.0.1 > "$OUT/ping_${name}.txt" 2>&1 &
  PING_PID=$!
  ( for _ in 1 2 3; do sleep 15; docker stats --no-stream --format '{{json .}}'; done ) \
    > "$OUT/docker_stats_${name}.jsonl" 2>&1 &
  STATS_PID=$!
  python3 "$HERE/victim_cycles.py" --ue ue2_2 --cycles "$CYCLES" --interval "$INTERVAL" \
    --out "$OUT/victim_${name}.csv"
  # a gNB or the AMF that died during the cycles (2026-12-23: gnb2 crashed and
  # the capped AMF aborted 0.4 s later) makes the block, and the round, invalid
  local why= gok=0
  dead=$(a2_gnbs_alive) || gok=1
  [ $gok -eq 0 ] || why="gnb_crashed:${dead// /,}"
  [ "$(docker inspect -f '{{.State.Running}}' amf 2>/dev/null)" = true ] || why="${why:+$why;}amf_down"
  [ -z "$why" ] || { say "after the victim cycles of $name: $why"; STATUS=invalid:$why; exit 3; }
  $A2 amf-counters > "$OUT/amf_${name}_after.json"; date +%s.%N > "$OUT/amf_${name}_after.t"
  python3 "$HERE/cgroup_cpu.py" snapshot > "$OUT/cg_${name}_after.json"
  if ! cm=$($A2 amf-quota --show 2>&1); then
    say "cannot read the AMF's cpu.max: $cm"; STATUS=invalid:amf_quota_show_failed:$name; exit 3
  fi
  cm=${cm##*cpu.max }; echo "amf_cpu_max_${name}=${cm/ //}" | tee -a "$OUT/meta.txt"
  # capped: exactly the asked quota; otherwise: no cap
  case "$capped:$cm" in
    "1:$AMF_CPU_MAX") ;;
    ":max "*) ;;
    *) STATUS=invalid:amf_quota_mismatch:$name; exit 3;;
  esac
  # the cap covers the victim's window only: the attackers' stop and the
  # cool-down run uncapped after storm and stormq alike (review 2026-12-23)
  if [ -n "$capped" ]; then
    $A2 amf-quota --clear || { STATUS=invalid:amf_quota_clear_failed; exit 3; }
  fi
  wait "$NEG_PID"; rc=$?; NEG_PID=
  [ $rc -eq 0 ] || { say "negative control iperf3 failed (rc=$rc)"; STATUS=invalid:negctl_failed:iperf3; exit 3; }
  wait "$PING_PID"; rc=$?; PING_PID=
  [ $rc -eq 0 ] || { say "negative control ping failed (rc=$rc)"; STATUS=invalid:negctl_failed:ping; exit 3; }
  wait "$STATS_PID"; STATS_PID=
  n=$(reg_delta "$name"); echo "extra_registrations_${name}=$((n - CYCLES))" | tee -a "$OUT/meta.txt"
  if [ "$base" = cpu ]; then
    n=$(docker ps --filter 'name=^a2-cpu-' --filter status=running -q | wc -l)
    [ "$n" -eq "$(echo "${A2_CPU_PCTS//,/ }" | wc -w)" ] || { STATUS=invalid:cpu_control_not_running; exit 3; }
    $A2 burn-stop || { STATUS=invalid:cpu_control_stop_failed; exit 3; }
    say "CPU control stopped; cool-down 30 s (as after the storm)"; sleep 30
  fi
  if [ "$base" = storm ]; then
    dead=$(a2_gnbs_alive) || { say "gNB down after the storm block: $dead"; STATUS=invalid:gnb_crashed:${dead// /,}; exit 3; }
    $A2 check > "$OUT/atk_check$sfx.txt" 2>&1 || { STATUS=invalid:attacker_not_running; exit 3; }
    $A2 logs > "$OUT/atk_tail$sfx.txt" 2>&1
    rate_ok "$name" | tee "$OUT/attack_rate$sfx.txt"
    # a capped AMF that serves less is what the quota test measures: a
    # shortfall (rc 4) is not judged there; a failed reading always is
    rc=${PIPESTATUS[0]}
    case "$rc:$capped" in
      0:*|4:1) ;;
      4:) STATUS=invalid:attack_rate_shortfall; exit 3;;
      *) STATUS=invalid:attack_rate_unreadable; exit 3;;
    esac
    $A2 stop > "$OUT/atk_stop$sfx.txt" 2>&1 || { tail -5 "$OUT/atk_stop$sfx.txt"; STATUS=invalid:attack_stop_failed; exit 3; }
    tail -4 "$OUT/atk_stop$sfx.txt"
    dead=$(a2_gnbs_alive) || { say "gNB down after the attackers' stop: $dead"; STATUS=invalid:gnb_crashed_at_stop:${dead// /,}; exit 3; }
    # The AMF keeps the attackers' contexts (ran_ue ~COUNT) until its own
    # timers expire; an i0 block after this starts with them (ran_ue is in
    # amf_i0_before.json). Removing the subscribers at least stops re-attach.
    $A2 unseed
    say "attackers stopped and unseeded; AMF cool-down 30 s"; sleep 30
  fi
}

for b in ${ORDER//,/ }; do block "$b"; echo "$(date +%s.%N)" >> "$OUT/block_${b}.t"; done

say "radio check"
RLF=""
for c in ue1 ue2_1; do
  # grep -c prints 0 and exits 1 on no match; a missing log or a failed exec prints nothing
  n=$(docker exec mn.$c sh -c "test -f /tmp/$c.log && { grep -ciE 'radio link failure|signal lost' /tmp/$c.log; true; }" 2>/dev/null)
  case "$n" in ''|*[!0-9]*) STATUS=invalid:radio_check_failed:$c; exit 3;; esac
  [ "$n" -gt 0 ] && RLF="$RLF $c"
done
docker exec mn.ue2_2 cat /tmp/a2_nrcli.log > "$OUT/nrcli.log" 2>&1
docker logs --tail 400 amf > "$OUT/amf_log_tail.txt" 2>&1
for g in $GNBS; do
  docker logs --tail 200 $g > "$OUT/${g}_log_tail.txt" 2>&1
  docker exec $g cat /proc/net/snmp > "$OUT/${g}_snmp.txt" 2>&1
done
if [ -n "$RLF" ]; then STATUS="invalid:radio_link_failure:${RLF# }"; exit 3; fi
STATUS=valid
exit 0
