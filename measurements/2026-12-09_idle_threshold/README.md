# Idle-ping threshold 3 ms, idle loss check, unknown host profile (#45, 2026-12-09)

No network, no environment: the recorded manifests are re-judged offline with
the runner's own `evaluate_idle_ping()` and the new `PROTOCOL` values
(`max_idle_ping_ms` 5.0 → 3.0, new `max_idle_ping_loss_pct` 5.0).

Calibration (round idle ping through the tunnel, worst UE median per round):

| VM state | campaigns | worst idle median per round |
|---|---|---|
| good (fresh boot) | `baseline2`, `check45`, `check45b` | 1.03–2.66 ms |
| degraded (boot -11, resumed after host reboots) | `baseline1` (8 rounds, slice 1 DL ~60 Mbps) | 3.455–3.86 ms (lowest single UE 3.45) |

The 9.3 ms quoted for the degraded VM is the canary's idle ping
(`~/host_bench.sh`), a different measurement. The margin around 3 ms is thin
(0.34 ms good side, 0.45 ms bad side): the idle ping is a weak separator; the
strong one is the canary's MSS-350 packet rate (good ~34k pkt/s, degraded
~5.8k), planned for the N-round loop.

## Files

**This is a calibration check, not a validation:** the same rounds chose the
3 ms value, so 8/8 and 0/14 hold by construction. It shows that the code
applies the rule as calibrated. Every degraded round comes from one boot
(-11), the good VM has two unexplained levels (~1.0 ms check45/check45b,
~2.5 ms baseline2), and all rounds are `--ues-per-slice 1,1`. Until degraded
data from another boot exists, the canary (MSS-350 pkt/s) stays required at
the start and end of every campaign.

- `rejudge.py` — the re-judgement (read-only; exit 0 when the result matches
  the expected counts: 8/8 `host_degraded` and no other idle reason in
  `baseline1`, no idle reason at all elsewhere).
- `rejudge.txt` — after: the new rule (3.0 ms, 5 % loss). **8/8 baseline1
  rounds `host_degraded`; 0 in baseline2 (10), check45 (3), check45b (1).**
  No round of any campaign lost an idle ping (worst loss 0 %).
- `rejudge_old_rule_5ms.txt` — before: the old 5.0 ms threshold, emulated with
  100 % loss tolerated (an unknown loss would still fail; none of these rounds
  has one, every loss is 0 %): 0/8 baseline1 rounds caught.
- `unittest.txt` — `python3 -m unittest discover -s tests -v` on this commit.

Reproduce from the repository root (needs the local `runs/`, not in git):

    python3 measurements/2026-12-09_idle_threshold/rejudge.py
    python3 measurements/2026-12-09_idle_threshold/rejudge.py \
        --max-idle-ping-ms 5.0 --max-idle-ping-loss-pct 100
