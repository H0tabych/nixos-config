# R9.12, VPN-DNS-1/2. Какие DNS-серверы видит системный резолвер после DHCP
# и появления корпоративного линка. В tests/tunnel-m2.nix адреса статические.
{ pkgs, nixosModules, ... }:
let
  node = mode: {
    imports = [
      nixosModules.tunnel-facts
      nixosModules.network-manager
      nixosModules.dns-resolver
    ];
    my.tunnel = {
      inherit mode;
      dns.scopedZones = [
        {
          link = "tun0";
          server = "192.0.2.54";
          zones = [ "corp.test" ];
        }
      ];
    };
    environment.systemPackages = [ pkgs.dnsmasq ];
  };
in
pkgs.testers.runNixOSTest {
  name = "dns-resolver";
  nodes = {
    m1 = node "m1";
    m2 = node "m2";
  };

  testScript = ''
    from datetime import timedelta

    ready = timedelta(seconds=30)
    for machine in (m2, m1):
        machine.wait_for_unit("NetworkManager.service")
        machine.wait_for_unit("systemd-resolved.service")

        # Отдельный DHCP-сервер в сетевом пространстве имён той же ВМ.
        machine.succeed(
            "nmcli con add con-name fixture type ethernet ifname test0 connection.autoconnect no "
            "ipv4.method auto ipv6.method disabled",
            "ip netns add provider",
            "ip link add test0 type veth peer name server0 netns provider",
            "ip -n provider addr add 192.0.2.1/24 dev server0",
            "ip -n provider link set server0 up",
            "ip netns exec provider dnsmasq --port=0 --dhcp-range=192.0.2.10,192.0.2.20 "
            "--dhcp-option=6,192.0.2.53",
        )
        # После ip link add созданный извне veth сначала отсутствует в NM
        # либо виден как unmanaged. Дожидаемся самого устройства, затем профиля.
        machine.wait_until_succeeds("nmcli -g GENERAL.DEVICE device show test0 | grep -Fx test0", timeout=ready)
        machine.succeed("nmcli device set test0 managed yes", "ip link set test0 up")
        for reconnect in (False, True):
            if reconnect:
                machine.succeed("ip link add tun0 type dummy", "ip link set tun0 up")
                machine.wait_for_unit("dns-resolver-scoped-tun0.service")
                machine.succeed("nmcli -w 15 con down fixture")
            machine.wait_until_succeeds(
                "nmcli -g CONNECTIONS.AVAILABLE-CONNECTIONS device show test0 | grep -E ' [|] fixture$'",
                timeout=ready,
            )
            machine.succeed("nmcli -w 15 con up fixture ifname test0")
            # Положительный контроль. Клиент действительно получил DNS из DHCP.
            machine.succeed("nmcli --escape no -g IP4.DNS,IP6.DNS device show test0 | grep -Fx 192.0.2.53")
            if machine is m2:
                dns = machine.succeed("resolvectl dns")
                assert "Global: 198.18.0.2" in dns.splitlines(), dns
                for line in dns.splitlines():
                    if line.startswith("Link ") and " (tun0):" not in line:
                        assert line.split("):", 1)[1].strip() == "", dns
                machine.succeed("resolvectl domain | grep -Fx 'Global: ~.'")
            else:
                machine.wait_until_succeeds("resolvectl dns test0 | grep -F '): 192.0.2.53'")
            if reconnect:
                for field, expected in (("dns", "192.0.2.54"), ("domain", "~corp.test"), ("default-route", "no")):
                    value = machine.succeed(f"resolvectl {field} tun0")
                    assert value.strip().partition("): ")[2] == expected, value
  '';
}
