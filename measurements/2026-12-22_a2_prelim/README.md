# A2 preliminary result: slice-2 victim with and without a slice-1 registration storm (2026-12-22)

> **Correction (2026-12-22, later the same night, branch `feat/a2-second-gnb`,
> `measurements/2026-12-22_a2_gnb2/`):** the 200 ms delayed SACK is set by
> **Open5GS itself**, per socket (`spp_sackdelay`, SCTP_PEER_ADDR_PARAMS,
> default 200 ms), which overrides `net.sctp.sack_timeout`. Setting the
> sysctl to 10 ms in the AMF at container creation left the stalls at
> 200–209 ms; setting `spp_sackdelay: 10` on the AMF's NGAP server made them
> 11 ms and the victim's t_pdu dropped from ~213 to ~22 ms. Read "kernel
> delayed SACK / sack_timeout" below as "Open5GS's delayed SACK".

PRELIMINARY: 3 paired rounds, one boot, one intensity, attackers on the
victim's gNB. The first reading ("t_reg ~6x") was WRONG as worded: see
"Reading", the review in `notes/review_a2.md` and the diagnostic in
`../2026-12-22_a2_sctp/`. Not yet the experiment of `notes/a2_design.md`.

## Setup

- Fresh VM (boot 6cb487c2, powered on 17:27; this ran 18:31–18:56 after
  check2212 and the calibration), kernel -149, mitigations on.
- Driver `a2prelim.sh`: start canary → 3 rounds of
  `scripts/a2/prelim_round.sh <out> <order> 200 10 8 8` (commit 7eddd2c,
  clean) → end canary. Environment from `~/dev/fair5g-dev` (feat/45-host-state).
- Round: `down` → `up --ues-per-slice 1,2` → tunnels → settle 60 s → idle
  ping ue2_1 30 s (≤ 3.0 ms) → two blocks in the given order → radio check →
  cleanup → `down`. Block = AMF counters, negative control on ue2_1
  (iperf3 TCP DL 74 s + ping 0.2 s through the tunnel), 8 victim cycles on
  ue2_2 every 8 s (deregister switch-off, restart nr-ue, time from its log),
  AMF counters. Storm block: 200 attacker UEs of slice 1 (`a2-atk`,
  `--cpus 1.0`, batches of 10 s → 20 reg/s offered), 20 s warm-up before the
  cycles, 30 s cool-down after.
- Order: r001 i0→storm, r002 storm→i0, r003 i0→storm.

## Canary

| | idle ping median | dl | dl_350 pkt/s at the gNB |
|---|---|---|---|
| start 18:33 | 0.999 ms | 96.0 | 33.9k |
| end 18:54 | 1.08 ms | 96.1 | 33.8k |

## Result (`summary.txt`, `rounds.csv`, regenerated with the reviewed summarizer)

3/3 rounds valid; 48/48 victim cycles reached the session (no registration
failure, no NAS timer expired, no RLF), `dereg_rc` 0 in every cycle. The AMF
served 19.4–19.5 reg/s in the storm blocks (0.14 without).

| mean of the per-round medians (3 rounds) | i0 | storm 20 reg/s | A12(storm > i0) |
|---|---|---|---|
| t_reg (Initial Registration → accepted) | 21.3 ms | 128.7 ms | 1.00 |
| t_reg p95 | 26.6 ms | 224.3 ms | 1.00 |
| t_pdu (PDU request → accepted) | 214.0 ms | 16.8 ms | 0.00 |
| **t_reg + t_pdu** | **235.2 ms** | **143.3 ms** | **0.00** |
| t_total (first log line → TUN up) | 250.7 ms | 169.8 ms | 0.00 |
| t_total p95 | 258.7 ms | 1865.3 ms | 1.00 |
| cycles slower than 1 s end to end | 0 / 24 | 3 / 24 (2650–2767 ms) | |
| negative control ue2_1 DL | 9.62 Mbps | 9.63 Mbps | 0.67 |
| negative control ping | 1.07 ms | 1.06 ms | 0.50 |

Pooled cycles (24 vs 24, not independent): t_reg median 21.5 → 126.5 ms;
t_reg + t_pdu 234.5 → 140.5 ms (A12 0.20); t_total 250.5 → 170.0 ms, p95
259.7 → 2740 ms. CPU per container (3 `docker stats` samples per block;
i0 → storm): a2-atk – → 25–41 %, gnb 4 → 12 %, db 0.8 → 6–7 %, amf 0.2 →
5–6 %, udm 0.2 → 4–5 %, udr 0.1 → 3–4 %, ausf 0.1 → 2 %.

## Reading (corrected after the review)

- **No general control-plane slowdown.** Registration + session setup is
  FASTER under the storm. The ~200 ms that t_pdu carries without attack
  moves into t_reg under the storm, and t_reg never exceeds ~231 ms (base +
  one ~200 ms wait).
- **Mechanism (`../2026-12-22_a2_sctp/`):** the waits are stalls of the
  shared gNB ↔ AMF SCTP association. The gNB holds NGAP messages until the
  previous one is acknowledged, and the AMF's kernel delays the SACK by
  `sack_timeout` = 200 ms. Without attack this hits once per cycle (the PDU
  step). Under the storm the association is stalled ~75 % of the time, and
  the victim's Initial UE Message waits behind the attackers' traffic.
- **What is real:**
  - slice-1 signalling does reorder and delay slice-2 signalling through
    the shared N2 association: t_reg ×6, bounded by one stall;
  - in 3 of 24 storm cycles the victim spent 2498–2499 ms between "Selected
    plmn" and "Selected cell". The constant value looks like a retry period
    of UERANSIM's cell search after one lost or late RLS exchange on the
    shared gNB (unverified), not queueing. It is the largest user-visible
    delay (t_total p95 ×7).

  Both come from the shared gNB, not from the AMF (≤ 6 % CPU).
- The established slice-2 session is untouched, but this control only
  shows that the 10 Mbps AMBR-capped flow did not drop. A small VM slowdown
  would not show in it.
- r002 ran storm → i0: its i0 block started with the attackers' 199 AMF
  contexts still present (`ranUE0` column). Its i0 values do not differ from
  r001/r003, but the order is not clean (fixed afterwards: unseed after the
  storm, `ran_ue` recorded per block).

## Limitations (to declare)

1. The attackers share the victim's gNB, and the measured coupling IS the
   gNB (its N2 association and its radio side). A `gnb2` is needed to
   measure the core (`notes/a2_design.md` §3).
2. The mechanism is an emulator/transport property (UERANSIM's SCTP sending
   behaviour, kernel default `sack_timeout`). Real gNBs may differ: report
   it as such.
3. One intensity (20 reg/s); the AMF was never near saturation.
4. 3 rounds per condition, one boot. A12 = 1.00 with 3 vs 3 has p ≈ 0.1 in
   an exact rank test.
5. The cycles of a block are not independent.
6. No CPU-only control.
7. The victim always re-registers a known SUPI.
8. Rounds are recorded in `meta.txt`/`status`, not in the runner's manifest.
   The code had the fixes of 7eddd2c, but not the review fixes made after
   this run (`attack_start_failed`/`rate_shortfall` checks, negctl rc,
   radio-check failure, unseed after the storm). The rounds pass those
   checks by inspection: the attack ran (AMF 19.4–19.5 reg/s, `a2-atk`
   logs), negctl and ping had results, and the radio check ran.
