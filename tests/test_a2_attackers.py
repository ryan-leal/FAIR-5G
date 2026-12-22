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
        self.assertEqual(len(atk.attacker_imsi(1)), 15)

    def test_range_never_hits_the_legitimate_ues(self):
        # slicing.py: MSIN 123456789x / 12345678xx for the topology's UEs.
        from fair5gctl.core.slicing import build_slice_specs
        legit = {u.imsi for s in build_slice_specs(8, 4) for u in s.ues}
        attackers = {atk.attacker_imsi(k) for k in range(1, atk.MAX_COUNT + 1)}
        self.assertFalse(legit & attackers)
        self.assertTrue(all(i.startswith("001019") for i in attackers))
        self.assertFalse(any(i.startswith("001019") for i in legit))

    def test_seed_script_carries_every_imsi_and_slice1(self):
        js = atk.seed_js(3)
        imsis = json.loads(re.search(r"const ops = (\[[^\]]*\])", js).group(1))
        self.assertEqual(imsis, ["001019000000001", "001019000000002", "001019000000003"])
        s1 = atk.slice1()
        self.assertIn(f'"sst": {s1.sst}', js)
        self.assertIn(f'"sd": "{s1.sd_hex}"', js)

    def test_ue_config_has_no_session_and_first_imsi(self):
        cfg = atk.ue_config("10.34.0.3")
        self.assertIn("supi: 'imsi-001019000000001'", cfg)
        self.assertIn("sessions: []", cfg)
        self.assertIn("  - 10.34.0.3", cfg)


class GeneratorPlanTest(unittest.TestCase):
    def test_count_is_split_into_disjoint_imsi_ranges(self):
        steps = atk.plan(480, 4, 12)
        self.assertEqual([(g, first, per) for g, first, per, _ in steps],
                         [(1, 1, 120), (2, 121, 120), (3, 241, 120), (4, 361, 120)])
        ranges = [set(range(first, first + per)) for _, first, per, _ in steps]
        self.assertEqual(set().union(*ranges), set(range(1, 481)))
        self.assertEqual(sum(len(r) for r in ranges), 480)

    def test_offered_rate_is_count_over_batch(self):
        # each generator: per UEs, one every tempo ms -> per/(tempo/1000) reg/s
        for count, gens, batch in ((60, 1, 12), (240, 2, 12), (480, 4, 12), (200, 1, 10)):
            steps = atk.plan(count, gens, batch)
            rate = sum(1000.0 / tempo for _, _, _, tempo in steps)
            self.assertAlmostEqual(rate, count / batch, delta=0.02 * count / batch)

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

    def test_generator_command_removes_the_default_route_and_waits_for_the_config(self):
        cmd = atk.generator_cmd(120, 100, 12)
        self.assertTrue(cmd.startswith("ip route del default"))
        self.assertIn("nr-ue -c /tmp/atk.yaml -n 120 -t 100", cmd)
        self.assertLess(cmd.index("atk.yaml ]"), cmd.index("nr-ue"))


if __name__ == "__main__":
    unittest.main()
