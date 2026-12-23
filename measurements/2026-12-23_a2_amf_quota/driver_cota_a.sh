#!/usr/bin/env bash
# 2026-12-23 AMF CPU quota feasibility test, phase A (tasks 2), branch
# feat/a2-amf-quota. ONE process on the testbed.
#   start canary (abort if degraded or no dl result after one retry)
#   a2amfcpu_2312/cNN: calibrate.sh steps "0 60 120 240" / 12 s (0/5/10/20
#     reg/s, 2 generators, dereg), 60 s window, one environment; the AMF's
#     cgroup CPU per step. A ramp stopped by an nr-gnb crash is redone in a
#     new cNN (decision N), at most 3 attempts; the crash is recorded.
# Log: runs/driver_cota.log (phase B appends to the same log)
set -u
export LC_ALL=C
NOTES=$(cd "$(dirname "$0")" && pwd)
REPO=$HOME/dev/fair5g-gnb2
RUNS=$HOME/dev/fair5g-dev/runs
MEAS=$REPO/measurements/2026-12-23_a2_amf_quota
LOG=$RUNS/driver_cota.log
exec >>"$LOG" 2>&1 </dev/null
cd "$REPO" || exit 1
mkdir -p "$MEAS"
. "$NOTES/driver_cota_lib.sh"

say "=== cota A start; $(git rev-parse --abbrev-ref HEAD) $(git rev-parse --short HEAD) dirty=$(git status --porcelain | wc -l); boot_id $(cat /proc/sys/kernel/random/boot_id); uptime $(cut -d' ' -f1 /proc/uptime) s"
canary_with_retry dcota_inicio; rc=$?
if [ $rc -ne 0 ]; then say "start canary not good (rc=$rc): nothing run"; say "=== cota A aborted"; exit 1; fi

mkdir -p "$RUNS/a2amfcpu_2312"
for k in 1 2 3; do
  c=$(printf 'c%02d' $k)
  say "== ladder $c: steps 0 60 120 240 / 12 s, 2 generators, window 60 s"
  A2_VIA=gnb2 A2_GENERATORS=2 bash scripts/a2/calibrate.sh "$RUNS/a2amfcpu_2312/$c" "0 60 120 240" 12 60
  say "ladder $c exit $?"
  sudo chown -R "$(id -un):$(id -gn)" "$RUNS/a2amfcpu_2312"
  cat "$RUNS/a2amfcpu_2312/$c/ramp.txt"
  f=$RUNS/a2amfcpu_2312/$c/ramp.txt
  grep -q '^240 ' "$f" && ! grep -q '^stopped' "$f" && break
  say "ladder $c incomplete (crash or stop): redo (decision N)"
done
sudo ./fair5g down >/dev/null 2>&1
cd "$RUNS" && "$NOTES/close_campaign.sh" a2amfcpu_2312 dcota_up_*.log
say "=== cota A done"
