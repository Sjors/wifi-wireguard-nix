{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.wifiWireguard;
  profileSettings = import ../../lib/profiles.nix { inherit lib cfg; };
  inherit (lib)
    mkEnableOption
    mkIf
    mkOption
    types
    ;

  profileExclusions = lib.mapAttrs (
    _: profile:
    if (profile.excludedWifiProfileIds or null) == null then
      cfg.excludedWifiProfileIds
    else
      profile.excludedWifiProfileIds
  ) profileSettings.profiles;
  disabledStateFile = "/var/run/wireguard-${cfg.interface}.launchd-disabled-before-activation";

  wireguardGo = pkgs.writeShellScript "wireguard-go-logged-${cfg.interface}" ''
    # Without explicit LOG_LEVEL, wireguard-go daemonizes with /dev/null logs.
    # Use a file, not wg-quick's captured stdout pipe: the background process
    # would otherwise keep that pipe open and prevent bring_up from returning.
    export LOG_LEVEL=error
    exec ${pkgs.wireguard-go}/bin/wireguard-go "$@" >> ${lib.escapeShellArg cfg.logPath} 2>&1
  '';

  firewall = import ../../lib/firewall.nix { inherit pkgs; };

  stopWireguard = import ../../lib/stop.nix {
    inherit pkgs lib;
    inherit (cfg)
      interface
      configPath
      statusFile
      logPath
      launchdLabel
      resetDnsOnDown
      killSwitch
      profiles
      selectionFile
      ;
  };

  wireguardDaemon = pkgs.writeShellScript "wireguard-daemon-${cfg.interface}" ''
    set -eu

    interface=${lib.escapeShellArg cfg.interface}
    config_path=${lib.escapeShellArg cfg.configPath}
    status_file=${lib.escapeShellArg cfg.statusFile}
    wifi_interface=${lib.escapeShellArg cfg.wifiInterface}
    probe_url=${lib.escapeShellArg cfg.probe.url}
    probe_expect=${lib.escapeShellArg cfg.probe.expectedText}
    probe_max_time=${toString cfg.probe.maxTime}
    check_interval=${toString cfg.checkInterval}
    failure_threshold=${toString cfg.failureThreshold}
    kill_switch=${if cfg.killSwitch then "1" else "0"}
    up=0
    probe_dns_failure=0
    dns_reconnected=0
    failures=0
    captive_logged=0
    last_check_at=0
    last_direct_failure=0
    last_tunnel_failure=0
    last_direct_recovery=0
    last_tunnel_recovery=0

    ${import ../../lib/select-profile.nix {
      inherit lib;
      inherit (cfg)
        interface
        configPath
        profiles
        selectionFile
        ;
    }}

    ${import ../../lib/cleanup.nix { inherit pkgs; }}

    firewall() {
      if [ "$kill_switch" -eq 1 ]; then
        if [ "$1" = sync ]; then
          ${firewall}/bin/wifi-wireguard-firewall sync --mapping "/var/run/wireguard/$interface.name"
        else
          ${firewall}/bin/wifi-wireguard-firewall "$1"
        fi
      fi
    }

    firewall_error() {
      log "firewall failed; protection unverified, see log"
      write_status down firewall_error "$(wifi_profile_id)"
    }

    check_portal() {
      local result
      if ! result="$(firewall portal)"; then
        firewall_error
        return
      fi
      log "direct portal check: $result"
      if [ "$result" = captive ]; then
        write_status down captive "$(wifi_profile_id)"
      fi
    }

    network_diagnostics() {
      local reason="$1" actual_interface field now previous
      now="$(/bin/date +%s)"
      case "$reason" in
        direct-failed) previous=$last_direct_failure ;;
        tunnel-failed) previous=$last_tunnel_failure ;;
        direct-recovered) previous=$last_direct_recovery ;;
        tunnel-recovered) previous=$last_tunnel_recovery ;;
        *) return 0 ;;
      esac
      # Separate budgets preserve the post-teardown and recovery snapshots.
      # Retry during prolonged outages, but bound log volume when flapping.
      if [ "$previous" -ne 0 ] && [ "$now" -ge "$previous" ] && [ "$((now - previous))" -lt 300 ]; then
        return 0
      fi
      case "$reason" in
        direct-failed) last_direct_failure=$now ;;
        tunnel-failed) last_tunnel_failure=$now ;;
        direct-recovered) last_direct_recovery=$now ;;
        tunnel-recovered) last_tunnel_recovery=$now ;;
      esac
      log "diagnostics: reason=$reason tunnel_up=$up failures=$failures/$failure_threshold wifi_profile_id=$(wifi_profile_id)"
      log_command 'underlying network' ${pkgs.python3}/bin/python3 ${../../lib/network_diagnostics.py} --interface "$wifi_interface"
      log_command 'IPv4 default route' /sbin/route -n get -inet default
      log_command 'IPv6 default route' /sbin/route -n get -inet6 default
      /usr/sbin/scutil --dns 2>&1 | ${pkgs.gawk}/bin/awk '
        /resolver #|nameserver\[|if_index|flags|reach/ { print }
      ' | log_lines DNS

      # Resolve this tunnel's Darwin name; do not report an unrelated tunnel.
      actual_interface="$(cat "/var/run/wireguard/$interface.name" 2>/dev/null || true)"
      if [ -n "$actual_interface" ]; then
        /sbin/ifconfig "$actual_interface" 2>&1 | ${pkgs.gawk}/bin/awk 'NR == 1' | log_lines 'tunnel interface'
        # Explicit fields only: `wg show ... dump` includes private keys.
        for field in endpoints latest-handshakes transfer; do
          log_command "wg $actual_interface $field" ${pkgs.wireguard-tools}/bin/wg show "$actual_interface" "$field"
        done
      else
        log "diagnostics: no interface mapping for $interface"
      fi
    }

    actual_wireguard_interface() {
      local mapped_interface
      mapped_interface="$(cat "/var/run/wireguard/$interface.name" 2>/dev/null || true)"
      if [ -n "$mapped_interface" ] && /sbin/ifconfig "$mapped_interface" >/dev/null 2>&1; then
        printf '%s\n' "$mapped_interface"
      fi
    }

    latest_handshake() {
      actual_interface="$(actual_wireguard_interface)"
      if [ -z "$actual_interface" ]; then
        printf '%s\n' 0
        return 0
      fi

      ${pkgs.wireguard-tools}/bin/wg show "$actual_interface" latest-handshakes 2>/dev/null | ${pkgs.gawk}/bin/awk 'BEGIN { max = 0 } $2 > max { max = $2 } END { print max }'
    }

    write_status() {
      local mapped_interface=""
      state="$1"
      reason="$2"
      wifi_profile_id="$3"
      last_handshake=0
      if [ "$state" = "up" ]; then
        mapped_interface="$(actual_wireguard_interface)"
        last_handshake="$(latest_handshake)"
        if [ -z "$last_handshake" ]; then
          last_handshake=0
        fi
      fi

      tmp_file="$status_file.tmp"
      umask 022
      cat > "$tmp_file" <<STATUS_EOF
    state=$state
    reason=$reason
    interface=$interface
    profile=$selected_profile
    actual_interface=$mapped_interface
    wifi_profile_id=$wifi_profile_id
    last_handshake=$last_handshake
    updated_at=$(/bin/date +%s)
    STATUS_EOF
      chmod 0644 "$tmp_file"
      mv "$tmp_file" "$status_file"
    }

    probe_healthy() {
      local context="$1" probe_dir output metrics rc=0 matched=no
      shift
      probe_dns_failure=0
      probe_dir="$(${pkgs.coreutils}/bin/mktemp -d)" || {
        log "$context probe: could not create diagnostic temporary directory"
        return 1
      }
      metrics="$(${pkgs.curl}/bin/curl \
        "$@" \
        --silent \
        --show-error \
        --location \
        --max-time "$probe_max_time" \
        --output "$probe_dir/body" \
        --write-out 'http=%{http_code} remote=%{remote_ip} local=%{local_ip} dns=%{time_namelookup}s connect=%{time_connect}s first_byte=%{time_starttransfer}s total=%{time_total}s redirects=%{num_redirects}' \
        "$probe_url" 2>"$probe_dir/error")" || rc=$?
      output="$(cat "$probe_dir/body" 2>/dev/null || true)"
      case "$output" in
        *"$probe_expect"*) matched=yes ;;
      esac
      # Preserve the existing health decision (expected response text), while
      # recording transport errors separately. Never log captive-portal bodies.
      if [ "$matched" = no ]; then
        if [ "$rc" = 6 ] || { [ "$rc" = 28 ] && [[ "$metrics" = *"remote= "* ]]; }; then
          probe_dns_failure=1
        fi
        log "$context probe failed: curl_exit=$rc expected_text=$matched $metrics"
        if [ -s "$probe_dir/error" ]; then
          log_lines "$context curl" < "$probe_dir/error"
        fi
      elif [ "$failures" -gt 0 ] || [ "$captive_logged" -eq 1 ]; then
        log "$context probe recovered: curl_exit=$rc $metrics"
        network_diagnostics "$context-recovered"
      fi
      ${pkgs.coreutils}/bin/rm -rf "$probe_dir"
      [ "$matched" = yes ]
    }

    probe_with_tunnel_dns() {
      local actual host port server family answer address
      [ "$kill_switch" = 1 ] && [ "$probe_dns_failure" = 1 ] || return 1
      actual="$(actual_wireguard_interface)"
      [[ "$actual" =~ ^utun[0-9]+$ ]] || return 1
      [[ "$probe_url" =~ ^(https?)://([a-zA-Z0-9.-]+)(:([0-9]+))?(/|$) ]] || return 1
      host="''${BASH_REMATCH[2]}"
      port="''${BASH_REMATCH[4]:-}"
      if [ -z "$port" ]; then
        if [ "''${BASH_REMATCH[1]}" = https ]; then port=443; else port=80; fi
      fi
      while read -r server; do
        [ -n "$server" ] || continue
        case "$server" in *:*) family=-inet6 ;; *) family=-inet ;; esac
        if ! /sbin/route -n get "$family" "$server" 2>/dev/null | ${pkgs.gawk}/bin/awk -v dev="$actual" '
          $1 == "interface:" && $2 == dev { found = 1 } END { exit !found }
        '; then
          continue
        fi
        answer="$(/usr/bin/dig +short +tries=1 +time=2 "@$server" "$host." A 2>/dev/null)" || continue
        address="$(printf '%s\n' "$answer" | ${pkgs.gawk}/bin/awk '/^[0-9]+(\.[0-9]+){3}$/ { print; exit }')"
        [ -n "$address" ] || continue
        probe_healthy tunnel-dns --noproxy '*' --resolve "$host:$port:$address" && return 0
      done < <(wireguard_dns_servers)
      return 1
    }

    primary_network_service() {
      device="$(/sbin/route -n get default 2>/dev/null | ${pkgs.gawk}/bin/awk '/interface: / { print $2; exit }')"
      if [ -z "$device" ]; then
        return 1
      fi

      /usr/sbin/networksetup -listnetworkserviceorder 2>/dev/null | ${pkgs.gawk}/bin/awk -v target_device="$device" '
        /^\([0-9]+\)/ {
          service = $0
          sub(/^\([0-9]+\)[[:space:]]*/, "", service)
          sub(/^\*[[:space:]]*/, "", service)
        }
        /Device: / {
          if (match($0, /Device: ([^,)]+)/, m) && m[1] == target_device) {
            print service
            exit
          }
        }
      '
    }

    wifi_profile_id() {
      ${pkgs.coreutils}/bin/printf 'show State:/Network/Interface/%s/AirPort\n' "$wifi_interface" \
        | /usr/sbin/scutil 2>/dev/null \
        | ${pkgs.gawk}/bin/awk -F': ' '/ProfileID : / { print $2; exit }'
    }

    excluded_wifi_profile_id() {
      case "$interface" in
        ${lib.concatStringsSep "\n" (
          lib.mapAttrsToList (name: ids: ''
            ${lib.escapeShellArg name})
              ${lib.optionalString (ids != [ ]) ''
                case "$1" in
                  ${lib.concatMapStringsSep "|" lib.escapeShellArg ids})
                    printf '%s\n' "$1"
                    return 0
                    ;;
                esac
              ''}
              ;;
          '') profileExclusions
        )}
      esac
      return 1
    }

    ensure_fallback_dns() {
    ${lib.optionalString cfg.resetDnsOnDown ''
      service="$(primary_network_service || true)"
      reset_wireguard_dns

      if [ -n "$service" ] && service_uses_wireguard_dns "$service"; then
        reset_dns_service "$service"
        if service_uses_wireguard_dns "$service"; then
          log "DNS on $service still points at $interface; direct connectivity probe may fail"
        fi
      fi
    ''}
      return 0
    }

    bring_down() {
      # Revoke the utun exception before removing the interface. A stale
      # exception could otherwise match a different VPN reusing its number.
      if [ "$up" -eq 1 ] && ! firewall hold; then
        firewall_error
        return 1
      fi
      actual_interface="$(actual_wireguard_interface)"
      if [ "$up" -eq 1 ] || [ -n "$actual_interface" ]; then
        if [ -n "$actual_interface" ] && [ "$actual_interface" != "$interface" ]; then
          log "bringing $interface down from $actual_interface"
        else
          log "bringing $interface down"
        fi
        log_command 'wg-quick down' ${pkgs.wireguard-tools}/bin/wg-quick down "$config_path"
        up=0
      fi
      clat_routes cleanup
      ensure_fallback_dns
    }

    bring_up() {
      rc=0
      ${lib.optionalString cfg.killSwitch ''
        # A cold start cannot resolve an uncached peer through direct DNS.
        export WG_ENDPOINT_RESOLUTION_RETRIES=0
      ''}
      output="$(WG_QUICK_USERSPACE_IMPLEMENTATION=${wireguardGo} ${pkgs.wireguard-tools}/bin/wg-quick up "$config_path" 2>&1)" || rc=$?
      printf '%s\n' "$output" | log_lines 'wg-quick up'
      log "wg-quick up: exit=$rc"

      if [ "$rc" -ne 0 ]; then
        case "$output" in
          *"already exists as"*)
            ;;
          *)
            write_status down error "$(wifi_profile_id)"
            if [ "$kill_switch" -eq 1 ]; then
              ensure_fallback_dns
              check_portal
            fi
            return "$rc"
            ;;
        esac
      fi

      up=1
      clat_routes sync
      if ! firewall sync; then
        firewall_error
        if bring_down; then check_portal; fi
        return 1
      fi
      failures=0
      captive_logged=0
      if [ "$kill_switch" -eq 1 ]; then
        write_status up checking "$(wifi_profile_id)"
      else
        write_status up connected "$(wifi_profile_id)"
      fi
      return 0
    }

    cleanup() {
      # Signals must terminate the loop; cleanup runs exactly once on EXIT.
      trap - EXIT
      trap "" INT TERM
      log "supervisor stopping"
      # launchd restarts, rebuilds and profile switches retain the block.
      bring_down || return 1
      write_status down stopped "$(wifi_profile_id)"
    }

    check_loop_gap() {
      local now elapsed
      now="$(/bin/date +%s)"
      if [ "$last_check_at" -ne 0 ]; then
        elapsed=$((now - last_check_at))
        if [ "$elapsed" -gt "$((check_interval + probe_max_time + 15 + 60))" ]; then
          log "supervisor check gap: elapsed=''${elapsed}s expected_delay=''${check_interval}s; possible sleep or scheduling delay"
        fi
      fi
      last_check_at=$now
    }

    pause_loop() {
      # A foreground sleep defers bash's TERM trap until sleep finishes.
      sleep "$check_interval" &
      wait $! || true
    }

    # nix-darwin may bootstrap the new job before postActivation restores its
    # disabled flag. Do not create a tunnel during that rebuild window.
    ${lib.optionalString cfg.preserveManualDisable ''
      if [ -e ${lib.escapeShellArg disabledStateFile} ]; then
        log "rebuild preserving manual disable; not starting tunnel"
        write_status down disabled "$(wifi_profile_id)"
        exit 0
      fi
    ''}

    trap cleanup EXIT
    trap 'exit 0' INT TERM
    log "supervisor starting: check_interval=''${check_interval}s probe_timeout=''${probe_max_time}s failure_threshold=$failure_threshold"
    write_status down starting "$(wifi_profile_id)"

    while true; do
      check_loop_gap
      profile_id="$(wifi_profile_id)"
      if excluded_profile_id="$(excluded_wifi_profile_id "$profile_id")"; then
        log "current Wi-Fi profile \"$excluded_profile_id\" is excluded; leaving $interface down"
        if bring_down && firewall release; then
          write_status down excluded_ssid "$profile_id"
        else
          firewall_error
        fi
        pause_loop
        continue
      fi

      if [ "$up" -eq 1 ]; then
        clat_routes sync
        if ! firewall sync; then
          firewall_error
          if bring_down; then check_portal; fi
        elif probe_healthy tunnel; then
          failures=0
          dns_reconnected=0
          write_status up connected "$profile_id"
        elif probe_with_tunnel_dns; then
          failures=0
          if [ "$dns_reconnected" -eq 0 ]; then
            # macOS may still hold resolvers from a lease that arrived after
            # setup. It drops them once wg-quick applies the tunnel's DNS again.
            dns_reconnected=1
            log "native resolution failed but tunnel DNS and HTTP work; reconnecting once to reapply DNS"
            write_status down retrying "$profile_id"
            if bring_down; then
              continue
            fi
          else
            log "native resolution failed but tunnel DNS and HTTP work; keeping tunnel up"
            write_status up dns_failed "$profile_id"
          fi
        else
          failures=$((failures + 1))
          log "tunnel probe failures=$failures/$failure_threshold"
          network_diagnostics tunnel-failed
          if [ "$failures" -ge "$failure_threshold" ]; then
            if [ "$kill_switch" -eq 1 ]; then
              log "tunnel health probe failed; retrying behind firewall"
              write_status down retrying "$profile_id"
            else
              log "tunnel health probe failed; leaving $interface down until direct connectivity recovers"
              write_status down captive "$profile_id"
            fi
            if bring_down && [ "$kill_switch" -eq 1 ]; then
              check_portal
            fi
          else
            write_status up degraded "$profile_id"
          fi
        fi
      else
        if ! firewall hold; then
          firewall_error
          pause_loop
          continue
        fi
        prune_stale_mapping
        if [ -n "$(actual_wireguard_interface)" ]; then
          log "found stale $interface interface while marked down; resetting tunnel"
          bring_down
        else
          ensure_fallback_dns
        fi
        if [ "$kill_switch" -eq 1 ] || probe_healthy direct; then
          captive_logged=0
          bring_up || log "failed to bring $interface up; will retry"
        else
          write_status down captive "$profile_id"
          network_diagnostics direct-failed
          if [ "$captive_logged" -eq 0 ]; then
            log "direct network appears captive or offline; waiting before re-enabling $interface"
            captive_logged=1
          fi
        fi
      fi

      pause_loop
    done
  '';
