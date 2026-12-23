# Aggregation: refuse schema-2 rounds with idle ping > 3 ms (decision G, 2026-12-23)

Decision G: the refusal of decision 20 (schema-1 rounds whose idle-ping
median is above 3.0 ms) now also covers **schema-2 rounds judged with a
limit above 3.0 ms** (schema 2's default was 5.0 ms) **or with the check
off**, when their worst idle median is above 3.0 ms. Same flag,
`--allow-high-idle-ping`, which records the override as a `[WARN]`. Schema-3
rounds judged with a looser limit (already off-protocol) keep the old
`[WARN]` only.

- `baseline1_refused.txt`: baseline1 still refused (exit 2, schema 1).
- `others_exit.txt`: baseline2, check2212, check45, check45b, pilot2 exit 0.
  check45 / check45b are the only schema-2 campaigns: worst idle medians
  1.03–1.18 ms, so nothing real is refused.
- `summary_identical.txt`: their `summary.csv` is byte-identical to the one
  of 9d62a3c (the previous commit).
- `unittest.txt`: 80 tests, with the regression tests on the real runs
  (`FAIR5G_RUNS_DIR`). 11 are new for schema 2. One of them replaces the old
  "schema 2 only warns" test. Five come from the review (a string or
  missing `schema_version` is refused, not warned; an invalid round is not
  refused; a nonconformant round is refused only with
  `--include-nonconformant`; `--split-by-config` tags the refusal; `main`
  returns 0 with the flag).

After the review (notes/review_decisionG.md):
- The refusal covers every round **before schema 3**: a `schema_version`
  that is not a number >= 3 counts as older.
- The message for a round without a host check no longer says "schema 1".
- The wording of the override `[WARN]` in `summary.txt` changed ("counted
  rounds before schema 3"); the numbers did not (the summary.csv files are
  byte-identical).
