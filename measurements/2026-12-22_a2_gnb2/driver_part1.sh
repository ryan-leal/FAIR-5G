#!/usr/bin/env bash
# feat/a2-second-gnb, 2026-12-22/23: every measurement of the "done when" list,
# in ONE process (one thing on the testbed at a time). Log: runs/gnb2_driver.log.
#   start canary (abort if the VM is degraded)
#   (a) gnb2base_2212: 3 campaign.py rounds with --a2-gnb2 (gnb2 up, idle)
#   (b) a2calib_gnb2_g{1,2,3}: calibration ramp 5..80 reg/s through gnb2, N generators
#   (c) a2sctp_gnb2_{20,40}: N2 SCTP capture per gNB, without and with the storm
#   (C/E) a2sctp_gnb2_20_sack10: the same at 20 reg/s with the AMF's sack_timeout at 10 ms
#   end canary (its `up` has no --a2-amf-sack-ms: records the AMF back at 200 ms)
# Every finished campaign is closed (read-only, immutable) at the end.
set -u
export LC_ALL=C
NOTES=$(cd "$(dirname "$0")" && pwd)
REPO=$HOME/dev/fair5g-gnb2
RUNS=$HOME/dev/fair5g-dev/runs
LOG=$RUNS/gnb2_driver.log
exec >>"$LOG" 2>&1 </dev/null
cd "$REPO" || exit 1
say() { echo "$(date -Iseconds) $*"; }

env_up() {
  sudo ./fair5g down >/dev/null 2>&1
  sudo ./fair5g up --detach >"$RUNS/gnb2_up_$1.log" 2>&1 || { say "up failed ($1)"; return 1; }
  for _ in $(seq 120); do
    sudo docker exec mn.ue1 ip -4 -o addr show uesimtun0 2>/dev/null | grep -q inet && return 0
    sleep 2
  done
  say "ue1 has no tunnel after 240 s ($1)"; return 1
}
# canary <label> -> 0 good, 1 degraded, 2 no result (RLF / error)
canary() {
  local label=$1 s idle dl
  bash ~/host_bench.sh "$label"
  s=~/host_bench/$label/summary.txt
  idle=$(awk '/^idle +ping median/{print $4}' "$s")
  dl=$(awk '$1=="dl" && $3=="Mbits/sec"{print $2}' "$s")
  say "canary $label: idle median=${idle:-?} ms dl=${dl:-?} Mbps"
  [ -n "$idle" ] && awk -v v="$idle" 'BEGIN{exit !(v>5)}' && { say "canary $label: DEGRADED (idle > 5 ms)"; return 1; }
  [ -z "$dl" ] && { say "canary $label: no dl result (RLF?)"; return 2; }
  awk -v v="$dl" 'BEGIN{exit !(v<90)}' && { say "canary $label: DEGRADED (dl < 90 Mbps)"; return 1; }
  return 0
}
canary_with_retry() {
  local label=$1 rc p
  env_up "$label" || return 2
  p=$(sudo docker inspect -f '{{.State.Pid}}' amf)
  say "canary $label: AMF sack_timeout=$(sudo nsenter -t "$p" -n cat /proc/sys/net/sctp/sack_timeout) ms"
  canary "$label"; rc=$?
  if [ $rc -eq 2 ]; then
    say "retrying canary $label after down/up"
    env_up "${label}_b" || return 2
    canary "${label}_b"; rc=$?
  fi
  sudo ./fair5g down >/dev/null 2>&1
  return $rc
}
say "=== gnb2 measurements start; $(git rev-parse --abbrev-ref HEAD) $(git rev-parse --short HEAD) dirty=$(git status --porcelain | wc -l); boot_id $(cat /proc/sys/kernel/random/boot_id); uptime $(cut -d' ' -f1 /proc/uptime) s"
canary_with_retry gnb2_inicio; rc=$?
if [ $rc -ne 0 ]; then
  say "start canary not good (rc=$rc): nothing run"; say "=== aborted"; exit 1
fi

say "== (a) gnb2base_2212: 3 rounds with --a2-gnb2"
for i in 1 2 3; do
  sudo python3 scripts/campaign.py --campaign gnb2base_2212 --a2-gnb2 > "$RUNS/gnb2base_2212_round$i.out" 2>&1
  rc=$?; say "round $i exit $rc"
  [ $rc -eq 1 ] || [ $rc -eq 130 ] && { say "runner error/interrupted: stopping (a)"; break; }
done

vmstat -n -t 5 > "$RUNS/gnb2_vmstat.txt" 2>&1 &
VMSTAT=$!
for g in 1 2 3; do
  say "== (b) calibration through gnb2, $g generator(s)"
  A2_VIA=gnb2 A2_GENERATORS=$g bash scripts/a2/calibrate.sh "$RUNS/a2calib_gnb2_g$g" "60 120 240 480 720 960" 12 40
  say "calibration g$g exit $?"
done

for spec in "20 240 2" "40 480 3"; do
  set -- $spec
  say "== (c) SCTP per gNB at $1 reg/s ($2 UEs / 12 s, $3 generators)"
  A2_VIA=gnb2 A2_GENERATORS=$3 bash scripts/a2/diag_sctp.sh "$RUNS/a2sctp_gnb2_$1" "$2" 12 6
  say "diag $1 exit $?"
done

say "== (C/E) AMF sack_timeout 10 ms, 20 reg/s through gnb2 (reverted by the next up)"
A2_VIA=gnb2 A2_GENERATORS=2 A2_AMF_SACK_MS=10 bash scripts/a2/diag_sctp.sh "$RUNS/a2sctp_gnb2_20_sack10" 240 12 6
say "diag sack10 exit $?"
kill "$VMSTAT" 2>/dev/null

canary_with_retry gnb2_fim; say "end canary rc=$?"
sudo ./fair5g down >/dev/null 2>&1
sudo chown -R "$(id -un):$(id -gn)" "$RUNS" ~/host_bench 2>/dev/null
cd "$RUNS" && "$NOTES/close_campaign.sh" gnb2base_2212 a2calib_gnb2_g1 a2calib_gnb2_g2 \
  a2calib_gnb2_g3 a2sctp_gnb2_20 a2sctp_gnb2_40 a2sctp_gnb2_20_sack10 \
  $(ls -d 2026-12-2[23]_* 2>/dev/null) gnb2base_2212_round*.out gnb2_up_*.log gnb2_vmstat.txt
say "=== gnb2 measurements done"
