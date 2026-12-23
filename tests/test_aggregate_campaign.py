"""Unit tests for scripts/aggregate_campaign.py (no environment needed).

    python3 -m unittest discover -s tests -v
"""

import csv
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr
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


def manifest(rnd, valid=True, reasons=(), conformant=True, dl=96e6, ues=(("ue1", 1),),
             ambr=(100, 50), status="completed", schema=2, commit="abc123", dirty=False,
             boot_id="b1", host_profile="p", config=None):
    tests = [{"phase": "idle", "kind": "ping", "direction": None, "slice": s, "ue": u,
              "loss_pct": 0.0, "max_consecutive_lost": 0,
              "rtt_ms": {"n": 600, "median": 1.5, "p95": 2.5, "mean": 1.6}} for u, s in ues]
    tests += [{"phase": "concurrent", "kind": "iperf3", "direction": "down", "slice": s,
               "ue": u, "ok": True, "stall": False, "received_bps": dl, "sent_bps": dl,
               "retransmits": 100, "interval_bps": {"std": 1e6}} for u, s in ues]
    cfg = {"protocol_conformant": conformant, "slices": 1, "ues_per_slice": [len(ues)],
           "slice_specs": [{"index": 1, "ambr_down_mbps": ambr[0], "ambr_up_mbps": ambr[1]}],
           "ovs_meters": False, "settle_s": 60, "idle_s": 120, "iperf_duration_s": 30,
           "iperf_omit_s": 2, "iperf_protocol": "tcp", "ping_interval_s": 0.2,
           "max_idle_ping_ms": 5.0, "gap_s": 5, "stall_min_zero_intervals": 3}
    cfg.update(config or {})
    return {"schema_version": schema, "round": rnd, "status": status,
            "git": {"commit": commit, "dirty": dirty},
            "host": {"boot_id": boot_id, "host_profile": host_profile},
            "config": cfg,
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

    def summary_rows(self, out, phase, ue, metric):
        with open(out / "summary.csv") as fh:
            return [row for row in csv.DictReader(fh)
                    if (row["phase"], row["ue"], row["metric"]) == (phase, ue, metric)]

    def summary_row(self, out, phase, ue, metric):
        rows = self.summary_rows(out, phase, ue, metric)
        return rows[0] if rows else None

    def rounds_csv(self, out):
        with open(out / "rounds.csv") as fh:
            return {r["round"]: r for r in csv.DictReader(fh)}

    def test_invalid_and_nonconformant_rounds_are_not_averaged(self):
        self.write(manifest("r001", dl=96e6), manifest("r002", dl=94e6),
                   manifest("r003", valid=False, reasons=["radio_link_failure:ue1"], dl=1e6),
                   manifest("r004", conformant=False, dl=50e6))
        text = agg.aggregate(self.camp, self.camp)
        row = self.summary_row(self.camp, "concurrent", "ue1", "received_mbps")
        self.assertEqual(row["n"], "2")
        self.assertAlmostEqual(float(row["mean"]), 95.0)
        # r004 is off-protocol: listed apart, not in the invalid rate.
        self.assertIn("4 rounds; 3 complete and conformant: 2 valid, 1 invalid (33.3%); "
                      "2 counted", text)
        self.assertIn("not in the rate, nonconformant: 1 (r004)", text)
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

    def test_unreadable_manifest_is_listed(self):
        self.write(manifest("r001"))
        (self.camp / "r002").mkdir()
        (self.camp / "r002" / "manifest.json").write_text("{truncated")
        text = agg.aggregate(self.camp, self.camp)
        self.assertIn("2 rounds; 1 complete and conformant: 1 valid, 0 invalid", text)
        self.assertIn("not in the rate, unreadable: 1 (r002)", text)
        self.assertEqual(self.rounds_csv(self.camp)["r002"]["class"], "unreadable")

    def test_other_directories_are_ignored(self):
        self.write(manifest("r001"))
        (self.camp / "notes").mkdir()
        (self.camp / "rx01").mkdir()
        self.assertIn("1 rounds", agg.aggregate(self.camp, self.camp))

    # ── item 5: round directories

    def test_only_round_directories_count(self):
        # r001_bak / r003.old are copies: counting them would count r001 twice.
        self.write(manifest("r001", dl=96e6), manifest("r002", dl=94e6))
        for name in ("r001_bak", "r003.old", "r01", "R004", "r005x"):
            d = self.camp / name
            d.mkdir()
            (d / "manifest.json").write_text(json.dumps(manifest(name, dl=10e6)))
        (self.camp / "r006").write_text("a file, not a directory")
        text = agg.aggregate(self.camp, self.camp)
        self.assertIn("2 rounds;", text)
        row = self.summary_row(self.camp, "concurrent", "ue1", "received_mbps")
        self.assertEqual((row["n"], float(row["mean"])), ("2", 95.0))

    def test_numeric_order(self):
        self.write(manifest("r1000"), manifest("r999"), manifest("r010"), manifest("r002"))
        self.assertEqual([p.name for p in agg.round_dirs(self.camp)],
                         ["r002", "r010", "r999", "r1000"])

    def test_tmp_only_or_non_object_manifest_is_unreadable(self):
        self.write(manifest("r001"))
        (self.camp / "r002").mkdir()
        (self.camp / "r002" / "manifest.json.tmp").write_text(json.dumps(manifest("r002")))
        (self.camp / "r003").mkdir()
        (self.camp / "r003" / "manifest.json").write_text("[1, 2, 3]")
        (self.camp / "r004").mkdir()
        (self.camp / "r004" / "manifest.json").write_text('"just a string"')
        (self.camp / "r005").mkdir()
        (self.camp / "r005" / "manifest.json").write_text('{"validity": [], "status": "completed"}')
        text = agg.aggregate(self.camp, self.camp)
        rows = self.rounds_csv(self.camp)
        self.assertEqual({r: rows[r]["class"] for r in rows},
                         {"r001": "eligible", "r002": "unreadable", "r003": "unreadable",
                          "r004": "unreadable", "r005": "unreadable"})
        self.assertIn("only_manifest.json.tmp", rows["r002"]["reasons"])
        self.assertIn("not_an_object", rows["r003"]["reasons"])
        self.assertIn("malformed:validity", rows["r005"]["reasons"])
        self.assertIn("not in the rate, unreadable: 4", text)

    # ── item 6: invalid rate and main cause

    def test_invalid_rate_counts_only_complete_conformant_rounds(self):
        self.write(manifest("r001"), manifest("r002"),
                   manifest("r003", valid=False, reasons=["radio_link_failure:ue1"]),
                   manifest("r004", valid=False, reasons=["interrupted"], status="interrupted"),
                   manifest("r005", valid=False, reasons=["runner_error"], status="error"),
                   manifest("r006", valid=None, status="running"),
                   manifest("r007", conformant=False, valid=False, reasons=["up_failed"]))
        text = agg.aggregate(self.camp, self.camp)
        self.assertIn("7 rounds; 3 complete and conformant: 2 valid, 1 invalid (33.3%); "
                      "2 counted", text)
        for line in ("nonconformant: 1 (r007)", "interrupted: 1 (r004)",
                     "runner_error: 1 (r005)", "running: 1 (r006)"):
            self.assertIn(f"not in the rate, {line}", text)

    def test_main_cause_precedence(self):
        cases = {
            ("iperf_error:slice1/down/ue1", "radio_link_failure:ue1"): "radio_link_failure",
            ("radio_link_failure:ue1", "host_degraded"): "host_degraded",
            ("radio_link_failure:ue1", "idle_ping_no_replies:ue2"): "idle_ping_no_replies",
            ("idle_ping_no_replies:ue1", "host_degraded"): "host_degraded",
            ("iperf_error:a", "stall:b"): "iperf_error",
            (): None,
        }
        for reasons, expected in cases.items():
            with self.subTest(reasons=reasons):
                self.assertEqual(agg.main_cause(list(reasons)), expected)

    def test_main_cause_in_csv_and_text(self):
        self.write(manifest("r001"),
                   manifest("r002", valid=False,
                            reasons=["iperf_error:slice1/down/ue1", "radio_link_failure:ue1"]))
        text = agg.aggregate(self.camp, self.camp)
        rows = self.rounds_csv(self.camp)
        self.assertEqual(rows["r002"]["main_cause"], "radio_link_failure")
        self.assertEqual(rows["r001"]["main_cause"], "")
        self.assertIn("rounds per main cause: radio_link_failure 1", text)

    # ── item 4: configurations

    def test_mixed_topologies_are_refused(self):
        two = (("ue1_1", 1), ("ue1_2", 1))
        self.write(manifest("r001", dl=96e6), manifest("r002", dl=48e6, ues=two),
                   manifest("r003", dl=48e6, ues=two))
        with self.assertRaises(agg.MixedConfigError) as ctx:
            agg.aggregate(self.camp, self.camp)
        msg = str(ctx.exception)
        self.assertIn("2 different configurations", msg)
        self.assertIn("2 eligible rounds: slices=1 ues_per_slice=2", msg)
        self.assertIn("1 eligible rounds: slices=1 ues_per_slice=1", msg)
        self.assertFalse((self.camp / "summary.csv").exists())

    def test_main_exits_2_on_mixed_configs(self):
        self.write(manifest("r001"), manifest("r002", ambr=(10, 10)))
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(agg.main([str(self.camp), "--quiet"]), 2)
        self.assertIn("--split-by-config", err.getvalue())

    def test_each_part_of_the_config_counts(self):
        variants = {"ambr": dict(ambr=(10, 10)),
                    "meters": dict(config={"ovs_meters": True}, conformant=False),
                    "protocol": dict(config={"iperf_duration_s": 10}, conformant=False),
                    "threshold": dict(config={"max_idle_ping_ms": None}),
                    "slices": dict(config={"slices": 2})}
        for name, kw in variants.items():
            with self.subTest(name):
                shutil.rmtree(self.camp, ignore_errors=True)
                self.write(manifest("r001"), manifest("r002", **kw))
                with self.assertRaises(agg.MixedConfigError):
                    agg.aggregate(self.camp, self.camp, include_nonconformant=True)

    def test_same_value_written_as_int_or_float_is_one_config(self):
        self.write(manifest("r001"), manifest("r002", config={"max_idle_ping_ms": 5}))
        agg.aggregate(self.camp, self.camp)

    def test_invalid_round_of_another_config_is_refused_too(self):
        # It would distort the invalid rate of the campaign.
        self.write(manifest("r001"),
                   manifest("r002", ambr=(10, 10), valid=False, reasons=["up_failed"]))
        with self.assertRaises(agg.MixedConfigError):
            agg.aggregate(self.camp, self.camp)

    def test_nonconformant_round_of_another_config_is_only_listed(self):
        self.write(manifest("r001"), manifest("r002", conformant=False, ambr=(10, 10)))
        text = agg.aggregate(self.camp, self.camp)
        self.assertIn("s1:10/10", text)
        self.assertIn("s1:100/50", text)

    def test_split_by_config(self):
        two = (("ue1", 1), ("ue1_2", 1))
        self.write(manifest("r001", dl=96e6), manifest("r002", dl=94e6),
                   manifest("r003", dl=48e6, ues=two), manifest("r004", dl=50e6, ues=two))
        text = agg.aggregate(self.camp, self.camp, split_by_config=True)
        rows = self.summary_rows(self.camp, "concurrent", "ue1", "received_mbps")
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(float(r["mean"]) for r in rows), [49.0, 95.0])
        self.assertEqual(len({r["config_id"] for r in rows}), 2)
        self.assertEqual(sum("ues_per_slice=" in line for line in text.splitlines()), 2)

    # ── item 7: mixing warnings

    def test_warnings_for_mixed_provenance(self):
        self.write(manifest("r001"),
                   manifest("r002", schema=1, commit="def456", host_profile="q",
                            boot_id="b2", dirty=True))
        text = agg.aggregate(self.camp, self.camp)
        for field in ("schema_version", "commit", "host_profile", "boot_id"):
            self.assertIn(f"[WARN] counted rounds mix 2 values of {field}", text)
        self.assertIn("[WARN] counted rounds ran on a dirty tree (dirty=True): r002", text)
        row = self.summary_row(self.camp, "concurrent", "ue1", "received_mbps")
        self.assertEqual(row["boot_ids"], "b1;b2")
        self.assertEqual(row["host_profiles"], "p;q")

    def test_no_warnings_when_uniform(self):
        self.write(manifest("r001"), manifest("r002"))
        text = agg.aggregate(self.camp, self.camp)
        self.assertNotIn("[WARN]", text)
        row = self.summary_row(self.camp, "concurrent", "ue1", "received_mbps")
        self.assertNotIn("boot_ids", row)
        self.assertNotIn("host_profiles", row)

    def test_warnings_ignore_rounds_that_do_not_count(self):
        self.write(manifest("r001"), manifest("r002", valid=False, reasons=["up_failed"],
                                              commit="zzz", boot_id="b9"))
        self.assertNotIn("[WARN]", agg.aggregate(self.camp, self.camp))

    # ── item 8: missing values

    def test_n_missing(self):
        m2 = manifest("r002")
        m2["tests"] = [t for t in m2["tests"] if t["kind"] != "iperf3"]   # test absent
        m3 = manifest("r003")
        for t in m3["tests"]:
            if t["kind"] == "iperf3":
                t["received_bps"] = None                                   # value absent
        self.write(manifest("r001"), m2, m3)
        text = agg.aggregate(self.camp, self.camp)
        row = self.summary_row(self.camp, "concurrent", "ue1", "received_mbps")
        self.assertEqual((row["n"], row["n_missing"]), ("1", "2"))
        idle = self.summary_row(self.camp, "idle", "ue1", "rtt_median_ms")
        self.assertEqual((idle["n"], idle["n_missing"]), ("3", "0"))
        self.assertIn(" miss ", text)

    def test_partial_slice_sum_is_missing_not_smaller(self):
        two = (("ue1_1", 1), ("ue1_2", 1))
        m2 = manifest("r002", dl=45e6, ues=two)
        m2["tests"][-1]["received_bps"] = None
        self.write(manifest("r001", dl=40e6, ues=two), m2)
        agg.aggregate(self.camp, self.camp)
        row = self.summary_row(self.camp, "concurrent", "*sum", "received_mbps")
        self.assertEqual((row["n"], row["n_missing"]), ("1", "1"))
        self.assertAlmostEqual(float(row["mean"]), 80.0)

    # ── second review

    def test_schema1_rounds_from_two_kernels_warn(self):
        # baseline1 (degraded boot, -138) + baseline2 (fresh, -149) used to
        # average as 79 +- 9 Mbps with no warning: no boot id in schema 1.
        a = manifest("r001", schema=1, boot_id=None, host_profile=None)
        b = manifest("r002", schema=1, boot_id=None, host_profile=None, dl=60e6)
        a["host"]["kernel"], b["host"]["kernel"] = "6.8.0-149-generic", "6.8.0-138-generic"
        self.write(a, b)
        # Refused by default since 2026-12-22 (question 17), a [WARN] on request.
        text = agg.aggregate(self.camp, self.camp, allow_mixed_hosts=True)
        self.assertIn("[WARN] counted rounds mix 2 values of kernel", text)
        self.assertIn("[WARN] 2 counted rounds have no host state", text)

    # ── pending items from the review of #45 (2026-12-22)

    def _two_kernel_schema1(self, **kw):
        a = manifest("r001", schema=1, boot_id=None, host_profile=None, **kw)
        b = manifest("r002", schema=1, boot_id=None, host_profile=None, dl=60e6)
        a["host"]["kernel"], b["host"]["kernel"] = "6.8.0-149-generic", "6.8.0-138-generic"
        return a, b

    def test_schema1_rounds_from_two_kernels_are_refused(self):
        self.write(*self._two_kernel_schema1())
        with self.assertRaises(agg.MixedHostError) as cm:
            agg.aggregate(self.camp, self.camp)
        self.assertIn("2 guest kernels", str(cm.exception))
        self.assertFalse((self.camp / "summary.csv").exists())

    def test_main_exits_2_on_mixed_hosts(self):
        self.write(*self._two_kernel_schema1())
        err = io.StringIO()
        with redirect_stderr(err):
            rc = agg.main([str(self.camp), "--quiet"])
        self.assertEqual(rc, 2)
        self.assertIn("--allow-mixed-hosts", err.getvalue())
        with redirect_stderr(io.StringIO()):
            self.assertEqual(agg.main([str(self.camp), "--quiet", "--allow-mixed-hosts"]), 0)

    def test_one_round_without_host_state_and_two_kernels_is_refused(self):
        # A schema-3 round whose boot id could not be read, next to another kernel
        # (schema 1 and 3 never share a configuration: max_idle_ping_ms differs).
        a = manifest("r001", schema=3, boot_id="b1")
        b = manifest("r002", schema=3, boot_id=None)
        a["host"]["kernel"], b["host"]["kernel"] = "6.8.0-149-generic", "6.8.0-138-generic"
        self.write(a, b)
        with self.assertRaises(agg.MixedHostError):
            agg.aggregate(self.camp, self.camp)

    def test_schema1_rounds_of_one_kernel_and_rounds_with_state_are_not_refused(self):
        a, b = self._two_kernel_schema1()
        b["host"]["kernel"] = a["host"]["kernel"]
        self.write(a, b)
        agg.aggregate(self.camp, self.camp)                     # one kernel: no error
        c = manifest("r003", boot_id="b1")
        d = manifest("r004", boot_id="b2")
        c["host"]["kernel"], d["host"]["kernel"] = "6.8.0-149-generic", "6.8.0-138-generic"
        other = self.dir / "other"
        for m in (c, d):
            (other / m["round"]).mkdir(parents=True)
            (other / m["round"] / "manifest.json").write_text(json.dumps(m))
        text = agg.aggregate(other, other)                      # host state: only a WARN
        self.assertIn("[WARN] counted rounds mix 2 values of kernel", text)

    def _write_dir(self, name, *ms):
        d = self.dir / name
        for m in ms:
            (d / m["round"]).mkdir(parents=True)
            (d / m["round"] / "manifest.json").write_text(json.dumps(m))
        return d

    def test_split_by_config_judges_the_refusal_per_configuration(self):
        # baseline1 (schema 1, -138) + check45 (schema 2, -149): two configs, one kernel each.
        a = manifest("r001", schema=1, boot_id=None, host_profile=None,
                     config={"max_idle_ping_ms": None})
        b = manifest("r002", schema=2)
        a["host"]["kernel"], b["host"]["kernel"] = "6.8.0-138-generic", "6.8.0-149-generic"
        d = self._write_dir("split", a, b)
        text = agg.aggregate(d, d, split_by_config=True)
        self.assertNotIn("kernel", "".join(l for l in text.splitlines() if l.startswith("[WARN]")))
        # but a mix INSIDE one configuration is still refused with --split-by-config
        c = manifest("r003", schema=1, boot_id=None, host_profile=None,
                     config={"max_idle_ping_ms": None})
        c["host"]["kernel"] = "6.8.0-149-generic"
        d2 = self._write_dir("split2", a, b, c)
        with self.assertRaises(agg.MixedHostError) as cm:
            agg.aggregate(d2, d2, split_by_config=True)
        self.assertIn("configuration", str(cm.exception))

    def test_override_is_recorded(self):
        self.write(*self._two_kernel_schema1())
        text = agg.aggregate(self.camp, self.camp, allow_mixed_hosts=True)
        self.assertIn("[WARN] --allow-mixed-hosts overrode a refusal", text)

    def test_override_recorded_even_when_the_other_kernel_is_an_invalid_round(self):
        a, b = self._two_kernel_schema1()
        b["validity"] = {"valid": False, "reasons": ["radio_link_failure:ue1"]}
        self.write(a, b)
        text = agg.aggregate(self.camp, self.camp, allow_mixed_hosts=True)
        self.assertIn("overrode a refusal", text)
        self.assertNotIn("values of kernel", text)        # only one kernel is counted

    def test_include_nonconformant_schema1_round_triggers_the_refusal(self):
        a, b = self._two_kernel_schema1()
        b["config"]["protocol_conformant"] = False
        self.write(a, b)
        agg.aggregate(self.camp, self.camp)                # b not eligible
        with self.assertRaises(agg.MixedHostError):
            agg.aggregate(self.camp, self.camp, include_nonconformant=True)

    def test_schema1_idle_ping_comes_from_the_tests_and_warns_above_3ms(self):
        a = manifest("r001", schema=1, boot_id=None, host_profile=None)
        b = manifest("r002", schema=1, boot_id=None, host_profile=None)
        for m in (a, b):
            m["checks"] = {}
            m["host"]["kernel"] = "6.8.0-149-generic"
        a["tests"][0]["rtt_ms"]["median"] = 3.86
        a["tests"][0]["loss_pct"] = 0.5
        self.write(a, b)
        # Refused by default since 2026-12-22 (decision 20), a [WARN] on request.
        text = agg.aggregate(self.camp, self.camp, allow_high_idle_ping=True)
        rows = self.rounds_csv(self.camp)
        self.assertEqual((rows["r001"]["idle_ping_worst_median_ms"],
                          rows["r001"]["idle_ping_worst_loss_pct"],
                          rows["r001"]["idle_ping_source"]), ("3.86", "0.5", "tests"))
        self.assertEqual(rows["r002"]["idle_ping_worst_median_ms"], "1.5")
        self.assertIn("[WARN] 1 counted rounds without the host check have an idle ping median "
                      "above 3.0 ms", text)
        self.assertIn("r001 (3.86 ms)", text)

    # ── decision 20 (2026-12-22): refuse schema-1 rounds above the idle-ping limit

    def _schema1_high_idle(self, med=3.45):
        a = manifest("r001", schema=1, boot_id=None, host_profile=None)
        b = manifest("r002", schema=1, boot_id=None, host_profile=None)
        for m in (a, b):
            m["checks"] = {}
            m["host"]["kernel"] = "6.8.0-138-generic"
        a["tests"][0]["rtt_ms"]["median"] = med
        return a, b

    def test_schema1_round_above_3ms_is_refused(self):
        self.write(*self._schema1_high_idle())
        with self.assertRaises(agg.UnjudgedHostError) as cm:
            agg.aggregate(self.camp, self.camp)
        self.assertIn("r001 (3.45 ms)", str(cm.exception))
        self.assertNotIn("r002", str(cm.exception))
        self.assertFalse((self.camp / "summary.csv").exists())

    def test_schema1_round_at_the_limit_is_not_refused(self):
        self.write(*self._schema1_high_idle(med=3.0))
        text = agg.aggregate(self.camp, self.camp)
        self.assertNotIn("idle ping median above", text)

    def test_main_exits_2_on_high_idle_ping(self):
        self.write(*self._schema1_high_idle())
        err = io.StringIO()
        with redirect_stderr(err):
            rc = agg.main([str(self.camp), "--quiet"])
        self.assertEqual(rc, 2)
        self.assertIn("--allow-high-idle-ping", err.getvalue())
        with redirect_stderr(io.StringIO()):
            self.assertEqual(agg.main([str(self.camp), "--quiet", "--allow-high-idle-ping"]), 0)

    def test_high_idle_override_is_recorded(self):
        self.write(*self._schema1_high_idle())
        text = agg.aggregate(self.camp, self.camp, allow_high_idle_ping=True)
        self.assertIn("[WARN] --allow-high-idle-ping overrode a refusal: 1 counted rounds", text)
        self.assertIn("[WARN] 1 counted rounds without the host check have an idle ping", text)

    def test_high_idle_round_that_does_not_count_is_not_refused(self):
        a, b = self._schema1_high_idle()
        a["validity"] = {"valid": False, "reasons": ["radio_link_failure:ue1"]}
        self.write(a, b)
        agg.aggregate(self.camp, self.camp)

    def test_schema2_round_judged_at_5ms_above_3ms_is_refused(self):
        # decision of 2026-12-23 (G): schema 2 used 5.0 ms, which misses the
        # degraded state (3.45-3.86 ms): refused like schema 1, same flag.
        m = manifest("r001", schema=2)
        m["checks"]["host_degraded"].update(worst_median_ms=4.0, max_idle_ping_ms=5.0)
        n = manifest("r002", schema=2)
        n["checks"]["host_degraded"].update(worst_median_ms=2.0, max_idle_ping_ms=5.0)
        self.write(m, n)
        with self.assertRaises(agg.UnjudgedHostError) as cm:
            agg.aggregate(self.camp, self.camp)
        self.assertIn("1 counted rounds before schema 3 were judged with an idle-ping limit above "
                      "3.0 ms", str(cm.exception))
        self.assertIn("r001 (4.0 ms, limit 5.0)", str(cm.exception))
        self.assertNotIn("r002", str(cm.exception))
        self.assertFalse((self.camp / "summary.csv").exists())
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(agg.main([str(self.camp), "--quiet"]), 2)
        self.assertIn("--allow-high-idle-ping", err.getvalue())

    def test_schema2_override_is_recorded_once(self):
        m = manifest("r001", schema=2)
        m["checks"]["host_degraded"].update(worst_median_ms=4.0, max_idle_ping_ms=5.0)
        self.write(m)
        text = agg.aggregate(self.camp, self.camp, allow_high_idle_ping=True)
        self.assertIn("[WARN] --allow-high-idle-ping overrode a refusal: 1 counted rounds "
                      "before schema 3", text)
        # the override line records it; no second, generic loose-limit line
        self.assertNotIn("[WARN] 1 counted rounds were judged with an idle-ping limit", text)

    def test_schema2_with_the_check_off_above_3ms_is_refused(self):
        m = manifest("r001", schema=2)
        m["checks"]["host_degraded"].update(worst_median_ms=3.2, max_idle_ping_ms=0.0,
                                            enabled=False)
        self.write(m)
        with self.assertRaises(agg.UnjudgedHostError) as cm:
            agg.aggregate(self.camp, self.camp)
        self.assertIn("r001 (3.2 ms, limit off)", str(cm.exception))

    def test_schema2_at_the_limit_is_not_refused(self):
        m = manifest("r001", schema=2)
        m["checks"]["host_degraded"].update(worst_median_ms=3.0, max_idle_ping_ms=5.0)
        self.write(m)
        self.assertNotIn("overrode", agg.aggregate(self.camp, self.camp))

    def test_schema2_and_schema1_refusals_are_reported_together(self):
        a, b = self._schema1_high_idle()
        c = manifest("r003", schema=2)
        c["checks"]["host_degraded"].update(worst_median_ms=4.0, max_idle_ping_ms=5.0)
        c["host"]["kernel"] = "6.8.0-138-generic"
        self.write(a, b, c)
        with self.assertRaises(agg.UnjudgedHostError) as cm:
            agg.aggregate(self.camp, self.camp, allow_mixed_hosts=True)
        self.assertIn("r001 (3.45 ms)", str(cm.exception))
        self.assertIn("r003 (4.0 ms, limit 5.0)", str(cm.exception))

    def _loose2(self, rnd="r001", **kw):
        m = manifest(rnd, schema=2, **kw)
        m["checks"]["host_degraded"].update(worst_median_ms=4.0, max_idle_ping_ms=5.0)
        return m

    def test_schema_version_not_a_number_is_refused_not_warned(self):
        # review of G: "2" (a string) or a missing version must not slip through to [WARN]
        for sv in ("2", None):
            with self.subTest(schema_version=sv):
                m = self._loose2()
                if sv is None:
                    del m["schema_version"]
                else:
                    m["schema_version"] = sv
                d = self._write_dir(f"sv_{sv}", m)
                with self.assertRaises(agg.UnjudgedHostError):
                    agg.aggregate(d, d)

    def test_invalid_schema2_round_is_not_refused(self):
        self.write(self._loose2(valid=False, reasons=["radio_link_failure:ue1"]),
                   manifest("r002", schema=2))
        self.assertNotIn("overrode", agg.aggregate(self.camp, self.camp))

    def test_nonconformant_schema2_round_refused_only_when_included(self):
        self.write(self._loose2(conformant=False), manifest("r002", schema=2))
        self.assertNotIn("overrode", agg.aggregate(self.camp, self.camp))
        with self.assertRaises(agg.UnjudgedHostError):
            agg.aggregate(self.camp, self.camp, include_nonconformant=True)

    def test_split_by_config_tags_the_schema2_refusal(self):
        a = self._loose2("r001")
        b = manifest("r002", schema=2, ambr=(500, 50))
        d = self._write_dir("split_g", a, b)
        with self.assertRaises(agg.UnjudgedHostError) as cm:
            agg.aggregate(d, d, split_by_config=True)
        self.assertIn("(configuration ", str(cm.exception))
        text = agg.aggregate(d, d, split_by_config=True, allow_high_idle_ping=True)
        over = [l for l in text.splitlines() if "overrode a refusal" in l]
        self.assertEqual(len(over), 1)
        self.assertIn("r001 (4.0 ms, limit 5.0)", over[0])

    def test_main_returns_0_with_the_flag_for_schema2(self):
        self.write(self._loose2())
        with redirect_stderr(io.StringIO()):
            self.assertEqual(agg.main([str(self.camp), "--quiet", "--allow-high-idle-ping"]), 0)

    def test_schema3_with_a_loose_limit_only_warns(self):
        m = manifest("r001", schema=3)
        m["checks"]["host_degraded"].update(worst_median_ms=4.0, max_idle_ping_ms=5.0)
        self.write(m)
        text = agg.aggregate(self.camp, self.camp, include_nonconformant=True)
        self.assertNotIn("overrode", text)
        self.assertIn("[WARN] 1 counted rounds were judged with an idle-ping limit above 3.0 ms",
                      text)
        self.assertIn("r001 (4.0 ms, limit 5.0)", text)

    def test_disabled_host_check_with_high_idle_warns(self):
        m = manifest("r001", schema=3)
        m["checks"]["host_degraded"].update(worst_median_ms=4.0, max_idle_ping_ms=0.0,
                                            enabled=False)
        self.write(m)
        self.assertIn("r001 (4.0 ms, limit off)", agg.aggregate(self.camp, self.camp))

    def test_strict_host_check_gives_no_loose_limit_warning(self):
        m = manifest("r001", schema=3)
        m["checks"]["host_degraded"].update(worst_median_ms=2.9, max_idle_ping_ms=3.0)
        n = manifest("r002", schema=2)
        n["checks"]["host_degraded"].update(worst_median_ms=2.0, max_idle_ping_ms=5.0)
        self.write(m, n)
        self.assertNotIn("judged with an idle-ping limit", agg.aggregate(self.camp, self.camp))

    def test_null_idle_median_does_not_crash(self):
        # a UE without idle replies has median null in schema 1 (review 2026-12-22)
        a, b = self._schema1_high_idle()
        a["tests"][0]["rtt_ms"]["median"] = None
        a["tests"][0]["loss_pct"] = 100.0
        self.write(a, b)
        agg.aggregate(self.camp, self.camp)
        self.assertEqual(self.rounds_csv(self.camp)["r001"]["idle_ping_worst_loss_pct"], "100.0")
        two = manifest("r001", schema=1, boot_id=None, host_profile=None,
                       ues=(("ue1", 1), ("ue2", 2)))
        two["checks"] = {}
        two["tests"][0]["rtt_ms"]["median"] = None
        two["tests"][1]["rtt_ms"]["median"] = 3.5
        self.assertEqual(agg.idle_ping_worst(two)[0], 3.5)

    def test_mixed_hosts_flag_does_not_lift_the_high_idle_refusal(self):
        self.write(*self._schema1_high_idle())
        with self.assertRaises(agg.UnjudgedHostError):
            agg.aggregate(self.camp, self.camp, allow_mixed_hosts=True)

    def test_high_idle_flag_does_not_lift_the_mixed_host_refusal(self):
        a, b = self._two_kernel_schema1()
        self.write(a, b)
        with self.assertRaises(agg.MixedHostError):
            agg.aggregate(self.camp, self.camp, allow_high_idle_ping=True)

    def test_high_idle_refusal_is_judged_and_tagged_per_configuration(self):
        a, b = self._schema1_high_idle()
        c = manifest("r003", schema=3, config={"max_idle_ping_ms": 3.0})   # another config
        c["host"]["kernel"] = "6.8.0-138-generic"
        d = self._write_dir("split_high", a, b, c)
        with self.assertRaises(agg.UnjudgedHostError) as cm:
            agg.aggregate(d, d, split_by_config=True)
        self.assertIn("(configuration ", str(cm.exception))
        text = agg.aggregate(d, d, split_by_config=True, allow_high_idle_ping=True)
        over = [l for l in text.splitlines() if "--allow-high-idle-ping overrode" in l]
        self.assertEqual(len(over), 1)
        self.assertTrue(over[0].startswith("[WARN] config "))
        self.assertIn("r001 (3.45 ms)", over[0])
        # the clean configuration alone is not refused
        clean = self._write_dir("split_clean", manifest("r003", schema=3,
                                                       config={"max_idle_ping_ms": 3.0}))
        agg.aggregate(clean, clean, split_by_config=True)

    def test_host_check_median_is_preferred(self):
        m = manifest("r001")
        m["checks"]["host_degraded"]["worst_median_ms"] = 1.06
        self.assertEqual(agg.idle_ping_worst(m)[::2], (1.06, "host_check"))

    def test_reason_order_is_deterministic(self):
        bad = ["iperf_error:slice1/down/ue1", "radio_link_failure:ue1"]
        self.write(manifest("r001"), manifest("r002", valid=False, reasons=bad))
        text = agg.aggregate(self.camp, self.camp)
        self.assertIn("rounds per reason: iperf_error 1, radio_link_failure 1", text)

    def test_ineligible_schema1_round_does_not_trigger_the_refusal(self):
        a, b = self._two_kernel_schema1()
        b["config"]["protocol_conformant"] = False
        self.write(a, b)
        agg.aggregate(self.camp, self.camp)

    def test_idle_ping_loss_precedence(self):
        cases = {
            ("radio_link_failure:ue1", "idle_ping_loss:ue2"): "idle_ping_loss",
            ("idle_ping_loss:ue2", "idle_ping_no_replies:ue1"): "idle_ping_no_replies",
            ("idle_ping_loss:ue2", "host_degraded"): "host_degraded",
            ("iperf_error:a", "idle_ping_loss:ue1"): "idle_ping_loss",
        }
        for reasons, expected in cases.items():
            with self.subTest(reasons=reasons):
                self.assertEqual(agg.main_cause(list(reasons)), expected)

    def test_protocol_deviations_do_not_split(self):
        # Derived from the other keys and host_profile: never a configuration of its own.
        self.assertEqual(
            agg.config_id(agg.config_fingerprint(manifest("r001", config={"protocol_deviations": []}))),
            agg.config_id(agg.config_fingerprint(manifest("r002", config={"protocol_deviations": ["x"]}))))

    def test_existing_config_ids_unchanged(self):
        # The schema-3 key max_idle_ping_loss_pct must not change the ids of older rounds.
        m = manifest("r001")
        before = agg.config_id(agg.config_fingerprint(m))
        m["config"]["protocol_deviations"] = []
        self.assertEqual(agg.config_id(agg.config_fingerprint(m)), before)
        m["config"]["max_idle_ping_loss_pct"] = 5.0
        self.assertNotEqual(agg.config_id(agg.config_fingerprint(m)), before)

    def test_worst_loss_column(self):
        m = manifest("r001")
        m["checks"]["host_degraded"]["worst_loss_pct"] = 1.5
        self.write(m, manifest("r002"))
        text = agg.aggregate(self.camp, self.camp)
        rows = self.rounds_csv(self.camp)
        self.assertEqual(rows["r001"]["idle_ping_worst_loss_pct"], "1.5")
        self.assertEqual(rows["r002"]["idle_ping_worst_loss_pct"], "")
        self.assertIn("loss%", text)

    def test_unknown_config_key_splits_configurations(self):
        # A parameter the runner adds later (e.g. RLS buffer size) must not
        # be averaged across.
        self.write(manifest("r001", config={"rls_rcvbuf_bytes": 212992}),
                   manifest("r002", config={"rls_rcvbuf_bytes": 4194304}))
        with self.assertRaises(agg.MixedConfigError) as ctx:
            agg.aggregate(self.camp, self.camp)
        self.assertIn("rls_rcvbuf_bytes=4194304", str(ctx.exception))

    def test_per_ue_details_do_not_split(self):
        m2 = manifest("r002")
        m2["config"]["slice_specs"][0]["ues"] = [{"name": "ue1", "imsi": "x"}]
        m2["config"]["protocol_conformant"] = True
        self.write(manifest("r001"), m2)
        agg.aggregate(self.camp, self.camp)

    def test_duplicate_test_record_makes_the_round_unreadable(self):
        m2 = manifest("r002")
        m2["tests"].append(dict(m2["tests"][-1]))
        self.write(manifest("r001"), m2)
        agg.aggregate(self.camp, self.camp)
        rows = self.rounds_csv(self.camp)
        self.assertEqual(rows["r002"]["class"], "unreadable")
        self.assertIn("duplicate_test", rows["r002"]["reasons"])
        row = self.summary_row(self.camp, "concurrent", "ue1", "received_mbps")
        self.assertEqual((row["n"], row["n_missing"]), ("1", "0"))

    def test_slice_sum_with_a_missing_record_is_missing(self):
        three = (("ue1_1", 1), ("ue1_2", 1), ("ue1_3", 1))
        m1 = manifest("r001", dl=30e6, ues=three)
        m1["tests"] = m1["tests"][:-1]                 # one UE without a record
        self.write(m1, manifest("r002", dl=30e6, ues=three))
        agg.aggregate(self.camp, self.camp)
        row = self.summary_row(self.camp, "concurrent", "*sum", "received_mbps")
        self.assertEqual((row["n"], row["n_missing"]), ("1", "1"))
        self.assertAlmostEqual(float(row["mean"]), 90.0)

    def test_malformed_fields_do_not_crash(self):
        bad = {
            "r002": lambda m: m["tests"][0].update(ue=None),
            "r003": lambda m: m["tests"][-1].update(received_bps="96e6"),
            "r004": lambda m: m["validity"].update(reasons="radio_link_failure:ue1"),
            "r005": lambda m: m["phases"][0].update(name=None),
            "r006": lambda m: m["tests"][0]["rtt_ms"].update(median="1.5"),
        }
        ms = [manifest("r001")]
        for rnd, spoil in bad.items():
            m = manifest(rnd)
            spoil(m)
            ms.append(m)
        self.write(*ms)
        text = agg.aggregate(self.camp, self.camp)
        rows = self.rounds_csv(self.camp)
        self.assertEqual({r for r in rows if rows[r]["class"] == "unreadable"}, set(bad))
        self.assertIn("not in the rate, unreadable: 5", text)

    def test_unreadable_campaign_is_not_reported_as_a_write_error(self):
        import os as _os
        if _os.geteuid() == 0:
            self.skipTest("root reads everything")
        self.write(manifest("r001"))
        self.camp.chmod(0o300)                        # no read: iterdir fails
        self.addCleanup(self.camp.chmod, 0o755)
        out = self.dir / "out"
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(agg.main([str(self.camp), "--out-dir", str(out), "--quiet"]), 1)
        self.assertIn("cannot read the campaign", err.getvalue())

    def test_empty_campaign_fails(self):
        self.camp.mkdir()
        with self.assertRaises(SystemExit):
            agg.aggregate(self.camp, self.camp)


