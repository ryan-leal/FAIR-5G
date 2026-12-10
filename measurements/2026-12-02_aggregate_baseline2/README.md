# Aggregation check against baseline2

`python3 scripts/aggregate_campaign.py runs/baseline2 --out-dir <this dir>`
(run 2026-12-02 on the VM; `runs/` is not in git, so only the outputs are kept here).

Reproduces the figures reported on 2026-11-18 with the ad-hoc `campaign_summary.py`:
10 rounds, 9 valid, r008 invalid (`radio_link_failure:ue1`, which also produced
`iperf_error:slice1/down/ue1`); slice 1 DL 96.00 ± 0.18 Mbps (n = 9, 95% CI, t with 8 df),
UL 48.08 ± 0.05; slice 2 9.62 / 9.60; concurrent 95.85 / 48.07 and 9.63 / 9.60.

**Superseded** by `measurements/2026-12-09_aggregate_fixes/baseline2/` (same
figures; the new output adds n_missing, config_id, main cause and warnings).
