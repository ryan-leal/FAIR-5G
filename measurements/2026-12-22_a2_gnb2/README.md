# A2 with a second gNB for the attackers (2026-12-22, branch `feat/a2-second-gnb`)

Question: with the storm on its own gNB (`gnb2`, decision A), what rate
reaches the AMF with N generators, does the environment still repeat the
baseline, and how do the N2 SCTP stalls split per gNB, with and without the
storm? Plus the short declared comparison with a reduced delayed SACK in the
AMF only (decision C/E).

All runs: VM boot `6cb487c2` (fresh boot of 22/12, the same as `check2212`),
one process at a time, two drivers (`driver_part1.sh`, `driver_part2.sh`;
logs `driver_part*.log`). Part 1 ran on `de97bba`, part 2 on `b42573c`, both
clean trees. Victim = `ue2_2` (slice 2) on the shared gNB `gnb`; attackers =
`a2-atk-1..N` on `gnb2` (network `fair5g-attack`, off OVS/ONOS); M1–M4
untouched.

## Canaries (rule: idle median > 5 ms or dl < 90 Mbps → do not run)

| canary | idle median | dl | dl_350 |
|---|---|---|---|
| part 1 start (`canary_gnb2_inicio.txt`) | 1.19 ms | 96.2 Mbps | 33.9k pkt/s |
| part 1 end (`canary_gnb2_fim.txt`) | 0.938 ms | 96.1 | 33.8k |
| part 2 start (`canary_gnb2b_inicio.txt`) | 1.03 ms | 96.0 | see file |
| part 2 end (`canary_gnb2b_fim.txt`) | 0.952 ms | 96.1 | see file |

Each canary's `up` logged the AMF at the default: `sack_timeout` 200 ms and
no `spp_sackdelay` option, so every SACK change was reverted.

## (a) The environment with two gNBs repeats the baseline

`campaign.py --campaign gnb2base_2212 --a2-gnb2`, 3 rounds, 3/3 valid
(`checks.a2_gnb2` ok: gnb2 up and in NG Setup). Aggregated with
`aggregate_campaign.py --out-dir` (`a_baseline_gnb2/aggregate/`):

| | gnb2base_2212 (n = 3) | check2212 (n = 3) | baseline2 (n = 9) |
|---|---|---|---|
| slice 1 DL | 96.14 ± 0.04 | 96.12 ± 0.05 | 96.00 ± 0.18 |
| slice 1 UL | 48.16 ± 0.44 | 48.07 | 48.08 |
| slice 2 DL / UL | 9.62 / 9.61 | 9.62 / 9.59 | 9.62 / 9.60 |
| concurrent s1 DL / UL | 95.89 / 48.09 | 96.08 / 48.05 | 95.85 / 48.07 |
| concurrent s2 DL / UL | 9.63 / 9.59 | 9.64 / 9.60 | 9.63 / 9.60 |
| idle ping (tunnel) | 1.03 ms | 0.99 ms | 2.5 ms |

The second gNB, idle, changes nothing. Caveat: this branch is based on
`feat/a2-prototype` → `origin/main`, so its runner writes **schema 1** (no
host state; the aggregation warns about it). The host was judged by the
canaries instead (question H in the notes).

## (b) Calibration: rate that reaches the AMF with N generators

Part 1 (`b_calibration_part1/`, one environment per N, one ramp) was voided
by gnb2 segfaults (see "crashes"): a crash ended the whole ramp. Part 2
(`b_calibration/a2calib2_g<N>_n<UEs><try>/`) ran **one step per fresh
environment**, 40 s window, batches of 12 s, generators at `--cpus 1.0`
each, and retried a crashed step once. Served = AMF registrations per second
in the window (Prometheus counter delta).

| offered reg/s | N = 1 | N = 2 | N = 3 |
|---|---|---|---|
| 5 | 4.96 | 4.91 | 5.01 |
| 10 | 9.82 | 9.70 | 9.85 |
| 20 | 19.36 | 19.56 | 19.54 (2nd try; 1st: gnb2 crash) |
| 40 | crash, crash | 34.48 | 36.92 |
| 60 | generator limit (\*) | crash, crash | 46.67 |
| 80 | — | crash, crash | crash (42.76 before it), crash |

(\*) `nr-ue: Number of UEs is too big`: one UERANSIM process accepts at most
512 UEs, so one generator cannot offer 720 UEs per 12 s batch. The driver
read that 0.00 as "AMF serves < 50 %" and skipped the rest of N = 1; it is a
generator limit, not an AMF limit.

