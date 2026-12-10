# Aggregation fixes (review items 4–8), checked on real campaigns

Run 2026-12-09 on the VM with `scripts/aggregate_campaign.py` after the fixes.
`runs/` is not in git, so only the outputs are kept here (tests.csv left out).

- `baseline2/`: same figures as before the fixes (summary.csv and phases.csv
  compared value by value with the pre-fix output: no difference). Slice 1 DL
  96.00 ± 0.18 Mbps, n = 9, n_missing 0; 10 complete and conformant rounds,
  1 invalid (10.0%), r008 with main cause `radio_link_failure` (its
  `iperf_error:slice1/down/ue1` is the consequence).
- `check45/`: same figures as before. Slice 1 DL 96.14 ± 0.62, UL 48.08 ± 0.05;
  slice 2 9.63 / 9.60; 3/3 valid, no [WARN].
- `mixed_refused.txt`: baseline2 r001–r003 (schema 1, no host check) plus
  check45 r001–r003 (schema 2) in one directory. The default run refuses it
  (exit 2): the two configurations differ in `max_idle_ping_ms` (None vs 5).
- `mixed_split.txt`: the same directory with `--split-by-config`: one block per
  configuration and [WARN] lines for the mixed schema, commit, host profile
  and boot id.

After the second review (same day):

- `baseline2/summary.txt` now carries a [WARN]: its rounds are schema 1, with
  no boot id and no host check. Figures unchanged.
- `baseline1_plus_baseline2.txt`: baseline1 (degraded boot, kernel -138) and
  baseline2 (fresh, -149) in one directory. Same configuration and commit, so
  they still average (slice 1 DL 79.33 ± 9.38), but now with [WARN] lines for
  the two kernels and the missing host state. Before, no warning was printed.
