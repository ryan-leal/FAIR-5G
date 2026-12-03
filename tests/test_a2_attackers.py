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


if __name__ == "__main__":
    unittest.main()
