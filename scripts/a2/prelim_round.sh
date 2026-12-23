#!/usr/bin/env bash
# A2 preliminary round: victim timing on slice 2 without and with a
# registration storm from slice 1, in ONE environment (paired blocks).
#
#   bash scripts/a2/prelim_round.sh OUT_DIR ORDER COUNT BATCH_S [CYCLES] [INTERVAL_S]
#
#   OUT_DIR   e.g. ~/dev/fair5g-dev/runs/a2prelim/r001 (must not exist)
#   ORDER     i0,storm  or  storm,i0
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
# the victim cycles; after it the attackers stop and the AMF gets 30 s.
#
# Generators: A2_VIA / A2_GENERATORS / A2_GEN_CPUS / A2_AMF_SACK_MS, see
# common.sh. Default A2_VIA=gnb2: the attackers register through A2's second
# gNB (`up --a2-gnb2`) and share only the core with the victim. A2_VIA=gnb is
# the prototype of 2026-12-22 (attackers on the victim's gNB).
set -u
export LC_ALL=C   # mawk reads and prints numbers with the locale (pt_BR: "3,5")
OUT=${1:?OUT_DIR}; ORDER=${2:?ORDER}; COUNT=${3:?COUNT}; BATCH=${4:?BATCH_S}
CYCLES=${5:-8}; INTERVAL=${6:-8}
SETTLE=${A2_SETTLE:-60}
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=${FAIR5G_REPO:-$(cd "$HERE/../.." && pwd)}
. "$HERE/common.sh"
a2_check_count "$COUNT"
case "$ORDER" in i0,storm|storm,i0) ;; *) echo "ORDER must be i0,storm or storm,i0"; exit 2;; esac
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
  $A2 stop
  $A2 unseed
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
  echo "attacker_cpus=$A2_GEN_CPUS attacker_tempo_ms=$(( 1000 * BATCH * A2_GENERATORS / COUNT ))"
} | tee "$OUT/meta.txt"

cd "$REPO" || exit 1
sudo ./fair5g down >/dev/null 2>&1
say "up ${UP_ARGS[*]}"
if ! sudo ./fair5g up "${UP_ARGS[@]}" >"$OUT/up.log" 2>&1; then
  STATUS=invalid:up_failed; exit 3
fi
if ! why=$(a2_check_env "$OUT/meta.txt"); then
  say "environment check failed: $why"; STATUS=invalid:$why; exit 3
fi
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
sys.exit(0 if rate >= 0.8 * offered else 1)
PY
}

block() {
  local name=$1 dur rc
  say "== block $name"
  if [ "$name" = storm ]; then
    $A2 seed --count "$COUNT" || { STATUS=invalid:attack_seed_failed; exit 3; }
    $A2 start --count "$COUNT" --batch-seconds "$BATCH" "${START_ARGS[@]}" || { STATUS=invalid:attack_start_failed; exit 3; }
    sleep 20
  fi
  $A2 amf-counters > "$OUT/amf_${name}_before.json"; date +%s.%N > "$OUT/amf_${name}_before.t"
  dur=$(( CYCLES * INTERVAL + 10 ))
  timeout $((dur + 40)) docker exec mn.ue2_1 iperf3 -c 10.46.0.1 -B "$T21" -p 5301 -t $dur -O 2 -R -J \
    > "$OUT/negctl_${name}.json" 2>&1 &
  NEG_PID=$!
  docker exec mn.ue2_1 ping -I uesimtun0 -i 0.2 -c $(( dur * 5 )) 10.46.0.1 > "$OUT/ping_${name}.txt" 2>&1 &
  PING_PID=$!
  ( for _ in 1 2 3; do sleep 15; docker stats --no-stream --format '{{json .}}'; done ) \
    > "$OUT/docker_stats_${name}.jsonl" 2>&1 &
  local STATS_PID=$!
  python3 "$HERE/victim_cycles.py" --ue ue2_2 --cycles "$CYCLES" --interval "$INTERVAL" \
    --out "$OUT/victim_${name}.csv"
  $A2 amf-counters > "$OUT/amf_${name}_after.json"; date +%s.%N > "$OUT/amf_${name}_after.t"
  wait "$NEG_PID"; rc=$?; NEG_PID=
  [ $rc -eq 0 ] || { say "negative control iperf3 failed (rc=$rc)"; STATUS=invalid:negctl_failed:iperf3; exit 3; }
  wait "$PING_PID"; rc=$?; PING_PID=
  [ $rc -eq 0 ] || { say "negative control ping failed (rc=$rc)"; STATUS=invalid:negctl_failed:ping; exit 3; }
  wait "$STATS_PID"
  if [ "$name" = storm ]; then
    dead=$(a2_gnbs_alive) || { say "gNB down after the storm block: $dead"; STATUS=invalid:gnb_crashed:${dead// /,}; exit 3; }
    $A2 check > "$OUT/atk_check.txt" 2>&1 || { STATUS=invalid:attacker_not_running; exit 3; }
    $A2 logs > "$OUT/atk_tail.txt" 2>&1
    rate_ok storm | tee "$OUT/attack_rate.txt"
    [ "${PIPESTATUS[0]}" -eq 0 ] || { STATUS=invalid:attack_rate_shortfall; exit 3; }
    $A2 stop
    # The AMF keeps the attackers' contexts (ran_ue ~COUNT) until its own
    # timers expire; an i0 block after this starts with them (ran_ue is in
    # amf_i0_before.json). Removing the subscribers at least stops re-attach.
    $A2 unseed
    say "attackers stopped and unseeded; AMF cool-down 30 s"; sleep 30
  fi
}

for b in ${ORDER//,/ }; do block "$b"; done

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
