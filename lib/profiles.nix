{ lib, cfg }:
let
  profiles = {
    ${cfg.interface} = {
      label = cfg.interface;
      configPath = cfg.configPath;
    };
  }
  // cfg.profiles;
in
{
  options = {
    profiles = lib.mkOption {
      type = lib.types.attrsOf (
        lib.types.submodule (
          { name, ... }:
          {
            options = {
              label = lib.mkOption {
                type = lib.types.strMatching "[^|\n\r]+";
                default = name;
                description = "Plain profile name displayed in SwiftBar.";
              };
              configPath = lib.mkOption {
                type = lib.types.str;
                default = if name == cfg.interface then cfg.configPath else "/etc/wireguard/${name}.conf";
                description = "Root-owned wg-quick configuration; filename must match the profile name.";
              };
              excludedWifiProfileIds = lib.mkOption {
                type = lib.types.nullOr (lib.types.listOf lib.types.str);
                default = null;
                description = "Wi-Fi ProfileIDs where this tunnel stays down. Null inherits the Darwin service exclusions; an empty list allows every Wi-Fi network.";
              };
            };
          }
        )
      );
      default = { };
      description = "Selectable tunnels, keyed by logical interface name. The interface/configPath profile is always included as the default.";
    };

    selectionFile = lib.mkOption {
      type = lib.types.str;
      default = "/var/db/wifi-wireguard-${cfg.interface}/profile";
      description = "Root-owned file remembering the selected profile across restarts and rebuilds; match between Darwin and Home Manager.";
    };
  };

  inherit profiles;

  assertions = lib.mapAttrsToList (name: profile: {
    assertion =
      builtins.match "[a-zA-Z0-9_=+.-]{1,15}" name != null
      && lib.hasPrefix "/" profile.configPath
      && builtins.baseNameOf profile.configPath == "${name}.conf";
    message = "WireGuard profile ${name} needs a valid wg-quick interface name and an absolute configPath ending in /${name}.conf.";
  }) profiles;
}
