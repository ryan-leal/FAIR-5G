# A2: gradual-deregistration generator, crash count, CPU control and pilot (2026-12-23)

User's decisions of 2026-12-23:
- I: a generator that switches the UEs off gradually, no kill -9 of a batch.
- J: ladder 0/10/20/40, with 40 kept only if the new generator stops the
  crashes.

Tasks run here:
- 2: 10 storms at 40 reg/s, count the nr-gnb crashes.
- 3: a CPU control with the storm's CPU load and no registration at the AMF.
- 4: a pilot of 3 rounds × 3 conditions in alternating orders, default
  `spp_sackdelay`, with a canary before and after. 20 reg/s if 40 crashes
  more than once in 10.

Setup:
- Code `a82879d` (branch `feat/a2-second-gnb`). The tree was dirty only in
  docs (the README correction of 2026-12-22 and this folder; `repo_dirty=2`
  in the metas).
- VM boot `6cb487c2`, kernel 6.8.0-149, the same boot as `check2212`. One
  process: `driver_2312.sh`, log `driver_2312.log`, 01:09 → 03:02.
- Victim: `ue2_2` (slice 2) on `gnb`. Attackers: `a2-atk-1..N` on `gnb2`.
  M1–M4 untouched.
- Campaigns in `runs/`, all closed: `a2storm40_2312`, `a2storm20_2312`,
  `a2pilot_2312`.

## Canaries (rule: idle median > 5 ms or dl < 90 Mbps → do not run)

| canary | idle median | dl |
|---|---|---|
| start (`canary_d2312_inicio.txt`) | 0.984 ms | 95.8 Mbps |
| pre-pilot (`canary_d2312_prepiloto.txt`) | 0.788 ms | 95.5 |
| end, 1st try (`canary_d2312_fim.txt`) | 0.951 ms | no result: radio link failure during `dl` |
| end, retry after down/up (`canary_d2312_fim_b.txt`) | 1.00 ms | 96.3 |

The first end canary lost the cell at ~96 Mbps. That is the RLS UDP buffer
RLF of #47 (about 1 in 15 batteries, also without an attack), not a
degraded VM: the idle ping is unchanged and the retry is normal.

## Task 2: crashes of `nr-gnb` with the dereg generator

