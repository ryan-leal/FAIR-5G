"""Unit tests for the host-state record and the host_degraded check (#45).

Run from the repository root, no environment needed:

    python3 -m unittest discover -s tests -v
"""

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_campaign():
    spec = importlib.util.spec_from_file_location("campaign", REPO_ROOT / "scripts" / "campaign.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


campaign = load_campaign()


def idle_ping(ue, median, phase="idle", kind="ping"):
    rtt = {"n": 0} if median is None else {"n": 600, "median": median}
    return {"phase": phase, "kind": kind, "direction": None, "slice": 1, "ue": ue, "rtt_ms": rtt}


class ReadHostStateTest(unittest.TestCase):
    def make_root(self, files: dict) -> Path:
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(root))
        for rel, text in files.items():
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        return root

    def test_reads_every_field(self):
        root = self.make_root({
            "proc/sys/kernel/random/boot_id": "ffe14aa6-ccb7-4567-8c83-049202f5f096\n",
            "proc/uptime": "1869.25 6142.78\n",
            "proc/sys/kernel/osrelease": "6.8.0-149-generic\n",
            "sys/devices/system/cpu/vulnerabilities/spectre_v2":
                "Mitigation: IBRS; IBPB: conditional; STIBP: disabled\n",
            "sys/devices/system/clocksource/clocksource0/current_clocksource": "tsc\n",
        })
        self.assertEqual(campaign.read_host_state(root), {
            "boot_id": "ffe14aa6-ccb7-4567-8c83-049202f5f096",
            "uptime_s": 1869.2,
            "kernel": "6.8.0-149-generic",
            "spectre_v2": "Mitigation: IBRS; IBPB: conditional; STIBP: disabled",
            "clocksource": "tsc",
        })

    def test_missing_or_garbled_files_give_none(self):
        root = self.make_root({"proc/uptime": "not-a-number 1\n", "proc/sys/kernel/osrelease": ""})
        state = campaign.read_host_state(root)
        self.assertEqual(set(state), {"boot_id", "uptime_s", "kernel", "spectre_v2", "clocksource"})
        self.assertTrue(all(v is None for v in state.values()), state)

    def test_live_host_has_a_boot_id(self):
        boot_id = Path("/proc/sys/kernel/random/boot_id")
        if not boot_id.exists():
            self.skipTest("no /proc/sys/kernel/random/boot_id here")
        state = campaign.read_host_state()
        self.assertEqual(state["boot_id"], boot_id.read_text().strip())
        self.assertGreater(state["uptime_s"], 0)


