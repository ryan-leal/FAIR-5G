"""Offline tests of the A2 CPU control: cpu_profile.py and `attackers.py burn`."""

import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def load(name):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / "scripts" / "a2" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


cp = load("cpu_profile")
atk = load("attackers")


class CpuProfileTest(unittest.TestCase):
    def write(self, rows):
        f = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        self.addCleanup(Path(f.name).unlink)
        for name, pct in rows:
            f.write(json.dumps({"Name": name, "CPUPerc": f"{pct}%"}) + "\n")
        f.write("not json\n")
        f.close()
        return f.name

    def test_delta_per_container_and_absent_at_idle(self):
        idle = cp.samples(self.write([("amf", 1.0), ("amf", 1.0), ("gnb2", 0.5)]))
        storm = cp.samples(self.write([("amf", 12.0), ("amf", 14.0), ("gnb2", 20.5),
                                       ("a2-atk-1", 30.0), ("a2-atk-1", 32.0), ("ue", 0.2)]))
        d = cp.deltas(idle, storm)
        self.assertAlmostEqual(d["amf"], 12.0)
        self.assertAlmostEqual(d["gnb2"], 20.0)
        self.assertAlmostEqual(d["a2-atk-1"], 31.0)       # absent at idle: 0 there
        self.assertEqual(cp.burners(d), [31.0, 20.0, 12.0])  # ue 0.2 % dropped

    def test_large_deltas_are_split_and_many_are_merged(self):
        self.assertEqual(cp.burners({"x": 150.0}), [100.0, 50.0])
        many = {f"c{i}": 30.0 for i in range(12)}
        b = cp.burners(many, max_burners=8)
        self.assertEqual(len(b), 8)
        self.assertAlmostEqual(sum(b), 360.0)              # nothing dropped

    def test_shares_below_10_pct_are_pooled_and_the_total_kept(self):
        # CFS: a burner cannot run below 1 ms per 10 ms (review 2026-12-23)
        b = cp.burners({"a": 31, "b": 20, "c": 12, "x": 8, "y": 5, "z": 4})
        self.assertEqual(b, [31, 20, 17, 12])
        self.assertAlmostEqual(sum(b), 80)
        self.assertEqual(cp.burners({"a": 31, "x": 3}), [34])
        self.assertTrue(all(v >= 10 for v in b))

    def test_cli_prints_pcts(self):
        idle = self.write([("amf", 1.0)])
        storm = self.write([("amf", 11.0), ("gnb2", 20.0)])
        out = subprocess.run(["python3", str(REPO_ROOT / "scripts/a2/cpu_profile.py"), idle, storm],
                             capture_output=True, text=True, check=True).stdout
        self.assertIn("pcts=20,10", out)


class BurnTest(unittest.TestCase):
    def test_parse_pcts(self):
        self.assertEqual(atk.parse_pcts("30,12.5"), [30.0, 12.5])
        for bad in ("", "0", "5", "9.9", "101", "a,b", ",".join(["10"] * 9)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                atk.parse_pcts(bad)

    def test_burner_is_capped_in_10ms_slices_without_network(self):
        cmd = atk.burn_create_cmd(2, 30.0)
        self.assertIn("a2-cpu-2", cmd)
        self.assertEqual(cmd[cmd.index("--cpu-period") + 1], "10000")
        self.assertEqual(cmd[cmd.index("--cpu-quota") + 1], "3000")
        self.assertEqual(cmd[cmd.index("--network") + 1], "none")
        cmd = atk.burn_create_cmd(1, 12.5)
        self.assertEqual(cmd[cmd.index("--cpu-quota") + 1], "1250")


class PrelimOrderTest(unittest.TestCase):
    """The order check runs before anything touches the testbed. FAIR5G_REPO
    points at a stub tree (the compose file common.sh looks for, and a
    `fair5g` that only records being called), so a regression cannot reach
    the live testbed (review 2026-12-23)."""

    def setUp(self):
        import os
        import shutil
        self.tree = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tree, True)
        (self.tree / "compose-files/network-slicing").mkdir(parents=True)
        (self.tree / "compose-files/network-slicing/docker-compose.a2-gnb2.yaml").write_text("")
        fake = self.tree / "fair5g"
        fake.write_text(f"#!/bin/sh\necho called >> {self.tree}/fair5g_called\n")
        fake.chmod(0o755)
        self.env = dict(os.environ, FAIR5G_REPO=str(self.tree))
        self.env.pop("A2_CPU_PCTS", None)

    def test_bad_orders_are_refused_before_anything_runs(self):
        for order, msg in (("i0,i0", "twice"), ("i0,dos", "unknown block"), ("storm", "at least two"),
                           ("i0,storm,cpu", "needs A2_CPU_PCTS")):
            with self.subTest(order=order):
                out = self.tree / "r"
                r = subprocess.run(["bash", str(REPO_ROOT / "scripts/a2/prelim_round.sh"), str(out),
                                    order, "240", "12"], capture_output=True, text=True,
                                   env=self.env, timeout=20)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(msg, r.stdout + r.stderr)
                self.assertFalse(out.exists())
                self.assertFalse((self.tree / "fair5g_called").exists())


if __name__ == "__main__":
    unittest.main()
