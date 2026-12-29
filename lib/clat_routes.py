"""Maintain narrow NAT64 endpoint bypasses for Darwin wg-quick (no secrets read)."""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile


def run(*args, check=True):
    result = subprocess.run(args, text=True, capture_output=True, timeout=10)
    if check and result.returncode:
        raise RuntimeError(f'{args[0]} {args[1]}: {result.stderr.strip()}')
    return result


def fields(output):
    return dict(re.findall(r'^\s*([\w ]+):\s*(.*?)\s*$', output, re.M))


def synthesize(prefix, endpoint):
    """RFC 6052: skip the reserved u octet for prefixes shorter than /96."""
    network = ipaddress.IPv6Network(prefix)
    if network.prefixlen not in (32, 40, 48, 56, 64, 96):
        raise ValueError(f'unsupported NAT64 prefix length: {network.prefixlen}')
    data = bytearray(network.network_address.packed)
    offset = network.prefixlen // 8
    for octet in ipaddress.IPv4Address(endpoint).packed:
        if offset == 8:
            offset += 1
        data[offset] = octet
        offset += 1
    return str(ipaddress.IPv6Address(bytes(data)))


def desired_routes(mapping, wg):
    actual = mapping.read_text().strip()
    if not re.fullmatch(r'utun\d+', actual):
        raise ValueError('invalid Darwin WireGuard interface mapping')
    # This deliberately uses only endpoints, never `wg show ... dump`.
    endpoints = run(wg, 'show', actual, 'endpoints').stdout
    desired = []
    for line in endpoints.splitlines():
        endpoint = line.split()[-1]
        if endpoint == '(none)' or endpoint.startswith('['):
            continue
        address = str(ipaddress.IPv4Address(endpoint.rsplit(':', 1)[0]))
        for item in endpoint_routes(address):
            if item not in desired:
                desired.append(item)
    return desired


def endpoint_routes(address):
    desired = []
    route = fields(run('/sbin/route', '-n', 'get', '-inet', address).stdout)
    device = route['interface']
    if device.startswith('utun'):
        raise RuntimeError('IPv4 endpoint bypass is missing')
    interface = run('/sbin/ifconfig', '-v', device).stdout
    if not re.search(r'\bCLAT46\b', interface):
        return []
    prefixes = re.findall(r'nat64 prefix\s+(\S+)\s+prefixlen\s+(\d+)', interface)
    if not prefixes:
        raise RuntimeError(f'CLAT active on {device} but no NAT64 prefix available')
    physical = fields(run('/sbin/route', '-n', 'get', '-inet6',
                          '-ifscope', device, 'default').stdout)
    gateway = physical['gateway']
    ipaddress.IPv6Address(gateway.split('%', 1)[0])
    if physical['interface'] != device:
        raise RuntimeError('physical IPv6 gateway interface mismatch')
    for prefix, length in prefixes:
        item = {'destination': synthesize(f'{prefix}/{length}', address),
                'gateway': gateway, 'interface': device}
        if item not in desired:
            desired.append(item)
    return desired


def current_route(item):
    result = run('/sbin/route', '-n', 'get', '-inet6', item['destination'], check=False)
    if result.returncode:
        raise RuntimeError(f'cannot inspect route to {item["destination"]}')
    return fields(result.stdout)


def matches(current, item):
    return (current.get('destination') == item['destination']
            and 'HOST' in current.get('flags', '').strip('<>').split(',')
            and current.get('gateway') == item['gateway']
            and current.get('interface') == item['interface'])


def save(state, owned):
    # Persist each successful mutation, so a later failed command cannot lose
    # ownership of routes already installed. This file is root-owned at runtime.
    fd, name = tempfile.mkstemp(dir=state.parent, prefix=state.name + '.')
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(owned, stream)
        os.replace(name, state)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def reconcile(state, desired):
    owned = json.loads(state.read_text()) if state.exists() else []
    for item in owned.copy():
        current = current_route(item)
        if not matches(current, item):
            # A route removed/replaced elsewhere is no longer ours to delete.
            owned.remove(item)
            save(state, owned)
        elif item not in desired:
            run('/sbin/route', '-n', 'delete', '-inet6', '-host',
                item['destination'], item['gateway'])
            owned.remove(item)
            save(state, owned)
            print(f'CLAT bypass removed: {item["destination"]}', flush=True)
    for item in desired:
        if item in owned:
            continue
        current = current_route(item)
        if matches(current, item):
            # A manually installed bypass works, but remains user-owned.
            continue
        if current.get('destination') == item['destination'] and 'HOST' in current.get('flags', ''):
            raise RuntimeError(f'conflicting host route to {item["destination"]}; leaving it untouched')
        run('/sbin/route', '-n', 'add', '-inet6', '-host',
                     item['destination'], item['gateway'])
        owned.append(item)
        save(state, owned)
        print(f'CLAT bypass added: {item["destination"]} via {item["gateway"]}', flush=True)
    if not owned and state.exists():
        state.unlink()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('sync', 'cleanup'))
    parser.add_argument('--state', required=True, type=Path)
    parser.add_argument('--mapping', required=True, type=Path)
    parser.add_argument('--wg', required=True)
    args = parser.parse_args()
    try:
        desired = desired_routes(args.mapping, args.wg) if args.action == 'sync' else []
        reconcile(args.state, desired)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
        print(f'CLAT bypass: {error}', flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
