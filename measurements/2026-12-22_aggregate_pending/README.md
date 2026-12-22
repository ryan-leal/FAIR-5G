# Aggregation: pending items of the #45 review, checked on real campaigns (2026-12-22)

`scripts/aggregate_campaign.py` after the changes of 2026-12-22 (precedence of
`idle_ping_loss`, `protocol_deviations` out of the fingerprint, idle-ping worst
median/loss columns, refusal of host-less rounds from different kernels, and
the fixes of the review in `notes/review_agregacao_2212.md`). `runs/` is not in
git: only the outputs are kept (tests.csv left out).

- `check2212/`: first real schema-3 campaign (branch feat/45-host-state,
  ab07496, fresh VM boot 6cb487c2, 22/12). 3/3 valid, no [WARN]. Slice 1 DL
  96.12 ± 0.05, UL 48.07 ± 0.01; slice 2 9.62 / 9.59; concurrent 96.08 /
  48.05 and 9.64 / 9.60 Mbps. Idle ping 1.00–1.02 ms, loss 0.
- `baseline2/`: summary.csv and phases.csv byte-identical to
  `../2026-12-09_aggregate_fixes/baseline2/` (slice 1 DL 96.00 ± 0.18, n = 9).
  The same holds for check45 (not copied again).
- `baseline1/`: alone it still aggregates, now with a [WARN]: its 8 rounds have
  idle ping medians of 3.455–3.86 ms, read from the idle ping tests (schema 1
  has no host check), above the 3.0 ms limit of #45.
- `baseline1_plus_baseline2_refused.txt`: the two in one directory are refused
  (exit 2); with `--allow-mixed-hosts` they average to 79.33 ± 9.38 and the
  summary records the override.
- `unittest.txt`: 57 tests, OK (with `FAIR5G_RUNS_DIR` set, so the regression
  tests against baseline2 and check45 ran).