# runs/ is local data, not in git. In a worktree without it, point at the
# main clone: FAIR5G_RUNS_DIR=~/dev/fair5g-dev/runs python3 -m unittest ...
RUNS = Path(os.environ.get("FAIR5G_RUNS_DIR", REPO_ROOT / "runs"))
BASELINE2 = RUNS / "baseline2"
CHECK45 = RUNS / "check45"
BASELINE1 = RUNS / "baseline1"


def slice1_down(out):
    with open(out / "summary.csv") as fh:
        return next(r for r in csv.DictReader(fh)
                    if (r["phase"], r["direction"], r["ue"], r["metric"])
                    == ("slice1", "down", "ue1", "received_mbps"))


@unittest.skipUnless((BASELINE2 / "r001" / "manifest.json").exists(),
                     "runs/baseline2 not here (set FAIR5G_RUNS_DIR)")
class Baseline2RegressionTest(unittest.TestCase):
    """The figures reported for baseline2 (18/11) with ~/campaign_summary.py."""

    def test_slice1_downlink(self):
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out)
        text = agg.aggregate(BASELINE2, out)
        self.assertIn("10 rounds; 10 complete and conformant: 9 valid, 1 invalid (10.0%); "
                      "9 counted", text)
        self.assertIn("r008: main cause radio_link_failure", text)
        self.assertIn("[WARN] 9 counted rounds have no host state", text)   # schema 1
        row = slice1_down(out)
        self.assertEqual((row["n"], row["n_missing"]), ("9", "0"))
        self.assertEqual(f"{float(row['mean']):.2f}", "96.00")
        self.assertEqual(f"{float(row['ci95']):.2f}", "0.18")


