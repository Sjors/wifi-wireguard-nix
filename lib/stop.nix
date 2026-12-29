{
  pkgs,
  lib,
  interface,
  configPath,
  statusFile,
  logPath,
  launchdLabel,
  resetDnsOnDown,
  killSwitch ? false,
  profiles ? { },
  selectionFile ? "/var/db/wifi-wireguard-${interface}/profile",
}:
pkgs.writeShellScript "wireguard-stop-${interface}" ''
  set -eu
  config_path=${lib.escapeShellArg configPath}
  status_file=${lib.escapeShellArg statusFile}
  interface=${lib.escapeShellArg interface}
  launchd_label=${lib.escapeShellArg launchdLabel}
  exec >> ${lib.escapeShellArg logPath} 2>&1

  ${import ./select-profile.nix {
    inherit
      lib
      interface
      configPath
      profiles
      selectionFile
      ;
  }}

  ${import ./cleanup.nix { inherit pkgs; }}

  ${lib.optionalString killSwitch ''
    firewall=${import ./firewall.nix { inherit pkgs; }}/bin/wifi-wireguard-firewall
    if [ "''${1:-}" = switch ]; then
      "$firewall" hold
    fi
  ''}

  log "manual disable: stopping $launchd_label"
  /bin/launchctl disable "system/$launchd_label"
  daemon_pid="$(/bin/launchctl print "system/$launchd_label" 2>/dev/null | ${pkgs.gawk}/bin/awk '$1 == "pid" && $2 == "=" { print $3; exit }')"
  /bin/launchctl bootout "system/$launchd_label" >/dev/null 2>&1 || true
  # bootout can return while the old supervisor is still handling TERM.
  # Wait before the final DNS sweep and status write to avoid racing it.
  case "$daemon_pid" in
    ""|*[!0-9]*) ;;
    *)
      attempts=0
      while kill -0 "$daemon_pid" 2>/dev/null; do
        if [ "$attempts" -ge 150 ]; then
          log "manual disable: supervisor $daemon_pid did not exit; cleanup incomplete"
          exit 1
        fi
        sleep 0.2
        attempts=$((attempts + 1))
      done
      ;;
  esac

  ${lib.optionalString killSwitch ''
    # A previous supervisor may have observed an exclusion during bootout.
    if [ "''${1:-}" = switch ]; then
      "$firewall" hold
    else
      "$firewall" release
    fi
  ''}

  prune_stale_mapping
  if [ -f "/var/run/wireguard/$interface.name" ]; then
    log_command 'wg-quick down' ${pkgs.wireguard-tools}/bin/wg-quick down "$config_path"
    if [ -f "/var/run/wireguard/$interface.name" ]; then
      log "manual disable: interface mapping remains; cleanup incomplete"
      exit 1
    fi
  fi
  clat_routes cleanup
  ${lib.optionalString resetDnsOnDown ''
    # Run even when launchd already removed the interface, or after a reboot.
    # wg-quick down alone cannot restore DNS without its original monitor.
    reset_wireguard_dns
  ''}

  if [ "$logged_command_failed" -ne 0 ]; then
    log "manual disable: cleanup command failed; refusing to start another profile"
    exit 1
  fi

  umask 022
  tmp_file="$(${pkgs.coreutils}/bin/mktemp "$status_file.XXXXXX")"
  cat > "$tmp_file" <<STATUS_EOF
  state=down
  reason=disabled
  interface=$interface
  profile=$selected_profile
  wifi_profile_id=
  last_handshake=0
  updated_at=$(/bin/date +%s)
  STATUS_EOF
  chmod 0644 "$tmp_file"
  mv "$tmp_file" "$status_file"
  log "manual disable: cleanup complete"
''
