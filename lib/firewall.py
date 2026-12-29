"""Manage one Darwin PF anchor for the system-wide WireGuard supervisor."""
import argparse
import asyncio
from contextlib import contextmanager
import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import subprocess
import sys

import dns.message

import clat_routes
import portal

ANCHOR = 'com.apple/000.wifi-wireguard'
STATE = Path('/var/run/wifi-wireguard-pf.json')
TAG = 'WIFI_WG_TRANSPORT'


def command(*args, stdin=None):
    try:
        result = subprocess.run(args, input=stdin, text=True, capture_output=True, timeout=10)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f'{args[0]} timed out') from None
    if result.returncode:
        # Never log enable tokens or wg output.
        raise RuntimeError(f'{args[0]} failed (exit {result.returncode})')
    if args[1:] in (('-E',), ('-s', 'References')):
        return result.stdout + result.stderr
    return result.stdout


def pf(*args, stdin=None):
    return command('/sbin/pfctl', *args, stdin=stdin)


def load_filter(contents):
    # Limit the transaction to this anchor's filter rules, including when
    # clearing them. Darwin requires table loading for rule optimization,
    # so disable optimization when loading only filter rules.
    pf('-a', ANCHOR, '-R', '-o', 'none', '-f', '-', stdin=contents)


def port(value):
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 65535:
        raise ValueError('invalid WireGuard port')
    return int(value)


def transport(mapping, wg):
    actual = mapping.read_text().strip()
    if not re.fullmatch(r'utun[0-9]+', actual):
        raise ValueError('invalid tunnel mapping')
    # Match Darwin wg-quick's stale mapping check before exempting a utun.
    sock = mapping.with_name(actual + '.sock')
    if not sock.is_socket() or abs(int(sock.stat().st_mtime) - int(mapping.stat().st_mtime)) >= 2:
        raise ValueError('stale tunnel mapping')
    listen = port(command(wg, 'show', actual, 'listen-port').strip())
    endpoints = command(wg, 'show', actual, 'endpoints')
    peers = set()
    for line in endpoints.splitlines():
        _, endpoint = line.split()
        if endpoint == '(none)':
            continue
        host, number = endpoint.rsplit(':', 1)
        if '%' in host:
            raise ValueError('scoped endpoints are unsupported')
        address = ipaddress.ip_address(host.removeprefix('[').removesuffix(']'))
        peers.add((address, port(number)))
        if address.version == 4:
            for item in clat_routes.endpoint_routes(str(address)):
                peers.add((ipaddress.IPv6Address(item['destination']), port(number)))
    if not peers:
        raise ValueError('no configured WireGuard endpoint')
    return actual, listen, peers


def rules(actual=None, listen=None, peers=(), probe=None):
    # We run first. Only the deny is quick, so later filters can still veto
    # every exception. Do not create floating pass states across interfaces.
    allowed = [
        'on lo0 all',
        'inet proto udp from any port 68 to any port 67',
        'inet6 proto udp from any port 546 to any port 547',
        'inet6 proto ipv6-icmp all icmp6-type { 133, 135, 136 }',
    ]
    if probe:
        allowed.append(probe)
    for address, remote in sorted(peers, key=str):
        family = 'inet6' if address.version == 6 else 'inet'
        allowed.append(f'{family} proto udp from any port {listen} to {address} port {remote}')
    skip = f' on ! {actual}' if actual else ''
    # Fail blocked TCP connects promptly, so a resolver can try its next
    # candidate instead of waiting for a silent packet drop to time out.
    return ''.join(f'pass out {match} no state tag {TAG}\n' for match in allowed) + (
        f'block return-rst out quick{skip} proto tcp all ! tagged {TAG}\n'
        f'block drop out quick{skip} all ! tagged {TAG}\n')


def check_parent():
    filters = [line.strip() for line in pf('-s', 'rules').splitlines()
               if line.strip() and not line.startswith(('scrub ', 'scrub-anchor '))]
    if not filters or filters[0] != 'anchor "com.apple/*" all':
        raise RuntimeError('expected com.apple/* as the first active PF filter')
    children = {name.removeprefix('com.apple/')
                for name in pf('-a', 'com.apple', '-s', 'Anchors').split()}
    for child in children:
        if child < ANCHOR.split('/')[1]:
            raise RuntimeError('another PF anchor precedes the WireGuard filter')
    return ANCHOR.split('/')[1] in children


