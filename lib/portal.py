"""One private portal window. No system proxy, browser profile or general DNS."""
import asyncio
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
from urllib.parse import urljoin, urlsplit

CACHE = Path('/var/run/wifi-wireguard-portal.json')
OPEN = Path('/var/run/wifi-wireguard-portal.open')
CHECK_URL = 'http://captive.apple.com/hotspot-detect.html'


def destination(location):
    url = urljoin(CHECK_URL, location or CHECK_URL)
    parsed = urlsplit(url)
    host = parsed.hostname
    if (parsed.scheme not in ('http', 'https') or not host or parsed.username is not None
            or not re.fullmatch(r'[a-z0-9._:-]{1,253}', host)
            or len(url) > 4096 or '\\' in url or any(not 32 < ord(c) < 127 for c in url)):
        raise ValueError('unsupported portal redirect')
    port = parsed.port if parsed.port is not None else (443 if parsed.scheme == 'https' else 80)
    if not port:
        raise ValueError('invalid portal port')
    return url, host, port


def safe_address(address):
    return address and not (address.is_loopback or address.is_multicast or address.is_unspecified
                            or address.is_link_local or getattr(address, 'ipv4_mapped', None))


def network(command):
    # Recheck the underlying default route and the Wi-Fi association. The
    # VPN uses two /1 routes, leaving the physical default in place.
    for family in ('-inet', '-inet6'):
        try:
            route = command('/sbin/route', '-n', 'get', family, 'default')
        except RuntimeError:
            continue
        device = re.search(r'interface: (en[0-9]+)\s', route)
        gateway = re.search(r'gateway: (\S+)', route)
        if device and gateway:
            wifi = command('/usr/sbin/scutil', stdin=f'show State:/Network/Interface/{device[1]}/AirPort\n')
            profile = re.search(r'ProfileID : (\S+)', wifi)
            if profile:
                return [device[1], gateway[1], profile[1]]
    return None


def forget():
    OPEN.unlink(missing_ok=True)
    CACHE.unlink(missing_ok=True)


def exceptions():
    if OPEN.exists():
        window = json.loads(OPEN.read_text())
        try:
            os.kill(window['pid'], 0)  # Test process existence after abrupt shutdown.
        except ProcessLookupError:
            OPEN.unlink()
        else:
            return window['rules']
    return ''


async def authorize(reader, writer, password, host, port):
    # SOCKS5 CONNECT with mandatory username/password authentication. No
    # resolution for arbitrary requests, UDP forwarding or address fallback.
    read = reader.readexactly
    async def field():
        return await read((await read(1))[0])

    if await read(1) != b'\x05' or 2 not in await field():
        return False
    writer.write(b'\x05\x02')
    if await read(1) != b'\x01' or await field() != b'portal' or not secrets.compare_digest(
            await field(), password.encode()):
        return False
    writer.write(b'\x01\x00')
    if await read(3) != b'\x05\x01\x00':
        return False
    kind = (await read(1))[0]
    if kind == 3:
        target = (await field()).decode('ascii').lower()
    elif kind in (1, 4):
        target = str(ipaddress.ip_address(await read(4 if kind == 1 else 16)))
    else:
        return False
    return target == host and int.from_bytes(await read(2), 'big') == port


async def copy(reader, writer):
    while chunk := await reader.read(32768):
        writer.write(chunk)
        await writer.drain()


async def serve(record, update):
    url, host, port = destination(record['url'])
    address = ipaddress.ip_address(record['ip'])
    device = record['network'][0]
    index = socket.if_nametoindex(device)
    password = secrets.token_hex(24)
    active = set()

    async def handle(reader, writer):
        try:
            if not await asyncio.wait_for(authorize(reader, writer, password, host, port), 5):
                return
            if len(active) >= 16:
                return
            v6 = address.version == 6
            with socket.socket(socket.AF_INET6 if v6 else socket.AF_INET) as sock:
                # Darwin IPV6_BOUND_IF / IP_BOUND_IF. No machine-wide route.
                sock.setsockopt(socket.IPPROTO_IPV6 if v6 else socket.IPPROTO_IP,
                                125 if v6 else 25, index)
                sock.bind(('::' if v6 else '0.0.0.0', 0))
                sock.setblocking(False)
                rule = (f'pass out on {device} {"inet6" if v6 else "inet"} proto tcp '
                        f'from any port {sock.getsockname()[1]} to {address} port {port} '
                        'user 0 flags any no state tag WIFI_WG_TRANSPORT\n')
                active.add(rule)
                try:
                    update(''.join(sorted(active)))
                    await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, (str(address), port)), 8)
                    remote, upstream = await asyncio.open_connection(sock=sock)
                    writer.write(b'\x05\x00\x00\x01' + bytes(6))
                    tasks = [asyncio.create_task(copy(reader, upstream)),
                             asyncio.create_task(copy(remote, writer))]
                    try:
                        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        upstream.close()
                finally:
                    active.remove(rule)
                    update(''.join(sorted(active)))
        except (OSError, EOFError, ValueError, RuntimeError):
            pass
        finally:
            writer.close()

    async with await asyncio.start_server(handle, '127.0.0.1', 0) as server:
        config = dict(url=url, port=server.sockets[0].getsockname()[1], password=password)
        os.write(1, (json.dumps(config) + '\n').encode())
        while True:
            await asyncio.sleep(1)
            update(None)
            os.write(1, b'\n')  # Broken pipe when the window closes.