@unittest.skipUnless((BASELINE1 / "r001" / "manifest.json").exists(),
                     "runs/baseline1 not here (set FAIR5G_RUNS_DIR)")
class Baseline1RefusalTest(unittest.TestCase):
    """baseline1 (degraded VM, schema 1, idle 3.45-3.86 ms) is refused (decision 20)."""

    def test_refused_unless_allowed(self):
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out)
        with self.assertRaises(agg.UnjudgedHostError) as cm:
            agg.aggregate(BASELINE1, out)
        self.assertIn("8 counted rounds", str(cm.exception))
        text = agg.aggregate(BASELINE1, out, allow_high_idle_ping=True)
        self.assertIn("--allow-high-idle-ping overrode a refusal", text)
        self.assertEqual(f"{float(slice1_down(out)['mean']):.1f}", "60.6")


@unittest.skipUnless((CHECK45 / "r001" / "manifest.json").exists(),
                     "runs/check45 not here (set FAIR5G_RUNS_DIR)")
class Check45RegressionTest(unittest.TestCase):
    """The figures reported for check45 (02/12) before the review fixes."""

    def test_slice1_downlink(self):
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out)
        text = agg.aggregate(CHECK45, out)
        self.assertIn("3 rounds; 3 complete and conformant: 3 valid, 0 invalid (0.0%)", text)
        self.assertNotIn("[WARN]", text)
        row = slice1_down(out)
        self.assertEqual(row["n"], "3")
        self.assertEqual(f"{float(row['mean']):.2f}", "96.14")
        self.assertEqual(f"{float(row['ci95']):.2f}", "0.62")


if __name__ == "__main__":
    unittest.main()