Where the limit is (N = 3, offered 60, served 46.7):

- AMF 16 % CPU on average (18 % max), UDM 12 %, AUSF 5 %, gnb2 37 %, the
  three generators 59 / 53 / 47 %; the VM is 4–30 % idle (`vmstat_part2.txt`,
  22:50–22:51). The **VM's CPU** runs out, not the AMF.
- At 40 offered: AMF 12 %, VM not saturated, served 34.5–36.9 (86–92 %).

So, by decision B: **the AMF does not saturate up to ~47 reg/s, the most this
VM can generate**; above 20 reg/s gnb2 crashes more and more often.

## (c) N2 SCTP stalls per gNB, with and without the storm

`diag_sctp.sh`: one passive capture of the N2 association per gNB, a block
without attack (i0, 6 victim cycles) then a storm block (6 cycles).
Stall = silence ≥ the threshold ended by a late SACK from the AMF
(`sctp_windows.py`; `sctp_windows_50ms.txt` and `sctp_windows_5ms.txt`).

| run | served | gnb i0 | gnb storm | gnb2 i0 | gnb2 storm |
|---|---|---|---|---|---|
| `a2sctp_gnb2_20` (default SACK) | 19.50 | 6 (0.19/s) 200–208 ms | 5 (0.16/s) 201–208 | 0 | 116 (3.6/s, 74 % of time) 200–209 |
| `a2sctp_gnb2_40b` (default SACK) | 35.89 | 6 (0.19/s) 202–208 | 5 (0.16/s) 200–207 | 0 | 64 (2.0/s, 41 %) 200–208 |
| `a2sctp_gnb2_20_sack10` (sysctl only, 10 ms) | 17.85 | 6, 200 ms | 5, 200 ms | 0 | 107 (69 %), 200 ms |
| `a2sctp_gnb2_20_spp10_try2` (`spp_sackdelay` 10) | 19.61 | 6 (0.19/s) 10–12 ms | 5 (0.16/s) 11–12 | 0 | 353 (11/s, 12 %) 10–12 |

`a2sctp_gnb2_40` (part 1) and `a2sctp_gnb2_20_spp10` (1st try) are invalid
(`gnb_crashed`): kept, not counted.

- **The storm no longer touches the victim's association:** `gnb` has the same
  stalls with and without the storm (one per cycle: the PDU session
  step). All the storm's stalls are on `gnb2`. The coupling seen in
  `a2prelim` (shared gNB) is gone.
- At 40 reg/s `gnb2` stalls less (41 % vs 74 %) because its association
  carries bigger bundles; the AMF still SACKs at +200 ms.

### Victim (`ue2_2`, slice 2), registration + session (decision C/E: always summed)

| run | i0 t_reg (ms) | storm t_reg | i0 t_reg + t_pdu median | storm median | failures |
|---|---|---|---|---|---|
| `a2sctp_gnb2_20` | 16–21 | 17–25 | 231 | 235 | 0/12 |
| `a2sctp_gnb2_40b` | 15–24 | **41–130** | 236 | **270** | 0/12 |
| `a2sctp_gnb2_20_sack10` (sysctl) | 16–22 | 18–39 | 232 | 241 | 0/12 |
| `a2sctp_gnb2_20_spp10_try2` | 16–21 | 18–40 | **40** | **57** | 0/12 |

The calibration steps show the same (3 cycles each, `victim_t_reg_ms` in
`ramp.txt`): ≤ 35 ms up to 20 reg/s, 38–76 ms at 40, 48–80 ms at 60.

- With the default SACK, a storm on **another gNB** delays the victim's
  registration from 40 reg/s on (+~25 to +110 ms, n = 6), with no extra stall
  on the victim's association. At 20 reg/s the effect is within the noise.
- **Correction of 2026-12-23 (task 5 of the user):** the first version of
  this README attributed the 236 → 270 ms rise to contention in the core
  (AMF/AUSF/UDM). That does not follow from these runs. At 40 reg/s the
  generators and `gnb2` load the VM's 4 vCPUs heavily: at 60 reg/s the VM
  was 4–30 % idle (see Limits). The victim's `nr-ue`, its gNB and the core
  run on the same vCPUs, so the rise can come from that shared CPU just as
  well as from the core's processing. No run here separates the two. The
  CPU control of 2026-12-23 (same CPU load, no registration;
  `measurements/2026-12-23_a2_pilot/`) is the test that does. Until then:
  "the victim's registration + session rises by ~34 ms at 40 reg/s, cause
  not separated (core or VM CPU)". This was also one round of 6 cycles,
  with the kill9 generator.
  Pilot of 2026-12-23 (20 reg/s, dereg generator, n = 3): a CPU control
  with the same VM busy % and no registration at the AMF reproduces the
  victim's median rise (234 → 258 ms, storm 261), but not its tail (t_reg
  p95 49 vs 100 ms); the tail is not separated either (core, or the kind of
  load the busy loop does not reproduce). See that README.
