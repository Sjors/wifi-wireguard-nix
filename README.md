# wifi-wireguard-nix

Reusable nix-darwin and Home Manager modules for running WireGuard on macOS with Wi-Fi-aware behavior.

**100% vibe coded, be careful when using this**

The Darwin module runs a foreground `wg-quick` supervisor under launchd. It can keep a tunnel down on selected Wi-Fi networks, avoid re-enabling during captive portal or offline states, reset WireGuard DNS when the tunnel is down, and preserve a manual `launchctl disable` across rebuilds.

The Home Manager module installs an optional SwiftBar plugin that displays daemon status and can enable or disable the launchd service through `sudo`.

## What This Flake Does Not Manage

This flake does not generate WireGuard private keys or peer configuration. Keep your real configuration in a root-owned file such as `/etc/wireguard/wg0.conf`, or manage that file with your own secret-management setup.

It also does not include any Wi-Fi ProfileIDs by default. You provide the networks where the tunnel should stay down.

## Outputs

- `darwinModules.wifi-wireguard` / `darwinModules.default`
- `homeManagerModules.swiftbar-status` / `homeManagerModules.default`

## nix-darwin Usage

```nix
{
  inputs.wifi-wireguard-nix.url = "github:Sjors/wifi-wireguard-nix";

  outputs = { nix-darwin, nixpkgs, wifi-wireguard-nix, ... }: {
    darwinConfigurations.my-mac = nix-darwin.lib.darwinSystem {
      modules = [
        wifi-wireguard-nix.darwinModules.wifi-wireguard
        {
          services.wifiWireguard = {
            enable = true;
            interface = "wg0";
            configPath = "/etc/wireguard/wg0.conf";

            # Use the ProfileID values from macOS, not SSID names.
            excludedWifiProfileIds = [
              "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
            ];
          };
        }
      ];
    };
  };
}
```

Useful options:

- `services.wifiWireguard.interface`
- `services.wifiWireguard.configPath`
- `services.wifiWireguard.wifiInterface`
- `services.wifiWireguard.excludedWifiProfileIds`
- `services.wifiWireguard.launchdLabel`
- `services.wifiWireguard.statusFile`
- `services.wifiWireguard.logPath`
- `services.wifiWireguard.probe.url`
- `services.wifiWireguard.probe.expectedText`
- `services.wifiWireguard.checkInterval`
- `services.wifiWireguard.failureThreshold`
- `services.wifiWireguard.resetDnsOnDown`
- `services.wifiWireguard.preserveManualDisable`

## IPv6-only hotspots (CLAT/NAT64)

On CLAT networks, the supervisor adds IPv6 host routes for the translated IPv4
peer endpoints after `wg-quick up`, before its first tunnel probe. This prevents
the tunnel's IPv6 routes from interfering with the outer UDP transport. It uses
`wg show <mapped-interface> endpoints`, the endpoint's physical interface, that
interface's advertised NAT64 prefixes, and its scoped IPv6 default gateway.
It supports the RFC 6052 prefix lengths and does not hardcode a carrier prefix.

Routes are refreshed each supervisor interval, including after a prefix, gateway,
or endpoint change. Only individual translated endpoint addresses bypass the
VPN. The supervisor records routes it creates in
`/var/run/wireguard-<interface>.clat-routes.json` and removes them on teardown;
the shared manual-disable helper also performs this cleanup after interface loss.
Existing matching manual routes are used without taking ownership, and conflicting
host routes are left untouched with an error in the log. Failed operations are
logged and retried; network transitions can therefore take a check interval.

