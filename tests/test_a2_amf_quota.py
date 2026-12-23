"""Offline tests of the AMF CPU quota test (2026-12-23): cgroup_cpu.py,
`attackers.py amf-quota`, the i0q/stormq blocks and their summary."""

import importlib.util
import json
import os
import shutil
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


cg = load("cgroup_cpu")
atk = load("attackers")
sp = load("summarize_prelim")

STAT = ("usage_usec {u}\nuser_usec {us}\nsystem_usec {sy}\ncore_sched.force_idle_usec 0\n"
        "nr_periods {p}\nnr_throttled {t}\nthrottled_usec {tu}\nnr_bursts 0\nburst_usec 0\n")


def stat(u, p=0, t=0, tu=0):
    return {"usage_usec": u, "user_usec": u // 2, "system_usec": u - u // 2,
            "nr_periods": p, "nr_throttled": t, "throttled_usec": tu}


class CgroupCpuTest(unittest.TestCase):
    def test_parse_cpu_stat(self):
        d = cg.parse_cpu_stat(STAT.format(u=10, us=6, sy=4, p=3, t=1, tu=500))
        self.assertEqual(d, {"usage_usec": 10, "user_usec": 6, "system_usec": 4,
                             "nr_periods": 3, "nr_throttled": 1, "throttled_usec": 500})

    def _tree(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        proc, cgfs = root / "proc", root / "cg"
        # a docker scope and a cgroup elsewhere (Containernet's mn.* containers)
        for pid, rel in ((11, "system.slice/docker-aaa.scope"), (12, "other/mn-ue")):
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / "cgroup").write_text(f"0::/{rel}\n")
            (cgfs / rel).mkdir(parents=True)
            (cgfs / rel / "cpu.stat").write_text(STAT.format(u=7 * pid, us=4, sy=3, p=0, t=0, tu=0))
            (cgfs / rel / "cpu.max").write_text("5000 100000\n" if pid == 11 else "max 100000\n")
        (proc / "13").mkdir()
        (proc / "13" / "cgroup").write_text("0::/gone\n")
        return proc, cgfs

    def test_snapshot_follows_proc_cgroup_and_skips_vanished(self):
        proc, cgfs = self._tree()
        s = cg.snapshot({"amf": ("aaa", 11), "mn.ue1": ("ccc", 12), "gone": ("bbb", 13)},
                        proc, cgfs)
        self.assertEqual(set(s["containers"]), {"amf", "mn.ue1"})
        self.assertEqual(s["containers"]["amf"]["cpu_max"], "5000 100000")
        self.assertEqual(s["containers"]["amf"]["usage_usec"], 77)
        self.assertEqual(s["containers"]["amf"]["id"], "aaa")
        self.assertEqual(s["containers"]["mn.ue1"]["usage_usec"], 84)

    def test_snapshot_that_reads_nothing_warns(self):
        import contextlib
        import io
        proc, cgfs = self._tree()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            s = cg.snapshot({"gone": ("bbb", 13)}, proc, cgfs)
        self.assertEqual(s["containers"], {})
        self.assertIn("[WARN]", err.getvalue())

    def test_diff_cpu_pct_and_throttling(self):
        a = {"t": 100.0, "containers": {"amf": stat(1_000_000, 10, 0, 0), "x": stat(5)}}
        b = {"t": 110.0, "containers": {"amf": {**stat(1_500_000, 110, 40, 2_000_000),
                                                "cpu_max": "5000 100000"},
                                        "x": stat(1), "new": stat(9)}}
        d = cg.diff(a, b)
        self.assertAlmostEqual(d["interval_s"], 10.0)
        amf = d["containers"]["amf"]
        self.assertAlmostEqual(amf["cpu_pct"], 5.0)        # 0.5 s of CPU in 10 s
        self.assertAlmostEqual(amf["throttled_pct"], 40.0)  # 40 of 100 periods
        self.assertAlmostEqual(amf["throttled_ms"], 2000.0)
        self.assertEqual(amf["cpu_max"], "5000 100000")
        self.assertNotIn("x", d["containers"])             # usage went back: recreated
        self.assertNotIn("new", d["containers"])           # not in the first snapshot

    def test_diff_skips_a_recreated_container(self):
        a = {"t": 0.0, "containers": {"amf": {**stat(10), "id": "old"}}}
        b = {"t": 1.0, "containers": {"amf": {**stat(500), "id": "new"}}}
        self.assertEqual(cg.diff(a, b)["containers"], {})

    def test_diff_without_quota_has_zero_throttling(self):
        d = cg.diff({"t": 0.0, "containers": {"amf": stat(0)}},
                    {"t": 2.0, "containers": {"amf": stat(20_000)}})
        self.assertEqual(d["containers"]["amf"]["throttled_pct"], 0.0)
        self.assertAlmostEqual(d["containers"]["amf"]["cpu_pct"], 1.0)

    def test_diff_refuses_reversed_snapshots(self):
        with self.assertRaises(ValueError):
            cg.diff({"t": 5.0, "containers": {}}, {"t": 5.0, "containers": {}})


