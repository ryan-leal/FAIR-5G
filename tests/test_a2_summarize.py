"""Unit tests for scripts/a2/summarize_prelim.py (no environment needed)."""

import csv
import importlib.util
import json
import math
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

    def test_failed_cycles_count_as_inf_not_dropped(self):
        # review 2026-12-22: dropping failures made heavy storms look milder
        self.make_round("r001", "valid", {"i0": [20, 21], "storm": [40, 999]},
                        fail={("storm", 2)})
        rows, text = sp.summarize(self.dir)
        st = [r for r in rows if r["block"] == "storm"][0]
        self.assertEqual((st["cycles"], st["cycles_ok"], st["cycles_failed"]), (2, 1, "2:timeout"))
        self.assertEqual(st["fail_rate"], 0.5)
        self.assertTrue(math.isinf(st["t_reg_max_ms"]))
        self.assertTrue(math.isinf(st["t_reg_p95_ms"]))
        self.assertEqual(sp.a12(st["_t"]["t_reg"], [20, 21]), 1.0)

    def test_percentile_with_inf(self):
        self.assertEqual(sp.percentile([1, 2, math.inf], 0.5), 2)
        self.assertTrue(math.isinf(sp.percentile([1, 2, math.inf], 0.95)))
        self.assertEqual(sp.percentile([1, 2, 3, math.inf], 0.0), 1)

    def test_reg_plus_pdu_and_total(self):
        # the wait that moves from t_pdu to t_reg must show in reg+pdu
        self.make_round("r001", "valid", {"i0": [20, 20], "storm": [220, 220]})
        rows, text = sp.summarize(self.dir)
        i0, st = rows
        self.assertEqual((i0["t_reg_pdu_median_ms"], st["t_reg_pdu_median_ms"]), (230.0, 430.0))
        self.assertIn("reg+pdu median", text)

    def test_empty_dereg_rc_is_a_failure(self):
        self.make_round("r001", "valid", {"i0": [20, 21], "storm": [40, 41]})
        path = self.dir / "r001" / "victim_storm.csv"
        rows = list(csv.DictReader(open(path)))
        rows[0]["dereg_rc"], rows[1]["dereg_rc"] = "", "124"
        with open(path, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=FIELDS + ["dereg_rc"])
            w.writeheader()
            w.writerows(rows)
        out, _ = sp.summarize(self.dir)
        self.assertEqual([r["victim_dereg_failed"] for r in out], [0, 2])   # i0: no column (old CSVs)

    def test_mixed_intensities_are_refused(self):
        self.make_round("r001", "valid", {"i0": [20], "storm": [40]})
        self.make_round("r002", "valid", {"i0": [20], "storm": [40]})
        (self.dir / "r002" / "meta.txt").write_text(
            "order=i0,storm count=50 batch_s=10 offered_reg_s=5.00\nboot_id=abcd1234\n")
        with self.assertRaises(sp.MixedRoundsError):
            sp.summarize(self.dir)
        rows, text = sp.summarize(self.dir, allow_mixed=True)
        self.assertIn("[WARN] valid rounds mix offered_reg_s", text)
        self.assertEqual(sp.main([str(self.dir), "--out", str(self.dir / "o")]), 2)

    def test_old_shared_gnb_rounds_do_not_pool_with_gnb2_rounds(self):
        # rounds of 2026-12-22 record no via/generators: never pooled with new ones
        self.make_round("r001", "valid", {"i0": [20], "storm": [40]})
        self.make_round("r002", "valid", {"i0": [20], "storm": [40]})
        m = self.dir / "r002" / "meta.txt"
        m.write_text(m.read_text() + "via=gnb2 generators=2 gen_cpus=1.0 amf_sack_ms=default\n")
        with self.assertRaises(sp.MixedRoundsError) as cm:
            sp.summarize(self.dir)
        self.assertIn("via", str(cm.exception))

    def test_missing_files_do_not_crash(self):
        d = self.dir / "r001"
        d.mkdir()
        rows, text = sp.summarize(self.dir)
        self.assertEqual(rows[0]["status"], "running")
        self.assertIsNone(rows[0]["negctl_dl_mbps"])


if __name__ == "__main__":
    unittest.main()


