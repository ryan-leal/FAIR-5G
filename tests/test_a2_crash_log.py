"""a2_crash_log (scripts/a2/common.sh) passes journalctl a date it parses."""

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


class CrashLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        tree = self.tmp / "tree"
        (tree / "compose-files/network-slicing").mkdir(parents=True)
        (tree / "compose-files/network-slicing/docker-compose.a2-gnb2.yaml").write_text("")
        bin_ = self.tmp / "bin"
        bin_.mkdir()
        # sudo runs its arguments; journalctl refuses what the real one refuses
        (bin_ / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
        (bin_ / "journalctl").write_text(
            '#!/bin/sh\necho "$@" > "$ARGS"\n'
            'case "$*" in *[0-9]T[0-9]*) echo "Failed to parse timestamp" >&2; exit 1;; esac\n'
            'echo "dez 23 06:51:45 vm kernel: nr-gnb[1]: segfault at 0 ip 0 in nr-gnb[0+1]"\n'
            'echo "dez 23 06:51:46 vm kernel: other line"\n')
        for f in ("sudo", "journalctl"):
            (bin_ / f).chmod(0o755)
        self.env = dict(os.environ, PATH=f"{bin_}:{os.environ['PATH']}",
                        FAIR5G_REPO=str(tree), ARGS=str(self.tmp / "args"))
        self.out = self.tmp / "round"
        self.out.mkdir()

    def run_log(self):
        script = (f'HERE={REPO_ROOT}/scripts/a2; REPO=$FAIR5G_REPO; . "$HERE/common.sh"; '
                  f'a2_crash_log {self.out}/kernel_crashes.txt')
        subprocess.run(["bash", "-c", script], env=self.env, check=True, timeout=20)
        return (self.out / "kernel_crashes.txt").read_text()

    def test_iso_start_time_is_converted(self):
        (self.out / ".a2_env_up_at").write_text("2026-12-23T06:47:30-03:00\n")
        text = self.run_log()
        self.assertIn("segfault", text)
        self.assertNotIn("other line", text)
        args = (self.tmp / "args").read_text()
        self.assertIn("--since 2026-12-23 09:47:30 UTC", args)   # the offset is kept
        self.assertTrue(text.startswith("# since 2026-12-23 09:47:30 UTC\n"))

    def test_without_start_file_it_looks_30_min_back(self):
        text = self.run_log()
        self.assertIn("segfault", text)
        self.assertIn("(fallback)", text.splitlines()[0])

    def test_garbled_start_file_is_a_fallback(self):
        (self.out / ".a2_env_up_at").write_text("not a date\n")
        self.assertIn("(fallback)", self.run_log().splitlines()[0])

    def test_a_failed_query_is_written_not_left_empty(self):
        (self.tmp / "bin" / "journalctl").write_text('#!/bin/sh\necho boom >&2; exit 1\n')
        self.assertIn("journalctl failed", self.run_log())


if __name__ == "__main__":
    unittest.main()