class EvaluateIdlePingTest(unittest.TestCase):
    def test_good_vm_passes(self):
        r = campaign.evaluate_idle_ping([idle_ping("ue1", 1.03), idle_ping("ue2", 2.5)], 5.0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["idle_median_ms"], {"ue1": 1.03, "ue2": 2.5})
        self.assertEqual(r["worst_median_ms"], 2.5)
        self.assertEqual(r["slow_ues"], [])

    def test_degraded_vm_fails(self):
        # The #44 degraded state: ~9.3 ms idle.
        r = campaign.evaluate_idle_ping([idle_ping("ue1", 9.3), idle_ping("ue2", 9.1)], 5.0)
        self.assertFalse(r["ok"])
        self.assertEqual(r["slow_ues"], ["ue1", "ue2"])

    def test_one_slow_ue_is_enough(self):
        r = campaign.evaluate_idle_ping([idle_ping("ue1", 1.0), idle_ping("ue2", 5.01)], 5.0)
        self.assertFalse(r["ok"])
        self.assertEqual(r["slow_ues"], ["ue2"])

    def test_threshold_itself_passes(self):
        self.assertTrue(campaign.evaluate_idle_ping([idle_ping("ue1", 5.0)], 5.0)["ok"])

    def test_threshold_is_configurable(self):
        tests = [idle_ping("ue1", 3.0)]
        self.assertFalse(campaign.evaluate_idle_ping(tests, 2.5)["ok"])
        self.assertTrue(campaign.evaluate_idle_ping(tests, 3.5)["ok"])

    def test_zero_disables(self):
        r = campaign.evaluate_idle_ping([idle_ping("ue1", 50.0)], 0)
        self.assertTrue(r["ok"])
        self.assertFalse(r["enabled"])
        self.assertEqual(r["worst_median_ms"], 50.0)   # still recorded

    def test_ue_without_replies_is_reported_not_judged(self):
        r = campaign.evaluate_idle_ping([idle_ping("ue1", None), idle_ping("ue2", 1.2)], 5.0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["no_replies"], ["ue1"])
        self.assertEqual(r["worst_median_ms"], 1.2)

    def test_only_idle_pings_count(self):
        tests = [idle_ping("ue1", 1.0),
                 idle_ping("ue1", 40.0, phase="concurrent"),
                 idle_ping("ue1", 40.0, kind="iperf3")]
        r = campaign.evaluate_idle_ping(tests, 5.0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["idle_median_ms"], {"ue1": 1.0})

    def test_no_idle_pings(self):
        r = campaign.evaluate_idle_ping([], 5.0)
        self.assertTrue(r["ok"])
        self.assertIsNone(r["worst_median_ms"])

    def test_median_from_a_real_ping_transcript(self):
        lines = [f"[1.{i}] 64 bytes from 10.45.0.1: icmp_seq={i} ttl=64 time={t} ms"
                 for i, t in enumerate([8.9, 9.3, 9.6], start=1)]
        lines.append("3 packets transmitted, 3 received, 0% packet loss, time 400ms")
        record = {"phase": "idle", "kind": "ping", "ue": "ue1",
                  **campaign.summarize_ping("\n".join(lines))}
        r = campaign.evaluate_idle_ping([record], 5.0)
        self.assertEqual(r["idle_median_ms"], {"ue1": 9.3})
        self.assertFalse(r["ok"])


class ArgumentsTest(unittest.TestCase):
    def parse(self, *argv):
        with mock.patch.object(sys, "argv", ["campaign.py", "--campaign", "t", *argv]):
            return campaign.parse_args()

    def test_defaults(self):
        args = self.parse()
        self.assertEqual(args.host_profile, "unknown")
        self.assertEqual(args.max_idle_ping_ms, 5.0)

    def test_project_profile_string_is_accepted(self):
        args = self.parse("--host-profile", "vmware17-ulm-hyperv,mitig-on,4vcpu,8gb")
        self.assertEqual(args.host_profile, "vmware17-ulm-hyperv,mitig-on,4vcpu,8gb")

    def test_bad_values_are_refused(self):
        for argv in (["--host-profile", "has space"], ["--host-profile", ""],
                     ["--max-idle-ping-ms", "-1"]):
            with self.subTest(argv=argv), mock.patch("sys.stderr"):
                with self.assertRaises(SystemExit):
                    self.parse(*argv)

    def test_threshold_is_part_of_the_protocol(self):
        self.assertEqual(campaign.PROTOCOL["max_idle_ping_ms"], 5.0)


class CheckHostDegradedTest(unittest.TestCase):
    class FakeRound:
        def __init__(self, tests, threshold):
            self.manifest = {"tests": tests, "checks": {}}
            self.args = mock.Mock(max_idle_ping_ms=threshold)
            self.logged = []

        def save_manifest(self):
            pass

        def log(self, msg):
            self.logged.append(msg)

    def test_degraded_round_stops_with_the_reason(self):
        rnd = self.FakeRound([idle_ping("ue1", 9.3)], 5.0)
        with self.assertRaises(campaign.RoundInvalid) as ctx:
            campaign.check_host_degraded(rnd)
        self.assertEqual(str(ctx.exception), "host_degraded")
        self.assertFalse(rnd.manifest["checks"]["host_degraded"]["ok"])

    def test_good_round_records_the_check(self):
        rnd = self.FakeRound([idle_ping("ue1", 1.1)], 5.0)
        campaign.check_host_degraded(rnd)
        self.assertTrue(rnd.manifest["checks"]["host_degraded"]["ok"])


if __name__ == "__main__":
    unittest.main()