class AmfQuotaTest(unittest.TestCase):
    def test_cap_uses_quota_and_period_on_the_amf_only(self):
        cmd, want = atk.amf_quota_cmd(5.0)
        self.assertEqual(cmd, ["docker", "update", "--cpu-period", "100000", "--cpu-quota", "5000",
                               "amf"])
        self.assertEqual(want, "5000 100000")
        self.assertEqual(atk.amf_quota_cmd(12.5, 20)[1], "2500 20000")

    def test_clear(self):
        cmd, want = atk.amf_quota_cmd(None)
        self.assertEqual(cmd, ["docker", "update", "--cpu-quota", "-1", "amf"])
        self.assertIsNone(want)

    def test_out_of_range(self):
        for pct, period in ((0.5, 100), (0, 100), (-1, 100), (401, 100), (5, 10), (5, 0),
                            (5, 2000)):
            with self.subTest(pct=pct, period=period), self.assertRaises(ValueError):
                atk.amf_quota_cmd(pct, period)

    def _run(self, argv, cpu_max, rc=0):
        import argparse
        calls = []
        old_sh, old_max = atk.sh, atk.amf_cpu_max
        atk.sh = lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, rc, "", "err")
        atk.amf_cpu_max = lambda: cpu_max
        try:
            ns = argparse.Namespace(**{"show": False, "clear": False, "pct": None, "period_ms": 100, **argv})
            return atk.cmd_amf_quota(ns), calls
        finally:
            atk.sh, atk.amf_cpu_max = old_sh, old_max

    def test_change_is_read_back(self):
        self.assertEqual(self._run({"pct": 5.0}, "5000 100000")[0], 0)
        self.assertEqual(self._run({"pct": 5.0}, "max 100000")[0], 1)     # did not take
        self.assertEqual(self._run({"clear": True}, "max 100000")[0], 0)
        self.assertEqual(self._run({"clear": True}, "5000 100000")[0], 1)
        self.assertEqual(self._run({"pct": 5.0}, "5000 100000", rc=1)[0], 1)  # docker failed


class PrelimQuotaOrderTest(unittest.TestCase):
    """The quota checks run before anything touches the testbed (stub tree)."""

    def setUp(self):
        self.tree = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tree, True)
        (self.tree / "compose-files/network-slicing").mkdir(parents=True)
        (self.tree / "compose-files/network-slicing/docker-compose.a2-gnb2.yaml").write_text("")
        fake = self.tree / "fair5g"
        fake.write_text(f"#!/bin/sh\necho called >> {self.tree}/fair5g_called\n")
        fake.chmod(0o755)
        self.env = dict(os.environ, FAIR5G_REPO=str(self.tree))
        for k in ("A2_CPU_PCTS", "A2_AMF_QUOTA_PCT", "A2_AMF_QUOTA_PERIOD_MS"):
            self.env.pop(k, None)

    def test_quota_blocks_need_a_valid_quota(self):
        for order, extra, msg in (
                ("i0,i0q", {}, "need A2_AMF_QUOTA_PCT"),
                ("storm,stormq", {"A2_AMF_QUOTA_PCT": "abc"}, "need A2_AMF_QUOTA_PCT"),
                ("i0,stormq", {"A2_AMF_QUOTA_PCT": "0.5"}, "needs >= 1000 us"),
                ("i0,stormq", {"A2_AMF_QUOTA_PCT": "401"}, "refused"),
                ("i0,i0q", {"A2_AMF_QUOTA_PCT": "5", "A2_AMF_QUOTA_PERIOD_MS": "2000"}, "1..1000 ms"),
                ("i0,i0q", {"A2_AMF_QUOTA_PCT": "5", "A2_AMF_QUOTA_PERIOD_MS": "x"}, "integer"),
                ("i0,i0qq", {"A2_AMF_QUOTA_PCT": "5"}, "unknown block")):
            with self.subTest(order=order, extra=extra):
                out = self.tree / "r"
                r = subprocess.run(["bash", str(REPO_ROOT / "scripts/a2/prelim_round.sh"), str(out),
                                    order, "240", "12"], capture_output=True, text=True,
                                   env={**self.env, **extra}, timeout=20)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(msg, r.stdout + r.stderr)
                self.assertFalse(out.exists())
                self.assertFalse((self.tree / "fair5g_called").exists())

    def test_calibration_idle_step_is_exempt_from_the_count_check(self):
        out = self.tree / "c"
        r = subprocess.run(["bash", str(REPO_ROOT / "scripts/a2/calibrate.sh"), str(out), "0 7"],
                           capture_output=True, text=True,
                           env={**self.env, "A2_GENERATORS": "2"}, timeout=20)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("count 7 is not a positive multiple", r.stdout)
        self.assertNotIn("count 0", r.stdout)
        self.assertFalse(out.exists())