Run the unprivileged mocked routing tests with:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 tests/test_clat_routes.py
```

## Home Manager SwiftBar Usage

```nix
{
  imports = [ wifi-wireguard-nix.homeManagerModules.swiftbar-status ];

  programs.wifiWireguardStatus = {
    enable = true;
    interface = "wg0";
    configPath = "/etc/wireguard/wg0.conf";
    installSwiftBar = true;
  };
}
```

The plugin reads the status file written by the Darwin daemon and checks this tunnel's mapped interface and launchd state. Starting and disabled states are never promoted to connected merely because an interface exists. Rebuilds preserving a manual disable suppress tunnel startup until activation finishes. When `enableSystemControl` is true, it shows Enable/Disable actions that call `sudo`.

Disable waits for the supervisor to exit before performing a final tunnel DNS
cleanup and writing the disabled status. This also repairs leftover tunnel DNS
when the interface has already disappeared (including after reboot). Only network
services whose configured DNS contains a resolver from the tunnel config are
reset. The daemon, menu, and rebuild cleanup share this implementation. If you
set `services.wifiWireguard.resetDnsOnDown = false`, also set
`programs.wifiWireguardStatus.resetDnsOnDown = false`.

## Finding Wi-Fi ProfileIDs

On macOS the daemon compares ProfileIDs, not SSIDs. One way to inspect the current Wi-Fi ProfileID is:

```sh
sudo sh -c "printf 'show State:/Network/Interface/en0/AirPort\n' | /usr/sbin/scutil"
```

Look for the `ProfileID` field and put that value in `excludedWifiProfileIds`.

## Manual Control

Disable and keep disabled across rebuilds:

```sh
sudo launchctl disable system/local.wireguard.wg0
sudo launchctl bootout system/local.wireguard.wg0
sudo wg-quick down /etc/wireguard/wg0.conf
```

Enable again:

```sh
sudo launchctl enable system/local.wireguard.wg0
sudo launchctl kickstart -k system/local.wireguard.wg0
```

Adjust the label and config path for your `interface` if you do not use `wg0`.

## Troubleshooting

The system daemon writes a shared log at `services.wifiWireguard.logPath`
(default `/var/log/wireguard-<interface>.log`), readable by all local users.
For example, a local user can follow the `wg0` tunnel with:

```sh
tail -f /var/log/wireguard-wg0.log
```

The background `wireguard-go` process also writes its runtime errors to this log,
including failures to send packets or read the tunnel device.

Supervisor messages include UTC timestamps. Failed probes distinguish direct
connectivity from tunnel connectivity and record curl's exit code and error,
HTTP status, local/remote IPs, DNS/connect/response timings, and redirect count.
Recovery is logged after failures; routine successful probes stay quiet.

Before a health-triggered disconnect, and on the first failed direct probe,
the daemon records default routes, DNS resolvers, and the tunnel's MTU,
peer endpoints, latest handshake timestamps, and transfer counters when its
interface mapping exists. Tunnel teardown and DNS reset errors are also logged.
These diagnostics do not change the probe or reconnect policy. Response bodies
and WireGuard private/preshared keys are not included; logs do contain network
addresses and public peer keys.

A manual disable is preserved across rebuilds. Re-enable explicitly when ready
to reproduce a failure, then inspect the timestamped failures before teardown.

## Shutdown regression checks

After building a consuming Darwin configuration, run:

```sh
python3 tests/test_shutdown.py /nix/store/...-wireguard-daemon-wg0 /nix/store/...-wireguard-stop-wg0
```

Use the daemon path from `config.launchd.daemons.wireguard-<interface>.command`
and the stop script referenced in `config.system.activationScripts.postActivation.text`.
The tests mock networking commands and verify prompt TERM handling, cleanup after
interface loss, preservation of unrelated DNS, and waiting for a late daemon exit
before writing the final disabled status. They do not require root or change networking.

## Continuous integration

GitHub Actions runs all three regression suites on a native macOS runner for
pushes and pull requests. Nix generates a generic `wg0` daemon, stop helper, and
SwiftBar plugin from the real modules. The job also runs `deadnix` and
`actionlint`. It never activates a Darwin configuration or creates a real tunnel.

Run the same job locally from this repository's root on macOS:

```sh
nix run ./tests --no-update-lock-file
```

The separate test flake pins nixpkgs, nix-darwin, and Home Manager in
`tests/flake.lock`; the public module flake remains dependency-free. CI caches
the Nix store by OS, architecture, dependency lock, and source hashes, with
fallback keys for reusing dependencies after source changes. Tests run even on
a cache hit. Update the test dependencies explicitly with:

```sh
nix flake update --flake ./tests
```
