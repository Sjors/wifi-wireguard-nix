{
  lib,
  interface,
  configPath,
  profiles ? { },
  selectionFile ? "/var/db/wifi-wireguard-${interface}/profile",
}:
let
  available = {
    ${interface} = { inherit configPath; };
  }
  // profiles;
in
''
  selection_file=${lib.escapeShellArg selectionFile}

  resolve_profile() {
    case "$1" in
      ${lib.concatMapStringsSep "\n" (name: ''
        ${lib.escapeShellArg name})
          selected_profile=${lib.escapeShellArg name}
          interface=${lib.escapeShellArg name}
          config_path=${lib.escapeShellArg available.${name}.configPath}
          ;;
      '') (builtins.attrNames available)}
      *) return 1 ;;
    esac
  }

  load_profile() {
    saved_profile="$(cat "$selection_file" 2>/dev/null || true)"
    resolve_profile "$saved_profile" || resolve_profile ${lib.escapeShellArg interface}
  }

  load_profile
''
