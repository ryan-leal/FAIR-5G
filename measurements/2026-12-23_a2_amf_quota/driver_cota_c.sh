#!/usr/bin/env bash
# 2026-12-23 AMF CPU quota feasibility test, phase C (redo of the r001 crash, decision N), branch
# feat/a2-amf-quota. ONE process on the testbed.
#   bash notes/driver_cota_b.sh QUOTA_PCT
#   pre-round canary (abort if degraded)
#   a2amfquota_2312b/r001: prelim_round.sh, blocks i0,stormq,i0q,storm
#     (no quota / quota, each with 0 and 20 reg/s: 240 UEs / 12 s, 2
#     generators, dereg), default spp_sackdelay, AMF capped at QUOTA_PCT % of
#     one CPU per 100 ms in i0q and stormq. A round invalid for an nr-gnb
#     crash is kept and redone with the same order (decision N), at most 3
#     attempts.
#   end canary; summary outside runs/; the cap is checked gone; campaigns closed
set -u
export LC_ALL=C
QUOTA=${1:?QUOTA_PCT}
NOTES=$(cd "$(dirname "$0")" && pwd)
REPO=$HOME/dev/fair5g-gnb2
RUNS=$HOME/dev/fair5g-dev/runs
MEAS=$REPO/measurements/2026-12-23_a2_amf_quota
LOG=$RUNS/driver_cota.log
ORDER=i0,stormq,i0q,storm
exec >>"$LOG" 2>&1 </dev/null
cd "$REPO" || exit 1
mkdir -p "$MEAS"
. "$NOTES/driver_cota_lib.sh"

say "=== cota C start; quota $QUOTA %; $(git rev-parse --abbrev-ref HEAD) $(git rev-parse --short HEAD) dirty=$(git status --porcelain | wc -l); boot_id $(cat /proc/sys/kernel/random/boot_id); uptime $(cut -d' ' -f1 /proc/uptime) s"
canary_with_retry dcota_prec; rc=$?
if [ $rc -ne 0 ]; then
  say "pre-round canary not good (rc=$rc): round not run"
else
  for try in 1 2 3; do
    r=$(printf 'r%03d' $try)
    say "== round $r order $ORDER try $try (20 reg/s, 2 generators, quota $QUOTA %)"
    A2_VIA=gnb2 A2_GENERATORS=2 A2_AMF_QUOTA_PCT=$QUOTA \
      bash scripts/a2/prelim_round.sh "$RUNS/a2amfquota_2312b/$r" "$ORDER" 240 12
    prc=$?
    st=$(cat "$RUNS/a2amfquota_2312b/$r/status" 2>/dev/null)
    say "round $r exit $prc status ${st:-none}"
    case "$st" in
      valid) break;;
      invalid:gnb_crashed*amf_down*) say "nr-gnb crash AND the AMF died after it: redo (decision N); counted"
                                     echo "$r $st" >> "$MEAS/amf_down_after_gnb_crash.txt";;
      invalid:gnb_crashed*) say "nr-gnb crash: redo (decision N)";;
      *) break;;
    esac
  done
  python3 scripts/a2/summarize_prelim.py "$RUNS/a2amfquota_2312b" --out "$MEAS/summary_b" \
    > "$MEAS/summarize_b.log" 2>&1
  say "summary exit $?"
fi
canary_with_retry dcota_fimc; say "end canary rc=$?"
sudo ./fair5g down >/dev/null 2>&1
# the cap lives only on the amf container, which down removes
{ echo "after the test, $(date -Iseconds):"
  echo "amf container: $(docker inspect -f '{{.State.Running}} cpu.max via HostConfig quota={{.HostConfig.CpuQuota}}' amf 2>&1)"
  echo "running containers: $(docker ps -q | wc -l)"
  echo "compose/config cpu settings in the tree: $(git grep -n -E 'cpu_quota|cpus:|cpu_period' -- compose-files | wc -l)"
} | tee "$MEAS/quota_reverted_c.txt"
sudo chown -R "$(id -un):$(id -gn)" "$RUNS" ~/host_bench "$MEAS" 2>/dev/null
cd "$RUNS" && "$NOTES/close_campaign.sh" a2amfquota_2312b dcota_up_dcota_prec*.log dcota_up_dcota_fimc*.log
say "=== cota C done"
