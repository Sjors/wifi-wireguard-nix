{
  description = "Standalone macOS regression tests for wifi-wireguard-nix";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-25.11-darwin";
    nix-darwin = {
      url = "github:nix-darwin/nix-darwin/nix-darwin-25.11";
      inputs.nixpkgs.follows = "nixpkgs";
    };
    home-manager = {
      url = "github:nix-community/home-manager/release-25.11";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    {
      nixpkgs,
      nix-darwin,
      home-manager,
      ...
    }:
    let
      systems = [
        "aarch64-darwin"
        "x86_64-darwin"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
    in
    {
      packages = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          mkDarwin =
            killSwitch:
            nix-darwin.lib.darwinSystem {
              modules = [
                ../modules/darwin/wifi-wireguard.nix
                {
                  nixpkgs.hostPlatform = system;
                  system.stateVersion = 6;
                  services.wifiWireguard = {
                    inherit killSwitch;
                    enable = true;
                    interface = "wg0";
                    excludedWifiProfileIds = [ "example-default-wifi-profile-id" ];
                    profiles.wg1.label = "Work";
                    profiles.wg1.excludedWifiProfileIds = [ "example-work-wifi-profile-id" ];
                    profiles.wg2.excludedWifiProfileIds = [ ];
                  };
                }
              ];
            };
          darwin = mkDarwin false;
          protectedDaemon = (mkDarwin true).config.launchd.daemons.wireguard-wg0.command;
          home = home-manager.lib.homeManagerConfiguration {
            inherit pkgs;
            modules = [
              ../modules/home-manager/swiftbar-status.nix
              {
                home.username = "ci";
                home.homeDirectory = "/Users/ci";
                home.stateVersion = "25.11";
                programs.wifiWireguardStatus = {
                  killSwitch = true;
                  enable = true;
                  interface = "wg0";
                  profiles.wg1.label = "Work";
                };
              }
            ];
          };
          cfg = darwin.config.services.wifiWireguard;
          daemon = darwin.config.launchd.daemons.wireguard-wg0.command;
          stop = import ../lib/stop.nix {
            inherit pkgs;
            lib = pkgs.lib;
            inherit (cfg)
              interface
              configPath
              statusFile
              logPath
              launchdLabel
              resetDnsOnDown
              profiles
              selectionFile
              ;
          };
          plugin =
            pkgs.writeText "wireguard-test-plugin.sh"
              home.config.home.file.${home.config.programs.wifiWireguardStatus.pluginPath}.text;
          resolverTest = pkgs.runCommandCC "wireguard-resolver-test" { } ''
            $CC -fobjc-arc -framework Foundation -framework SystemConfiguration -DTEST_RESOLVER ${../lib/resolver.m} -o "$out"
          '';
          testSource = pkgs.runCommand "wireguard-regression-sources" { } ''
            mkdir -p "$out/tests" "$out/lib"
            cp ${./test_clat_routes.py} "$out/tests/test_clat_routes.py"
            cp ${./test_firewall.py} "$out/tests/test_firewall.py"
            cp ${../lib/portal.py} "$out/lib/portal.py"
            cp ${../lib/firewall.py} "$out/lib/firewall.py"
            cp ${./test_shutdown.py} "$out/tests/test_shutdown.py"
            cp ${./test_status.py} "$out/tests/test_status.py"
            cp ${./test_diagnostics.py} "$out/tests/test_diagnostics.py"
            cp ${./test_profiles.py} "$out/tests/test_profiles.py"
            cp ${../lib/network_diagnostics.py} "$out/lib/network_diagnostics.py"
            cp ${../lib/clat_routes.py} "$out/lib/clat_routes.py"
          '';
        in
        {
          default = pkgs.writeShellApplication {
            name = "test-wifi-wireguard";
            runtimeInputs = [
              (pkgs.python3.withPackages (ps: [ ps.dnspython ]))
              pkgs.deadnix
              pkgs.actionlint
            ];
            text = ''
              export PYTHONDONTWRITEBYTECODE=1
              deadnix --fail .
              actionlint .github/workflows/ci.yml
              python3 ${testSource}/tests/test_clat_routes.py
              ${resolverTest}
              python3 ${testSource}/tests/test_firewall.py ${protectedDaemon} ${plugin}
              python3 ${testSource}/tests/test_shutdown.py ${daemon} ${stop}
              python3 ${testSource}/tests/test_status.py ${plugin} ${daemon}
              python3 ${testSource}/tests/test_diagnostics.py ${daemon}
              python3 ${testSource}/tests/test_profiles.py ${plugin} ${daemon} ${stop}
            '';
          };
        }
      );
    };
}
