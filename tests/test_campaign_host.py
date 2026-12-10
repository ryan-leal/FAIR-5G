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

    def test_undecodable_file_gives_none(self):
        root = self.make_root({})
        path = root / "sys/devices/system/clocksource/clocksource0/current_clocksource"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff\xfe\x00garbage\n")
        self.assertIsNone(campaign.read_host_state(root)["clocksource"])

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
        self.assertFalse(r["degraded"])                 # only meaningful when enabled
        self.assertEqual(r["worst_median_ms"], 50.0)   # still recorded

    def test_ue_without_replies_invalidates(self):
        # Fail closed: an unanswered idle ping means the VM was not verified.
        r = campaign.evaluate_idle_ping([idle_ping("ue1", None), idle_ping("ue2", 1.2)], 5.0)
        self.assertFalse(r["ok"])
        self.assertFalse(r["degraded"])
        self.assertEqual(r["no_replies"], ["ue1"])
        self.assertEqual(r["reasons"], ["idle_ping_no_replies:ue1"])
        self.assertEqual(r["worst_median_ms"], 1.2)

    def test_no_ue_answering_does_not_pass(self):
        r = campaign.evaluate_idle_ping([idle_ping("ue1", None), idle_ping("ue2", None)], 5.0)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reasons"], ["idle_ping_no_replies:ue1,ue2"])
        self.assertIsNone(r["worst_median_ms"])

    def test_expected_ue_without_a_record_counts_as_no_reply(self):
        r = campaign.evaluate_idle_ping([idle_ping("ue1", 1.0)], 5.0, expected_ues=["ue1", "ue2"])
        self.assertFalse(r["ok"])
        self.assertEqual(r["no_replies"], ["ue2"])
        self.assertEqual(r["reasons"], ["idle_ping_no_replies:ue2"])

    def test_degraded_and_no_replies_keep_their_order(self):
        r = campaign.evaluate_idle_ping([idle_ping("ue1", None), idle_ping("ue2", 9.3)], 5.0)
        self.assertEqual(r["reasons"], ["host_degraded", "idle_ping_no_replies:ue1"])

    def test_disabled_check_does_not_judge_missing_replies(self):
        r = campaign.evaluate_idle_ping([idle_ping("ue1", None)], 0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["no_replies"], ["ue1"])
        self.assertEqual(r["reasons"], [])

    def test_only_idle_pings_count(self):
        tests = [idle_ping("ue1", 1.0),
                 idle_ping("ue1", 40.0, phase="concurrent"),
                 idle_ping("ue1", 40.0, kind="iperf3")]
        r = campaign.evaluate_idle_ping(tests, 5.0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["idle_median_ms"], {"ue1": 1.0})

    def test_no_idle_pings_at_all_fails_when_ues_are_expected(self):
        r = campaign.evaluate_idle_ping([], 5.0, expected_ues=["ue1", "ue2"])
        self.assertFalse(r["ok"])
        self.assertEqual(r["reasons"], ["idle_ping_no_replies:ue1,ue2"])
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

    def test_non_finite_threshold_is_refused(self):
        # float() accepts these; nan compares False with everything and would
        # silently disable the check, inf would never trigger it.
        for value in ("nan", "NaN", "inf", "-inf", "Infinity"):
            with self.subTest(value=value), mock.patch("sys.stderr"):
                with self.assertRaises(SystemExit):
                    self.parse("--max-idle-ping-ms", value)

    def test_zero_still_disables(self):
        self.assertEqual(self.parse("--max-idle-ping-ms", "0").max_idle_ping_ms, 0.0)

    def test_threshold_is_part_of_the_protocol(self):
        self.assertEqual(campaign.PROTOCOL["max_idle_ping_ms"], 5.0)


class FakeRound:
    def __init__(self, tests, threshold, ues=("ue1",)):
        self.manifest = {"tests": tests, "checks": {}, "validity": {"valid": None, "reasons": []}}
        self.args = mock.Mock(max_idle_ping_ms=threshold)
        self.specs = [mock.Mock(ues=[mock.Mock(name=u) for u in ues])]
        for ue, name in zip(self.specs[0].ues, ues):
            ue.name = name   # Mock(name=...) names the mock, not the attribute
        self.logged = []

    def save_manifest(self):
        pass

    def log(self, msg):
        self.logged.append(msg)

    def invalidate(self, reason):
        if reason not in self.manifest["validity"]["reasons"]:
            self.manifest["validity"]["reasons"].append(reason)


class CheckHostDegradedTest(unittest.TestCase):

    def test_degraded_round_stops_with_the_reason(self):
        rnd = FakeRound([idle_ping("ue1", 9.3)], 5.0)
        with self.assertRaises(campaign.RoundInvalid) as ctx:
            campaign.check_host_degraded(rnd)
        self.assertEqual(str(ctx.exception), "host_degraded")
        self.assertFalse(rnd.manifest["checks"]["host_degraded"]["ok"])

    def test_good_round_records_the_check(self):
        rnd = FakeRound([idle_ping("ue1", 1.1)], 5.0)
        campaign.check_host_degraded(rnd)
        self.assertTrue(rnd.manifest["checks"]["host_degraded"]["ok"])

    def test_no_replies_stops_the_round(self):
        rnd = FakeRound([idle_ping("ue1", None)], 5.0)
        with self.assertRaises(campaign.RoundInvalid) as ctx:
            campaign.check_host_degraded(rnd)
        self.assertEqual(ctx.exception.reasons, ["idle_ping_no_replies:ue1"])


