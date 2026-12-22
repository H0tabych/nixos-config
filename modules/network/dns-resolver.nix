# Фича: dns-resolver · Слот: — · Домен: network · Классы: N · Для: хостов с туннелем
# Контракт: VPN-DNS-2 (единственный upstream = точка входа DNS клиента туннеля,
# DNS из DHCP игнорируется), VPN-DNS-1 (класс `scoped`), VPN-DNS-6 (при
# недоступном туннеле — быстрый отказ, откат на DNS провайдера запрещён),
# VPN-DNS-4 (IPv6 по политике). Единственный владелец системного резолвера
# (ADR-34): фичи не пишут resolv.conf сами, а вкладываются в
# my.tunnel.dns.scopedZones.
#
# Почему systemd-resolved. Нужен резолвер, умеющий адресовать запрос по зоне на
# конкретный сервер через конкретный линк — это ровно его domain-routing
# (`Domains=~зона` на линке). Плоский resolv.conf этого не выражает, а именно
# из-за него возникло D6.
#
# Два независимых контура (ADR-37, дефект D8):
#   1. Класс `scoped` — включается, когда владелец линка вложил зоны, НЕЗАВИСИМО
#      от my.tunnel.mode. Корпоративный split-horizon — свойство активного
#      vpn-client, а не режима xray-туннеля; привязка всей фичи к `mode == m2`
#      делала зоны в M1 мёртвым конфигом.
#   2. Строгая политика upstream (VPN-DNS-2, VPN-DNS-6, VPN-DNS-7) — только M2.
#      В M1 обнуление upstream отрезало бы DNS целиком, поэтому там глобальный
#      резолвер остаётся штатным (адреса из DHCP через network-manager), а
#      scoped-зоны ложатся поверх него.
# Зависимости: tunnel-facts (my.tunnel.*) — только чтение (ARCH-3);
# network-manager не должен навязывать DNS в M2 (§2.6) — обеспечено ниже.
_: {
  flake.modules.nixos.dns-resolver =
    { config, lib, ... }:
    let
      cfg = config.my.tunnel;
      m2 = cfg.mode == "m2";

      scoped = cfg.dns.scopedZones;
      links = lib.unique (map (z: z.link) scoped);

      # Линк появляется во время работы. Передаём resolvectl сразу все его
      # серверы и зоны, поскольку dns и domain заменяют список целиком.
      applyLink =
        link:
        let
          entries = lib.filter (z: z.link == link) scoped;
          servers = lib.concatMapStringsSep " " (z: z.server) entries;
          # `~зона` — routing-only domain: на этот линк уходят запросы ТОЛЬКО
          # для перечисленных зон, а не весь прочий трафик (иначе корпоративный
          # резолвер увидел бы личные запросы — причина D6).
          domains = lib.concatMapStringsSep " " (
            z: lib.concatMapStringsSep " " (zone: "~${zone}") z.zones
          ) entries;
        in
        ''
          resolvectl dns ${link} ${servers}
          resolvectl domain ${link} ${domains}
          # Запросы вне зон на этот линк не уходят.
          resolvectl default-route ${link} false
        '';

      # По юниту на линк: каждый привязан к появлению своего устройства.
      scopedUnits = lib.listToAttrs (
        map (
          link:
          lib.nameValuePair "dns-resolver-scoped-${link}" {
            description = "Адресация scoped-зон на линке ${link} (VPN-DNS-1)";

            # Юнит висит на ПОЯВЛЕНИИ линка, а не на multi-user.target. Линк
            # туннеля поднимается позже загрузки (у vpn-client autoStart = false,
            # туннель включают вручную), поэтому oneshot на multi-user.target
            # отрабатывал в пустоту, а с RemainAfterExit = true больше не
            # запускался — зоны не применялись никогда.
            #
            # Имя device-юнита выводится из поля link в данных политики, а не из
            # имени юнита чужой фичи, поэтому ARCH-3 не нарушается: dns-resolver
            # по-прежнему не знает, кто именно поднимает линк.
            bindsTo = [ "sys-subsystem-net-devices-${link}.device" ];
            wantedBy = [ "sys-subsystem-net-devices-${link}.device" ];
            after = [
              "sys-subsystem-net-devices-${link}.device"
              "systemd-resolved.service"
            ];
            requires = [ "systemd-resolved.service" ];

            # resolvectl — из systemd; отдельной опции services.resolved.package нет.
            path = [ config.systemd.package ];
            serviceConfig = {
              Type = "oneshot";
              RemainAfterExit = true;
            };
            # Проверки существования линка нет намеренно: BindsTo гарантирует,
            # что юнит запускается только при живом устройстве и гаснет с ним.
            script = applyLink link;
          }
        ) links
      );
    in
    lib.mkMerge [
      # Системным резолвером становимся в обоих контурах: и для scoped-зон, и
      # для строгой политики M2 — без resolved ни то, ни другое невыразимо.
      (lib.mkIf (m2 || scoped != [ ]) {
        services.resolved = {
          enable = true;

          settings.Resolve = {
            DNSStubListener = "yes";
            # Корпоративный split-horizon не проходит валидацию: внутренние зоны
            # подписаны не так, как их публичные тёзки.
            DNSSEC = false;
          };
        };
      })

      # Контур 1 — класс `scoped` (VPN-DNS-1), независимо от режима (ADR-37).
      (lib.mkIf (scoped != [ ]) {
        assertions = [
          {
            assertion = lib.all (z: z.link != "") scoped;
            message = "dns-resolver: в my.tunnel.dns.scopedZones пустой link — по VPN-DNS-1 это отказ, зону некуда адресовать";
          }
        ];

        systemd.services = scopedUnits;
      })

      # Контур 2 — строгая политика upstream, только M2.
      (lib.mkIf m2 {
        services.resolved.settings.Resolve = {
          # VPN-DNS-2/6. Все запросы вне scoped-зон направляем клиенту
          # через туннель. Без клиента маршрутизация даёт быстрый отказ.
          DNS = [ cfg.interface.dnsAddress ];
          Domains = [ "~." ];

          # VPN-DNS-6: откат на DNS провайдера запрещён — резервных нет.
          FallbackDNS = [ ];

          # VPN-DNS-7: кэш держит клиент туннеля; второй кэш здесь не нужен.
          Cache = "no";
        };

        # VPN-DNS-2, ADR-34. В M2 адреса из DHCP не должны попадать в resolved.
        # В M1 сохраняем штатный DNS сети. В обоих режимах scoped-зонами
        # управляет контур 1 через resolvectl.
        networking.networkmanager = {
          # ARCH-13. Модуль resolved в nixpkgs задаёт "systemd-resolved"
          # без mkDefault, поэтому отключаем основной плагин через mkForce.
          dns = lib.mkForce "none";
          # NetworkManager.conf(5). Даже при dns=none по умолчанию включена
          # отдельная передача DNS каждого соединения в systemd-resolved.
          settings.main.systemd-resolved = false;
        };
      })
    ];
}
