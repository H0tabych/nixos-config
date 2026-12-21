# Фича: sgms-laptop · Слот: — · Домен: hosts · Классы: N · Для: sgm
# Контракт: ARCH-4, HOST-1, STR-8. Композиция хоста + факты my.host.* (без пакетов и сервисов).
# Зависимости: presets base/laptop/desktop/development/media/gaming/containers/ml/tunnel; gpu-*, vpn-client
# подключаются прямо из хоста (HOST-3, персональная фича, не для класса laptop);
# machines/sgms-laptop/hardware.nix — исключение STR-9.
{ config, inputs, ... }:
let
  n = config.flake.modules.nixos;
in
{
  flake.nixosConfigurations.sgms-laptop = inputs.nixpkgs.lib.nixosSystem {
    system = "x86_64-linux";
    modules = [ n.sgms-laptop ];
  };

  flake.modules.nixos.sgms-laptop = {
    imports = [
      n.base
      n.laptop
      n.desktop
      n.development
      n.media
      n.gaming
      n.containers
      n.ml
      n.gpu-integrated
      n.gpu-discrete
      n.gpu-hybrid
      n.tunnel
      n.vpn-client
      ../../machines/sgms-laptop/hardware.nix
    ];

    my.host = {
      name = "sgms-laptop";
      class = "laptop";
      # Установка 26.05. В R9.12 проверены сборки системы и HM с обеими версиями (HOST-5).
      stateVersion = "26.11";
      users = [ "sgm" ];

      gpu = {
        integratedBusId = "0000:00:02.0";
        discreteBusId = "0000:01:00.0";
        vramGiB = 4;
        compute = "cuda";
        computeCapability = "7.5";
      };

      battery = {
        present = true;
        capacityWh = 48;
      };

      inputDevices = [
        "AT Translated Set 2 keyboard"
        "ELAN1203:00 04F3:307A Touchpad"
        "Lid Switch"
        "Power Button"
        "Asus WMI hotkeys"
      ];

      keyboardLayout = "us,ru";

      outputs = [
        {
          name = "internal";
          # Подтверждено логом waybar на хосте (2026-10-12): "Bar configured ... for
          # output: eDP-1" — встроенная панель.
          connector = "eDP-1";
          width = 1920;
          height = 1080;
          refreshRate = 144;
          internal = true;
        }
      ];

      # Подтверждено lsblk + ls -l /dev/disk/by-id/ на машине (2026-10-10): единственный
      # NVMe, Intel SSDPEKNU512GZ (совпадает с §5 docs/hosts/sgms-laptop.md); by-id — для
      # устойчивости к порядку перечисления при декларативной разметке (STO-1).
      disk.device = "/dev/disk/by-id/nvme-INTEL_SSDPEKNU512GZ_PHKA237205CL512A";

      # STO-4: ≥ объёма RAM (24 ГиБ = 16+8, docs/hosts/sgms-laptop.md §4) с
      # запасом на рост сжатых страниц при гибернации → 28 ГиБ.
      # При замене планок пересчитать и пересоздать файл (затем resume.offset).
      swap.sizeMiB = 28672;

      # STO-5: смещение swap-файла. Считается на машине по уже созданному файлу
      # (`just hibernate-offset`) и пересчитывается при его пересоздании.
      # ПРОВЕРИТЬ: значение ниже — заполняется после первого прогона R5.1.
      # resume.offset = null;
      resume.offset = 15787436;
    };

    my.ai.inference = {
      # 5 минут простоя — компромисс между повторной загрузкой модели (FIM
      # ждёт первый токен) и временем до освобождения VRAM под игры/проектные
      # сборки (AI-RES-1, AI-RES-5). Пересмотреть после замера p95 (AI-A2).
      keepAlive = "5m";
    };

    # dsh ходит к провайдеру напрямую, в родном протоколе агента (ADR-051): ключ провайдера —
    # секрет из sops пользователя, фича agents-keys отдаёт его лаунчеру файлом 0400. Имя ключа в
    # sops прежнее (`ai.gateway.providerKey.primary`): переименовать в `ai.agents.dsh.apiKey` —
    # `just sops-edit` и правка строки ниже (делает человек).
    my.ai.agentKeys.dsh.sopsKey = "ai.gateway.providerKey.primary";

    # Шлюз: MCP-вход агентов (AI-GW-14) и локальные роли (AI-GW-2). Облачных провайдеров, ролей и
    # цен в нём нет (ADR-051): модель выбирает владелец в интерфейсе агента, агент ходит к ней в
    # родном протоколе (dsh — на DeepSeek напрямую, claude и codex — по подписке).
    # Матрица ключей доступа (AI-GW-4): на агента — ключи `-online` и `-offline`; ключ нужен для
    # инструментов MCP-шлюза, `offline` инструментов не получает.
    my.ai.gateway.agents = {
      # Те же инструменты у всех трёх агентов (AI-A16): claude — плагин `ai-tools`, dsh — плагин
      # `dsh-mcp-client`, codex — переопределения конфигурации; вход `gateway`, доступ — ключом
      # `<агент>-online`.
      dsh.mcp = [
        "jira"
        "web-search"
      ];
      claude.mcp = [
        "jira"
        "web-search"
      ];
      codex.mcp = [
        "jira"
        "web-search"
      ];
    };

    # MCP-шлюз (AI-GW-14, R9.23): серверы с секретом и удалённые. `jira` и `web-search`
    # определяют фичи mcp-jira и web-search-searxng (пакет и обёртка), здесь — адрес трекера и
    # источник токена. Токен Jira — файл в домашнем каталоге (решение владельца 2026-11-14: не в
    # sops); файл виден агентам с доступом к $HOME, поэтому токен выдавать с минимальными правами.
    # Нет файла — сервер вычёркивается (AI-GW-9). `github` (удалённый сервер, только чтение:
    # заголовок `X-MCP-Readonly` + токен «только чтение») не заведён: токена в
    # ~/Documents/job/ControlSystems/projects нет. Добавить: `github = { type = "http"; url =
    # "https://api.githubcopilot.com/mcp/"; headers.X-MCP-Readonly = "true"; secret = true;
    # secretHomeFile = "<файл токена>"; };` и `github` в `agents.<агент>.mcp`.
    my.ai.gateway.mcp.jira = {
      env.JIRA_URL = "https://jira.controlsystems.ru";
      secretHomeFile = "Documents/job/ControlSystems/projects/token_jira.txt";
    };

    my.tunnel = {
      # M2 включён на машине 2026-11-06 (гейт 7.3, результаты — docs/runbook/tunnel.md,
      # «Результаты гейта на машине»). Откат — `mode = "m1"` и пересборка (VPN-MOD-5):
      # порядок и таймер автоотката — docs/runbook/tunnel.md, раздел «Переход на M2».
      mode = "m2";

      # Корпоративный split-horizon (VPN-DNS-1, класс scoped; ADR-34 — зоны
      # вкладываются в dns-resolver, а не пишутся vpn-client'ом).
      # Данные публичные (SEC-2 класс C, VPN-RTE-1): адрес внутреннего резолвера
      # и имена зон — не секрет, секрет только учётные данные (vpnClient.credentials).
      # link: в assets/vpn-client/sgms-laptop.ovpn задан `dev tun` → первый
      # свободный интерфейс tun0. Опущенный link по VPN-DNS-1 — отказ.
      #
      # Значения сверены с живым туннелем 2026-12-03 (профиль ovpn.controlsystems.ru,
      # VPN сменён 2026-11-23): сервер отдаёт `dhcp-option DNS 10.0.1.252` и
      # `DOMAIN-SEARCH cs.local controlsystems.ru metasfera.ru`; 10.0.1.252 отвечает
      # `jira.controlsystems.ru` → 10.128.0.18, `gitlab.metasfera.ru` → 10.150.0.19.
      # Прежний 10.150.0.254 (данные профиля 176.108.246.18 от 2026-10-14) внутренних
      # имён controlsystems.ru не знает (NXDOMAIN), публичный DNS — тоже, поэтому
      # Jira не открывалась. Зоны — ровно те, что присылает сервер; в `cs.local`
      # ресурсы не проверялись. Имя самого сервера VPN тоже в зоне — переподключение
      # от этого не зависит (persist-remote-ip в vpn-client).
      #
      # Почему scoped, а не глобальный резолвер: корпоративный резолвер не должен
      # видеть личные запросы (D6; прежний 10.150.0.254 к тому же подменял внешние
      # имена: example.com → 8.6.112.0). Routing-only домены этого не допускают.
      dns.scopedZones = [
        {
          zones = [
            "metasfera.ru"
            "controlsystems.ru"
            "cs.local"
          ];
          server = "10.0.1.252";
          link = "tun0";
        }
      ];

      # VPN-KS-2: корпоративный линк исключён из kill switch — иначе рабочие
      # ресурсы стали бы недоступны при поднятом туннеле (§2.6, сосуществование).
      killswitch.allowedInterfaces = [ "tun0" ];
    };
  };
}
