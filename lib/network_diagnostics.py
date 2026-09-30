"""Read-only, bounded snapshots of the physical network (no packet capture)."""

import argparse
import re
import subprocess


def command(args):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=3)
    except subprocess.TimeoutExpired:
        return "", "timed out after 3s"
    except OSError as error:
        return "", str(error)
    if result.returncode:
        # Do not dump arbitrary tool output, which may include unrelated data.
        return "", f"unavailable (exit={result.returncode})"
    return result.stdout, None


def snapshot(interface, run=command):
    def collect(label, args, select):
        output, error = run(args)
        lines = list(select(output)) if not error else []
        if error or not lines:
            yield f"{label}: {error or 'no information available'}"
        for line in lines:
            yield f"{label}: {line.strip()}"

    yield from collect(
        f"physical interface {interface}", ["/sbin/ifconfig", interface],
        lambda text: (line for line in text.splitlines() if re.search(
            r"(^\S+: flags=|^\s+(inet6? |status:|media:))", line)),
    )
    # Preserve section labels so DHCPv4, DHCPv6 and router-advertisement states
    # remain distinguishable. Omit the embedded DHCP packet and identifiers.
    yield from collect(
        f"IP configuration {interface}",
        ["/usr/sbin/ipconfig", "getsummary", interface],
        lambda text: (line for line in text.splitlines() if re.search(
            r"^\s*(IPv4|IPv6|DHCP|DHCPv6|RTADV|ConfigMethod|State|"
            r"LeaseStartTime|LeaseExpirationTime|Router|RouterARPVerified|"
            r"LinkStatusActive|LastFailureStatus|IsPublished) :", line)),
    )
    for family in ("inet", "inet6"):
        yield from collect(
            f"physical {family} gateway {interface}",
            ["/sbin/route", "-n", "get", f"-{family}", "-ifscope", interface, "default"],
            lambda text: (line for line in text.splitlines() if re.search(
                r"^\s*(gateway|interface|flags):", line)),
        )

    def wifi_fields(text):
        # wdutil also describes other radios. Only select the Wi-Fi section,
        # and never include SSIDs, BSSIDs, saved networks or hardware addresses.
        section = text.splitlines()
        start = next((i for i, line in enumerate(section) if line.strip() == "WIFI"), None)
        if start is None:
            return
        for line in section[start + 1:]:
            if re.fullmatch(r"[A-Z][A-Z -]+", line.strip()):
                break
            if re.search(r"^\s*(Interface Name|Power|Op Mode|RSSI|Noise|Channel)\s*:", line):
                yield line

    yield from collect("Wi-Fi radio", ["/usr/bin/wdutil", "info"], wifi_fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--interface", required=True)
    args = parser.parse_args()
    for line in snapshot(args.interface):
        print(line)


if __name__ == "__main__":
    main()
