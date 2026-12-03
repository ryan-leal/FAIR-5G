# A2 prototype: one manual pass (2026-12-03, fresh VM, same boot as check45)

`manual_pass.sh` (the exact script used; paths point at the worktrees of that
night): `up --ues-per-slice 1,2` → I0: 8 victim cycles on `ue2_2` → 50 attacker
subscribers seeded, `attackers.py start --count 50 --batch-seconds 10` → 20 s
warm-up → 8 victim cycles while `ue2_1` runs iperf3 TCP DL (negative control) →
cleanup (container removed, subscribers deleted, `down`).

ONE round: these numbers validate the tooling, they are not a result.

| | I0 | ~5 reg/s |
|---|---|---|
| t_reg (8 cycles) | 20–27 ms | 21–196 ms (median ~40 ms) |
| t_pdu | 210–219 ms | 212–222 ms (one 14 ms outlier) |
| AMF initial registrations in the window | 8 | 468 in ~95 s (≈ 4.9 reg/s) |
| negative control (ue2_1 DL) | — | 9.62 Mbps (baseline2: 9.62) |

Findings for the design (`notes/a2_design.md`):

- The AMF serves the offered rate at 5 reg/s with ~1.4% CPU; the attacker
  container uses ~2.6%. The calibration needs much larger N.
- The AMF keeps one context per attacker SUPI across batches (`ran_ue` grows by 52,
  not by 468): `kill -9` + re-registration does not accumulate state.
- `nr-cli … deregister switch-off` is accepted, but the victim still gets a NEW
  address every cycle (10.46.0.4 → .19): the SMF2 session is not released in time.
  It does not matter for t_reg/t_pdu, but address exhaustion and SMF state grow
  with the number of cycles.
- `nr-cli` sometimes never answers (`rc=124` in `nrcli.log`); first attempt
  (`first_attempt_run.txt`) hung there for 30 s and aborted. Fixed with `timeout 3`.
- Auth resync (SQN) did not happen in these cycles (`auth_resyncs` 0): the
  SQN in the DB is already ahead after the first registration of the boot.
- The attackers join the EXISTING gNB through the `fair5g-access` Docker network
  (prototype only; they do not cross OVS, M1 is unchanged).
