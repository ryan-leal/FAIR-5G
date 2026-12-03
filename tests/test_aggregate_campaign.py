"""Unit tests for scripts/aggregate_campaign.py (no environment needed).

    python3 -m unittest discover -s tests -v
"""

import csv
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "aggregate_campaign", REPO_ROOT / "scripts" / "aggregate_campaign.py")
agg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agg)


class StudentTTest(unittest.TestCase):
    # Two-sided 95% critical values from any t table.
    TABLE = {1: 12.7062, 2: 4.3027, 4: 2.7764, 8: 2.3060, 9: 2.2622, 29: 2.0452,
             30: 2.0423, 60: 2.0003, 120: 1.9799}

    def test_against_the_table(self):
        for df, expected in self.TABLE.items():
            with self.subTest(df=df):
                self.assertAlmostEqual(agg.t_quantile(0.975, df), expected, places=3)

    def test_tends_to_the_normal(self):
        self.assertAlmostEqual(agg.t_quantile(0.975, 100000), 1.95996, places=3)

    def test_symmetry_and_centre(self):
        self.assertEqual(agg.t_quantile(0.5, 7), 0.0)
        self.assertAlmostEqual(agg.t_quantile(0.025, 7), -agg.t_quantile(0.975, 7), places=9)

    def test_cdf_inverts_quantile(self):
        for df in (1, 3, 10):
            for p in (0.6, 0.9, 0.99):
                self.assertAlmostEqual(agg.t_cdf(agg.t_quantile(p, df), df), p, places=8)


class DescribeTest(unittest.TestCase):
    def test_known_sample(self):
        s = agg.describe([2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0])
        self.assertEqual(s["n"], 8)
        self.assertAlmostEqual(s["mean"], 5.0)
        self.assertAlmostEqual(s["sd"], 2.13809, places=4)          # sample sd (n-1)
        self.assertAlmostEqual(s["ci95"], 2.3646 * 2.13809 / 8 ** 0.5, places=3)
        self.assertAlmostEqual(s["cv_pct"], 100 * 2.13809 / 5, places=3)
        self.assertAlmostEqual(s["median"], 4.5)
        self.assertAlmostEqual(s["p95"], 8.3)                        # numpy linear
        self.assertEqual((s["min"], s["max"]), (2.0, 9.0))

    def test_single_value_has_no_spread(self):
        s = agg.describe([3.0])
        self.assertEqual(s["n"], 1)
        self.assertIsNone(s["sd"])
        self.assertIsNone(s["ci95"])

    def test_none_values_are_ignored(self):
        self.assertEqual(agg.describe([None, 1.0, None, 3.0])["n"], 2)
        self.assertEqual(agg.describe([None]), {"n": 0})


def manifest(rnd, valid=True, reasons=(), conformant=True, dl=96e6, ues=(("ue1", 1),)):
    tests = [{"phase": "idle", "kind": "ping", "direction": None, "slice": s, "ue": u,
              "loss_pct": 0.0, "max_consecutive_lost": 0,
              "rtt_ms": {"n": 600, "median": 1.5, "p95": 2.5, "mean": 1.6}} for u, s in ues]
    tests += [{"phase": "concurrent", "kind": "iperf3", "direction": "down", "slice": s,
               "ue": u, "ok": True, "stall": False, "received_bps": dl, "sent_bps": dl,
               "retransmits": 100, "interval_bps": {"std": 1e6}} for u, s in ues]
    return {"schema_version": 2, "round": rnd, "status": "completed",
            "git": {"commit": "abc123"}, "host": {"boot_id": "b1", "host_profile": "p"},
            "config": {"protocol_conformant": conformant, "ues_per_slice": [len(ues)],
                       "slice_specs": [{"index": 1, "ambr_down_mbps": 100, "ambr_up_mbps": 50}]},
            "phases": [{"name": "idle", "duration_s": 120, "cpu": {"busy_pct": 3.0},
                        "pressure": {"cpu_some_pct": 1.0}}],
            "checks": {"host_degraded": {"worst_median_ms": 1.5}},
            "tests": tests if valid or not reasons else tests[:1],
            "validity": {"valid": valid, "reasons": list(reasons)}}


class AggregateTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.camp = self.dir / "camp"

    def write(self, *manifests):
        for m in manifests:
            d = self.camp / m["round"]
            d.mkdir(parents=True)
            (d / "manifest.json").write_text(json.dumps(m))

    def summary_row(self, out, phase, ue, metric):
        with open(out / "summary.csv") as fh:
            for row in csv.DictReader(fh):
                if (row["phase"], row["ue"], row["metric"]) == (phase, ue, metric):
                    return row
        return None

    def test_invalid_and_nonconformant_rounds_are_not_averaged(self):
        self.write(manifest("r001", dl=96e6), manifest("r002", dl=94e6),
                   manifest("r003", valid=False, reasons=["radio_link_failure:ue1"], dl=1e6),
                   manifest("r004", conformant=False, dl=50e6))
        text = agg.aggregate(self.camp, self.camp)
        row = self.summary_row(self.camp, "concurrent", "ue1", "received_mbps")
        self.assertEqual(row["n"], "2")
        self.assertAlmostEqual(float(row["mean"]), 95.0)
        self.assertIn("4 rounds, 3 valid, 1 invalid (25.0%), 2 counted", text)
        self.assertIn("radio_link_failure 1", text)

    def test_include_nonconformant(self):
        self.write(manifest("r001", dl=96e6), manifest("r002", conformant=False, dl=94e6))
        agg.aggregate(self.camp, self.camp, include_nonconformant=True)
        self.assertEqual(self.summary_row(self.camp, "concurrent", "ue1", "received_mbps")["n"], "2")

    def test_tests_csv_keeps_every_round(self):
        self.write(manifest("r001"), manifest("r002", valid=False, reasons=["up_failed"]))
        agg.aggregate(self.camp, self.camp)
        with open(self.camp / "tests.csv") as fh:
            rows = list(csv.DictReader(fh))
        self.assertEqual({r["round"] for r in rows}, {"r001", "r002"})
        self.assertEqual({r["counted"] for r in rows if r["round"] == "r002"}, {"False"})

    def test_slice_with_two_ues_gets_a_sum_row(self):
        two = (("ue1_1", 1), ("ue1_2", 1))
        self.write(manifest("r001", dl=40e6, ues=two), manifest("r002", dl=45e6, ues=two))
        agg.aggregate(self.camp, self.camp)
        row = self.summary_row(self.camp, "concurrent", "*sum", "received_mbps")
        self.assertAlmostEqual(float(row["mean"]), 85.0)

    def test_unreadable_manifest_counts_as_invalid(self):
        self.write(manifest("r001"))
        (self.camp / "r002").mkdir()
        (self.camp / "r002" / "manifest.json").write_text("{truncated")
        text = agg.aggregate(self.camp, self.camp)
        self.assertIn("2 rounds, 1 valid, 1 invalid", text)
        self.assertIn("unreadable_manifest 1", text)

    def test_other_directories_are_ignored(self):
        self.write(manifest("r001"))
        (self.camp / "notes").mkdir()
        (self.camp / "rx01").mkdir()
        self.assertIn("1 rounds", agg.aggregate(self.camp, self.camp))

    def test_empty_campaign_fails(self):
        self.camp.mkdir()
        with self.assertRaises(SystemExit):
            agg.aggregate(self.camp, self.camp)


BASELINE2 = REPO_ROOT / "runs" / "baseline2"


@unittest.skipUnless((BASELINE2 / "r001" / "manifest.json").exists(),
                     "runs/baseline2 is local data, not in git")
class Baseline2RegressionTest(unittest.TestCase):
    """The figures reported for baseline2 (18/11) with ~/campaign_summary.py."""

    def test_slice1_downlink(self):
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out)
        text = agg.aggregate(BASELINE2, out)
        self.assertIn("10 rounds, 9 valid, 1 invalid (10.0%), 9 counted", text)
        with open(out / "summary.csv") as fh:
            row = next(r for r in csv.DictReader(fh)
                       if (r["phase"], r["direction"], r["ue"], r["metric"])
                       == ("slice1", "down", "ue1", "received_mbps"))
        self.assertEqual(row["n"], "9")
        self.assertEqual(f"{float(row['mean']):.2f}", "96.00")
        self.assertEqual(f"{float(row['ci95']):.2f}", "0.18")


if __name__ == "__main__":
    unittest.main()
