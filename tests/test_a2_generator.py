"""Offline test of scripts/a2/generator.sh with stub nr-ue / nr-cli (no Docker).

The stub nr-ue writes a proc-table entry like UERANSIM's, logs each UE it
"registers" (one every -t ms), and exits once every one of its UEs has been
switched off through the stub nr-cli, which logs the switch-off. A stub
nr-cli can be told to fail for one IMSI, so that its batch never empties.
"""

import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
GEN = REPO_ROOT / "scripts" / "a2" / "generator.sh"

NR_UE = r"""#!/bin/sh
# stub: nr-ue -c CFG -n N -t T (no -l: the switch-offs need its command interface)
[ "$#" -eq 6 ] || { echo "unexpected args: $*" >&2; exit 9; }
cfg=$2 n=$4 t=$6
msin=$(sed -n "s/^supi: 'imsi-00101\([0-9]*\)'/\1/p" "$cfg")
D=$A2_GEN_DIR
since=$(date +%s.%N)                 # only switch-offs after this batch started count
echo "3 2 7 $$ 0 $n imsi-00101$msin" > "$A2_PROC_TABLE/$$"
k=0
while [ $k -lt $n ]; do
  # like nr-ue -n, not necessarily in IMSI order: reverse when asked
  if [ -f "$D/reverse" ]; then m=$((msin + n - 1 - k)); else m=$((msin + k)); fi
  echo "reg $m $(date +%s.%N)" >> "$D/events"
  echo "[t] [00101$(printf %010d $m)|nas] [info] UE switches to state [MM-DEREGISTERED/PLMN-SEARCH]"
  k=$((k + 1)); sleep "$(awk -v t=$t 'BEGIN{print t/1000}')"
done
seen=" "
while :; do
  k=0 all=1
  while [ $k -lt $n ]; do
    m=$((msin + k))
    if awk -v m=$m -v s=$since '$1=="off" && $2==m && $3>s {f=1} END{exit !f}' "$D/events" 2>/dev/null; then
      case "$seen" in *" $m "*) ;; *) echo "[$m|app] [info] UE device is switching off"; seen="$seen$m ";; esac
    else
      all=0
    fi
    k=$((k + 1))
  done
  [ $all = 1 ] && exit 0
  sleep 0.02
done
"""

NR_CLI = r"""#!/bin/sh
# stub: nr-cli imsi-00101XXXXXXXXXX -e "deregister switch-off"
msin=$(echo "$1" | sed 's/^imsi-00101//' | sed 's/^0*//')
[ -f "$A2_GEN_DIR/fail_$msin" ] && exit 1
[ -f "$A2_GEN_DIR/slow_cli" ] && sleep 0.4
echo "off $msin $(date +%s.%N)" >> "$A2_GEN_DIR/events"
"""

CFG = "supi: 'imsi-001019000000001'\nmcc: '001'\n"


