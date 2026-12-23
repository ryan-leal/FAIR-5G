#!/usr/bin/env bash
# feat/a2-second-gnb, part 2 (2026-12-22/23), after finding that nr-gnb
# segfaults under storms and that the AMF's delayed SACK is Open5GS's
# spp_sackdelay (not the sysctl). ONE process. Log: runs/gnb2b_driver.log.
#   start canary
#   (b) calibration, ONE step per fresh environment (a gnb2 crash ends only
#       that step): N = 1, 2, 3 generators x 5/10/20/40/60/80 reg/s; a crashed
#       step is retried once; the ramp of N stops when the AMF serves < 50 %
#       of the offered rate in a step whose gNBs stayed up
#   (c) a2sctp_gnb2_40b: 40 reg/s again (gnb2 crashed in a2sctp_gnb2_40), up to 2 tries
#   (C/E) a2sctp_gnb2_20_spp10: 20 reg/s with the AMF's spp_sackdelay at 10 ms
#       (the default arm is a2sctp_gnb2_20), up to 2 tries
#   end canary (its up has the defaults: AMF back at 200 ms)
set -u
export LC_ALL=C
NOTES=$(cd "$(dirname "$0")" && pwd)
REPO=$HOME/dev/fair5g-gnb2
RUNS=$HOME/dev/fair5g-dev/runs
LOG=$RUNS/gnb2b_driver.log
exec >>"$LOG" 2>&1 </dev/null
cd "$REPO" || exit 1
say() { echo "$(date -Iseconds) $*"; }

env_up() {
  sudo ./fair5g down >/dev/null 2>&1
  sudo ./fair5g up --detach >"$RUNS/gnb2b_up_$1.log" 2>&1 || { say "up failed ($1)"; return 1; }
  for _ in $(seq 120); do
    sudo docker exec mn.ue1 ip -4 -o addr show uesimtun0 2>/dev/null | grep -q inet && return 0
    sleep 2
  done
  say "ue1 has no tunnel after 240 s ($1)"; return 1
}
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
  say "canary $label: AMF sack_timeout=$(sudo nsenter -t "$p" -n cat /proc/sys/net/sctp/sack_timeout) ms, spp_sackdelay=$(sudo docker exec amf sh -c "grep -o 'spp_sackdelay: [0-9]*' /etc/open5gs/custom/amf.yaml" 2>/dev/null || echo default)"
  canary "$label"; rc=$?
  if [ $rc -eq 2 ]; then
    say "retrying canary $label after down/up"
    env_up "${label}_b" || return 2
    canary "${label}_b"; rc=$?
  fi
  sudo ./fair5g down >/dev/null 2>&1
  return $rc
}

say "=== gnb2 part 2 start; $(git rev-parse --abbrev-ref HEAD) $(git rev-parse --short HEAD) dirty=$(git status --porcelain | wc -l); boot_id $(cat /proc/sys/kernel/random/boot_id); uptime $(cut -d' ' -f1 /proc/uptime) s"
canary_with_retry gnb2b_inicio; rc=$?
if [ $rc -ne 0 ]; then say "start canary not good (rc=$rc): nothing run"; say "=== aborted"; exit 1; fi

vmstat -n -t 5 > "$RUNS/gnb2b_vmstat.txt" 2>&1 &
VMSTAT=$!
CLOSE=""
for g in 1 2 3; do
  for n in 60 120 240 480 720 960; do
    stop=no
    for try in a b; do
      out=a2calib2_g${g}_n${n}${try}
      say "== (b) g=$g step $n (try $try)"
      A2_VIA=gnb2 A2_GENERATORS=$g bash scripts/a2/calibrate.sh "$RUNS/$out" "$n" 12 40
      say "$out exit $?"; CLOSE="$CLOSE $out"
      row=$(awk -v n=$n '$1==n' "$RUNS/$out/ramp.txt" 2>/dev/null)
      say "$out: ${row:-no row}"
      if grep -q "_down" "$RUNS/$out/ramp.txt" 2>/dev/null || [ -z "$row" ]; then
        continue                       # gNB crashed or no result: retry once
      fi
      awk -v r="$(echo "$row" | awk '{print $3}')" -v o="$(echo "$row" | awk '{print $2}')" \
        'BEGIN{exit !(r < 0.5*o)}' && stop=yes
      break
    done
    [ $stop = yes ] && { say "g=$g: AMF served < 50 % of the offered rate at $n: next g"; break; }
  done
done

for spec in "a2sctp_gnb2_40b 480 3 " "a2sctp_gnb2_20_spp10 240 2 10"; do
  set -- $spec
  for try in 1 2; do
    out=$1; [ $try = 2 ] && out=${1}_try2
    say "== $out ($2 UEs / 12 s, $3 generators, AMF sack ${4:-default})"
    A2_VIA=gnb2 A2_GENERATORS=$3 A2_AMF_SACK_MS=${4:-} bash scripts/a2/diag_sctp.sh "$RUNS/$out" "$2" 12 6
    say "$out exit $? status $(cat "$RUNS/$out/status" 2>/dev/null)"; CLOSE="$CLOSE $out"
    [ "$(cat "$RUNS/$out/status" 2>/dev/null)" = valid ] && break
  done
done
kill "$VMSTAT" 2>/dev/null

canary_with_retry gnb2b_fim; say "end canary rc=$?"
sudo ./fair5g down >/dev/null 2>&1
sudo chown -R "$(id -un):$(id -gn)" "$RUNS" ~/host_bench 2>/dev/null
cd "$RUNS" && "$NOTES/close_campaign.sh" $CLOSE $(ls -d 2026-12-2[23]_* 2>/dev/null) \
  gnb2b_up_*.log gnb2b_vmstat.txt
say "=== gnb2 part 2 done"
