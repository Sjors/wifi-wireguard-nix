# wifi-wireguard-nix

Reusable nix-darwin and Home Manager modules for running WireGuard on macOS
with Wi-Fi-aware behavior.

**100% vibe coded, be careful when using this**

The Darwin module runs a foreground `wg-quick` supervisor under launchd. It
can keep a tunnel down on selected Wi-Fi networks, avoid re-enabling during
captive portal or offline states, reset WireGuard DNS when the tunnel is
down, and preserve a manual `launchctl disable` across rebuilds.

The Home Manager module installs an optional SwiftBar plugin that displays
daemon status and can select a profile or disconnect through `sudo`.

## What This Flake Does Not Manage

This flake does not generate WireGuard private keys or peer configuration.
Keep your real configuration in a root-owned file such as
`/etc/wireguard/wg0.conf`, or manage that file with your own
secret-management setup.

It also does not include any Wi-Fi ProfileIDs by default. You provide the
networks where the tunnel should stay down.

## Outputs

- `darwinModules.wifi-wireguard` / `darwinModules.default`
- `homeManagerModules.swiftbar-status` / `homeManagerModules.default`

## nix-darwin Usage

Add this fragment to an existing nix-darwin flake. It assumes you already
declare the `nixpkgs` and `nix-darwin` inputs and configure your host
platform, users, and state version. Merge the module entries into your
existing configuration.

```nix
{
  inputs.wifi-wireguard-nix.url = "github:Sjors/wifi-wireguard-nix";

  outputs = { nix-darwin, wifi-wireguard-nix, ... }: {
    darwinConfigurations.my-mac = nix-darwin.lib.darwinSystem {
      modules = [
        wifi-wireguard-nix.darwinModules.wifi-wireguard
        {
          services.wifiWireguard = {
            enable = true;
            interface = "wg0";
            configPath = "/etc/wireguard/wg0.conf";

            # Add your macOS ProfileIDs here, not SSID names.
            excludedWifiProfileIds = [ ];
          };
        }
      ];
    };
  };
}
```

Before activation, provision the existing `wg-quick` configuration at
`configPath` with root ownership and mode `0600`. Keep its contents out of
Nix expressions and the Nix store. The module installs the WireGuard tools
and, by default, creates `/etc/wireguard` with mode `0700`; it does not
create the configuration file. The logical `interface` should match the
configuration filename (`wg0.conf` here); macOS assigns the actual tunnel a
separate `utun` name.

All options below are under `services.wifiWireguard`. Paths containing
`<interface>` follow the configured logical name.

| Option | Default | Meaning |
| --- | --- | --- |
| `enable` | `false` | Enable the system-wide supervisor. |
| `interface` | `"wg0"` | Logical tunnel name. |
| `configPath` | `"/etc/wireguard/<interface>.conf"` | Existing `wg-quick` configuration. |
| `wifiInterface` | `"en0"` | Interface checked for Wi-Fi exclusions. |
| `excludedWifiProfileIds` | `[ ]` | Default Wi-Fi exclusions, inherited unless a tunnel overrides them. |
| `launchdLabel` | `"local.wireguard.<interface>"` | System LaunchDaemon label. |
| `statusFile` | `"/var/run/wireguard-<interface>.status"` | Shared daemon status. |
| `logPath` | `"/var/log/wireguard-<interface>.log"` | Shared diagnostic log. |
| `probe.url` | `"http://captive.apple.com/hotspot-detect.html"` | Connectivity probe URL. |
| `probe.expectedText` | `"Success"` | Required text in the probe response. |
| `probe.maxTime` | `15` | Probe timeout in seconds. |
| `checkInterval` | `30` | Delay in seconds between loop iterations. |
| `failureThreshold` | `2` | Consecutive tunnel probe failures before teardown. |
| `resetDnsOnDown` | `true` | Reset services using tunnel DNS to automatic DNS. |
| `manageConfigDirectory` | `true` | Create `/etc/wireguard` with root-only permissions. |
| `preserveManualDisable` | `true` | Keep a manually disabled service off across rebuilds. |

## Connection policy

### Selectable profiles

Declare the same `profiles` in `services.wifiWireguard` and
`programs.wifiWireguardStatus`. Keep `interface` and `configPath` as the default
profile and the stable supervisor identity; switching profiles does not change
the launchd label, status path, or log path. For example, in both modules:

