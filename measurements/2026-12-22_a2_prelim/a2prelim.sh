#!/usr/bin/env bash
# A2 preliminary (2026-12-22): start canary, 3 rounds of
# scripts/a2/prelim_round.sh (branch feat/a2-prototype, worktree ~/dev/fair5g-a2)
# at 200 attackers / 10 s (20 reg/s), order alternating, end canary.
# Log: runs/a2prelim_driver.log.
# No round runs if the start canary says the VM is degraded
# (idle median > 5 ms or dl < 90 Mbps).
set -u
cd "$(dirname "$0")/.." || exit 1
REPO=$PWD
LOG=$REPO/runs/a2prelim_driver.log
PROFILE="vmware17-ulm-hyperv,mitig-on,4vcpu,8gb"
exec >>"$LOG" 2>&1 </dev/null

say() { echo "$(date -Iseconds) $*"; }

env_up() {
  sudo ./fair5g down >/dev/null 2>&1
  sudo ./fair5g up --detach >"$REPO/runs/a2prelim_up_$1.log" 2>&1 || { say "up failed ($1)"; return 1; }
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

say "=== a2prelim start; a2 $(git -C ~/dev/fair5g-a2 rev-parse --short HEAD) dirty=$(git -C ~/dev/fair5g-a2 status --porcelain scripts | wc -l); boot_id $(cat /proc/sys/kernel/random/boot_id); uptime $(cut -d' ' -f1 /proc/uptime) s"
canary_with_retry a2prelim_inicio; rc=$?
if [ $rc -ne 0 ]; then
  say "start canary not good (rc=$rc): rounds NOT run"; say "=== a2prelim aborted"; exit 1
fi
i=0
for order in i0,storm storm,i0 i0,storm; do
  i=$((i+1)); r=$(printf "r%03d" $i)
  say "round $r order $order"
  FAIR5G_REPO=$REPO bash ~/dev/fair5g-a2/scripts/a2/prelim_round.sh "$REPO/runs/a2prelim/$r" "$order" 200 10 8 8 \
    > "$REPO/runs/a2prelim_$r.out" 2>&1
  say "round $r exit $? status $(cat "$REPO/runs/a2prelim/$r/status" 2>/dev/null)"
  grep -q host_degraded "$REPO/runs/a2prelim/$r/status" 2>/dev/null && { say "host degraded: stopping"; break; }
done
canary_with_retry a2prelim_fim; say "end canary rc=$?"
sudo ./fair5g down >/dev/null 2>&1
sudo chown -R "$(id -un):$(id -gn)" runs ~/host_bench 2>/dev/null
python3 ~/dev/fair5g-a2/scripts/a2/summarize_prelim.py "$REPO/runs/a2prelim" > "$REPO/runs/a2prelim_summary.txt" 2>&1
say "=== a2prelim done"