class ThreeBlockTest(unittest.TestCase):
    """Pilot of 2026-12-23: i0, storm and the CPU control in one round."""

    setUp = SummarizeTest.setUp
    make_round = SummarizeTest.make_round

    def make3(self, name, order, regs):
        self.make_round(name, "valid", regs)
        d = self.dir / name
        (d / "meta.txt").write_text(f"order={order} count=240 batch_s=12 offered_reg_s=20.00\n"
                                    "boot_id=abcd1234 idle_ping_median_ms=1.1 cpu_pcts=30,20\n")
        # vmstat -n -t 1 lines: busy = 100 - id (field 15); block times bracket them
        import datetime
        lines, t = [], 1000.0
        for block, idle in (("i0", 90), ("storm", 40), ("cpu", 45)):
            (d / f"block_{block}.t").write_text(f"{t - 5}\n{t + 15}\n")   # wider: ramp, stop
            (d / f"amf_{block}_before.t").write_text(f"{t}")          # the victim's window
            (d / f"amf_{block}_after.t").write_text(f"{t + 10}")
            for k in range(1, 10):
                ts = datetime.datetime.fromtimestamp(t + k).strftime("%Y-%m-%d %H:%M:%S")
                lines.append(f" 1  0 0 1000 100 1000 0 0 0 0 100 100 5 5 {idle} 0 0 {ts}")
            t += 20
            (d / f"docker_stats_{block}.jsonl").write_text(
                json.dumps({"Name": "amf", "CPUPerc": "10.0%"}) + "\n"
                + json.dumps({"Name": "gnb2", "CPUPerc": f"{100 - idle}%"}) + "\n")
        (d / "vmstat.txt").write_text("\n".join(lines) + "\n")

    def test_cpu_block_is_summarized_with_its_pairs(self):
        self.make3("r001", "i0,storm,cpu", {"i0": [20, 21], "storm": [40, 50], "cpu": [20, 22]})
        self.make3("r002", "storm,cpu,i0", {"i0": [20, 22], "storm": [45, 55], "cpu": [21, 23]})
        rows, text = sp.summarize(self.dir)
        self.assertEqual({r["block"] for r in rows}, {"i0", "storm", "cpu"})
        cpu = [r for r in rows if r["round"] == "r001" and r["block"] == "cpu"][0]
        self.assertAlmostEqual(cpu["vm_busy_pct"], 55.0)
        self.assertAlmostEqual(cpu["containers_cpu_pct"], 65.0)
        self.assertIn("A12(storm>i0) 1.00", text)
        self.assertIn("A12(storm>cpu) 1.00", text)
        self.assertIn("A12(cpu>i0)", text)
        self.assertIn("cpu", text.split("== ACROSS")[1])
        self.assertNotIn("[WARN] r001: the CPU control", text)   # 55 vs 60 %: within 10 points

    def test_cpu_control_that_misses_the_storm_load_warns(self):
        self.make3("r001", "i0,storm,cpu", {"i0": [20], "storm": [40], "cpu": [20]})
        vm = self.dir / "r001" / "vmstat.txt"
        lines = vm.read_text().splitlines()
        vm.write_text("\n".join(l.replace(" 45 0 0 ", " 80 0 0 ") for l in lines) + "\n")
        _, text = sp.summarize(self.dir)
        self.assertIn("[WARN] r001: the CPU control's VM busy % differs from the storm's by -40.0",
                      text)

    def test_two_block_rounds_have_no_cpu_pairs(self):
        self.make_round("r001", "valid", {"i0": [20, 21], "storm": [40, 50]})
        rows, text = sp.summarize(self.dir)
        self.assertEqual({r["block"] for r in rows}, {"i0", "storm"})
        self.assertNotIn("A12(cpu", text)

    def test_different_cpu_controls_do_not_pool(self):
        self.make3("r001", "i0,storm,cpu", {"i0": [20], "storm": [40], "cpu": [20]})
        self.make3("r002", "storm,cpu,i0", {"i0": [20], "storm": [40], "cpu": [20]})
        meta = self.dir / "r002" / "meta.txt"
        meta.write_text(meta.read_text().replace("cpu_pcts=30,20", "cpu_pcts=60,20"))
        with self.assertRaises(sp.MixedRoundsError):
            sp.summarize(self.dir)