class SummarizeQuotaTest(unittest.TestCase):
    FIELDS = ["cycle", "started_at", "status", "t_reg_ms", "t_pdu_ms", "t_total_ms", "tun_ip",
              "auth_resyncs", "nas_timers_expired", "rlf", "wall_s", "log"]

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def make(self, name, regs, quota="5", amf_used=None):
        import csv
        d = self.dir / name
        d.mkdir()
        (d / "status").write_text("valid\n")
        (d / "meta.txt").write_text(
            "order=i0,stormq,i0q,storm count=240 batch_s=12 offered_reg_s=20.00\n"
            f"boot_id=abcd1234 amf_quota_pct={quota} amf_quota_period_ms=100\n")
        t = 1000.0
        for block, vals in regs.items():
            with open(d / f"victim_{block}.csv", "w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=self.FIELDS)
                w.writeheader()
                for i, v in enumerate(vals, 1):
                    w.writerow({"cycle": i, "status": "ok", "t_reg_ms": v, "t_pdu_ms": 210,
                                "t_total_ms": v + 230, "tun_ip": f"10.46.0.{i}", "rlf": False,
                                "nas_timers_expired": "[]"})
            used = (amf_used or {}).get(block, 0.1)       # s of CPU in the 10 s window
            capped = block.endswith("q")
            (d / f"cg_{block}_before.json").write_text(json.dumps(
                {"t": t, "containers": {"amf": stat(0, 0, 0, 0)}}))
            (d / f"cg_{block}_after.json").write_text(json.dumps(
                {"t": t + 10, "containers": {"amf": {
                    **stat(int(used * 1e6), 100 if capped else 0, 30 if capped else 0, 0),
                    "cpu_max": "5000 100000" if capped else "max 100000"}}}))
            t += 20
        return d

    def test_quota_blocks_pairs_and_amf_cpu(self):
        regs = {"i0": [20, 21], "stormq": [90, 95], "i0q": [30, 31], "storm": [40, 45]}
        self.make("r001", regs, amf_used={"stormq": 0.5, "storm": 0.7})
        rows, text = sp.summarize(self.dir)
        self.assertEqual({r["block"] for r in rows}, {"i0", "storm", "i0q", "stormq"})
        b = {r["block"]: r for r in rows}
        self.assertAlmostEqual(b["storm"]["amf_cpu_pct"], 7.0)
        self.assertAlmostEqual(b["stormq"]["amf_cpu_pct"], 5.0)
        self.assertAlmostEqual(b["stormq"]["amf_throttled_pct"], 30.0)
        self.assertEqual(b["i0"]["amf_throttled_pct"], 0.0)
        self.assertEqual(b["stormq"]["offered_reg_s"], "20.00")
        self.assertEqual(b["i0q"]["offered_reg_s"], "0")
        self.assertEqual(b["i0q"]["amf_quota_pct"], "5")
        self.assertEqual(b["storm"]["amf_quota_pct"], "none")
        for pair in ("A12(i0q>i0) 1.00", "A12(stormq>storm) 1.00", "A12(stormq>i0q) 1.00",
                     "A12(storm>i0) 1.00"):
            self.assertIn(pair, text)
        self.assertNotIn("A12(cpu", text)
        self.assertIn("AMF CPU %", text)

    def test_rounds_with_other_quotas_do_not_pool(self):
        regs = {"i0": [20], "stormq": [90], "i0q": [30], "storm": [40]}
        self.make("r001", regs)
        self.make("r002", regs, quota="8")
        with self.assertRaises(sp.MixedRoundsError):
            sp.summarize(self.dir)

    def test_rounds_without_cgroup_files_have_no_amf_cpu(self):
        d = self.make("r001", {"i0": [20], "storm": [40]})
        for f in d.glob("cg_*"):
            f.unlink()
        rows, _ = sp.summarize(self.dir)
        self.assertTrue(all(r["amf_cpu_pct"] is None for r in rows))


if __name__ == "__main__":
    unittest.main()
