"""Unit tests for scripts/a2/sctp_windows.py (no capture needed)."""

import importlib.util
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "sctp_windows", REPO_ROOT / "scripts" / "a2" / "sctp_windows.py")
sw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sw)

GNB, AMF = "10.33.33.19", "10.33.33.9"


def pkt(t, src, dst, *chunks):
    return {"t": t, "src": src, "dst": dst, "chunks": list(chunks)}


class HeldReleasesTest(unittest.TestCase):
    def test_late_sack_then_held_data_is_a_stall(self):
        pk = [pkt(0.000, GNB, AMF, "DATA"), pkt(0.203, AMF, GNB, "SACK"),
              pkt(0.2031, GNB, AMF, "DATA", "DATA"), pkt(0.204, AMF, GNB, "SACK", "DATA")]
        r = sw.held_releases(pk)
        self.assertEqual(len(r), 1)
        self.assertAlmostEqual(r[0][1], 0.203)
        self.assertEqual(r[0][2:], (AMF, GNB))

    def test_sack_with_data_or_late_answer_is_not_a_stall(self):
        pk = [pkt(0.0, GNB, AMF, "DATA"), pkt(0.2, AMF, GNB, "SACK", "DATA"),
              pkt(0.2001, GNB, AMF, "DATA"), pkt(0.5, AMF, GNB, "SACK"),
              pkt(0.51, GNB, AMF, "DATA"), pkt(0.6, AMF, GNB, "SACK")]
        self.assertEqual(sw.held_releases(pk), [])   # piggybacked SACK; DATA 10 ms after

    def test_short_gap_is_ignored(self):
        pk = [pkt(0.0, GNB, AMF, "DATA"), pkt(0.01, AMF, GNB, "SACK"),
              pkt(0.0101, GNB, AMF, "DATA"), pkt(0.02, AMF, GNB, "SACK")]
        self.assertEqual(sw.held_releases(pk), [])


class CapturesTest(unittest.TestCase):
    def test_one_capture_per_gnb_or_the_old_single_one(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        self.assertEqual(sw.captures(d), [])
        (d / "ngap.pcap").write_bytes(b"")
        self.assertEqual([g for g, _ in sw.captures(d)], ["gnb"])
        (d / "ngap_gnb.pcap").write_bytes(b"")
        (d / "ngap_gnb2.pcap").write_bytes(b"")
        self.assertEqual([g for g, _ in sw.captures(d)], ["gnb", "gnb2"])

    def test_block_stats(self):
        rel = [(10.5, 0.2, "a", "b"), (11.0, 0.2, "a", "b"), (30.0, 0.2, "a", "b")]
        st = sw.block_stats(rel, 10.0, 20.0)
        self.assertEqual(st["stalls"], 2)
        self.assertAlmostEqual(st["stalled_pct"], 4.0)
        self.assertAlmostEqual(st["per_s"], 0.2)


if __name__ == "__main__":
    unittest.main()
