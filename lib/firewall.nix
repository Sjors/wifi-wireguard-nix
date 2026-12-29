{ pkgs }:
let
  python = pkgs.python3.withPackages (ps: [ ps.dnspython ]);
  source = pkgs.runCommand "wifi-wireguard-firewall" { } ''
    mkdir "$out"
    cp ${./portal.py} "$out/portal.py"
    cp ${./firewall.py} "$out/firewall.py"
    cp ${./clat_routes.py} "$out/clat_routes.py"
  '';
in
pkgs.writeShellScriptBin "wifi-wireguard-firewall" ''
  set -eu
  umask 077
  exec ${python}/bin/python3 -EsB ${source}/firewall.py --wg ${pkgs.wireguard-tools}/bin/wg "$@"
''
