# check2212: confirmation campaign and first real schema-3 rounds (2026-12-22)

Fresh VM (boot `6cb487c2`, powered on 17:27, kernel 6.8.0-149, clocksource
`tsc`, VMware mitigations on, profile `vmware17-ulm-hyperv,mitig-on,4vcpu,8gb`).
Branch `feat/45-host-state` at `ab07496`, clean tree. Driver: `check2212.sh`
(start canary → 3 rounds of `campaign.py --campaign check2212 --host-profile …`
→ end canary; no round if the start canary says degraded: idle > 5 ms or
dl < 90 Mbps). Log: `driver.log`; round outputs `round1..3.out`.

## Canary (`~/host_bench.sh`, AMBR 100/50)

| | idle ping median | dl | ul | dl4 | dl_350 (pkt/s at the gNB) | RLF |
|---|---|---|---|---|---|---|
| start 17:44 | 1.03 ms | 96.3 | 48.0 | 95.4 | 86.7 (33.9k) | 0 |
| end 18:11 | 0.995 ms | 97.1 | 48.0 | 95.7 | 86.7 (33.9k) | 0 |

Equal: the VM did not degrade during the campaign (good state ~1 ms /
~34k pkt/s; degraded 9.3 ms / ~5.8k).

## Rounds

3/3 valid, exit 0, protocol-conformant, one boot, one commit. Schema 3 as
intended (`schema3_fields.txt`): `protocol_deviations` [], `max_idle_ping_ms`
3.0, `max_idle_ping_loss_pct` 5.0, `host_profile` named, `host_degraded.ok`
true with worst idle median 1.00 / 1.02 / 1.02 ms and loss 0.0 %.

Aggregated with `scripts/aggregate_campaign.py` (branch
feat/campaign-aggregate, 14040ca): `summary.txt`, `summary.csv`, `rounds.csv`.

| Mbps (mean ± CI95) | check2212 (n = 3) | baseline2 (n = 9, 18/11) | difference |
|---|---|---|---|
| slice 1 DL | 96.12 ± 0.05 | 96.00 ± 0.18 | +0.12 (+0.1 %) |
| slice 1 UL | 48.07 ± 0.01 | 48.08 ± 0.05 | −0.01 |
| slice 2 DL | 9.62 ± 0.05 | 9.62 ± 0.01 | 0 |
| slice 2 UL | 9.59 ± 0.02 | 9.60 ± 0.01 | −0.01 |
| concurrent slice 1 DL / UL | 96.08 / 48.05 | 95.85 / 48.07 | +0.23 / −0.02 |
| concurrent slice 2 DL / UL | 9.64 / 9.60 | 9.63 / 9.60 | +0.01 / 0 |
| idle ping median (ms) | 0.99 (both UEs) | ~2.5 | lower |
| concurrent ping median (ms) | 1.04–1.10 | 2.0–2.2 | lower |

Throughput is the same as baseline2 (all within 0.25 %, CV ≤ 0.3 %). The ping
is in the ~1 ms level seen in check45 and check45b, not the ~2.5 ms level of
baseline2: both are "good VM" levels with no explanation yet (#45 notes).
One concurrent slice-1 DL ping lost 0.62 % in one round; idle loss 0 in all.
