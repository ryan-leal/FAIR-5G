# Smoke round of prelim_round.sh after the review fixes (2026-12-22)

`A2_SETTLE=10 prelim_round.sh runs/a2smoke_2212/r001 storm,i0 200 10 2 6` on the
uncommitted review fixes (`a2_dirty=6`, diff sha1 544dc3fc419d; the code
committed right after). Exit 0, status `valid`. The new checks ran:
- `attack_rate.txt`: served 19.45 of 20.00 reg/s offered (threshold 0.8);
- after the storm block the attackers were stopped AND unseeded
  ("attackers deleted=200") before the cool-down;
- the i0 block that followed started with `ran_ue` 200 (the AMF keeps the
  attackers' contexts: recorded, not cleared);
- negative control and ping exit codes were 0; the radio check read both logs.
Also checked with the environment down: `attackers.py start` exits 1 and
leaves no `a2-atk` container (the gNB address is resolved before creating it).
Not a measurement (2 cycles per block, settle 10 s).
