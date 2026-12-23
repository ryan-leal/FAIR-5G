"""Offline tests for A2's second gNB (feat/a2-second-gnb): no Docker calls."""

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


try:
    import jinja2  # noqa: F401
    HAVE_JINJA = True
except ImportError:
    HAVE_JINJA = False


@unittest.skipUnless(HAVE_JINJA, "jinja2 not installed")
class RenderTest(unittest.TestCase):
    def setUp(self):
        self.r = load("render_slice_configs", "scripts/render_slice_configs.py")
        self.tmp = Path(tempfile.mkdtemp())
        self.r.render_all(2, "1,2", runtime_dir=self.tmp / "rt", compose_dir=self.tmp / "c",
                          seed_dir=self.tmp / "s")

    def lines(self, name):
        return [l for l in (self.tmp / "rt" / name).read_text().splitlines()
                if not l.lstrip().startswith("#")]

    def test_gnb_yaml_is_unchanged_but_for_comments(self):
        # the template as it was before the second gNB (fa7e0ba), rendered the same way
        old = subprocess.run(["git", "-C", str(REPO_ROOT), "show", "fa7e0ba:configs/templates/gnb.yaml.j2"],
                             capture_output=True, text=True)
        if old.returncode:
            self.skipTest("fa7e0ba not in this clone")
        env = self.r.make_env()
        from fair5gctl.core.slicing import build_slice_specs
        text = env.from_string(old.stdout).render(slices=build_slice_specs(2, "1,2"))
        self.assertEqual([l for l in text.splitlines() if not l.lstrip().startswith("#")],
                         self.lines("gnb.yaml"))

    def test_gnb2_differs_only_in_identity_and_addresses(self):
        a, b = self.lines("gnb.yaml"), self.lines("gnb2.yaml")
        self.assertEqual(len(a), len(b))
        diff = {(x, y) for x, y in zip(a, b) if x != y}
        self.assertEqual(diff, {("nci: '0x000000010'", "nci: '0x000000020'"),
                                ("linkIp: gnb.access", "linkIp: gnb2.attack"),
                                ("ngapIp: gnb.ueransim.org", "ngapIp: gnb2.ueransim.org"),
                                ("gtpIp: gnb.ueransim.org", "gtpIp: gnb2.ueransim.org")})

    def test_amf_sack_option_only_on_request(self):
        import os
        self.assertNotIn("spp_sackdelay", (self.tmp / "rt" / "amf.yaml").read_text())
        with mock.patch.dict(os.environ, {"FAIR5G_A2_AMF_SACK_MS": "10"}):
            self.r.render_all(2, "1,2", runtime_dir=self.tmp / "rt10", compose_dir=self.tmp / "c",
                              seed_dir=self.tmp / "s")
        text = (self.tmp / "rt10" / "amf.yaml").read_text()
        self.assertIn("option:\n          sctp:\n            spp_sackdelay: 10", text)
        # only the ngap server gets it
        self.assertEqual(text.count("spp_sackdelay"), 1)


class ComposeOverrideTest(unittest.TestCase):
    def test_gnb2_is_off_the_access_network_and_does_not_route(self):
        text = (REPO_ROOT / "compose-files/network-slicing/docker-compose.a2-gnb2.yaml").read_text()
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML not installed")
        c = yaml.safe_load(text)
        g = c["services"]["gnb2"]
        self.assertEqual(set(g["networks"]), {"open5gs", "fair5g-attack"})
        self.assertEqual(g["sysctls"]["net.ipv4.ip_forward"], 0)
        net = c["networks"]["fair5g-attack"]
        self.assertTrue(net["internal"])
        self.assertEqual(net["ipam"]["config"][0]["subnet"], "10.35.0.0/24")
        self.assertEqual(set(c["services"]), {"gnb2"})      # nothing else is overridden


class CheckCommandTest(unittest.TestCase):
    def setUp(self):
        self.atk = load("attackers", "scripts/a2/attackers.py")

    def fake_sh(self, states):
        def sh(cmd, **kw):
            if cmd[:2] == ["docker", "ps"]:
                out = "\n".join(states)
            else:
                out = states.get(cmd[-1], "") + "\n"
            return subprocess.CompletedProcess(cmd, 0, out, "")
        return sh

    def test_check_fails_when_a_generator_stopped_or_none_exists(self):
        with mock.patch.object(self.atk, "sh", self.fake_sh({"a2-atk-1": "true", "a2-atk-2": "false"})):
            self.assertEqual(self.atk.cmd_check(None), 1)
        with mock.patch.object(self.atk, "sh", self.fake_sh({"a2-atk-1": "true", "a2-atk-2": "true"})):
            self.assertEqual(self.atk.cmd_check(None), 0)
        with mock.patch.object(self.atk, "sh", self.fake_sh({})):
            self.assertEqual(self.atk.cmd_check(None), 1)

    def test_other_containers_with_the_prefix_are_ignored(self):
        with mock.patch.object(self.atk, "sh", self.fake_sh({"a2-atk-1": "true", "a2-atkfoo": "true"})):
            self.assertEqual(self.atk.generator_names(), ["a2-atk-1"])


if __name__ == "__main__":
    unittest.main()


class MergedWith45Test(unittest.TestCase):
    """feat/45-host-state merged into feat/a2-second-gnb (decision H, 2026-12-23):
    a gnb2 round is schema 3, judged by host_degraded, and still records
    config.a2_gnb2; the baseline's config has no a2_gnb2 key."""
    PROFILE = "vmware17-ulm-hyperv,mitig-on,4vcpu,8gb"

    def round_config(self, *argv):
        import shutil
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import campaign
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        specs = [mock.Mock(index=1, sst=1, sd_hex="000001", upf_subnet="10.45.0.0/16",
                           upf_gateway="10.45.0.1", ambr_down_mbps=100, ambr_up_mbps=50,
                           ues=[])]
        with mock.patch.object(sys, "argv", ["campaign.py", "--campaign", "t", *argv]), \
                mock.patch.object(campaign, "RUNS_DIR", tmp):
            rnd = campaign.Round("t", campaign.parse_args(), specs)
        self.addCleanup(rnd._log.close)
        self.addCleanup(rnd._cmdlog.close)
        return rnd.manifest

    def test_gnb2_round_is_schema_3_and_conformant(self):
        m = self.round_config("--a2-gnb2", "--host-profile", self.PROFILE)
        self.assertEqual(m["schema_version"], 3)
        self.assertIs(m["config"]["a2_gnb2"], True)
        self.assertEqual(m["config"]["max_idle_ping_ms"], 3.0)
        self.assertIs(m["config"]["protocol_conformant"], True)

    def test_baseline_config_has_no_a2_key(self):
        m = self.round_config("--host-profile", self.PROFILE)
        self.assertNotIn("a2_gnb2", m["config"])
        self.assertEqual(m["schema_version"], 3)