def local_addresses(actual):
    device = None
    addresses = set()
    for line in command('/sbin/ifconfig', '-a').splitlines():
        if line and not line[0].isspace():
            device = line.split(':')[0]
        match = re.match(r'\s+inet6?\s+(\S+)', line)
        if match and device not in ('lo0', actual):
            address = ipaddress.ip_address(match[1].split('%')[0])
            if not address.is_loopback and not address.is_unspecified:
                addresses.add(str(address))
    if not device:
        raise RuntimeError('could not enumerate local interfaces')
    return addresses


def reference_exists(token):
    return any(len(fields) >= 3 and fields[2] == token
               for fields in map(str.split, pf('-s', 'References').splitlines()))


def apply(state, tunnel=()):
    # PF can still list our anchor after release emptied its rules. An
    # anchor name alone neither proves ownership nor means filtering is active.
    existing = pf('-a', ANCHOR, '-s', 'rules').strip() if check_parent() else ''
    previous = json.loads(state.read_text()) if state.exists() else {}
    if existing and not state.exists():
        raise RuntimeError('refusing to replace unowned PF filter rules')
    if not existing:
        previous.pop('addresses', None)
    token = previous.get('token')
    if token and not reference_exists(token):
        token = None
    # Load before enabling so the first PF reference starts with rules in place.
    # A failed atomic replacement leaves the previous ruleset in effect.
    if not state.exists():
        portal.forget()
        clat_routes.save(state, {})
    if portal.CACHE.exists() and json.loads(portal.CACHE.read_text())['network'] != portal.network(command):
        portal.forget()
    base = rules(*tunnel)
    load_filter(portal.exceptions() + base)
    if not token:
        output = pf('-E')
        match = re.search(r'^Token\s*:\s*([0-9]+)\s*$', output, re.M)
        if not match:
            raise RuntimeError('cannot identify PF enable reference')
        token = match[1]
        previous = {}
        clat_routes.save(state, {'token': token})
    if not re.search(r'^block drop out quick\b.*! tagged', pf('-a', ANCHOR, '-s', 'rules'), re.M):
        raise RuntimeError('PF block missing after load')
    if not re.search(r'^Status: Enabled\b', pf('-s', 'info'), re.M):
        raise RuntimeError('PF is disabled')
    actual = tunnel[0] if tunnel else None
    addresses = local_addresses(actual)
    # Preexisting states bypass new rules. Target only local off-tunnel
    # addresses in both directions. Never flush the system state table.
    for address in sorted(addresses.difference(previous.get('addresses', []))):
        pf('-k', address)
        pf('-k', '::/0' if ':' in address else '0.0.0.0/0', '-k', address)
    clat_routes.save(state, {'token': token, 'addresses': sorted(addresses), 'base': base})


def release(state):
    portal.forget()
    if not state.exists():
        return
    token = json.loads(state.read_text()).get('token')
    load_filter('')
    if token and reference_exists(token):
        pf('-X', token)
    state.unlink()


@contextmanager
def probe_socket(address, service):
    # Bind first. Only the root probe's exact socket can use the exception.
    udp = service == 53
    family = 'inet6' if address.version == 6 else 'inet'
    proto = 'udp' if udp else 'tcp'
    with socket.socket(socket.AF_INET6 if address.version == 6 else socket.AF_INET,
                       socket.SOCK_DGRAM if udp else socket.SOCK_STREAM) as sock:
        sock.settimeout(2)
        sock.bind(('::' if address.version == 6 else '0.0.0.0', 0))
        local = sock.getsockname()[1]
        exception = (f'{family} proto {proto} from any port {local} to {address} '
                     f'port {service} user 0' + ('' if udp else ' flags any'))
        load_filter(rules(probe=exception))
        try:
            sock.connect((str(address), service))
            yield sock
        finally:
            load_filter(rules())


def probe_address(server, kind, host='captive.apple.com'):
    query = dns.message.make_query(host.rstrip('.') + '.', kind)
    with probe_socket(server, 53) as sock:
        sock.sendall(query.to_wire())
        answer = dns.message.from_wire(sock.recv(4096))
    if query.is_response(answer) and not answer.rcode():
        records = answer.resolve_chaining().answer
        if records:
            return ipaddress.ip_address(records[0].address)
    return None


def remember_portal(location, server, kind, address, network):
    if not network or portal.network(command) != network:
        return
    url, host, _ = portal.destination(location)
    if host != 'captive.apple.com':
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = probe_address(server, kind, host)
    if portal.safe_address(address) and str(address) not in local_addresses(None):
        clat_routes.save(portal.CACHE, {'url': url, 'ip': str(address), 'network': network})


