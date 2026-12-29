"""Test filtered snapshots and generated daemon transitions without networking."""

import importlib.util
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "network_diagnostics", Path(__file__).resolve().parents[1] / "lib/network_diagnostics.py")
diagnostics = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diagnostics)


class SnapshotTests(unittest.TestCase):
    def test_filters_identifiers_and_dhcp_packet(self):
        def run(args):
            if args[0].endswith("ifconfig"):
                return "en0: flags=8863<UP>\n\tinet 192.0.2.10\n\tstatus: active\n\tether SECRET\n", None
            if args[0].endswith("ipconfig"):
                return """  IPv4 : <array> {
      DHCP : <dictionary> {
        LeaseStartTime : 01/01/2026 12:00:00
        LeaseExpirationTime : 01/01/2026 13:00:00
        State : BOUND
        Packet : op = BOOTREPLY
chaddr = SECRET
captive_portal_url (string): SECRET
      Router : 192.0.2.1
  SSID : SECRET
  LinkStatusActive : TRUE
""", None
            if args[0].endswith("wdutil"):
                return """WIFI
——————————————————
    Interface Name : en0
    Op Mode : Station
    RSSI : -55 dBm
    Channel : 36
    SSID : SECRET
    BSSID : SECRET
BLUETOOTH
    Power : SECRET
""", None
            self.assertEqual(args[-3:], ["-ifscope", "en0", "default"])
            return "    gateway: 192.0.2.1\n  interface: en0\n", None
        result = "\n".join(diagnostics.snapshot("en0", run))
        self.assertNotIn("SECRET", result)
        for expected in ("status: active", "inet 192.0.2.10", "State : BOUND",
                         "LeaseExpirationTime", "LinkStatusActive : TRUE",
                         "RSSI : -55 dBm", "Channel : 36", "gateway: 192.0.2.1"):
            self.assertIn(expected, result)

    def test_unassociated_and_unavailable(self):
        def run(args):
            if args[0].endswith("ifconfig"):
                return "en0: flags=8863<UP>\n\tstatus: inactive\n", None
            if args[0].endswith("ipconfig"):
                return " LinkStatusActive : FALSE\n LastFailureStatus : media inactive\n", None
            return "", "unavailable (exit=1)"
        result = "\n".join(diagnostics.snapshot("en0", run))
        self.assertIn("status: inactive", result)
        self.assertIn("LinkStatusActive : FALSE", result)
        self.assertIn("Wi-Fi radio: unavailable", result)

    def test_command_failure_and_timeout(self):
        with patch.object(diagnostics.subprocess, "run", side_effect=subprocess.TimeoutExpired("tool", 3)) as run:
            self.assertEqual(diagnostics.command(["tool"]), ("", "timed out after 3s"))
            self.assertEqual(run.call_args.kwargs["timeout"], 3)
        with patch.object(diagnostics.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "SECRET", "SECRET")):
            self.assertEqual(diagnostics.command(["tool"]), ("", "unavailable (exit=1)"))


def daemon_checks(path):
    daemon = Path(path).read_text()
    bash = daemon.splitlines()[0][2:]
    prefix = daemon.split("# nix-darwin may bootstrap", 1)[0]
    with tempfile.TemporaryDirectory(prefix="wireguard-diagnostics-test-") as tmp:
        root = Path(tmp)
        def executable(name, content):
            p = root / name
            p.write_text("#!/bin/sh\n" + content)
            p.chmod(0o700)
            return shlex.quote(str(p))
        date = executable("date", 'echo "$TEST_NOW"\n')
        scutil = executable("scutil", 'echo "resolver #1"\n')
        curl = executable("curl", """
while [ "$#" -gt 0 ]; do
  if [ "$1" = --output ]; then shift; body="$1"; fi
  shift
done
if [ "$TEST_PROBE_OK" = 1 ]; then echo Success > "$body"; exit 0; fi
echo 'mock resolution failure' >&2
exit 6
""")
        prefix = prefix.replace("/bin/date", date).replace("/usr/sbin/scutil", scutil)
        prefix = re.sub(r"/nix/store/[^\s]+/bin/curl", curl, prefix)
        prefix = prefix.replace('/var/run/wireguard/$interface.name', str(root / "absent.name"))
        overrides = """
log() { echo "$*"; }
log_command() { echo "COMMAND:$1"; }
wifi_profile_id() { echo synthetic; }
"""
        def run(body):
            return subprocess.run([bash], input=prefix + overrides + body,
                                  text=True, capture_output=True, check=True, timeout=5,
                                  env=dict(os.environ, TEST_NOW="1000", TEST_PROBE_OK="1")).stdout
        result = run("""
network_diagnostics tunnel-failed
network_diagnostics tunnel-failed
network_diagnostics direct-failed
network_diagnostics direct-recovered
network_diagnostics tunnel-recovered
TEST_NOW=1299
network_diagnostics tunnel-failed
TEST_NOW=1300
network_diagnostics tunnel-failed
""")
        assert result.count("reason=tunnel-failed") == 2, result
        assert result.count("COMMAND:underlying network") == 5, result
        print("PASS: snapshots rate-limit repeats and preserve separate failure/recovery budgets")
        result = run("""
probe_healthy tunnel
failures=1
probe_healthy tunnel
failures=0
captive_logged=1
probe_healthy direct
TEST_PROBE_OK=0
if probe_healthy direct; then exit 99; fi
""")
        assert result.count("COMMAND:underlying network") == 2, result
        assert "reason=tunnel-recovered" in result and "reason=direct-recovered" in result, result
        assert "direct probe failed: curl_exit=6" in result, result
        print("PASS: recovery snapshots occur before counters reset; healthy probes stay quiet")
        result = run("""
check_loop_gap
last_check_at=970
check_loop_gap
last_check_at=500
check_loop_gap
last_check_at=1100
check_loop_gap
""")
        assert result.count("supervisor check gap:") == 1, result
        assert "elapsed=500s" in result, result
        print("PASS: long check gaps are logged without mistaking startup or clock rollback for sleep")
        loop = daemon.split("\nwhile true; do", 1)[1]
        result = run("""
iteration=0
TEST_PROBE_OK=0
prune_stale_mapping() { :; }
actual_wireguard_interface() { :; }
ensure_fallback_dns() { :; }
write_status() { echo "STATUS:$1:$2"; }
clat_routes() { :; }
bring_up() { up=1; failures=0; captive_logged=0; echo UP; }
bring_down() { up=0; echo DOWN; }
pause_loop() {
  iteration=$((iteration + 1))
  TEST_NOW=$((TEST_NOW + 301))
  case "$iteration" in
    1|3|7) TEST_PROBE_OK=1 ;;
    2|4|5|6) TEST_PROBE_OK=0 ;;
    8) exit 0 ;;
  esac
}
while true; do
""" + loop)
        assert result.count("UP\n") == 2 and result.count("DOWN\n") == 1, result
        assert "reason=direct-failed" in result and "reason=tunnel-failed" in result, result
        assert result.count("reason=direct-recovered") == 2, result
        assert result.count("reason=tunnel-recovered") == 1, result
        assert "STATUS:up:degraded" in result, result
        print("PASS: main loop snapshots both failures and recovery while retaining reconnect policy")



if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(SnapshotTests)
    if not unittest.TextTestRunner().run(suite).wasSuccessful():
        sys.exit(1)
    daemon_checks(sys.argv[1])
