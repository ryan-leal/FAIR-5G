#!/usr/bin/env bash
# 2026-12-23 (decisions I/J, tasks 2-4), feat/a2-second-gnb @ a82879d. ONE process.
#   start canary (abort if degraded)
#   task 2: a2storm40_2312, 10 storms at 40 reg/s (480 UEs / 12 s, 3 generators,
#           dereg teardown), one fresh env each; count the nr-gnb crashes
#   if > 1 crash in 10: a2storm20_2312, 10 storms at 20 reg/s (240 / 12 s, 2 generators)
#   task 3: CPU profile of the chosen rate (cpu_profile.py over the storms'
#           docker stats, only the samples taken before a crash) -> A2_CPU_PCTS
#   pre-pilot canary
#   task 4: a2pilot_2312, 3 rounds, blocks i0 / storm / cpu in alternating
#           orders, default spp_sackdelay; a round invalid for a gNB crash is
#           retried with the same order (at most 3 attempts per planned round)
#   end canary; summary outside runs/; campaigns closed
# Log: runs/driver_2312.log
set -u
export LC_ALL=C
NOTES=$(cd "$(dirname "$0")" && pwd)
REPO=$HOME/dev/fair5g-gnb2
RUNS=$HOME/dev/fair5g-dev/runs
MEAS=$REPO/measurements/2026-12-23_a2_pilot
LOG=$RUNS/driver_2312.log
exec >>"$LOG" 2>&1 </dev/null
cd "$REPO" || exit 1
mkdir -p "$MEAS"
say() { echo "$(date -Iseconds) $*"; }

env_up() {
  sudo ./fair5g down >/dev/null 2>&1
  sudo ./fair5g up --detach >"$RUNS/d2312_up_$1.log" 2>&1 || { say "up failed ($1)"; return 1; }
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
  cp "$s" "$MEAS/canary_$label.txt" 2>/dev/null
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
crashes() { awk 'NR>1 && $4!="none"' "$1/storms.txt" | wc -l; }
CLOSE=""

say "=== 2312 start; $(git rev-parse --abbrev-ref HEAD) $(git rev-parse --short HEAD) dirty=$(git status --porcelain | wc -l); boot_id $(cat /proc/sys/kernel/random/boot_id); uptime $(cut -d' ' -f1 /proc/uptime) s"
canary_with_retry d2312_inicio; rc=$?
if [ $rc -ne 0 ]; then say "start canary not good (rc=$rc): nothing run"; say "=== aborted"; exit 1; fi

# ---- task 2: 40 reg/s
say "== task 2: a2storm40_2312 (10 x 480/12 s, 3 generators)"
A2_GENERATORS=3 bash scripts/a2/storm_test.sh "$RUNS/a2storm40_2312" 10 480 12 90
say "a2storm40_2312 exit $?"; CLOSE="$CLOSE a2storm40_2312"
c40=$(crashes "$RUNS/a2storm40_2312"); say "a2storm40_2312: $c40 storms with an nr-gnb crash out of 10"
cp "$RUNS/a2storm40_2312/storms.txt" "$MEAS/storms40.txt"

if [ "$c40" -le 1 ]; then
  RATE=40 COUNT=480 GENS=3 PROF=$RUNS/a2storm40_2312
else
  say "== more than 1 crash at 40: a2storm20_2312 (10 x 240/12 s, 2 generators)"
  A2_GENERATORS=2 bash scripts/a2/storm_test.sh "$RUNS/a2storm20_2312" 10 240 12 90
  say "a2storm20_2312 exit $?"; CLOSE="$CLOSE a2storm20_2312"
  c20=$(crashes "$RUNS/a2storm20_2312"); say "a2storm20_2312: $c20 storms with an nr-gnb crash out of 10"
  cp "$RUNS/a2storm20_2312/storms.txt" "$MEAS/storms20.txt"
  RATE=20 COUNT=240 GENS=2 PROF=$RUNS/a2storm20_2312
fi

# ---- task 3: CPU profile (blocks of docker stats at +20/+40/+60 s; keep those
# taken before the storm's crash, from storms whose environment came up)
python3 - "$PROF" "$MEAS/profile_$RATE" <<'EOF'
import sys, json, pathlib
prof, out = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)
rows = [l.split() for l in (prof / "storms.txt").read_text().splitlines()[1:] if l.strip()]
idle_f, storm_f = open(out / "idle.jsonl", "w"), open(out / "storm.jsonl", "w")
used = []
for r in rows:
    s, env, crash, crash_s, phase = r[0], r[2], r[3], r[4], r[5]
    if env != "ok":
        continue
    limit = float(crash_s) if crash != "none" and phase == "storm" else 1e9
    d = prof / f"s{s}"
    blocks, cur, seen = [], [], set()
    for line in (d / "stats_storm.jsonl").read_text().splitlines():
        n = json.loads(line)["Name"]
        if n in seen:
            blocks.append(cur); cur, seen = [], set()
        cur.append(line); seen.add(n)
    if cur:
        blocks.append(cur)
    keep = [b for k, b in enumerate(blocks, 1) if 20 * k + 5 < limit]
    if not keep:
        continue
    idle_f.write((d / "stats_idle.jsonl").read_text())
    for b in keep:
        storm_f.write("\n".join(b) + "\n")
    used.append(f"s{s}:{len(keep)}")
print("storms used (blocks):", " ".join(used))
EOF
python3 scripts/a2/cpu_profile.py "$MEAS/profile_$RATE/idle.jsonl" "$MEAS/profile_$RATE/storm.jsonl" \
  | tee "$MEAS/profile_$RATE/profile.txt"
PCTS=$(sed -n 's/^pcts=//p' "$MEAS/profile_$RATE/profile.txt")
say "task 3: rate $RATE reg/s, A2_CPU_PCTS=$PCTS"
[ -n "$PCTS" ] || { say "no CPU profile: pilot not run"; PCTS=""; }

# ---- task 4: pilot
if [ -n "$PCTS" ]; then
  canary_with_retry d2312_prepiloto; rc=$?
  if [ $rc -ne 0 ]; then
    say "pre-pilot canary not good (rc=$rc): pilot not run"
  else
    n=0
    for order in i0,storm,cpu storm,cpu,i0 cpu,i0,storm; do
      for try in 1 2 3; do
        n=$((n + 1)); r=$(printf 'r%03d' $n)
        say "== pilot $r order $order try $try ($RATE reg/s, $GENS generators, pcts $PCTS)"
        A2_VIA=gnb2 A2_GENERATORS=$GENS A2_CPU_PCTS=$PCTS \
          bash scripts/a2/prelim_round.sh "$RUNS/a2pilot_2312/$r" "$order" "$COUNT" 12
        prc=$?
        st=$(cat "$RUNS/a2pilot_2312/$r/status" 2>/dev/null)
        say "pilot $r exit $prc status ${st:-none}"
        [ "$st" = valid ] && break
      done
    done
    CLOSE="$CLOSE a2pilot_2312"
    python3 scripts/a2/summarize_prelim.py "$RUNS/a2pilot_2312" --out "$MEAS/summary" \
      > "$MEAS/summarize.log" 2>&1
    say "summary exit $?"
  fi
  canary_with_retry d2312_fim; say "end canary rc=$?"
fi

sudo ./fair5g down >/dev/null 2>&1
sudo chown -R "$(id -un):$(id -gn)" "$RUNS" ~/host_bench "$MEAS" 2>/dev/null
cd "$RUNS" && "$NOTES/close_campaign.sh" $CLOSE d2312_up_*.log
say "=== 2312 done"