```nix
interface = "wg0";
profiles = {
  wg0.label = "Home";
  wg0.excludedWifiProfileIds = [ "example-home-wifi-profile-id" ];
  wg1.label = "Work";
  wg1.excludedWifiProfileIds = [ ];
};
```

Profile keys must be valid wg-quick interface names (up to 15 characters).
Each profile has a `label` and a `configPath`, defaulting to
`/etc/wireguard/<profile>.conf`; the filename must match the profile key.
Provision those configurations yourself, owned by root with mode `0600`.
The default `interface`/`configPath` profile is always included, even when
`profiles` is empty. An explicit entry for that profile can override its label
and path. Each profile can also set `excludedWifiProfileIds`: `null` (the
default) inherits `services.wifiWireguard.excludedWifiProfileIds`, a list
replaces those defaults for that tunnel, and `[ ]` allows every Wi-Fi network.
These exclusions are enforced by the Darwin supervisor.

SwiftBar shows plain names and a check mark next to the connected profile.
Choosing a name stops the old supervisor, cleans up its routes and DNS, saves
the choice, and starts the new profile. Failed cleanup prevents startup of the
new profile. Unknown names or missing configuration files leave the current
tunnel untouched. Menu actions are serialized, and switches are blocked during
a rebuild preserving manual disable. **Disconnect** disables the supervisor
until a profile is selected again. Wi-Fi exclusions follow the selected profile;
every profile shares the connectivity checks.

The root-owned `selectionFile` (default
`/var/db/wifi-wireguard-<interface>/profile`) remembers the choice across reboots
and rebuilds. Match this option between both modules if overriding it.
Its parent directory is created with mode `0700` during activation. If the saved
profile is no longer declared, the next start uses the default profile.
The menu reads only the daemon's public status file; it does not read keys or
enumerate the root-only configuration directory.

### Connectivity checks

By default the supervisor keeps the tunnel down on excluded Wi-Fi profiles. Otherwise,
it checks direct connectivity before bringing the tunnel up, using the probe
URL and expected response text above. A failed direct probe leaves it
waiting for connectivity or captive portal login.

While the tunnel is up, the same probe follows the active routing
configuration. With the defaults, the first failed probe marks the
connection degraded and two consecutive failures bring it down. The
supervisor then waits for a successful direct probe before reconnecting.
Each loop sleeps for `checkInterval` after its work, so probe and setup time
add to the interval. A manual disable prevents these retries.

**With the default settings there is no kill switch.** Ordinary network access remains possible
while the tunnel is down, including during startup, on excluded networks,
and after a failed tunnel health check. The probe tests access to its URL;
with split routing, that URL may be reachable outside the VPN. Peer routes
come from your WireGuard configuration.

### Optional PF kill switch and captive portals

Set `services.wifiWireguard.killSwitch = true;` and, for the menu,
`programs.wifiWireguardStatus.killSwitch = true;`. Both default to false.
Use full-tunnel profiles with numeric peer endpoints or local host mappings.
An uncached peer hostname may prevent startup because bootstrap DNS is blocked.
Split routes outside the selected tunnel will also be blocked.

On a non-excluded network the supervisor installs the block **before**
starting WireGuard. It skips the normal direct connectivity probe. After
setup it checks the mapped utun and WireGuard control socket and refreshes
the UDP exceptions for the current listen port, peer addresses and ports,
including NAT64 translations. Failed setup and health checks trigger retries
with the block in place. Switching profiles and stopping the supervisor
retain the block. **Disconnect** and a configured exclusion restore ordinary
network access for every app.

The filter uses the first child of the active `com.apple/*` PF filter anchor.
It denies IPv4 and IPv6 egress including LAN, other tunnels and encrypted DNS.
Loopback, the managed utun, DHCP, IPv6 neighbor discovery and peer transport
remain subject to subsequent PF policies. Installing protection removes PF
states for local off-tunnel addresses in both directions. Existing connections
on those addresses can break. No global rules or state tables are flushed.

Some networks advertise encrypted resolvers separately from ordinary DNS
addresses, for example through DHCP. macOS then sends every system lookup to
them, even after wg-quick replaced the DNS addresses of the network service.
Behind the kill switch those lookups time out. Without it they bypass the
tunnel. While the kill switch is active, the supervisor moves
`EncryptedServers` aside in the dynamic DNS state of physical services. macOS
applies that only with the next DNS change of the service, so the supervisor
does it before wg-quick sets the tunnel's DNS. It restores the field on
Disconnect or exclusion unless macOS replaced the lease.

