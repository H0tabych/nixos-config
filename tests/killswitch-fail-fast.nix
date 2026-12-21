# Проверка свойства (STRUCTURE 5.1): kill switch в M2 отвечает **отказом**, а не
# молчаливым отбрасыванием (VPN-KS-3), и делает это до общего разрешения
# локальной сети для DNS (VPN-KS-5).
#
# Зачем именно так. Разница drop/reject не видна в конфиге — она видна только по
# поведению: при drop клиент висит до своего таймаута, при reject получает
# ошибку немедленно. От этого зависит AI-GW-5/AI-A9 (уход на локальную роль за
# ≤ 10 с), поэтому свойство проверяется в ВМ, а не глазами в ревью.
#
# ВМ без реального выхода: туннель не поднимается, его интерфейса нет — это и есть
# проверяемое состояние «туннель недоступен» (VPN-DNS-6, NET-8). Весь режим M2 с
# настоящим выходом проверяет tests/tunnel-m2.nix.
{
  pkgs,
  nixosModules,
  ...
}:
let
  n = nixosModules;
  leaseHook = pkgs.writeShellScript "killswitch-lease" ''
    set -eu
    case "$1" in
      bound|renew)
        ${pkgs.iproute2}/bin/ip addr replace "$ip/24" dev "$interface"
        echo "$1 $ip" >> /run/lease-events
        ;;
    esac
  '';

  # Во второй сети ВМ есть реальные слушатели и на запрещённых портах.
  # Успех или отказ определяем по сокету, а не только по тексту правил.
  probe = pkgs.writeText "killswitch-probe.py" ''
    import errno
    import selectors
    import socket
    import sys
    import time

    lan = ["192.168.42.2", "fd42::2"]
    outside = ["192.0.2.2", "2001:db8:42::2"]
    tcp, udp = socket.SOCK_STREAM, socket.SOCK_DGRAM

    def endpoint(addr, kind):
        return socket.socket(socket.AF_INET6 if ":" in addr else socket.AF_INET, kind)

    def serve():
        selector = selectors.DefaultSelector()
        for addr in lan + outside:
            for kind in (tcp, udp):
                for port in (53, 853, 8080, 67, 68):
                    sock = endpoint(addr, kind)
                    sock.bind((addr, port))
                    if kind == tcp:
                        sock.listen()
                    selector.register(sock, selectors.EVENT_READ)
        while True:
            for key, _ in selector.select():
                sock = key.fileobj
                if sock.type == tcp:
                    conn, _ = sock.accept()
                    with conn:
                        conn.sendall(b"ok")
                else:
                    _, peer = sock.recvfrom(1024)
                    sock.sendto(b"ok", peer)

    def check(addr, kind, port, allowed, source=0):
        label = f"{sys.argv[1]} {addr} {kind.name} {source}->{port}"
        with endpoint(addr, kind) as sock:
            if source:
                sock.bind(("::" if ":" in addr else "0.0.0.0", source))
            sock.settimeout(10)
            start = time.monotonic()
            try:
                sock.connect((addr, port))
                if kind == udp:
                    sock.send(b"probe")
                assert sock.recv(2) == b"ok", label
            except OSError as exc:
                # REJECT локально даёт EPERM, через маршрутизатор — ICMP unreachable.
                assert not allowed and exc.errno in (errno.EPERM, errno.EACCES, errno.EHOSTUNREACH), (label, exc)
                # На машине предел 2 с, под нагрузкой CI допускаем 5 с (R9.2).
                assert time.monotonic() - start <= 5, label
            else:
                assert allowed, f"пропущен запрещённый пакет: {label}"

    if sys.argv[1] == "serve":
        serve()
    for addr in lan:
        for kind in (tcp, udp):
            check(addr, kind, 8080, True)
            for port in (53, 853):
                check(addr, kind, port, False)
    for addr in outside:
        check(addr, tcp, 8080, False)
        for port in (67, 68):
            check(addr, udp, port, False)
        # DHCPv4 только с хоста. Адрес вне LAN исключает успех за счёт lanRules.
        check(addr, udp, 67, sys.argv[1] == "output" and addr == outside[0], source=68)
        check(addr, udp, 68, False, source=67)
  '';
