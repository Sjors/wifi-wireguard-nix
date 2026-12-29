"""All macOS networking and firewall operations are mocked."""
import asyncio
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).parents[1] / 'lib'))
import firewall as fw
import portal


class Firewall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / 'state'
        self.calls = []
        self.anchor = None
        self.parent = 'scrub-anchor "com.apple/*" all fragment reassemble\nanchor "com.apple/*" all\n'
        self.fail = None
        self.patch = patch.multiple(portal, CACHE=self.root / 'portal', OPEN=self.root / 'open')
        self.patch.start()
        self.addCleanup(self.patch.stop)
        commands = patch.object(fw, 'command', side_effect=self.run_command)
        commands.start()
        self.addCleanup(commands.stop)

    def run_command(self, cmd, *args, stdin=None):
        self.calls.append(args)
        if args[0] == self.fail:
            raise RuntimeError('mock failure')
        if cmd == '/sbin/ifconfig':
            return ('lo0: flags\n inet 127.0.0.1\nen0: flags\n inet 192.0.2.2\n'
                    ' inet6 2001:db8::2\nutun4: flags\n inet 198.51.100.10\n')
        assert cmd == '/sbin/pfctl'
        if args == ('-s', 'rules'):
            return self.parent
        if args == ('-a', 'com.apple', '-s', 'Anchors'):
            return 'com.apple/200.AirDrop\n' + (fw.ANCHOR if self.anchor is not None else '')
        if args == ('-a', fw.ANCHOR, '-R', '-o', 'none', '-f', '-'):
            self.anchor = stdin
            return ''
        if args == ('-a', fw.ANCHOR, '-s', 'rules'):
            return self.anchor
        if args == ('-E',):
            return 'pf enabled\nToken : 123456\n'
        if args == ('-s', 'References'):
            return '123 pfctl 123456 0 days\n124 other 7654321 0 days'
        if args == ('-s', 'info'):
            return 'Status: Enabled for 0 days'
        if args == ('-X', '123456') or args[0] == '-k':
            return ''
        raise AssertionError(args)

    def test_lifecycle(self):
        tunnel = ('utun4', 54444, {(ipaddress.ip_address('192.0.2.1'), 51820)})
        fw.apply(self.state, tunnel)
        self.assertIn('block drop out quick on ! utun4 all ! tagged', self.anchor)
        self.assertNotIn('pass out quick', self.anchor)
        self.assertIn('from any port 54444 to 192.0.2.1 port 51820', self.anchor)
        self.assertIn(('-k', '192.0.2.2'), self.calls)
        self.assertIn(('-k', '::/0', '-k', '2001:db8::2'), self.calls)
        self.assertEqual(len([c for c in self.calls if c[0] == '-k']), 4)
        fw.apply(self.state, tunnel)
        self.assertEqual(len([c for c in self.calls if c[0] == '-k']), 4)
        fw.apply(self.state)
        self.assertNotIn('utun', self.anchor)
        self.assertNotIn('51820', self.anchor)
        self.assertEqual(self.calls.count(('-E',)), 1)
        self.fail = '-X'
        with self.assertRaises(RuntimeError):
            fw.release(self.state)
        self.assertTrue(self.state.exists())
        self.fail = None
        fw.release(self.state)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.anchor, '')
        fw.release(self.state)
        self.assertEqual(self.calls[-1], ('-X', '123456'))

    def test_reconnect_after_release_leaves_empty_anchor(self):
        fw.apply(self.state)
        fw.release(self.state)
        self.assertTrue(fw.check_parent())
        self.assertEqual(self.anchor, '')
        self.assertFalse(self.state.exists())
        fw.apply(self.state)
        self.assertEqual(self.anchor, fw.rules())
        self.assertEqual(self.calls.count(('-E',)), 2)
        self.assertEqual(self.calls.count(('-k', '192.0.2.2')), 2)

    def test_unowned_filter_is_untouched(self):
        self.anchor = 'block drop in all'
        with self.assertRaisesRegex(RuntimeError, 'unowned'):
            fw.apply(self.state)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.anchor, 'block drop in all')
        self.assertNotIn(('-E',), self.calls)

    def test_failed_setup(self):
        self.parent = 'pass out quick all\n' + self.parent
        with self.assertRaises(RuntimeError):
            fw.apply(self.state)
        self.assertFalse(self.state.exists())
        self.parent = 'anchor "com.apple/*" all'
        self.fail = '-k'
        with self.assertRaises(RuntimeError):
            fw.apply(self.state)
        self.assertIn('block drop out quick', self.anchor)
        self.assertEqual(json.loads(self.state.read_text()), {'token': '123456'})
        self.fail = None
        fw.apply(self.state)
        self.assertEqual(self.calls.count(('-E',)), 1)

    def test_transport(self):
        name = self.root / 'wg0.name'
        name.write_text('utun4')
        with self.assertRaisesRegex(ValueError, 'stale'):
            fw.transport(name, 'wg')
        (self.root / 'utun4.sock').touch()
        with patch.object(Path, 'is_socket', return_value=True), patch.object(
                fw.clat_routes, 'endpoint_routes', return_value=[{'destination': '64:ff9b::c000:201'}]), patch.object(
                fw, 'command', side_effect=['54444', 'key 192.0.2.1:51820\nkey [2001:db8::1]:51821']) as wg:
            rules = fw.rules(*fw.transport(name, 'wg'))
            self.assertEqual([c.args[-1] for c in wg.call_args_list], ['listen-port', 'endpoints'])
            self.assertIn('to 64:ff9b::c000:201 port 51820', rules)
            self.assertIn('to 2001:db8::1 port 51821', rules)

    def test_probe_exception(self):
        sock = Mock()
        sock.getsockname.return_value = ('0.0.0.0', 54445)
        with patch.object(fw.socket, 'socket') as factory:
            factory.return_value.__enter__.return_value = sock
            with self.assertRaises(TimeoutError):
                with fw.probe_socket(ipaddress.ip_address('192.0.2.53'), 53):
                    self.assertIn('from any port 54445 to 192.0.2.53 port 53 user 0', self.anchor)
                    raise TimeoutError()
        self.assertEqual(self.anchor, fw.rules())

    def test_window_scope(self):
        self.assertEqual(portal.destination('https://login.example.org/auth')[1:], ('login.example.org', 443))
        for bad in ['file:///etc/hosts', 'http://user@example.org', 'javascript:alert(1)']:
            with self.assertRaises(ValueError):
                portal.destination(bad)
        async def handshake(host, port, password):
            reader = asyncio.StreamReader()
            reader.feed_data(b'\x05\x01\x02\x01\x06portal\x03' + password +
                             b'\x05\x01\x00\x03' + bytes([len(host)]) + host + port.to_bytes(2, 'big'))
            reader.feed_eof()
            return await portal.authorize(reader, Mock(), 'abc', 'login.example.org', 443)
        self.assertTrue(asyncio.run(handshake(b'login.example.org', 443, b'abc')))
        self.assertFalse(asyncio.run(handshake(b'login.example.org', 443, b'bad')))
        self.assertFalse(asyncio.run(handshake(b'login.example.org', 80, b'abc')))
        self.assertFalse(asyncio.run(handshake(b'other.example.org', 443, b'abc')))


    def test_portal_across_reconnect_and_network_change(self):
        fw.apply(self.state)
        network = ['en0', '192.0.2.1', 'example-network']
        with patch.object(portal, 'network', return_value=network), patch.object(
                fw, 'probe_address', return_value=ipaddress.ip_address('192.0.2.15')):
            fw.remember_portal('https://login.example.org/auth', None, 'A', None, network)
            self.assertEqual(json.loads(portal.CACHE.read_text())['ip'], '192.0.2.15')
            self.assertEqual(portal.CACHE.stat().st_mode & 0o777, 0o600)
            extra = 'pass out on en0 inet proto tcp from any port 54446 to 192.0.2.15 port 443 user 0 flags any no state tag WIFI_WG_TRANSPORT\n'
            fw.clat_routes.save(portal.OPEN, {'session': 'example', 'pid': os.getpid(), 'rules': extra})
            fw.apply(self.state)
            self.assertIn(extra, self.anchor)
            fw.apply(self.state, ('utun4', 54444, set()))
            self.assertIn(extra, self.anchor)
            self.assertIn('! utun4', self.anchor)
        with patch.object(portal, 'network', return_value=None):
            fw.apply(self.state)
        self.assertNotIn(extra, self.anchor)
        self.assertFalse(portal.OPEN.exists() or portal.CACHE.exists())

    def test_supervisor(self):
        daemon = Path(sys.argv[1]).read_text()
        bash = daemon.splitlines()[0][2:]
        prefix = daemon.split('# nix-darwin may bootstrap', 1)[0]
        prefix = re.sub(r'^selection_file=.*$', 'selection_file=/dev/null', prefix, flags=re.M)
        prefix = re.sub(r'/nix/store/[^ ]+/bin/wg-quick up', 'mock_start', prefix)
        loop = daemon.split('\nwhile true; do', 1)[1]
        script = prefix + '''
iteration=0
log() { :; }
log_command() { echo "$1"; }
network_diagnostics() { :; }
wifi_profile_id() {
  if [ "$iteration" = 5 ]; then echo example-default-wifi-profile-id; else echo other; fi
}
prune_stale_mapping() { :; }
actual_wireguard_interface() { :; }
ensure_fallback_dns() { :; }
clat_routes() { :; }
mock_start() { [ "$iteration" != 1 ]; }
write_status() { state="$1"; reason="$2"; echo "$1:$2"; }
probe_healthy() { echo "probe:$1"; return 1; }
firewall() {
  if [ "$1" = portal ]; then echo captive; return; fi
  echo "pf:$1"
  [ "$iteration" != 0 ]
}
pause_loop() {
  iteration=$((iteration + 1))
  if [ "$iteration" -ge 6 ]; then exit 0; fi
}
while true; do
''' + loop
        result = subprocess.run([bash], input=script, text=True, capture_output=True, check=True, timeout=5)
        self.assertEqual(result.stdout.splitlines(), [
            'pf:hold', 'down:firewall_error',
            'pf:hold', 'down:error', 'down:captive',
            'pf:hold', 'pf:sync', 'up:checking',
            'pf:sync', 'probe:tunnel', 'up:degraded',
            'pf:sync', 'probe:tunnel', 'down:retrying', 'pf:hold', 'wg-quick down', 'down:captive',
            'pf:release', 'down:excluded_ssid',
        ])

    def test_native_dns_timeout(self):
        daemon = Path(sys.argv[1]).read_text()
        bash = daemon.splitlines()[0][2:]
        prefix = daemon.split('# nix-darwin may bootstrap', 1)[0]
        prefix = re.sub(r'^selection_file=.*$', 'selection_file=/dev/null', prefix, flags=re.M)
        prefix = re.sub(r'/nix/store/[^ ]+/bin/curl', 'mock_curl', prefix)
        prefix = prefix.replace('/usr/bin/dig', 'mock_dig').replace('/sbin/route', 'mock_route')
        loop = daemon.split('\nwhile true; do', 1)[1]
        script = prefix + """
up=1
failures=1
log() { echo "$*"; }
wireguard_dns_servers() { echo 192.0.2.53; }
mock_route() { echo 'interface: utun4'; }
mock_dig() { echo 198.51.100.15; }
mock_curl() {
  if [[ "$*" != *"--resolve captive.apple.com:80:198.51.100.15"* ]]; then
    echo 'http=000 remote= local= dns=0'
    return 28
  fi
  while [ "$1" != --output ]; do shift; done
  echo Success > "$2"
}
firewall() { echo "pf:$1"; }
network_diagnostics() { :; }
actual_wireguard_interface() { if [ "$up" = 1 ]; then echo utun4; fi; }
ensure_fallback_dns() { :; }
prune_stale_mapping() { :; }
bring_down() { echo wg-quick down; up=0; }
bring_up() { echo wg-quick up; up=1; }
clat_routes() { :; }
wifi_profile_id() { echo other; }
write_status() { echo "$1:$2:$failures"; }
checks=0
pause_loop() {
  checks=$((checks + 1))
  if [ "$checks" -ge 3 ]; then exit 0; fi
}
while true; do
""" + loop
        result = subprocess.run([bash], input=script, text=True, capture_output=True, check=True, timeout=5)
        events = [line for line in result.stdout.splitlines()
                  if re.match(r'(pf|wg-quick|up|down)[: ]', line)]
        # Reapply DNS once by reconnecting behind the block, then keep the tunnel.
        self.assertEqual(events, [
            'pf:sync', 'down:retrying:0', 'wg-quick down', 'pf:hold', 'wg-quick up',
            'pf:sync', 'up:dns_failed:0',
            'pf:sync', 'up:dns_failed:0',
        ], result.stdout)

    def test_switch_and_disconnect(self):
        def read(source, suffix):
            return Path(re.search(r'/nix/store/[^\s"\x27]+-' + suffix, source)[0]).read_text()
        wrapper = read(Path(sys.argv[2]).read_text(), 'wifi-wireguard-swiftbar-control')
        control = read(wrapper, 'wifi-wireguard-swiftbar-root-control')
        stop = read(control, 'wireguard-stop-wg0')
        bash = stop.splitlines()[0][2:]
        # Keep the actual conditional firewall calls around the mocked bootout.
        body = stop[stop.index('firewall=/nix/store/'):stop.index('if [ -f "/var/run/wireguard/')]
        body = re.sub(r'^firewall=.*$', 'firewall=mock_firewall', body, flags=re.M)
        body = body.replace('/bin/launchctl', 'mock_launchctl')
        script = '''
set -eu
launchd_label=example
log() { :; }
prune_stale_mapping() { :; }
mock_firewall() { echo "pf:$1"; }
mock_launchctl() { if [ "$1" = disable ]; then echo disable; fi; }
''' + body
        for args, expected in [(['switch'], ['pf:hold', 'disable', 'pf:hold']),
                               ([], ['disable', 'pf:release'])]:
            result = subprocess.run([bash, '-s', '--', *args], input=script, text=True,
                                    capture_output=True, check=True, timeout=5)
            self.assertEqual(result.stdout.splitlines(), expected)


if __name__ == '__main__':
    unittest.main(argv=[sys.argv[0]])