def portal_check():
    network = portal.network(command)
    # Only use the default resolver after tunnel DNS cleanup. Neither the
    # native resolver nor a proxy gets a general exception. Never follow redirects.
    config = command('/usr/sbin/scutil', '--dns').split('resolver #2', 1)[0]
    servers = re.findall(r'nameserver\[\d+\]\s*:\s*(\S+)', config)
    for value in servers[:2]:
        if '%' in value:
            continue
        server = ipaddress.ip_address(value)
        for kind in (('AAAA', 'A') if server.version == 6 else ('A', 'AAAA')):
            try:
                address = probe_address(server, kind)
                if not portal.safe_address(address) or str(address) in local_addresses(None):
                    continue
                with probe_socket(address, 80) as sock:
                    sock.sendall(b'GET /hotspot-detect.html HTTP/1.0\r\nHost: captive.apple.com\r\n\r\n')
                    with http.client.HTTPResponse(sock) as response:
                        response.begin()
                        if response.status == 200 and b'Success' in response.read(8192):
                            return 'reachable'
                        location = response.getheader('Location') if 300 <= response.status < 400 else None
                try:
                    remember_portal(location, server, kind, address, network)
                except (ValueError, OSError, dns.exception.DNSException):
                    pass
                return 'captive'
            except (OSError, dns.exception.DNSException, http.client.HTTPException):
                continue
    return 'unknown'


def detect_portal(state):
    apply(state)
    if portal.OPEN.exists():
        return 'captive'

    def deadline(*_):
        raise ProbeDeadline()

    class ProbeDeadline(Exception):
        pass

    signal.signal(signal.SIGALRM, deadline)
    signal.alarm(10)
    try:
        return portal_check()
    except ProbeDeadline:
        return 'unknown'
    finally:
        signal.alarm(0)
        load_filter(rules())


@contextmanager
def locked():
    with STATE.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def close_window():
    if portal.OPEN.exists():
        portal.OPEN.unlink()
        if STATE.exists():
            load_filter(json.loads(STATE.read_text())['base'])


def open_window():
    if os.isatty(1):
        raise RuntimeError('use the portal menu action')
    session = secrets.token_hex(16)
    with locked():
        record = json.loads(portal.CACHE.read_text())
        if not STATE.exists() or record['network'] != portal.network(command):
            raise RuntimeError('portal network changed')
        close_window()
        clat_routes.save(portal.OPEN, {'session': session, 'pid': os.getpid(), 'rules': ''})

    def owns_window():
        return portal.OPEN.exists() and json.loads(portal.OPEN.read_text())['session'] == session

    def update(extra):
        # Serialize only rule replacement. The supervisor must remain free to
        # reconnect while the window and its in-memory cookie store stay open.
        with locked():
            if not owns_window():
                raise RuntimeError('portal session ended')
            if record['network'] != portal.network(command):
                close_window()
                portal.forget()
                raise RuntimeError('portal network changed')
            if extra is not None:
                base = json.loads(STATE.read_text())['base']
                clat_routes.save(portal.OPEN, {'session': session, 'pid': os.getpid(), 'rules': extra})
                load_filter(extra + base)

    try:
        asyncio.run(portal.serve(record, update))
    except BrokenPipeError:
        pass
    finally:
        with locked():
            if owns_window():
                close_window()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('hold', 'sync', 'release', 'portal', 'open', 'close'))
    parser.add_argument('--mapping', type=Path)
    parser.add_argument('--wg')
    args = parser.parse_args()
    try:
        if args.action == 'sync' and not (args.mapping and args.wg):
            parser.error('sync requires --mapping and --wg')
        if args.action == 'open':
            open_window()
            return 0
        with locked():
            if args.action in ('sync', 'release'):
                action = 'sync' if args.action == 'sync' else 'restore'
                try:
                    output = command(str(Path(__file__).with_name('resolver')), action,
                                     stdin=sys.stdin.read() if action == 'sync' else '')
                    if output:
                        print(output.strip())
                except (RuntimeError, OSError) as error:
                    # A resolver error must not prevent PF refresh or release.
                    print(f'DNS {action} failed: {error}', file=sys.stderr)
            if args.action == 'close':
                close_window()
            elif args.action == 'release':
                release(STATE)
            elif args.action == 'portal':
                print(detect_portal(STATE))
            else:
                tunnel = transport(args.mapping, args.wg) if args.action == 'sync' else ()
                apply(STATE, tunnel)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.TimeoutExpired) as error:
        print(f'WireGuard firewall {args.action}: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
