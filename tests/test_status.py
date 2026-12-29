"""Exercise a generated SwiftBar plugin with mocked status and network state.

Usage: python3 tests/test_status.py /path/to/generated-plugin.sh /path/to/daemon
"""
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

plugin, daemon = [Path(p).read_text() for p in sys.argv[1:]]
with tempfile.TemporaryDirectory(prefix='wireguard-status-test-') as tmp:
    root = Path(tmp)
    status, mapping, marker = [root / n for n in ('status', 'mapping', 'rebuild-disabled')]
    def executable(name, content):
        path = root / name
        path.write_text('#!/bin/sh\n' + content)
        path.chmod(0o700)
        return str(path)
    launchctl = executable('launchctl', '''
[ "$1" = print-disabled ] || exit 99
if [ "$TEST_DISABLED" = 1 ]; then
  echo '"local.wireguard.wg0" => disabled'
fi
exit 0
''')
    ifconfig = executable('ifconfig', '''
[ "$1" = utun4 ] && [ "$TEST_INTERFACE_UP" = 1 ]
''')
    source = re.sub(r'^\s*status_file=.*$', 'status_file=' + shlex.quote(str(status)), plugin, flags=re.M)
    source = source.replace('/var/run/wireguard/$interface.name', str(mapping))
    source = source.replace('/var/run/wireguard-$manager_interface.launchd-disabled-before-activation', str(marker))
    source = re.sub(r'^\s*launchd_label=.*$', 'launchd_label=local.wireguard.wg0', source, flags=re.M)
    source = source.replace('/sbin/ifconfig', ifconfig).replace('/bin/launchctl', launchctl)
    source = source.replace('/var/run/wifi-wireguard-portal.json', str(root / 'portal.json'))
    source = source.replace('/var/run/wifi-wireguard-portal.open', str(root / 'portal.open'))
    source = source.replace('/var/run/wifi-wireguard-pf.json', str(root / 'firewall.json'))
    # No query to any other live WireGuard interface is permitted.
    assert 'wg show' not in source
    for name, state, reason, mapped, present, disabled, rebuilding, expected in [
        ('starting interface is not connected', 'down', 'starting', True, True, False, False, ('down', 'starting')),
        ('disabled overrides old connected status', 'up', 'connected', True, True, True, False, ('down', 'disabled')),
        ('rebuild preserves disabled while launchd enables job', 'up', 'connected', True, True, False, True, ('down', 'disabled')),
        ('unrelated tunnel cannot set status up', 'down', 'disabled', False, True, False, False, ('down', 'disabled')),
        ('lost interface invalidates connected status', 'up', 'connected', True, False, False, False, ('down', 'stopped')),
        ('missing mapping invalidates connected status', 'up', 'connected', False, True, False, False, ('down', 'stopped')),
        ('connected status remains connected', 'up', 'connected', True, True, False, False, ('up', 'connected')),
        ('DNS failure keeps the tunnel', 'up', 'dns_failed', True, True, False, False, ('up', 'dns_failed')),
        ('degraded status remains degraded', 'up', 'degraded', True, True, False, False, ('up', 'degraded')),
    ]:
        actual = 'utun4' if mapped else ''
        status.write_text(f'state={state}\nreason={reason}\nactual_interface={actual}\nlast_handshake=0\nupdated_at=0\n')
        mapping.unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        if mapped:
            mapping.write_text('utun4\n')
        if rebuilding:
            marker.touch()
        result = subprocess.run(['/bin/bash'], input=source, text=True, capture_output=True, check=True,
                                env=dict(os.environ, TEST_DISABLED=str(int(disabled)),
                                         TEST_INTERFACE_UP=str(int(present))))
        assert f'State: {expected[0]}\nReason: {expected[1]}\n' in result.stdout, result.stdout
        if reason == 'dns_failed':
            assert 'Tunnel works, but macOS DNS failed' in result.stdout
            assert 'Captive portal unavailable' in result.stdout
        if rebuilding:
            assert 'Rebuild in progress' in result.stdout
            assert 'param1=select' not in result.stdout
        print('PASS:', name)

    # Exercise the real early-exit branch while replacing network/status functions.
    before, after = daemon.split('    # nix-darwin may bootstrap', 1) if '    # nix-darwin may bootstrap' in daemon else daemon.split('# nix-darwin may bootstrap', 1)
    guard = after.split('trap cleanup EXIT', 1)[0]
    guard = re.sub(r'/var/run/wireguard-[^\s\x27]+\.launchd-disabled-before-activation', str(marker), guard)
    marker.touch()
    script = '''set -eu
log() { :; }
wifi_profile_id() { echo test; }
write_status() { echo "$1:$2"; }
# nix-darwin may bootstrap''' + guard + '\necho UNEXPECTED_START\n'
    bash = daemon.splitlines()[0][2:]
    result = subprocess.run([bash], input=script, capture_output=True, text=True, check=True)
    assert result.stdout == 'down:disabled\n', result.stdout
    print('PASS: daemon refuses to start during a rebuild preserving manual disable')