Blocked TCP connections get an immediate reset. When a system lookup fails,
the supervisor retries the HTTP probe with an A record from a configured DNS
server routed through the managed tunnel. If this succeeds, it reconnects
once behind the block to make macOS apply the tunnel's DNS again, for example
after a new lease. If lookups still fail, the menu shows `dns_failed` and the
tunnel stays up. Applications still depend on macOS resolution. To see which
resolver macOS assigned to recent lookups, run

```sh
log show --last 2m --info --predicate \
  'process == "mDNSResponder" AND eventMessage CONTAINS "DNS service"'
```

Each `Question assigned DNS service` line names an entry of the preceding
`DNS service` list. A `DoH` or `DoT` entry with `scope: uuid` is a resolver
advertised by the network.

When setup or tunnel health fails, a bounded helper queries the default
resolver for `captive.apple.com` and checks Apple's HTTP hotspot page.
It can also resolve the first redirect host. Each direct exception is scoped
to a bound root socket, protocol, destination and port. The network can see
these requests and supply an untrusted login page. A changed response is a
portal hint, never permission to unblock apps.

On identified Wi-Fi, **Allow captive portal** opens a private WebKit window
using the local Swift toolchain (macOS 14+ with Command Line Tools). A
credentialed loopback proxy pins the detected host, IP, port and underlying
interface for this window. Cross-domain redirects, third-party resources and
some login flows will fail. No global browser or DNS exception is added.
Cookies stay in memory while the window is open, including across tunnel
retries. Close it or uncheck the menu item to end the session. The root-only
portal URL can be reopened on the same network after connection. A detected
change of Wi-Fi ProfileID, gateway or interface, or release of the block,
forgets it. Networks without a recognizable redirect or ProfileID may have
no usable portal action.

**Limits and recovery.** Protection begins only after PF setup and state
cleanup succeed. Boot, leaving an excluded network, sleep and external
changes to PF or interface ownership can leave gaps before the next check.
This assumes the stock PF parent layout, without skipped physical interfaces
or conflicting stateful filters. `firewall_error` means protection could not
be verified. Check the log and inspect the active rules with
`sudo pfctl -a com.apple/000.wifi-wireguard -s rules`. Verify native DNS and
off-tunnel traffic separately on a test network. Blocking an alternate DNS
service can cause timeouts.

Use Disconnect before disabling this option or rolling back. If the menu
fails, stop the supervisor first, then release only this module's anchor
and recorded PF enable reference. Adjust the label for your installation.

```sh
sudo launchctl disable system/local.wireguard.wg0
sudo launchctl bootout system/local.wireguard.wg0
sudo /run/current-system/sw/bin/wifi-wireguard-firewall release
```

Retry Disconnect for leftover WireGuard routes or DNS. Never disable PF
globally or delete the reference file to recover.

## IPv6-only hotspots (CLAT/NAT64)

On CLAT networks, the supervisor adds IPv6 host routes for the translated
IPv4 peer endpoints after `wg-quick up`, before its first tunnel probe. This
prevents the tunnel's IPv6 routes from interfering with the outer UDP
transport. It uses `wg show <mapped-interface> endpoints`, the endpoint's
physical interface, that interface's advertised NAT64 prefixes, and its
scoped IPv6 default gateway. It supports the RFC 6052 prefix lengths and
does not hardcode a carrier prefix.

Routes are refreshed each supervisor interval, including after a prefix,
gateway, or endpoint change. Only individual translated endpoint addresses
bypass the VPN. The supervisor records routes it creates in
`/var/run/wireguard-<interface>.clat-routes.json` and removes them on
teardown; the shared manual-disable helper also performs this cleanup after
interface loss. Existing matching manual routes are used without taking
ownership, and conflicting host routes are left untouched with an error in
the log. Failed operations are logged and retried; network transitions can
therefore take a check interval.

## Home Manager SwiftBar Usage

For Home Manager integrated into nix-darwin, include its Darwin module and
pass the flake input to your Home Manager modules. Declare your
`home-manager` input alongside the other inputs and add it to the `outputs`
function arguments above. Then add these entries to the Darwin `modules`
list:

