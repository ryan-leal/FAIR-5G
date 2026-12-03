"""Unit tests for scripts/a2/ue_log_timing.py (no environment needed)."""

import importlib.util
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "ue_log_timing", REPO_ROOT / "scripts" / "a2" / "ue_log_timing.py")
timing = importlib.util.module_from_spec(spec)
spec.loader.exec_module(timing)

# Excerpt of runs/baseline2/r001/collect/nr-ue_ue2.log (2026-11-19).
GOOD = """UERANSIM v3.2.7
[2026-11-19 01:25:47.143] [nas] [info] UE switches to state [MM-DEREGISTERED/PLMN-SEARCH]
[2026-11-19 01:25:47.155] [nas] [debug] Sending Initial Registration
[2026-11-19 01:25:47.155] [nas] [info] UE switches to state [MM-REGISTER-INITIATED]
[2026-11-19 01:25:47.159] [nas] [debug] Sending Authentication Failure due to SQN out of range
[2026-11-19 01:25:47.174] [nas] [debug] Registration accept received
[2026-11-19 01:25:47.174] [nas] [info] UE switches to state [MM-REGISTERED/NORMAL-SERVICE]
[2026-11-19 01:25:47.174] [nas] [info] Initial Registration is successful
[2026-11-19 01:25:47.174] [nas] [debug] Sending PDU Session Establishment Request
[2026-11-19 01:25:47.384] [nas] [debug] Configuration Update Command received
[2026-11-19 01:25:47.410] [nas] [debug] PDU Session Establishment Accept received
[2026-11-19 01:25:47.410] [nas] [info] PDU Session establishment is successful PSI[1]
[2026-11-19 01:25:47.431] [app] [info] Connection setup for PDU session[1] is successful, TUN interface[uesimtun0, 10.46.0.2] is up.
"""


class ParseLogTest(unittest.TestCase):
    def test_successful_cycle(self):
        r = timing.parse_log(GOOD)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["t_reg_ms"], 19.0)
        self.assertEqual(r["t_pdu_ms"], 236.0)
        self.assertEqual(r["t_total_ms"], 288.0)
        self.assertEqual(r["tun_ip"], "10.46.0.2")
        self.assertEqual(r["auth_resyncs"], 1)
        self.assertFalse(r["rlf"])

    def test_registration_never_completes(self):
        text = "\n".join(GOOD.splitlines()[:5]) + \
            "\n[2026-11-19 01:26:02.155] [nas] [debug] NAS timer[3510] expired [1]\n"
        r = timing.parse_log(text)
        self.assertEqual(r["status"], "registration_incomplete")
        self.assertIsNone(r["t_reg_ms"])
        self.assertEqual(r["nas_timers_expired"], [3510])

    def test_registration_reject(self):
        text = GOOD.splitlines()[2] + \
            "\n[2026-11-19 01:25:47.300] [nas] [error] Registration Reject received\n"
        self.assertEqual(timing.parse_log(text)["status"], "registration_rejected")

    def test_session_missing(self):
        text = "\n".join(GOOD.splitlines()[:9])
        r = timing.parse_log(text)
        self.assertEqual(r["status"], "pdu_incomplete")
        self.assertEqual(r["t_reg_ms"], 19.0)
        self.assertIsNone(r["t_pdu_ms"])

    def test_first_occurrence_wins(self):
        later = ("[2026-11-19 01:30:00.000] [nas] [info] Initial Registration is successful\n")
        self.assertEqual(timing.parse_log(GOOD + later)["t_reg_ms"], 19.0)

    def test_radio_link_failure_is_flagged(self):
        text = GOOD + "[2026-11-19 01:26:00.000] [nas] [error] Radio link failure detected\n"
        self.assertTrue(timing.parse_log(text)["rlf"])

    def test_empty_log(self):
        self.assertEqual(timing.parse_log("UERANSIM v3.2.7\n")["status"], "no_log")


if __name__ == "__main__":
    unittest.main()
