"""Offline tests for scripts/a2/attackers.py (no Docker calls)."""

import importlib.util
import json
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("attackers", REPO_ROOT / "scripts" / "a2" / "attackers.py")
atk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(atk)


class AttackerIdentityTest(unittest.TestCase):
    def test_imsi_range(self):
        self.assertEqual(atk.attacker_imsi(1), "001019000000001")
        self.assertEqual(atk.attacker_imsi(1000), "001019000001000")
        self.assertRegex(atk.attacker_imsi(atk.MAX_IMSIS), atk.UNSEED_RE)
        self.assertEqual(len(atk.attacker_imsi(1)), 15)

    def test_range_never_hits_the_legitimate_ues(self):
        # slicing.py: MSIN 123456789x / 12345678xx for the topology's UEs.
        from fair5gctl.core.slicing import build_slice_specs
        legit = {u.imsi for s in build_slice_specs(8, 4) for u in s.ues}
        attackers = {atk.attacker_imsi(k) for k in range(1, atk.MAX_IMSIS + 1)}
        self.assertFalse(legit & attackers)
        self.assertTrue(all(i.startswith("001019") for i in attackers))
        self.assertFalse(any(i.startswith("001019") for i in legit))

    def test_seed_script_carries_every_set_and_slice1(self):
        js = atk.seed_js(3)            # `start --count 3` rotates three sets of 3
        imsis = json.loads(re.search(r"const ops = (\[[^\]]*\])", js).group(1))
        self.assertEqual(imsis, [atk.attacker_imsi(k) for k in range(1, 10)])
        js1 = atk.seed_js(3, "kill9")
        self.assertEqual(len(json.loads(re.search(r"const ops = (\[[^\]]*\])", js1).group(1))), 3)
        self.assertLessEqual(3 * atk.MAX_COUNT["dereg"], atk.MAX_IMSIS)
        self.assertLessEqual(atk.MAX_COUNT["kill9"], atk.MAX_IMSIS)
        s1 = atk.slice1()
        self.assertIn(f'"sst": {s1.sst}', js)
        self.assertIn(f'"sd": "{s1.sd_hex}"', js)

    def test_ue_config_has_no_session_and_first_imsi(self):
        cfg = atk.ue_config("10.34.0.3")
        self.assertIn("supi: 'imsi-001019000000001'", cfg)
        self.assertIn("sessions: []", cfg)
        self.assertIn("  - 10.34.0.3", cfg)


class GeneratorPlanTest(unittest.TestCase):
    def test_kill9_keeps_the_2026_12_22_layout(self):
        steps = atk.plan(480, 4, 12, "kill9")
        self.assertEqual([(g, f, per) for g, f, per, _ in steps],
                         [(1, [1], 120), (2, [121], 120), (3, [241], 120), (4, [361], 120)])

    def test_dereg_sets_are_disjoint_and_seeded(self):
        steps = atk.plan(480, 3, 12)
        self.assertEqual([(g, f, per) for g, f, per, _ in steps],
                         [(1, [1, 161, 321], 160), (2, [481, 641, 801], 160),
                          (3, [961, 1121, 1281], 160)])
        ranges = [set(range(x, x + per)) for _, f, per, _ in steps for x in f]
        self.assertEqual(sum(len(r) for r in ranges), 1440)
        self.assertEqual(set().union(*ranges), set(range(1, 1441)))   # = seed --count 480
        seeded = json.loads(re.search(r"const ops = (\[[^\]]*\])", atk.seed_js(480)).group(1))
        self.assertEqual(seeded[-1], atk.attacker_imsi(1440))

    def test_offered_rate_is_count_over_batch(self):
        # each generator: per UEs, one every tempo ms -> per/(tempo/1000) reg/s
        for count, gens, batch in ((60, 1, 12), (240, 2, 12), (480, 3, 12), (200, 1, 10)):
            for teardown in atk.TEARDOWNS:
                steps = atk.plan(count, gens, batch, teardown)
                rate = sum(1000.0 / tempo for *_, tempo in steps)
                self.assertAlmostEqual(rate, count / batch, delta=0.02 * count / batch)

    def test_limits(self):
        with self.assertRaisesRegex(ValueError, "above 500"):
            atk.plan(504, 4, 12)                      # dereg needs 2 x 504 IMSIs
        atk.plan(1000, 2, 12, "kill9")
        with self.assertRaisesRegex(ValueError, "at most 512"):
            atk.plan(1000, 1, 12, "kill9")           # nr-ue: "Number of UEs is too big"
        with self.assertRaises(ValueError):
            atk.plan(60, 1, 12, "kill-9")
        with self.assertRaisesRegex(ValueError, "batch-seconds >= 4"):
            atk.plan(60, 1, 3)

    def test_uneven_split_is_refused(self):
        with self.assertRaises(ValueError):
            atk.plan(50, 4, 10)

    def test_generator_addresses(self):
        self.assertEqual(atk.generator_ip("gnb2", 1), "10.35.0.100")
        self.assertEqual(atk.generator_ip("gnb2", 4), "10.35.0.103")
        self.assertEqual(atk.generator_ip("gnb", 1), "10.34.0.150")   # the prototype's address
        # never in the UEs' range (.200 upward) of the access network
        self.assertTrue(all(int(atk.generator_ip("gnb", g).split(".")[3]) < 200
                            for g in range(1, atk.MAX_GENERATORS + 1)))

    def test_each_generator_starts_at_its_own_imsi(self):
        self.assertIn("supi: 'imsi-001019000000121'", atk.ue_config("10.35.0.2", 121))

    def test_generator_command_removes_the_default_route_then_runs_the_script(self):
        cmd = atk.generator_cmd(160, 75, 12, "dereg", [1, 161, 321])
        self.assertTrue(cmd.startswith("ip route del default"))
        self.assertTrue(cmd.endswith("exec bash /tmp/atk_gen.sh dereg 160 75 12 9000000001 9000000161 9000000321"))
        self.assertLess(cmd.index("default route left"), cmd.index("atk_gen.sh"))
        self.assertTrue(atk.generator_cmd(120, 100, 12, "kill9", [121])
                        .endswith("exec bash /tmp/atk_gen.sh kill9 120 100 12 9000000121"))
        self.assertTrue(atk.GENERATOR_SH.is_file())


if __name__ == "__main__":
    unittest.main()