- The 200 ms of the AMF's delayed SACK is **Open5GS's** per-socket
  `spp_sackdelay`, not the kernel's `net.sctp.sack_timeout`: the sysctl at
  10 ms in the AMF changed nothing (null result, declared); `spp_sackdelay:
  10` brings the victim's sum from ~232 to ~40 ms without attack.
- With `spp_sackdelay` 10 and a 20 reg/s storm the sum goes 40 → 57 ms
  (median, n = 6): the effect at 20 reg/s exists but is hidden under the
  200 ms delay in the default setting. This is an n = 6 comparison, one
  round each: indicative only.
- Dev test before the driver (`sack_devtest/`, shared gNB, 10 ms option):
  victim t_pdu 21–23 ms, stalls 11 ms.

## Crashes: UERANSIM's nr-gnb segfaults under storms (decision F: finding and emulator property)

`crashes/kernel_log_2212.txt`: 28 lines from 17:00 to 23:10 on 22/12.
`crashes/nr-gnb_0x3faec.txt`: the binary's sha256, `addr2line` and the
disassembly at the crashing instruction.

- 18 `nr-gnb` crashes: one of the victim's gNB (18:28:55, the prototype's
  calibration at 50 reg/s) and 17 of gnb2 (5 in part 1, 12 in part 2). 17 are
  at the **same instruction**: offset 0x3faec,
  `nr::gnb::RlsUdpTask::send(int, rls::RlsMessage const&)`,
  `mov 0x8(%rbx),%esi` on a list node of the gNB's UE map (likely a
  use-after-free); one (22:51:20) is in libc.
- **Correction of 2026-12-23:** the reading below ("at a batch turnover,
  when a batch is killed") is weakened. With a generator that switches the
  UEs off one by one (`measurements/2026-12-23_a2_pilot/`), gnb2 still
  crashed in 10/10 storms at 40 reg/s and 2/10 at 20, at the same
  instruction. 4 of the 10 crashes at 40 came before any process was
  signalled. The kill made the crash more likely at the turnover; it is not
  required.
- **When (part 2, where the storm start is logged):** all 12 come at a batch
  turnover, when a 12 s batch of attacker UEs is killed (`kill -9`) and
  hundreds of UEs vanish at once: 6 at +14–15 s after the storm starts (the
  first batch), 2 at +27–28 s (second), 2 at +51–52 s (fourth), 2 at the end
  of the storm (the last batch). The probability grows with the batch size:
  in part 2, 2 of the 12 storms at ≤ 20 reg/s crashed gnb2 (both at 20),
  10 of the 12 storms at ≥ 40.
- In `a2calib2_g3_n480a` and `a2calib2_g3_n720a` the crash came at the last
  kill, after the window: the served rate is valid, but `kernel_crashes.txt`
  of those steps is empty. **Correction 2026-12-23:** not "written before the
  crash": every `kernel_crashes.txt` written by `a2_crash_log`
  (prelim_round.sh, calibrate.sh, diag_sctp.sh) up to b68728d is empty,
  because journalctl rejected the ISO date it was given. Those files carry no
  information; the crash verdicts come from the docker state check
  (`gnb_crashed`), and storm_test.sh's own crash files are correct. The
  kernel lines of every nr-gnb crash since 2026-12-22 are in
  `../2026-12-23_a2_amf_quota/kernel_nr-gnb_since_2212.txt`. Take this file
  as the reference.
- `open5gs-udmd` / `open5gs-smfd` "general protection fault" lines happen at
  `down` (shutdown), never during a measurement.
- With the shared gNB (prototype), the same crash takes down the cell of
  **both slices** (the victim: "no cells in coverage"; ue1: RLF): a much
  stronger cross-slice effect than the delay, but an emulator bug, not a
  property of a real gNB.

## Limits

- n is small (one round per condition in (c), 3 victim cycles per step in
  (b)). These are calibration and mechanism measurements, not the campaign.
- Generators and gnb2 share the VM's 4 vCPUs with the core: above ~45 reg/s
  the VM, not the AMF, is the bottleneck.
- Schema 1 runner on this branch (no host state in the manifests).