```nix
home-manager.darwinModules.home-manager
{
  home-manager.extraSpecialArgs = { inherit wifi-wireguard-nix; };
  home-manager.users.example = import ./home.nix;
}
```

Replace `example` with an existing macOS user. In that user's `home.nix`,
merge the following with their existing Home Manager settings:

```nix
{ wifi-wireguard-nix, ... }:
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

For standalone Home Manager, pass the same input through
`home-manager.lib.homeManagerConfiguration`'s `extraSpecialArgs` instead.
Launch SwiftBar and select `~/Library/Application Support/SwiftBar/Plugins`
as its plugin directory, or set `pluginPath` to a file in your existing
directory. The module installs the plugin; it does not configure SwiftBar's
preferences.

The Darwin and Home Manager options are configured independently. Match
`interface`, `configPath`, `launchdLabel`, `statusFile`, `logPath`, and
`resetDnsOnDown`, `profiles`, and `selectionFile` between them. Matching `interface` is enough for paths and
labels that retain their defaults. Each user can install the plugin, but all
control the same system-wide tunnel.

Additional options under `programs.wifiWireguardStatus`:

| Option | Default | Meaning |
| --- | --- | --- |
| `enable` | `false` | Install the status plugin. |
| `installSwiftBar` | `false` | Add SwiftBar to the Home Manager profile. |
| `enableSystemControl` | `true` | Show profile selection and Disconnect actions; the user needs sudo access. |
| `pluginPath` | `"Library/Application Support/SwiftBar/Plugins/wireguard.30s.sh"` | Plugin file relative to the user's home; the default refreshes every 30 seconds. |
| `launchdPlist` | `"/Library/LaunchDaemons/<launchdLabel>.plist"` | Plist used to bootstrap the service on enable. |

The plugin reads the status file written by the Darwin daemon and checks
this tunnel's mapped interface and launchd state. Starting and disabled
states are never promoted to connected merely because an interface exists.
Rebuilds preserving a manual disable suppress tunnel startup until
activation finishes. When `enableSystemControl` is true, it shows
profile selection and Disconnect actions that call `sudo`.

Disable waits for the supervisor to exit before performing a final tunnel
DNS cleanup and writing the disabled status. This also repairs leftover
tunnel DNS when the interface has already disappeared (including after
reboot). Only network services whose configured DNS contains a resolver from
the tunnel config are reset. The daemon, menu, and rebuild cleanup share
this implementation. If you set `services.wifiWireguard.resetDnsOnDown =
false`, also set `programs.wifiWireguardStatus.resetDnsOnDown = false`.

## Finding Wi-Fi ProfileIDs

On macOS the daemon compares ProfileIDs, not SSIDs. One way to inspect the
current Wi-Fi ProfileID is:

```sh
sudo sh -c "printf 'show State:/Network/Interface/en0/AirPort\n' | /usr/sbin/scutil"
```

Look for the `ProfileID` field and put that value in
`excludedWifiProfileIds`. Replace `en0` in the command if you configured a
different `wifiInterface`.

## Manual Control

Use the SwiftBar profile names and **Disconnect** action for
normal operation. Disconnect invokes the shared stop helper, which waits for
the supervisor, cleans up owned CLAT routes and leftover tunnel DNS, and
writes the disabled status. With `preserveManualDisable = true` (the
default), it stays disabled across rebuilds.

For terminal-only operation, use the same generated stop helper. With
`preserveManualDisable` enabled, find its absolute store path in the
activation script of your built configuration. Run this from your consuming
flake's root, replacing `my-mac` with your Darwin configuration name:

```sh
nix eval --raw .#darwinConfigurations.my-mac.config.system.activationScripts.postActivation.text
```

Locate the line ending in `-wireguard-stop-wg0` and run that absolute path
with `sudo`. For example, the following is a template: replace
`REPLACE_WITH_HASH` with the hash from that output, and use the helper from
your current built configuration.

```sh
sudo /nix/store/REPLACE_WITH_HASH-wireguard-stop-wg0
```

Using just `launchctl bootout` and `wg-quick down` skips the helper's final
cleanup, which is needed when the tunnel interface has already disappeared.

To enable again after the helper has unloaded the service:

```sh
sudo launchctl enable system/local.wireguard.wg0
sudo launchctl bootstrap system /Library/LaunchDaemons/local.wireguard.wg0.plist
sudo launchctl kickstart -k system/local.wireguard.wg0
```

The bootstrap step loads the job removed during disable. If it is already
loaded, skip that step; `sudo launchctl print system/local.wireguard.wg0`
shows whether it is loaded. Adjust the label, plist path, and helper name
for your configuration.

## Troubleshooting

The system daemon writes a shared log at `services.wifiWireguard.logPath`
(default `/var/log/wireguard-<interface>.log`), readable by all local users.
For example, a local user can follow the `wg0` tunnel with:

```sh
tail -f /var/log/wireguard-wg0.log
```

The background `wireguard-go` process also writes its runtime errors to this
log, including failures to send packets or read the tunnel device.

Supervisor messages include UTC timestamps. Failed probes distinguish direct
connectivity from tunnel connectivity and record curl's exit code and error,
HTTP status, local/remote IPs, DNS/connect/response timings, and redirect
count. Recovery is logged after failures; routine successful probes stay
quiet.

On failed probes and recovery, the daemon records a network snapshot. Each
event type (direct/tunnel, failure/recovery) is limited to one snapshot per
five minutes; prolonged failures get another snapshot after that interval.
Snapshots include default routes, effective DNS, and the tunnel's MTU, peer
endpoints, handshake timestamps, and transfer counters when available.

For the configured `wifiInterface`, snapshots also include link status, IP
addresses, interface-scoped gateways, and DHCP state and lease times. Wi-Fi
mode, signal strength, and channel are included when `wdutil info` provides
them. Missing information and command timeouts are logged explicitly; each
new diagnostic command has a three-second timeout. These fields help
distinguish a disconnected Wi-Fi link from address acquisition or tunnel
failures. Raw DHCP packets, SSIDs, BSSIDs, and unrelated radio details are
omitted from these snapshots.

A gap between checks exceeding the check interval, probe timeout, and a
15-second snapshot allowance by more than 60 seconds logs a possible sleep
or scheduling delay. This is a timing clue, not proof that the laptop slept.
Tunnel teardown and DNS reset errors are also logged.
These diagnostics do not change the probe criteria or reconnect policy.
Response bodies and WireGuard private/preshared keys are not included; logs
do contain network addresses, Wi-Fi profile IDs, and public peer keys.

A manual disable is preserved across rebuilds. Re-enable explicitly when
ready to reproduce a failure, then inspect the timestamped failures before
teardown.

## Testing and continuous integration

Run all checks from this repository's root on macOS with Nix flakes enabled:

```sh
nix run ./tests --no-update-lock-file
```

This runs `deadnix`, `actionlint`, and six regression suites covering PF rules,
portal isolation, tunnel retries, CLAT
route ownership and refresh, shutdown and DNS cleanup, SwiftBar status and
disabled startup, diagnostic filtering and transitions, and profile switching.
Nix generates a generic `wg0` supervisor with two selectable profiles, a stop
helper, and a SwiftBar plugin from the real modules.
Networking commands are mocked: the
checks need no root access, never activate a Darwin configuration, and never
create a real tunnel. They do not test live VPN connectivity.

GitHub Actions runs the same command on a native ARM64 macOS runner for
pushes and pull requests. The test flake also supports local Intel macOS
runs.

The separate test flake pins nixpkgs, nix-darwin, and Home Manager in
`tests/flake.lock`; the public module flake remains dependency-free. CI
caches the Nix store by OS, architecture, dependency lock, and source
hashes, with fallback keys for reusing dependencies after source changes.
Tests run even on a cache hit. Update the test dependencies explicitly with:

```sh
nix flake update --flake ./tests
```

### Advanced: individual regression suites

The routing suite can run directly with Python 3 from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 tests/test_clat_routes.py
```

To test scripts generated by a consuming configuration, build that
configuration first, then supply the script paths to the other suites:

```sh
python3 tests/test_shutdown.py /nix/store/...-wireguard-daemon-wg0 /nix/store/...-wireguard-stop-wg0
python3 tests/test_status.py /path/to/generated-wireguard-plugin.sh /nix/store/...-wireguard-daemon-wg0
```

These paths are placeholders. Use the daemon from
`config.launchd.daemons.wireguard-<interface>.command`, the stop helper
referenced in `config.system.activationScripts.postActivation.text` when
manual-disable preservation is enabled, and the installed plugin at the Home
Manager `programs.wifiWireguardStatus.pluginPath`. Use a generic `wg0`
configuration matching the test fixtures; the main test command builds this
automatically.