in
pkgs.testers.runNixOSTest {
  name = "killswitch-fail-fast";

  nodes.machine = {
    imports = [
      n.host-facts
      n.firewall
      n.tunnel-facts
      n.killswitch
    ];

    my.host = {
      name = "killswitch-fixture";
      class = "vm";
    };

    my.tunnel.mode = "m2";
    # Порт 68 нужен пробам. DHCP-клиент запускается только на отдельной veth.
    networking.dhcpcd.enable = false;
    boot.kernel.sysctl = {
      "net.ipv4.ip_forward" = 1;
      "net.ipv6.conf.all.forwarding" = 1;
      # Серия проверок REJECT не должна упираться в лимит частоты ICMP самой ВМ.
      "net.ipv4.icmp_ratelimit" = 0;
      "net.ipv6.icmp.ratelimit" = 0;
    };
  };

  testScript = ''
    from datetime import timedelta

    machine.wait_for_unit("multi-user.target")

    with subtest("VPN-KS-1/4/5: в обеих цепочках DNS и DoT запрещены до LAN"):
        for chain in ("output", "forward"):
            rules = machine.succeed(f"nft -nn list chain inet killswitch {chain}")
            dns = rules.index("th dport { 53, 853 } reject")
            assert dns < min(rules.index("192.168.0.0/16"), rules.index("fc00::/7")), rules

    # Слева аналог контейнера, справа LAN и тестовые внешние адреса с явными
    # маршрутами. Обе сети целиком внутри ВМ, весь forward проходит через неё.
    for ns, subnet in (("client", 41), ("server", 42)):
        machine.succeed(f"""
          set -e
          ip netns add {ns}
          ip link add veth{subnet} type veth peer name eth0 netns {ns}
          ip link set veth{subnet} up
          ip addr add 192.168.{subnet}.1/24 dev veth{subnet}
          ip addr add fd{subnet}::1/64 dev veth{subnet} nodad
          ip -n {ns} link set lo up
          ip -n {ns} link set eth0 up
          ip -n {ns} addr add 192.168.{subnet}.2/24 dev eth0
          ip -n {ns} addr add fd{subnet}::2/64 dev eth0 nodad
          ip -n {ns} route add default via 192.168.{subnet}.1
          ip -n {ns} -6 route add default via fd{subnet}::1
        """)
    machine.succeed("""
      set -e
      ip -n server addr add 192.0.2.2/32 dev lo
      ip -n server addr add 2001:db8:42::2/128 dev lo nodad
      ip route add 192.0.2.2/32 via 192.168.42.2
      ip -6 route add 2001:db8:42::2/128 via fd42::2
    """)
    probe = "${pkgs.python3}/bin/python3 ${probe}"
    machine.succeed(f"systemd-run --unit=probe ip netns exec server {probe} serve")
    machine.wait_until_succeeds(
        "ip netns exec server ss -Hlun | grep -q '2001:db8:42::2.*:68 '", timeout=timedelta(seconds=20)
    )
    with subtest("VPN-KS-2/3/5: исходящие IPv4 и IPv6, DHCPv4, быстрый отказ"):
        machine.succeed(f"{probe} output")
    with subtest("VPN-KS-3/4/5: пересылка IPv4 и IPv6, быстрый отказ"):
        machine.succeed(f"ip netns exec client {probe} forward")

    with subtest("VPN-KS-2: получение аренды DHCPv4 по broadcast и продление по unicast"):
        # Сервер в отдельной сети вне разрешённых LAN. Счётчики на его стороне
        # отличают unicast при продлении от повторного получения через broadcast.
        machine.succeed("""
          set -e
          ip netns add dhcp
          ip link add lease0 type veth peer name eth0 netns dhcp
          ip link set lease0 up
          ip -n dhcp link set lo up
          ip -n dhcp link set eth0 up
          ip -n dhcp addr add 198.51.100.1/24 dev eth0
          echo '
          table ip observe {
            chain input {
              type filter hook input priority filter; policy accept;
              ip daddr 255.255.255.255 udp sport 68 udp dport 67 counter
              ip daddr 198.51.100.1 udp sport 68 udp dport 67 counter
            }
          }
          ' | ip netns exec dhcp nft -f -
          systemd-run --unit=lease-server ip netns exec dhcp ${pkgs.dnsmasq}/bin/dnsmasq \
            --no-daemon --port=0 --interface=eth0 --bind-interfaces --dhcp-authoritative \
            --dhcp-range=198.51.100.2,198.51.100.2,255.255.255.0,2m --dhcp-leasefile=/run/leases
        """)
        wait = timedelta(seconds=20)
        machine.wait_until_succeeds("ip netns exec dhcp ss -Hlun | grep -q ':67 '", timeout=wait)
        machine.succeed("systemd-run --unit=lease-client ${pkgs.busybox}/bin/udhcpc -f -n -i lease0 -s ${leaseHook}")
        observe = "ip netns exec dhcp nft -nn list chain ip observe input"
        machine.wait_until_succeeds("grep -Fxq 'bound 198.51.100.2' /run/lease-events", timeout=wait)
        machine.succeed(observe + " | grep -E '255[.]255[.]255[.]255 .*counter packets [1-9]'")
        machine.succeed(observe + " | grep -F '198.51.100.1 ' | grep -F 'counter packets 0 '")
        machine.succeed("systemctl kill --signal=USR1 --kill-whom=main lease-client.service")
        machine.wait_until_succeeds("grep -Fxq 'renew 198.51.100.2' /run/lease-events", timeout=wait)
        machine.succeed(observe + " | grep -E '198[.]51[.]100[.]1 .*counter packets [1-9]'")
        machine.succeed("ip -4 addr show dev lease0 | grep -F '198.51.100.2/24'")
  '';
}
