"""Unprivileged CLAT regression tests. Every network command is mocked."""
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('clat', Path(__file__).parents[1] / 'lib/clat_routes.py')
clat = importlib.util.module_from_spec(spec)
spec.loader.exec_module(clat)

DEST = '64:ff9b::c000:27b'
GATEWAY = 'fe80::1%en0'
ITEM = {'destination': DEST, 'gateway': GATEWAY, 'interface': 'en0'}


class Routes(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / 'routes.json'
        self.mapping = Path(self.temp.name) / 'wg0.name'
        self.mapping.write_text('utun4\n')
        self.table = {}
        self.mutations = []
        self.prefix = '64:ff9b:: prefixlen 96'
        self.gateway = GATEWAY
        self.clat_active = True
        self.endpoints = 'public-key\t192.0.2.123:51820\n'
        self.fail_add = False
        self.fail_delete = False
        self.patcher = patch.object(clat, 'run', side_effect=self.run_command)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def run_command(self, *args, check=True):
        if args == ('wg', 'show', 'utun4', 'endpoints'):
            output = self.endpoints
        elif args == ('/sbin/ifconfig', '-v', 'en0'):
            output = ('eflags=<CLAT46>\n nat64 prefix ' + self.prefix) if self.clat_active else 'eflags=<UP>'
        elif args == ('/sbin/route', '-n', 'get', '-inet', '192.0.2.123'):
            output = '  interface: en0\n'
        elif args == ('/sbin/route', '-n', 'get', '-inet6', '-ifscope', 'en0', 'default'):
            output = f'gateway: {self.gateway}\ninterface: en0\n'
        elif args[:4] == ('/sbin/route', '-n', 'get', '-inet6'):
            item = self.table.get(args[4])
            output = (f'destination: {item["destination"]}\ngateway: {item["gateway"]}\n'
                      f'interface: {item["interface"]}\nflags: <UP,GATEWAY,HOST,DONE,STATIC>\n') if item else (
                          'destination: ::\nmask: 8000::\ninterface: utun4\nflags: <UP,DONE>\n')
        elif args[:3] == ('/sbin/route', '-n', 'add'):
            assert args[3:5] == ('-inet6', '-host'), args
            if self.fail_add:
                raise RuntimeError('add failed')
            assert args[5] not in self.table, args
            self.table[args[5]] = dict(destination=args[5], gateway=args[6], interface='en0')
            self.mutations.append(args)
            output = ''
        elif args[:3] == ('/sbin/route', '-n', 'delete'):
            assert args[3:5] == ('-inet6', '-host'), args
            if self.fail_delete:
                raise RuntimeError('delete failed')
            del self.table[args[5]]
            self.mutations.append(args)
            output = ''
        else:
            raise AssertionError(f'unexpected command: {args}')
        return subprocess.CompletedProcess(args, 0, output, '')

    def sync(self):
        clat.reconcile(self.state, clat.desired_routes(self.mapping, 'wg'))

    def test_nat64_endpoint_and_cleanup(self):
        self.sync()
        self.assertEqual(self.table, {DEST: ITEM})
        self.assertTrue(self.state.exists())
        self.sync()
        self.assertEqual(len(self.mutations), 1)
        clat.reconcile(self.state, [])
        self.assertFalse(self.table)
        self.assertFalse(self.state.exists())
        clat.reconcile(self.state, [])
        self.assertEqual(len(self.mutations), 2)

    def test_manual_route_is_not_adopted_or_removed(self):
        self.table[DEST] = ITEM.copy()
        self.sync()
        clat.reconcile(self.state, [])
        self.assertEqual(self.table, {DEST: ITEM})
        self.assertFalse(self.mutations)

    def test_network_prefix_and_gateway_change(self):
        self.sync()
        self.prefix = '2001:db8:1234:: prefixlen 96'
        self.gateway = 'fe80::2%en0'
        self.sync()
        new_dest = '2001:db8:1234::c000:27b'
        self.assertEqual(self.table, {new_dest: dict(destination=new_dest, gateway=self.gateway, interface='en0')})
        self.gateway = 'fe80::3%en0'
        self.sync()
        self.assertEqual(self.table[new_dest]['gateway'], self.gateway)

    def test_native_ipv4_removes_old_bypass(self):
        self.sync()
        self.clat_active = False
        self.sync()
        self.assertFalse(self.table)

    def test_ipv6_and_unconfigured_peers_need_no_bypass(self):
        self.endpoints = 'key\t[2001:db8::1]:51820\nkey2\t(none)\n'
        self.sync()
        self.assertFalse(self.mutations)

    def test_lost_route_is_recreated(self):
        self.sync()
        self.table.clear()
        self.sync()
        self.assertEqual(self.table, {DEST: ITEM})

    def test_replaced_route_is_not_deleted(self):
        self.sync()
        replacement = dict(ITEM, gateway='fe80::999%en0')
        self.table[DEST] = replacement
        clat.reconcile(self.state, [])
        self.assertEqual(self.table[DEST], replacement)
        self.assertFalse(self.state.exists())

    def test_conflicting_route_is_preserved(self):
        self.table[DEST] = dict(ITEM, gateway='fe80::999%en0')
        with self.assertRaisesRegex(RuntimeError, 'conflicting'):
            self.sync()
        self.assertFalse(self.mutations)

    def test_failed_delete_retains_ownership_for_retry(self):
        self.sync()
        self.fail_delete = True
        with self.assertRaises(RuntimeError):
            clat.reconcile(self.state, [])
        self.assertTrue(self.state.exists())
        self.fail_delete = False
        clat.reconcile(self.state, [])
        self.assertFalse(self.table)

    def test_failed_add_is_not_recorded(self):
        self.fail_add = True
        with self.assertRaises(RuntimeError):
            self.sync()
        self.assertFalse(self.state.exists())

    def test_missing_prefix_preserves_current_route(self):
        self.sync()
        self.prefix = ''
        with self.assertRaisesRegex(RuntimeError, 'no NAT64 prefix'):
            self.sync()
        self.assertEqual(self.table, {DEST: ITEM})

    def test_duplicate_endpoints(self):
        self.endpoints *= 2
        self.sync()
        self.assertEqual(len(self.mutations), 1)


class Translation(unittest.TestCase):
    def test_rfc6052_table_1(self):
        for prefix, expected in [
            ('2001:db8::/32', '2001:db8:c000:221::'),
            ('2001:db8:100::/40', '2001:db8:1c0:2:21::'),
            ('2001:db8:122::/48', '2001:db8:122:c000:2:2100::'),
            ('2001:db8:122:300::/56', '2001:db8:122:3c0:0:221::'),
            ('2001:db8:122:344::/64', '2001:db8:122:344:c0:2:2100:0'),
            ('2001:db8:122:344::/96', '2001:db8:122:344::c000:221'),
        ]:
            with self.subTest(prefix=prefix):
                self.assertEqual(clat.synthesize(prefix, '192.0.2.33'), expected)

    def test_invalid_prefix_rejected(self):
        with self.assertRaises(ValueError):
            clat.synthesize('2001:db8::/80', '192.0.2.33')


if __name__ == '__main__':
    unittest.main()
