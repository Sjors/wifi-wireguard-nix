"""Run against built daemon and stop scripts; all network operations are mocked.

Usage: python3 tests/test_shutdown.py /nix/store/...-wireguard-daemon-wg0 \
    /nix/store/...-wireguard-stop-wg0
"""
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time


def executable(path, content):
    path.write_text(content)
    path.chmod(0o700)
    return str(path)


def main():
    daemon, stop = [Path(p).read_text() for p in sys.argv[1:]]
    bash = daemon.splitlines()[0][2:]
    for source in (daemon, stop):
        subprocess.run([bash, '-n'], input=source, text=True, check=True)
    with tempfile.TemporaryDirectory(prefix='wireguard-shutdown-test-') as tmp:
        root = Path(tmp)
        # Exercise the generated daemon's real traps and pause_loop. Replace
        # its main loop and network functions so no privileged action can run.
        header = daemon.split('    while true; do')[0] if '    while true; do' in daemon else daemon.split('\nwhile true; do')[0]
        prefix, traps = header.split('trap cleanup EXIT', 1)
        script = prefix + '''
bring_down() { echo CLEANED >> "$TEST_EVENTS"; }
write_status() { echo "$1:$2" >> "$TEST_EVENTS"; }
wifi_profile_id() { echo test; }
trap cleanup EXIT
''' + traps + '''
echo READY >> "$TEST_EVENTS"
pause_loop
echo RESUMED >> "$TEST_EVENTS"
'''
        runner = root / 'daemon.sh'
        runner.write_text(script)
        events = root / 'events'
        proc = subprocess.Popen([bash, str(runner)], env=dict(os.environ, TEST_EVENTS=str(events)),
                                stdout=subprocess.DEVNULL, start_new_session=True)
        try:
            deadline = time.monotonic() + 3
            while not events.exists() or 'READY' not in events.read_text():
                assert time.monotonic() < deadline, 'daemon did not reach its wait'
                time.sleep(.02)
            proc.terminate()
            assert proc.wait(timeout=3) == 0
            text = events.read_text()
            assert text.count('CLEANED') == 1, text
            assert text.endswith('down:stopped\n') and 'RESUMED' not in text, text
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        print('PASS: TERM interrupts sleep, cleans up once, and never resumes the loop')

        networksetup = executable(root / 'networksetup', '#!' + sys.executable + '\n' + '''
import json, os, sys
from pathlib import Path
p = Path(os.environ['TEST_DNS'])
d = json.loads(p.read_text())
a = sys.argv[1:]
if a[0] == '-listallnetworkservices':
    print('An asterisk (*) denotes that a network service is disabled.')
    print('\\n'.join(d))
elif a[0] == '-getdnsservers':
    print('\\n'.join(d[a[1]]) or 'No DNS servers set')
elif a[0] == '-setdnsservers':
    assert a[2:] == ['Empty']
    if os.environ.get('TEST_DNS_FAIL') == '1':
        sys.exit(1)
    d[a[1]] = []
    p.write_text(json.dumps(d))
elif a[0] == '-setsearchdomains':
    assert a[2:] == ['Empty']
else:
    raise AssertionError(a)
''')
        launchctl = executable(root / 'launchctl', '''#!/bin/sh
case "$1" in
  print) [ -n "$TEST_DAEMON_PID" ] && echo "pid = $TEST_DAEMON_PID" ;;
  disable|bootout) exit 0 ;;
  *) exit 99 ;;
esac
''')
        config = root / 'wg0.conf'
        config.write_text('[Interface]\nDNS = 192.0.2.53, 2001:db8::53\n[Peer]\n')
        status, log, dns = root / 'status', root / 'log', root / 'dns.json'
        script = stop.replace('/etc/wireguard/wg0.conf', str(config))
        script = re.sub(r'^status_file=.*$', 'status_file=' + shlex.quote(str(status)), script, flags=re.M)
        script = re.sub(r'^exec >> .*$', 'exec >> ' + shlex.quote(str(log)) + ' 2>&1', script, flags=re.M)
        script = script.replace('/bin/launchctl', launchctl).replace('/usr/sbin/networksetup', networksetup)
        script = script.replace('/var/run/wireguard/$interface.name', str(root / 'absent.name'))
        script = script.replace('clat_routes cleanup', ': # CLAT tested separately')
        script = script.replace('/var/run/wireguard/$mapped.sock', str(root / 'mock.sock'))
        script = script.replace('/sbin/ifconfig -l', "printf 'lo0 en0'")
        script = re.sub(r'/nix/store/[^ ]+/bin/wg-quick down', 'false', script)
        runner.write_text(script)
        for late_writer in (False, True):
            stale = {'Wi-Fi': ['192.0.2.53'], 'iPhone USB': ['2001:db8::53'], 'Custom': ['198.51.100.53']}
            dns.write_text(json.dumps(stale))
            env = dict(os.environ, TEST_DNS=str(dns), TEST_DAEMON_PID='')
            if late_writer:
                # Simulate an old daemon/monitor completing after bootout.
                child = subprocess.Popen([sys.executable, '-c',
                    'import time; from pathlib import Path; time.sleep(.4); '
                    f'Path({str(dns)!r}).write_text({json.dumps(stale)!r}); '
                    f'Path({str(status)!r}).write_text("state=up\\n")'])
                reaper = threading.Thread(target=child.wait)
                reaper.start()
                env['TEST_DAEMON_PID'] = str(child.pid)
            subprocess.run([bash, str(runner)], env=env, timeout=5, check=True)
            if late_writer:
                reaper.join()
            assert json.loads(dns.read_text()) == {'Wi-Fi': [], 'iPhone USB': [], 'Custom': ['198.51.100.53']}
            assert 'state=down\nreason=disabled\n' in status.read_text()
            print('PASS: final cleanup waits for old daemon' if late_writer else
                  'PASS: stale DNS cleared without an interface; unrelated DNS preserved')
        subprocess.run([bash, str(runner)], env=dict(env, TEST_DAEMON_PID=''), timeout=5, check=True)
        assert json.loads(dns.read_text())['Custom'] == ['198.51.100.53']
        print('PASS: repeated disable is harmless')

        mapping = root / 'absent.name'
        mapping.write_text('utun8\n')
        sock = root / 'mock.sock'
        sock.touch()
        assert subprocess.run([bash, str(runner)], env=dict(env, TEST_DAEMON_PID=''), timeout=5).returncode
        assert mapping.exists()
        sock.unlink()
        subprocess.run([bash, str(runner)], env=dict(env, TEST_DAEMON_PID=''), timeout=5, check=True)
        assert not mapping.exists() and 'reason=disabled' in status.read_text()
        print('PASS: an orphaned mapping no longer blocks cleanup or profile changes')

        dns.write_text(json.dumps(stale))
        result = subprocess.run([bash, str(runner)], env=dict(env, TEST_DAEMON_PID='', TEST_DNS_FAIL='1'),
                                timeout=5)
        assert result.returncode == 1
        assert 'cleanup command failed' in log.read_text()
        print('PASS: failed DNS cleanup prevents a successful stop')


if __name__ == '__main__':
    main()
