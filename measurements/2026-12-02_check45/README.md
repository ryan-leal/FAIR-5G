# #45 validation on the VM (2026-12-02)

Fresh VM boot (boot id ffe14aa6…, kernel 6.8.0-149, VMware mitigations on),
branch `feat/45-host-state` at a577728.

1. Canary `check45_inicio` (`~/host_bench.sh`): idle ping median 1.12 ms, dl 96.0 Mbps.
2. Three rounds: `sudo python3 scripts/campaign.py --campaign check45
   --host-profile vmware17-ulm-hyperv,mitig-on,4vcpu,8gb`, all exit 0.
   `summary.txt` (from `scripts/aggregate_campaign.py`, branch
   `feat/campaign-aggregate`): 3/3 valid and conformant, one boot id, one commit,
   worst idle median 1.03–1.06 ms; slice 1 DL 96.14, UL 48.08; slice 2 9.63 / 9.60,
   the same as baseline2. `r001_manifest.json` shows the new `host` fields and
   `checks.host_degraded`.
3. Canary `check45_fim`: idle 0.99 ms, dl 97.1 Mbps, dl_350 86.7 Mbps at 33.9k pkt/s:
   the same as at the start.
4. Forced invalidation (`--campaign smoke45 --settle 5 --idle 10 --duration 5
   --max-idle-ping-ms 0.1`): exit 3, `validity.reasons == ["host_degraded"]`, the round
   stopped right after the idle phase and still collected and tore down
   (`forced_host_degraded.json`).

## After the review fixes (2026-12-09, commit 24f3a38)

`fix_round.txt`: start canary good (idle 1.03 ms, dl 96.2 Mbps), then one real
round `check45b` (exit 0, VALID, conformant; `checks.host_degraded` ok with
idle medians 1.18 / 1.12 ms; slice 1 DL 96.15, UL 48.07; slice 2 9.62 / 9.60)
and one forced round `smoke45b` with `--max-idle-ping-ms 0.1` (exit 3,
`reasons == ["host_degraded"]`, stopped right after idle; the idle radio check
still ran and found nothing).