class GeneratorShTest(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.d, True)
        (self.d / "bin").mkdir()
        (self.d / "table").mkdir()
        for name, body in (("nr-ue", NR_UE), ("nr-cli", NR_CLI)):
            f = self.d / "bin" / name
            f.write_text(body)
            f.chmod(0o755)
        (self.d / "atk.yaml").write_text(CFG)
        self.env = dict(os.environ, A2_GEN_DIR=str(self.d), A2_UERANSIM_BIN=str(self.d / "bin"),
                        A2_PROC_TABLE=str(self.d / "table"), LC_ALL="C")

    def run_gen(self, args, stop_after_s):
        p = subprocess.Popen(["bash", str(GEN), *args], env=self.env)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        time.sleep(stop_after_s)
        (self.d / "atk_stop").touch()
        try:
            rc = p.wait(timeout=20)
        except subprocess.TimeoutExpired:
            p.kill()
            self.fail("generator did not stop within 20 s of atk_stop")
        events = [line.split() for line in (self.d / "events").read_text().splitlines()]
        log = (self.d / "atk_batches.log").read_text()
        return rc, events, log

    def test_batches_alternate_sets_and_every_ue_is_switched_off(self):
        # PER 4, one every 100 ms (the first batch waits BATCH = 1 s); sets 1..4 and 5..8
        rc, events, log = self.run_gen(["dereg", "4", "100", "1", "9000000001", "9000000005", "9000000009"], 2.6)
        self.assertEqual(rc, 0)
        regs = [int(e[1]) for e in events if e[0] == "reg"]
        offs = [int(e[1]) for e in events if e[0] == "off"]
        self.assertGreaterEqual(len(regs), 8)               # at least two batches
        self.assertTrue(set(regs) <= set(range(9000000001, 9000000013)))   # the three sets only
        self.assertTrue(set(range(9000000001, 9000000009)) <= set(regs))   # two batches at least
        # every registration is matched by a switch-off (counted per batch)
        self.assertEqual(sorted(regs), sorted(offs))
        sets = re.findall(r"batch \d+ \S+ set=(\d+)", log)
        self.assertEqual(sets[:4], ["9000000001", "9000000005", "9000000009", "9000000001"])
        self.assertIn("stopped", log)
        self.assertNotIn("term=1", log)
        self.assertRegex(log, r"failed=0 term=0 held=0")

    def test_switch_offs_are_paced_not_simultaneous(self):
        rc, events, _ = self.run_gen(["dereg", "5", "100", "1", "9000000001", "9000000006", "9000000011"], 1.5)
        self.assertEqual(rc, 0)
        offs = [(int(e[1]), float(e[2])) for e in events if e[0] == "off"]
        first_batch = sorted(t for m, t in offs if m <= 9000000005)[:5]   # set A's first teardown
        self.assertEqual(len(first_batch), 5)
        gaps = [b - a for a, b in zip(first_batch, first_batch[1:])]
        self.assertGreater(min(gaps), 0.05)                # one every ~100 ms
        self.assertGreater(first_batch[-1] - first_batch[0], 0.3)

    def test_switch_offs_follow_the_start_order(self):
        (self.d / "reverse").touch()                       # UEs start 5, 4, 3, 2, 1
        rc, events, _ = self.run_gen(["dereg", "5", "100", "1", "9000000001", "9000000006",
                                      "9000000011"], 1.5)
        self.assertEqual(rc, 0)
        offs = [int(e[1]) for e in events if e[0] == "off" and int(e[1]) <= 9000000005][:5]
        self.assertEqual(offs, [9000000005, 9000000004, 9000000003, 9000000002, 9000000001])

    def test_a_slow_nr_cli_does_not_slow_the_pace(self):
        (self.d / "slow_cli").touch()                      # each switch-off takes 0.4 s
        rc, _, log = self.run_gen(["dereg", "6", "100", "1", "9000000001", "9000000007", "9000000013"], 1.5)
        self.assertEqual(rc, 0)
        start, end = (re.search(rf"teardown 9000000001 {w} (\S+)", log).group(1)
                      for w in ("start", "end"))
        secs = lambda t: int(t[11:13]) * 3600 + int(t[14:16]) * 60 + float(t[17:-1])
        # 6 commands, one every 100 ms (0.6 s), + the last one's 0.4 s, + 0.2 s
        self.assertLess(secs(end) - secs(start), 1.6)

    def test_a_batch_that_does_not_empty_is_terminated_and_logged(self):
        (self.d / "fail_9000000002").touch()               # IMSI ...0002 cannot be switched off
        rc, events, log = self.run_gen(["dereg", "3", "100", "1", "9000000001", "9000000004", "9000000007"], 1.0)
        self.assertEqual(rc, 0)
        self.assertRegex(log, r"teardown 9000000001 end \S+ failed=1 term=1 held=1")
        self.assertNotIn("off 9000000002 ", " ".join(" ".join(e[:2]) + " " for e in events))

    def test_stale_proc_table_entries_are_removed(self):
        (self.d / "table" / "dead").write_text("3 2 7 999999 0 1 imsi-001019000000001\n")
        rc, _, _ = self.run_gen(["dereg", "2", "100", "1", "9000000001", "9000000003", "9000000005"], 1.0)
        self.assertEqual(rc, 0)
        self.assertFalse((self.d / "table" / "dead").exists())

    def test_unknown_mode_exits_2(self):
        r = subprocess.run(["bash", str(GEN), "nope", "1", "1", "1", "1"], env=self.env,
                           timeout=5)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
