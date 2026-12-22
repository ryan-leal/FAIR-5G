# Decision 20: refuse schema-1 rounds above the idle-ping limit (2026-12-22)

The user decided (22/12, evening) that the aggregation refuses counted rounds
without the host check (schema 1) whose idle-ping median is above 3.0 ms,
unless `--allow-high-idle-ping` is given (then a [WARN] records the override).
Before, they only got a [WARN].

Real campaigns (read-only since 22/12; outputs written with `--out-dir`):
- `baseline1_refused.txt`: baseline1 (8 rounds, 3.46-3.86 ms) -> exit 2, all 8
  listed;
- `baseline1_allowed_summary.txt`: with the flag, exit 0, override [WARN],
  slice 1 DL 60.6 Mbps as in November;
- `others_exit.txt`: baseline2, check2212, check45, check45b, pilot2 -> exit 0,
  and the summary.csv and summary.txt of baseline2 and check2212 are
  byte-identical to `../2026-12-22_aggregate_pending/` (nothing changes for
  healthy rounds). `../2026-12-22_aggregate_pending/baseline1/summary.txt`
  predates this decision (no override line): `baseline1_allowed_summary.txt`
  replaces it;
- `closed_campaign_no_outdir.txt`: without `--out-dir` on a closed campaign the
  script stops with "cannot write into ... use --out-dir".
After the review (`notes/review_decision20.md`, local): a schema-1 idle ping
with median null no longer crashes the script; counted rounds judged with a
limit above 3.0 ms (schema 2: 5.0 ms) or with the check off, whose median is
above 3.0 ms, get their own [WARN] (not refused: decision 20 is about schema
1; no current campaign has such a round).
Unit tests: 70 OK (`unittest.txt`).
