"""Unit tests for scripts/a2/summarize_prelim.py (no environment needed)."""

import csv
import importlib.util
import json
import shutil
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "summarize_prelim", REPO_ROOT / "scripts" / "a2" / "summarize_prelim.py")
sp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sp)

FIELDS = ["cycle", "started_at", "status", "t_reg_ms", "t_pdu_ms", "t_total_ms", "tun_ip",
          "auth_resyncs", "nas_timers_expired", "rlf", "wall_s", "log"]


class A12Test(unittest.TestCase):
    def test_known_values(self):
        self.assertEqual(sp.a12([3, 4], [1, 2]), 1.0)
        self.assertEqual(sp.a12([1, 2], [3, 4]), 0.0)
        self.assertEqual(sp.a12([1, 2], [1, 2]), 0.5)
        self.assertAlmostEqual(sp.a12([1, 3], [2]), 0.5)
        self.assertIsNone(sp.a12([], [1]))

    def test_percentile_linear(self):
        self.assertAlmostEqual(sp.percentile([2, 4, 4, 4, 5, 5, 7, 9], 0.95), 8.3)
        self.assertIsNone(sp.percentile([], 0.5))


class SummarizeTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)

    def make_round(self, name, status, reg, pdu=210.0, mbps=9.6, fail=()):
        d = self.dir / name
        d.mkdir()
        (d / "status").write_text(status + "\n")
        (d / "meta.txt").write_text("order=i0,storm count=200 batch_s=10 offered_reg_s=20.00\n"
                                    "boot_id=abcd1234 idle_ping_median_ms=1.1\n")
        for block, regs in reg.items():
            with open(d / f"victim_{block}.csv", "w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=FIELDS)
                w.writeheader()
                for i, t in enumerate(regs, 1):
                    st = "timeout" if (block, i) in fail else "ok"
                    w.writerow({"cycle": i, "status": st, "t_reg_ms": t, "t_pdu_ms": pdu,
                                "tun_ip": f"10.46.0.{i + 3}"})
            (d / f"amf_{block}_before.json").write_text(json.dumps(
                {sp.REG_REQ: 10.0, sp.REG_SUCC: 10.0}))
            n = 200.0 if block == "storm" else 8.0
            (d / f"amf_{block}_after.json").write_text(json.dumps(
                {sp.REG_REQ: 10.0 + n, sp.REG_SUCC: 10.0 + n}))
            (d / f"amf_{block}_before.t").write_text("100.0")
            (d / f"amf_{block}_after.t").write_text("110.0")
            (d / f"negctl_{block}.json").write_text(json.dumps(
                {"end": {"sum_received": {"bits_per_second": mbps * 1e6}}}))
            (d / f"ping_{block}.txt").write_text(
                "64 bytes time=1.0 ms\n64 bytes time=2.0 ms\n64 bytes time=3.0 ms\n"
                "3 packets transmitted, 3 received, 0% packet loss\n")

    def test_rows_and_a12(self):
        self.make_round("r001", "valid", {"i0": [20, 21, 22], "storm": [40, 50, 60]})
        self.make_round("r002", "valid", {"i0": [20, 22, 24], "storm": [30, 35, 200]})
        self.make_round("r003", "invalid:radio_link_failure:ue2_1",
                        {"i0": [20, 20, 20], "storm": [1, 1, 1]})
        rows, text = sp.summarize(self.dir)
        r1 = [r for r in rows if r["round"] == "r001" and r["block"] == "storm"][0]
        self.assertEqual(r1["t_reg_median_ms"], 50)
        self.assertAlmostEqual(r1["amf_reginit_req_s"], 20.0)
        self.assertAlmostEqual(r1["negctl_dl_mbps"], 9.6)
        self.assertEqual(r1["negctl_ping_median_ms"], 2.0)
        self.assertEqual(r1["victim_distinct_ips"], 3)
        self.assertIn("3 rounds, 2 valid", text)
        # invalid r003 (storm faster) is left out: storm > i0 in both valid rounds
        self.assertIn("t_reg median     i0     21.5 (n=2)  storm     42.5 (n=2)  A12(storm>i0) 1.00", text)

    def test_failed_cycles_are_listed_not_timed(self):
        self.make_round("r001", "valid", {"i0": [20, 21], "storm": [40, 999]},
                        fail={("storm", 2)})
        rows, text = sp.summarize(self.dir)
        st = [r for r in rows if r["block"] == "storm"][0]
        self.assertEqual((st["cycles"], st["cycles_ok"], st["cycles_failed"]), (2, 1, "2:timeout"))
        self.assertEqual(st["t_reg_max_ms"], 40.0)

    def test_missing_files_do_not_crash(self):
        d = self.dir / "r001"
        d.mkdir()
        rows, text = sp.summarize(self.dir)
        self.assertEqual(rows[0]["status"], "running")
        self.assertIsNone(rows[0]["negctl_dl_mbps"])


if __name__ == "__main__":
    unittest.main()