class CheckAfterIdleTest(unittest.TestCase):
    """Item 1 of the review: host state is judged and recorded BEFORE radio."""

    def radio_fails(self, rnd, lost="ue1"):
        def fake_check_radio(r, after):
            # The host_degraded record must already be in the manifest here.
            self.seen_before_radio = "host_degraded" in r.manifest["checks"]
            r.manifest["checks"]["radio"] = {"ok": False, "events": {lost: {"detected_after": after}}}
            raise campaign.RoundInvalid(f"radio_link_failure:{lost}")
        return mock.patch.object(campaign, "check_radio", side_effect=fake_check_radio)

    def run_and_record(self, rnd):
        try:
            campaign.check_after_idle(rnd)
        except campaign.RoundInvalid as e:
            campaign.record_invalid(rnd, e)
        return rnd.manifest["validity"]["reasons"]

    def test_degraded_vm_that_also_lost_the_radio_keeps_both_reasons(self):
        rnd = FakeRound([idle_ping("ue1", 9.3)], 5.0)
        with self.radio_fails(rnd):
            reasons = self.run_and_record(rnd)
        self.assertTrue(self.seen_before_radio)
        self.assertFalse(rnd.manifest["checks"]["host_degraded"]["ok"])
        self.assertEqual(reasons, ["host_degraded", "radio_link_failure:ue1"])

    def test_radio_failure_alone_still_records_the_host_check(self):
        rnd = FakeRound([idle_ping("ue1", 1.1)], 5.0)
        with self.radio_fails(rnd):
            reasons = self.run_and_record(rnd)
        self.assertTrue(self.seen_before_radio)
        self.assertTrue(rnd.manifest["checks"]["host_degraded"]["ok"])
        self.assertEqual(reasons, ["radio_link_failure:ue1"])

    def test_no_replies_of_another_ue_and_rlf_keep_their_order(self):
        rnd = FakeRound([idle_ping("ue1", 1.0), idle_ping("ue2", None)], 5.0, ues=("ue1", "ue2"))
        with self.radio_fails(rnd, lost="ue1"):
            reasons = self.run_and_record(rnd)
        self.assertEqual(reasons, ["idle_ping_no_replies:ue2", "radio_link_failure:ue1"])

    def test_silence_of_a_ue_that_lost_the_radio_is_not_a_second_cause(self):
        # The lost cell explains the missing replies: radio_link_failure is the
        # cause, but the record still shows the UE was not verified.
        rnd = FakeRound([idle_ping("ue1", None)], 5.0)
        with self.radio_fails(rnd, lost="ue1"):
            reasons = self.run_and_record(rnd)
        self.assertEqual(reasons, ["radio_link_failure:ue1"])
        record = rnd.manifest["checks"]["host_degraded"]
        self.assertFalse(record["ok"])
        self.assertEqual(record["no_replies"], ["ue1"])
        self.assertEqual(record["no_replies_after_radio_loss"], ["ue1"])

    def test_degraded_vm_whose_ue_lost_the_radio(self):
        rnd = FakeRound([idle_ping("ue1", None), idle_ping("ue2", 9.3)], 5.0, ues=("ue1", "ue2"))
        with self.radio_fails(rnd, lost="ue1"):
            reasons = self.run_and_record(rnd)
        self.assertEqual(reasons, ["host_degraded", "radio_link_failure:ue1"])

    def test_degraded_vm_with_good_radio(self):
        rnd = FakeRound([idle_ping("ue1", 9.3)], 5.0)
        with mock.patch.object(campaign, "check_radio") as radio:
            reasons = self.run_and_record(rnd)
        radio.assert_called_once_with(rnd, "idle")
        self.assertEqual(reasons, ["host_degraded"])

    def test_all_good(self):
        rnd = FakeRound([idle_ping("ue1", 1.1)], 5.0)
        with mock.patch.object(campaign, "check_radio"):
            self.assertEqual(self.run_and_record(rnd), [])
        self.assertTrue(rnd.manifest["checks"]["host_degraded"]["ok"])

    def test_main_uses_check_after_idle(self):
        # Guards the call order in main(): no separate radio check before it.
        import inspect
        src = inspect.getsource(campaign.main)
        self.assertIn("check_after_idle(rnd)", src)
        self.assertNotIn('check_radio(rnd, "idle")', src)
        self.assertIn("record_invalid(rnd, e)", src)


class RoundInvalidTest(unittest.TestCase):
    def test_single_reason_keeps_its_string(self):
        self.assertEqual(str(campaign.RoundInvalid("host_degraded")), "host_degraded")
        self.assertEqual(campaign.RoundInvalid("a", "b").reasons, ["a", "b"])

    def test_needs_a_reason(self):
        # With no reason record_invalid would record nothing and the round
        # would end VALID.
        with self.assertRaises(ValueError):
            campaign.RoundInvalid()


if __name__ == "__main__":
    unittest.main()