in
{
  options.services.wifiWireguard = profileSettings.options // {
    enable = mkEnableOption "a Wi-Fi aware WireGuard launchd daemon for macOS";

    killSwitch = mkEnableOption "blocking direct outbound traffic with Darwin PF while the manager is enabled outside excluded Wi-Fi networks";

    interface = mkOption {
      type = types.str;
      default = "wg0";
      description = "Logical WireGuard interface name used for status, launchd names, and default paths.";
    };

    configPath = mkOption {
      type = types.str;
      default = "/etc/wireguard/${cfg.interface}.conf";
      defaultText = lib.literalExpression ''"/etc/wireguard/\${config.services.wifiWireguard.interface}.conf"'';
      description = "Path to the wg-quick configuration file. This module does not generate the file.";
    };

    wifiInterface = mkOption {
      type = types.str;
      default = "en0";
      description = "macOS network interface whose AirPort ProfileID should be inspected.";
    };

    excludedWifiProfileIds = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [ "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef" ];
      description = "Default Wi-Fi ProfileID exclusions, inherited by profiles unless they override excludedWifiProfileIds.";
    };

    launchdLabel = mkOption {
      type = types.str;
      default = "local.wireguard.${cfg.interface}";
      defaultText = lib.literalExpression ''"local.wireguard.\${config.services.wifiWireguard.interface}"'';
      description = "LaunchDaemon label.";
    };

    statusFile = mkOption {
      type = types.str;
      default = "/var/run/wireguard-${cfg.interface}.status";
      defaultText = lib.literalExpression ''"/var/run/wireguard-\${config.services.wifiWireguard.interface}.status"'';
      description = "Machine-readable status file written by the daemon.";
    };

    logPath = mkOption {
      type = types.str;
      default = "/var/log/wireguard-${cfg.interface}.log";
      defaultText = lib.literalExpression ''"/var/log/wireguard-\${config.services.wifiWireguard.interface}.log"'';
      description = "Path for launchd stdout and stderr.";
    };

    probe = {
      url = mkOption {
        type = types.str;
        default = "http://captive.apple.com/hotspot-detect.html";
        description = "URL used to detect direct connectivity and captive portals.";
      };

      expectedText = mkOption {
        type = types.str;
        default = "Success";
        description = "Text expected in the connectivity probe response.";
      };

      maxTime = mkOption {
        type = types.ints.positive;
        default = 15;
        description = "Maximum probe time in seconds.";
      };
    };

    checkInterval = mkOption {
      type = types.ints.positive;
      default = 30;
      description = "Main daemon loop interval in seconds.";
    };

    failureThreshold = mkOption {
      type = types.ints.positive;
      default = 2;
      description = "Consecutive failed probes before an up tunnel is treated as captive/offline.";
    };

    resetDnsOnDown = mkOption {
      type = types.bool;
      default = true;
      description = "Reset network services using WireGuard DNS back to DHCP defaults when the tunnel is down.";
    };

    manageConfigDirectory = mkOption {
      type = types.bool;
      default = true;
      description = "Create /etc/wireguard with root-only permissions during activation.";
    };

    preserveManualDisable = mkOption {
      type = types.bool;
      default = true;
      description = "Preserve a manual launchctl disable across nix-darwin rebuilds.";
    };
  };

  config = mkIf cfg.enable {
    assertions = profileSettings.assertions;

    environment.systemPackages = [
      pkgs.wireguard-go
      pkgs.wireguard-tools
    ]
    ++ lib.optional cfg.killSwitch firewall;

    system.activationScripts.etc.text = mkIf cfg.manageConfigDirectory (
      lib.mkAfter ''
        install -d -m 0700 -o root -g wheel /etc/wireguard
      ''
    );

    system.activationScripts.preActivation.text = mkIf cfg.preserveManualDisable (
      lib.mkAfter ''
        if /bin/launchctl print-disabled system 2>/dev/null | /usr/bin/grep -q '"${cfg.launchdLabel}" => disabled'; then
          /usr/bin/touch ${disabledStateFile}
        else
          /bin/rm -f ${disabledStateFile}
        fi
      ''
    );

    system.activationScripts.postActivation.text = lib.mkMerge [
      (lib.mkBefore ''
        install -d -m 0700 -o root -g wheel ${lib.escapeShellArg (builtins.dirOf cfg.selectionFile)}
      '')
      (mkIf cfg.preserveManualDisable (
        lib.mkAfter ''
          if [ -e ${disabledStateFile} ]; then
            printf '%s\n' "wireguard: preserving manual launchd disable for ${cfg.launchdLabel}"
            ${stopWireguard}
            /bin/rm -f ${disabledStateFile}
          fi
        ''
      ))
    ];

    launchd.daemons."wireguard-${cfg.interface}" = {
      command = wireguardDaemon;
      serviceConfig = {
        EnvironmentVariables = {
          PATH = "${pkgs.wireguard-tools}/bin:${pkgs.wireguard-go}/bin:${config.environment.systemPath}";
        };
        KeepAlive = {
          NetworkState = true;
          SuccessfulExit = false;
        };
        Label = cfg.launchdLabel;
        ProcessType = "Background";
        RunAtLoad = true;
        StandardErrorPath = cfg.logPath;
        StandardOutPath = cfg.logPath;
      };
    };
  };
}
