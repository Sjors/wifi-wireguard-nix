"""Exercise generated profile controls with temporary files and mocked networking."""
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile


plugin, daemon, stop = [Path(p).read_text() for p in sys.argv[1:]]
wrapper_path = re.search(r'/nix/store/[^\s"\']+-wifi-wireguard-swiftbar-control', plugin)[0]
wrapper = Path(wrapper_path).read_text()
control_path = re.search(r'/nix/store/[^\s"\']+-wifi-wireguard-swiftbar-root-control', wrapper)[0]
control = Path(control_path).read_text()
bash = control.splitlines()[0][2:]

with tempfile.TemporaryDirectory(prefix='wireguard-profiles-test-') as tmp:
    root = Path(tmp)
    selection, status, events, lock, marker = [root / n for n in ('profile', 'status', 'events', 'lock', 'marker')]
    configs = {name: root / f'{name}.conf' for name in ('wg0', 'wg1')}
    for config in configs.values():
        config.write_text('[Interface]\n')

    def executable(name, text):
        path = root / name
        path.write_text('#!/bin/sh\n' + text)
        path.chmod(0o700)
        return str(path)

    launchctl = executable('launchctl', '''
printf '%s:%s\n' "$1" "$(cat "$TEST_SELECTION")" >> "$TEST_EVENTS"
''')
    stop_mock = executable('stop', '''
printf 'stop:%s:%s\n' "$1" "$(cat "$TEST_SELECTION")" >> "$TEST_EVENTS"
[ "$TEST_STOP_FAIL" = 0 ]
''')

    def redirect(source):
        source = re.sub(r'^\s*selection_file=.*$', 'selection_file=' + shlex.quote(str(selection)), source, flags=re.M)
        for name, path in configs.items():
            source = source.replace(f'/etc/wireguard/{name}.conf', str(path))
        return source

    script = redirect(control)
    script = re.sub(r'^\s*status_file=.*$', 'status_file=' + shlex.quote(str(status)), script, flags=re.M)
    script = re.sub(r'^\s*lock_dir=.*$', 'lock_dir=' + shlex.quote(str(lock)), script, flags=re.M)
    script = script.replace('/var/run/wireguard-wg0.launchd-disabled-before-activation', str(marker))
    script = script.replace('/bin/launchctl', launchctl)
    script = re.sub(r'/nix/store/[^\s]+-wireguard-stop-wg0', stop_mock, script)
    runner = root / 'control.sh'
    runner.write_text(script)
    subprocess.run([bash, '-n', str(runner)], check=True)

    def run(action, profile='', fail=False):
        return subprocess.run([bash, str(runner), action, profile], text=True, capture_output=True,
                              env=dict(os.environ, TEST_SELECTION=str(selection), TEST_EVENTS=str(events),
                                       TEST_STOP_FAIL=str(int(fail))))

    selection.write_text('wg0\n')
    assert run('select', 'wg1').returncode == 0
    assert events.read_text().splitlines() == ['stop:switch:wg0', 'enable:wg1', 'bootstrap:wg1', 'kickstart:wg1']
    assert selection.read_text() == 'wg1\n'
    assert selection.stat().st_mode & 0o777 == 0o600
    assert 'interface=wg1\nprofile=wg1\n' in status.read_text()
    assert not lock.exists()
    print('PASS: switching stops the old profile before persisting and starting the new one')

    for invalid in ('unknown', '../wg0', 'wg0; echo BAD'):
        events.write_text('')
        assert run('select', invalid).returncode == 64
        assert events.read_text() == '' and selection.read_text() == 'wg1\n'
    configs['wg0'].unlink()
    assert run('select', 'wg0').returncode == 1
    assert events.read_text() == '' and selection.read_text() == 'wg1\n'
    configs['wg0'].write_text('[Interface]\n')
    print('PASS: unknown profiles and missing configs leave the current tunnel untouched')

    failed = run('select', 'wg0', fail=True)
    assert failed.returncode == 1 and 'Cannot switch WireGuard profiles' in failed.stderr
    assert events.read_text() == 'stop:switch:wg1\n' and selection.read_text() == 'wg1\n'
    assert not lock.exists()
    print('PASS: failed teardown prevents selection changes and connection startup')

    for blocker in (lock, marker):
        events.write_text('')
        blocker.mkdir() if blocker == lock else blocker.touch()
        assert run('select', 'wg0').returncode == 1
        assert events.read_text() == '' and selection.read_text() == 'wg1\n'
        blocker.rmdir() if blocker == lock else blocker.unlink()
    print('PASS: concurrent controls and rebuilds block profile switching')

    # Run only the generated selection functions, never daemon or stop networking.
    for source in (daemon, stop):
        source = redirect(source)
        selector = source[source.index('selection_file='):source.index('\nload_profile\n') + len('\nload_profile\n')]
        for saved, expected in [('wg1', 'wg1'), ('removed', 'wg0'), ('', 'wg0')]:
            selection.write_text(saved + '\n')
            result = subprocess.run([bash], input='set -eu\n' + selector + '\nprintf "%s:%s" "$interface" "$config_path"\n',
                                    text=True, capture_output=True, check=True)
            assert result.stdout == f'{expected}:{configs[expected]}', result.stdout
    print('PASS: daemon and shutdown use the saved profile and fall back when it is removed')

    # Exercise the real loop with networking mocked: blocked Wi-Fi must skip
    # probes and startup, and an override must replace the inherited defaults.
    prefix = redirect(daemon).split('# nix-darwin may bootstrap', 1)[0]
    loop = daemon.split('\nwhile true; do', 1)[1]
    for saved, wifi, excluded in [
        ('wg0', 'example-default-wifi-profile-id', True),
        ('wg0', 'example-work-wifi-profile-id', False),
        ('wg1', 'example-default-wifi-profile-id', False),
        ('wg1', 'example-work-wifi-profile-id', True),
        ('wg2', 'example-default-wifi-profile-id', False),
        ('wg2', 'example-work-wifi-profile-id', False),
        ('removed', 'example-default-wifi-profile-id', True),
        ('wg0', '', False),
    ]:
        selection.write_text(saved + '\n')
        overrides = '''
log() { :; }
check_loop_gap() { :; }
wifi_profile_id() { printf '%s\\n' "$TEST_WIFI_PROFILE"; }
write_status() { printf 'STATUS:%s:%s\\n' "$1" "$2"; }
prune_stale_mapping() { :; }
actual_wireguard_interface() { :; }
ensure_fallback_dns() { :; }
probe_healthy() { echo PROBE; }
bring_up() { echo UP; }
bring_down() { echo DOWN; }
pause_loop() { exit 0; }
'''
        result = subprocess.run([bash], input=prefix + overrides + '\nwhile true; do\n' + loop,
                                text=True, capture_output=True, check=True, timeout=5,
                                env=dict(os.environ, TEST_WIFI_PROFILE=wifi))
        lines = result.stdout.splitlines()
        assert ('STATUS:down:excluded_ssid' in lines) == excluded, result.stdout
        assert ('DOWN' in lines) == excluded, result.stdout
        assert ('UP' in lines) == (not excluded), result.stdout
        assert ('PROBE' in lines) == (not excluded), result.stdout
    print('PASS: Wi-Fi exclusions inherit, replace, or clear defaults for the selected tunnel')

    # Render the real menu, mocking all queries to macOS network state.
    menu = re.sub(r'^\s*status_file=.*$', 'status_file=' + shlex.quote(str(status)), plugin, flags=re.M)
    query = executable('query', 'exit 0\n')
    menu = menu.replace('/bin/launchctl', query).replace('/sbin/ifconfig', query)
    menu = menu.replace('/var/run/wireguard-$manager_interface.launchd-disabled-before-activation', str(marker))
    for state in ('up', 'down'):
        status.write_text(f'state={state}\nreason=connected\ninterface=wg1\nprofile=wg1\nactual_interface=utun4\n')
        result = subprocess.run([bash], input=menu, text=True, capture_output=True, check=True)
        assert ('✓ Work |' in result.stdout) == (state == 'up'), result.stdout
        assert 'wg0 |' in result.stdout and 'param2=wg1' in result.stdout
        assert 'click to connect' not in result.stdout and 'Disconnect |' in result.stdout
    print('PASS: SwiftBar lists plain profile names and checks only the active tunnel')
