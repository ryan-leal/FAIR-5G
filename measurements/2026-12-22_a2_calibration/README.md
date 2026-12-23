# A2 calibration ramp (2026-12-22, one environment)

> **Correction (2026-12-22, later the same night, branch `feat/a2-second-gnb`,
> `measurements/2026-12-22_a2_gnb2/crashes/`):** at 50 reg/s the shared gNB
> did not merely "fail": **nr-gnb segfaulted** (kernel log, 18:28:55,
> `nr-gnb[53286]: segfault ... ip ...aec`, the same instruction as five later
> crashes of gnb2 under storms: `nr::gnb::RlsUdpTask::send`, the broadcast
> loop over the gNB's UE map). "No cells in coverage" for the victim and the
> RLF of ue1 are the consequence: the cell of BOTH slices went down. The RLS
> socket hypothesis below is withdrawn.
>
> **Correction (2026-12-22, later the same night, branch `feat/a2-second-gnb`,
> `measurements/2026-12-22_a2_gnb2/`):** the 200 ms delayed SACK is set by
> **Open5GS itself**, per socket (`spp_sackdelay`, SCTP_PEER_ADDR_PARAMS,
> default 200 ms), which overrides `net.sctp.sack_timeout`. Setting the
> sysctl to 10 ms in the AMF at container creation left the stalls at
> 200–209 ms; setting `spp_sackdelay: 10` on the AMF's NGAP server made them
> 11 ms and the victim's t_pdu dropped from ~213 to ~22 ms. Read "kernel
> delayed SACK / sack_timeout" below as "Open5GS's delayed SACK".

`scripts/a2/calibrate.sh runs/a2calib_2212 "50 100 200 500" 10 40` on an
UNCOMMITTED tree: `meta.txt` says `a2_commit=314da78`, but victim_cycles.py
already had the proc-table fix and the `dereg_rc` column of 7eddd2c, and
calibrate.sh was an earlier draft of the 7eddd2c version (no `LC_ALL=C`:
comma decimals in `ramp.txt`). The meta had no dirty flag then (added since).
fresh VM (boot 6cb487c2, ~1 h uptime, after check2212 with good canaries),
`--ues-per-slice 1,2`, environment from `~/dev/fair5g-dev` (feat/45-host-state).
Attackers in one container (`a2-atk`, `--cpus 1.0`) on the victim's gNB
(prototype limitation). Per step: 15 s warm-up, 40 s window between AMF
counter reads, 2 `docker stats` samples, then 3 victim cycles (ue2_2), stop,
20 s cool-down. ONE pass: this sizes the storm, it is not a result.

| N / 10 s | offered reg/s | AMF reg requests/s (successes/s) | served / offered | CPU a2-atk | gnb | amf | db | udm | victim t_reg (3 cycles, ms) |
|---|---|---|---|---|---|---|---|---|---|
| 0 | 0 | — | — | — | — | — | — | — | 18, 20, 17 |
| 50 | 5 | 4.94 (4.94) | 99 % | 4.9 % | 1.8 % | 1.6 % | 2.0 % | 1.2 % | 183, 170, 132 |
| 100 | 10 | 9.80 (9.80) | 98 % | 13.7 % | 3.6 % | 3.0 % | 3.5 % | 2.3 % | 228, 175, 61 |
| 200 | 20 | 19.40 (19.47) | 97 % | 52.0 % | 9.6 % | 5.5 % | 5.8 % | 4.5 % | 105, 53, 52 |
| 500 | 50 | 33.07 (33.20) | 66 % | **102.6 %** (cap) | 17.1 % | 6.5 % | 7.4 % | 5.1 % | 103, 219, **no cell** |

Findings:

- **The generator saturates first, not the AMF.** At N = 500 the attacker
  container sits at its 1-CPU cap and delivers 33 reg/s; the AMF uses 6.5 %
  of a CPU. The AMF's capacity is not reached by this generator on this VM
  (inferred from its CPU, not measured: it is probably well above 33 reg/s). Generator cost grows faster than N (every
  UE keeps an RLS heartbeat and its own NAS/RRC tasks).
- **The shared gNB breaks next.** At N = 500 the victim's third cycle found
  no cell ("PLMN selection failure, no cells in coverage") and ue1 (slice 1)
  had a radio link failure. Probably the gNB's RLS socket overflowing (#47),
  but the gNB's UDP counters were not collected in this run: a hypothesis. With
  attackers on the victim's gNB any intensity above ~20 reg/s measures the
  gNB, not the AMF. This is the case for `gnb2`.
- **Chosen intensity for the preliminary repetitions: N = 200 / 10 s
  (20 reg/s)**, the highest step served at ≥ 95 % with no RLF and the
  generator below its cap (conservative choice, `notes/perguntas.md`).
- t_reg rises already at 5 reg/s (18 → 132–183 ms) and is not monotonic in
  the intensity over 3 cycles. It never exceeds ~228 ms: this is the ~200 ms
  stall of the shared N2 SCTP association (`../2026-12-22_a2_sctp/`), not a
  dose-response.
- **t_pdu anomaly:** without attack t_pdu ≈ 211–214 ms; under the storm
  some cycles finish in 20–84 ms. The ~200 ms of the idle case looks like a
  wait inside UERANSIM (or the SMF) that load shortens, not processing time:
  t_pdu is not a clean metric until this is explained. In the victim logs the
  AMF's `Configuration Update Command` arrives ~206 ms after the PDU session
  request without attack (victim_0, cycle 1) and 2 ms after it under the
  storm (victim_500, cycle 2); the Accept follows 8 ms later in both.
  `net.sctp.sack_timeout` is 200 ms on the host and in the AMF. Hypothesis
  (unverified): an idle NGAP association waits for a delayed SCTP SACK
  before sending the next small message; storm traffic brings SACKs early.
- `deregister switch-off` worked in every cycle (`dereg_rc` 0) after the
  proc-table fix of 7eddd2c.

Files: `ramp.txt`, `run.log`, `meta.txt`, `victim_*.csv`,
`docker_stats_*.jsonl`, `amf_<N>_{a,b}.json` (counters before/after the window).
The AMF log tail and the gNB UDP counters were not collected (the script
exited on the RLF before collecting; fixed after this run: collection moved
into the cleanup).
