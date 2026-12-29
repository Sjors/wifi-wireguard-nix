{ pkgs }:
''
  logged_command_failed=0

  log() {
    printf '[%s] wireguard: %s\n' "$(/bin/date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"
  }

  log_lines() {
    local label="$1" line
    while IFS= read -r line || [ -n "$line" ]; do
      log "$label: $line"
    done
  }

  log_command() {
    local label="$1" output rc=0
    shift
    output="$("$@" 2>&1)" || rc=$?
    if [ -n "$output" ]; then
      printf '%s\n' "$output" | log_lines "$label"
    fi
    if [ "$rc" -ne 0 ]; then
      log "$label: exit=$rc"
      logged_command_failed=1
    fi
    return 0
  }

  prune_stale_mapping() {
    local mapping="/var/run/wireguard/$interface.name" mapped devices
    [ -f "$mapping" ] || return 0
    mapped="$(cat "$mapping")" || return 0
    [[ "$mapped" =~ ^utun[0-9]+$ ]] || return 0
    [ ! -e "/var/run/wireguard/$mapped.sock" ] || return 0
    devices="$(/sbin/ifconfig -l)" || return 0
    case " $devices " in
      "  "|*" $mapped "*) return 0 ;;
    esac
    # launchd may have killed wireguard-go before wg-quick removed the
    # logical name. Only discard a mapping with no socket and no interface.
    log "removing stale $interface mapping for $mapped"
    /bin/rm -f "$mapping"
  }

  clat_routes() {
    log_command 'CLAT routes' ${pkgs.python3}/bin/python3 ${./clat_routes.py} "$1" \
      --state "/var/run/wireguard-$interface.clat-routes.json" \
      --mapping "/var/run/wireguard/$interface.name" \
      --wg ${pkgs.wireguard-tools}/bin/wg
  }

  wireguard_dns_servers() {
    ${pkgs.gawk}/bin/awk '
      BEGIN { interface_section = 0 }
      /^[[:space:]]*\[/ { interface_section = 0 }
      /^[[:space:]]*\[Interface\][[:space:]]*$/ { interface_section = 1 }
      interface_section && /^[[:space:]]*DNS[[:space:]]*=/ {
        sub(/^[^=]*=[[:space:]]*/, "")
        sub(/[[:space:]]*(#.*)?$/, "")
        gsub(/[[:space:]]*,[[:space:]]*/, " ")
        for (i = 1; i <= NF; i++) {
          if ($i ~ /^([0-9.]+|.*:.*)$/) {
            print $i
          }
        }
      }
    ' "$config_path" 2>/dev/null | /usr/bin/sort -u
  }

  service_uses_wireguard_dns() {
    local service="$1"
    local configured_dns current_dns dns_server
    configured_dns="$(wireguard_dns_servers)"
    if [ -z "$configured_dns" ]; then
      return 1
    fi

    current_dns="$(/usr/sbin/networksetup -getdnsservers "$service" 2>/dev/null || true)"
    if [ -z "$current_dns" ]; then
      return 1
    fi

    while IFS= read -r dns_server; do
      if [ -n "$dns_server" ] && printf '%s\n' "$configured_dns" | /usr/bin/grep -Fxq "$dns_server"; then
        return 0
      fi
    done <<DNS_EOF
  $current_dns
  DNS_EOF

    return 1
  }

  reset_dns_service() {
    local service="$1"
    if [ -z "$service" ]; then
      return 0
    fi

    log "resetting DNS on $service to DHCP-provided defaults"
    log_command "reset DNS on $service" /usr/sbin/networksetup -setdnsservers "$service" Empty
    log_command "reset search domains on $service" /usr/sbin/networksetup -setsearchdomains "$service" Empty
  }

  reset_wireguard_dns() {
    local service
    while IFS= read -r service; do
      [ -n "$service" ] || continue
      case "$service" in
        "An asterisk "*"denotes that a network service is disabled." | \**)
          continue
          ;;
      esac

      if service_uses_wireguard_dns "$service"; then
        reset_dns_service "$service"
      fi
    done <<SERVICES_EOF
  $(/usr/sbin/networksetup -listallnetworkservices 2>/dev/null || true)
  SERVICES_EOF
  }

''
