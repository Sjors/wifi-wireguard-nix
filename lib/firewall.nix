{ pkgs }:
let
  python = pkgs.python3.withPackages (ps: [ ps.dnspython ]);
  source = pkgs.runCommandCC "wifi-wireguard-firewall" { } ''
    mkdir "$out"
    $CC -fobjc-arc -framework Foundation -framework SystemConfiguration ${./resolver.m} -o "$out/resolver"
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