Files: `storms40.txt`, `storms20.txt` (the runner's rows),
`storms*_crash_timing.txt` (recomputed from each storm's `stop.txt` and
kernel line), `kernel_crashes_*.txt`.

| offered | generators | storms | with a crash | crash time (s after the start) | served reg/s (no crash) |
|---|---|---|---|---|---|
| 40 (480 UEs / 12 s) | 3 | 10 | **10** | 21–89, all during the storm | ~16.6 (s02/s03, crash at 87–89 s) |
| 20 (240 / 12 s) | 2 | 10 | **2** | 36.9, 77.8, during the storm | 19.2–19.4 |

- **All 12 crashes are at the same instruction**, offset 0x3faec
  (`RlsUdpTask::send`), as on 2026-12-22. One of them (s08 at 40) is logged
  as a general protection fault at the same offset.
- **The gradual teardown does not remove the crash.** At 40 reg/s, 4 of the
  10 crashes came **before any SIGTERM** (1–15 s before; `sigterms_before_crash
  = 0`). Nothing had been killed: the UEs were only being switched off one
  by one. 2 crashes coincide with the first SIGTERM (0.0 / −0.1 s); the
  other 4 came after earlier SIGTERMs. At 20 reg/s, the 8 storms without a
  crash also had 11–15 SIGTERMs each, every one with a few UEs still held
  (26–45 per storm). So a SIGTERM of a batch is neither necessary nor
  sufficient: the trigger is the load itself (concurrent attach and release
  of hundreds of UEs on gnb2). The 2026-12-22 reading "crash at batch
  turnover, when a batch is killed" is weakened (corrected in that README).
- **At 40 offered, the dereg generator does not reach 40.** The AMF serves
  ~16.6 reg/s; the kill9 generator reached 36.9 with 3 generators on
  2026-12-22. The 3 generators sit at their 1.0-CPU cap (83–99 %): each UE
  now also costs an `nr-cli` and a deregistration, and ~1,360–3,550 UEs per
  storm are still held when their batch gets the SIGTERM. On this VM the
  40 step cannot be run with gradual teardown, crashes aside.
- Columns: `failed_switchoffs` = `nr-cli` errors or timeouts;
  `sigterm_batches` = batches ended by SIGTERM; `held_at_sigterm` = UEs
  without "switching off" in their batch log at that SIGTERM. In
  `storms*.txt` (the runner's output) `sigterm_batches` is wrong: it summed
  the "held" numbers too (parsing bug, fixed after the run). Use
  `storms*_crash_timing.txt`.

**Decision J applied: 10/10 crashes at 40 → the pilot ran at 20 reg/s.**

## Task 3: CPU control

`profile_20/`: `cpu_profile.py` over the 10 storms at 20 reg/s. Each storm's
idle `docker stats` are compared with its storm samples at +20/+40/+60 s;
only the samples taken before a crash are kept (s08: 1 block). The
difference is 166 % of one CPU: generators 59 + 58.8, gnb2 16.1, the core
(db, amf, udm, udr, ausf, pcf) 32.1 pooled. Burners: `a2-cpu-1..4` at
`59,58.8,32.1,16.1` (busy loops, `--network none`, CFS quota per 10 ms).
The AMF sees no registration in the cpu block (`extra_registrations_cpu=0`
in every round).

## Task 4: pilot `a2pilot_2312` (20 reg/s, 2 generators, default SACK)

3 rounds, all valid on the first try. Orders: r001 i0,storm,cpu; r002
storm,cpu,i0; r003 cpu,i0,storm. 8 victim cycles per block, 0 failures in
72 cycles. Full output: `summary/summary.txt`, `summary/rounds.csv`.

Across rounds (median of the per-round values, n = 3: indicative):

| | i0 | storm 20 reg/s | cpu control | Â12 storm>cpu |
|---|---|---|---|---|
| t_reg + t_pdu median (ms) | 234.3 | 261.0 | **258.2** | 0.44 |
| t_reg median | 21.7 | 40.0 | 40.2 | 0.33 |
| t_reg p95 | 25.1 | **100.0** | 49.3 | 1.00 |
| t_total median | 252.0 | 283.3 | 280.8 | 0.33 |
| t_total p95 | 258.5 | **355.2** | 292.7 | 1.00 |
| negative control DL (Mbps) | 9.63 | 9.62 | 9.62 | |
| negative control ping (ms) | 1.02 | 1.10 | 1.48 | |
| AMF reg req/s | 0.1 | 19.4 | 0.1 | |
| VM busy % (victim's window) | 13.4 | 56.1 | 56.4 | |
| VM user % / sys % | 6.2 / 7.4 | 26.2 / 30.0 | 50.4 / 6.0 | |
| context switches/s | 12.8k | 92.0k | 15.2k | |
| interrupts/s | 7.9k | 45.6k | 9.1k | |

What this shows:
- **The median rise is reproduced by the CPU load alone.** The control
  matches the storm's VM busy % (56.4 vs 56.1) and, with no registration at
  the AMF, gives the victim's t_reg + t_pdu median 258 ms vs the storm's 261
  (i0 234). About 24 of the 27 ms therefore do not need the AMF. Medians do
  not separate (Â12 0.33–0.44).
- **The tail is not reproduced.** t_reg p95 is 100 ms with the storm vs 49
  with the control; t_total p95 355 vs 293. Â12 = 1.00: the storm is above
  the control in all 3 rounds.
- **The tail is not attributable to the AMF either.** The control matches
  the total CPU time but not the kind of load: the storm is half system time
  (sy 30 % vs 6 %), with 6× the context switches and 5× the interrupts
  (hundreds of nr-ue threads, UDP/SCTP, veth/bridge softirq). The busy loop
  does not reproduce that. Two explanations remain, and these runs do not
  separate them: queueing in the core behind the attackers' registrations,
  or kernel/scheduler contention (question K in the notes).
- The negative control (an established slice-2 session) is unaffected in
  throughput. Its ping rises more under the busy loop (1.48 ms) than under
  the storm (1.10).

## Limits

- n = 3 rounds of 8 cycles per block: a pilot. Rounds are the unit; the
  pooled cycles are not independent.
- The stimulus is register + deregister (dereg generator), not the
  register-only kill9 storm of 2026-12-22: do not pool or compare the two as
  if they were the same (`teardown` is in MIX_KEYS).
- The CPU profile comes from `storm_test` (one `nr-cli ue-count` every 5 s,
  idle samples 30 s after `up`), not from the pilot's own storm blocks; it
  matched the VM busy % within 0.6 points in every round.
- The 2 crashes in 10 storms at 20 reg/s did not hit the pilot (3/3 valid).
  A campaign at 20 reg/s should still expect about 1 in 5 storms to lose
  gnb2 and be retried.
