#!/usr/bin/env bash
# check2212 (2026-12-22): start canary, 3 rounds of check2212 (schema 3, branch
# feat/45-host-state), end canary. Log: runs/check2212_driver.log.
# No round runs if the start canary says the VM is degraded
# (idle median > 5 ms or dl < 90 Mbps).
set -u
cd "$(dirname "$0")/.." || exit 1
REPO=$PWD
LOG=$REPO/runs/check2212_driver.log
PROFILE="vmware17-ulm-hyperv,mitig-on,4vcpu,8gb"
exec >>"$LOG" 2>&1 </dev/null

say() { echo "$(date -Iseconds) $*"; }

env_up() {
  sudo ./fair5g down >/dev/null 2>&1
  sudo ./fair5g up --detach >"$REPO/runs/check2212_up_$1.log" 2>&1 || { say "up failed ($1)"; return 1; }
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
  local label=$1 rc
  env_up "$label" || return 2
  canary "$label"; rc=$?
  if [ $rc -eq 2 ]; then
    say "retrying canary $label after down/up"
    env_up "${label}_b" || return 2
    canary "${label}_b"; rc=$?
  fi
  sudo ./fair5g down >/dev/null 2>&1
  return $rc
}

say "=== check2212 start; branch $(git rev-parse --abbrev-ref HEAD) $(git rev-parse --short HEAD); boot_id $(cat /proc/sys/kernel/random/boot_id); uptime $(cut -d' ' -f1 /proc/uptime) s"
canary_with_retry check2212_inicio; rc=$?
if [ $rc -ne 0 ]; then
  say "start canary not good (rc=$rc): round NOT run"
  say "=== check2212 aborted"
  exit 1
fi
say "start canary good: 3 rounds of check2212"
for i in 1 2 3; do
  say "round $i"
  sudo python3 scripts/campaign.py --campaign check2212 --host-profile "$PROFILE" > runs/check2212_round$i.out 2>&1
  rc=$?
  say "round $i exit $rc"
  if grep -q "\[INVALID\].*host_degraded" runs/check2212_round$i.out; then
    say "round $i reports host_degraded: stopping the campaign"; break
  fi
  [ $rc -eq 1 ] || [ $rc -eq 130 ] && { say "runner error/interrupted: stopping"; break; }
done
canary_with_retry check2212_fim; say "end canary rc=$?"
sudo ./fair5g down >/dev/null 2>&1
sudo chown -R "$(id -un):$(id -gn)" runs ~/host_bench 2>/dev/null
say "=== check2212 done"
