# Фича: inference-service-ollama · Слот: inference-service · Домен: ai · Классы: N · Для: хоста с ml
# Контракт: AI-INF-1…12 (AI_SUBSYSTEM.md §3.1), AI-RES-1…3 (§5.1-5.2). Пакет и теги
# моделей — ПРОВЕРИТЬ перед первой сборкой (Приложение P.2/P.3: эскиз помечен
# «синтаксис проверить сборкой»); API inference-release (/api/ps, keep_alive) —
# ПРОВЕРИТЬ живым вызовом (не подтверждается статическим анализом). Pre-sleep/post-resume
# (AI-INF-6) — первый такой паттерн в репозитории; порядок целей — ПРОВЕРИТЬ на хосте.
# R8.4 (AI-CMP-4): адрес инференса и роль→модель пишутся в machine.d/ai-env —
# тот же приём, что zsh-env у shell-zsh.nix (сама фича пишет файл в каталог,
# которым владеет dotfiles-link, DOT-5/§2.4 AI_SUBSYSTEM.md); dotfiles читают
# переменные, именам моделей там взяться нельзя (AI-ROLE-2, DOT-1/DOT-6).
# Зависимости: host-facts (my.host.gpu.*), ai-facts (my.ai.*), при M2 — факты
# клиента из my.tunnel.route. Только чтение значений, состав — пресетом ml (ARCH-3).
{ lib, ... }:
{
  flake.modules.nixos.inference-service-ollama =
    { config, pkgs, ... }:
    let
      gpu = config.my.host.gpu;
      inference = config.my.ai.inference;
      ollama = config.services.ollama;

      pkg =
        {
          cuda = pkgs.ollama-cuda;
          vulkan = pkgs.ollama-vulkan;
          none = pkgs.ollama-cpu;
        }
        .${gpu.compute};

      # Теги — ПРОВЕРИТЬ по карточкам моделей (P.2).
      roles =
        if gpu.compute == "none" || gpu.vramGiB == null then
          { }
        else if gpu.vramGiB >= 6 then
          {
            local-fast = "qwen2.5-coder:1.5b-base";
            local-chat = "qwen2.5-coder:7b";
          }
        else if gpu.vramGiB >= 3 then
          { local-fast = "qwen2.5-coder:1.5b-base"; }
        else
          { };

      inferenceRelease = pkgs.writeShellScriptBin "inference-release" ''
        set -euo pipefail
        url="http://${inference.host}:${toString inference.port}"
        # ПРОВЕРИТЬ: путь /api/ps и поле .models[].name — по документации Ollama.
        models=$(${pkgs.curl}/bin/curl -sf "$url/api/ps" | ${pkgs.jq}/bin/jq -r '.models[]?.name')
        for m in $models; do
          ${pkgs.curl}/bin/curl -sf "$url/api/generate" \
            -d "{\"model\":\"$m\",\"keep_alive\":0}" >/dev/null || true
        done
        # Запрос с keep_alive=0 возвращается сразу, а память освобождается позже. Вызывающему
        # (сон, игра) нужна уже свободная VRAM, поэтому ждём пустой /api/ps с ограничением.
        for _ in $(${pkgs.coreutils}/bin/seq 1 100); do
          [ -z "$(${pkgs.curl}/bin/curl -sf "$url/api/ps" | ${pkgs.jq}/bin/jq -r '.models[]?.name')" ] && exit 0
          ${pkgs.coreutils}/bin/sleep 0.1
        done
        echo "inference-release: модели не выгрузились за 10 с" >&2
      '';

      # AI-INF-6. Ollama обнаруживает GPU при старте. udev создаёт узлы NVIDIA и UVM
      # асинхронно. Ограничиваем ожидание, при отказе оставляем диагностику и запуск на CPU.
      gpuReady = pkgs.writeShellScript "inference-gpu-ready" ''
        wait_for() { # функция проверки, секунды
          for ((i=0; i < $2 * 10; i++)); do
            "$1" && return 0
            ${pkgs.coreutils}/bin/sleep 0.1
          done
          return 1
        }
        driver_live() {
          [ "$(${pkgs.coreutils}/bin/cat /sys/module/nvidia/initstate 2>/dev/null)" = live ]
        }
        allowed_device() {
          # После перезагрузки UVM старый узел может ещё иметь прежний major.
          local major
          [ -c "$1" ] && major=$(${pkgs.coreutils}/bin/stat -Lc %Hr "$1") &&
            ${pkgs.gnugrep}/bin/grep -qE "^[[:space:]]*''${major}[[:space:]]+$2$" /proc/devices
        }
        devices_ready() {
          allowed_device /dev/nvidiactl nvidiactl &&
            allowed_device /dev/nvidia0 nvidiactl &&
            allowed_device /dev/nvidia-uvm nvidia-uvm
        }
        wait_for driver_live 30 \
          || { echo "inference-gpu-ready: драйвер NVIDIA не поднялся за 30 с, сервис стартует без GPU" >&2; exit 0; }
        ${pkgs.kmod}/bin/modprobe nvidia_uvm \
          || echo "inference-gpu-ready: не удалось загрузить nvidia_uvm" >&2
        wait_for devices_ready 10 \
          || echo "inference-gpu-ready: устройства NVIDIA или их группы не готовы за 10 с" >&2
      '';
    in
    {
      my.ai.local = roles;

      services.ollama = {
        enable = true;
        package = pkg;
        inherit (inference) host;
        inherit (inference) port;
        inherit (inference) modelsDir;
        loadModels = lib.attrValues roles;
        environmentVariables = {
          OLLAMA_KEEP_ALIVE = inference.keepAlive;
          OLLAMA_MAX_LOADED_MODELS = "1"; # AI-RES-1
        };
      };

      environment.systemPackages = [ inferenceRelease ];

      # В M2 маршрут появляется в ExecStartPost клиента, уже после network-online.
      # Упорядочиваем только фоновый pull при совместном старте. After не тянет
      # клиент за собой и не мешает серверу отвечать локально без сети.
      systemd.services.ollama-model-loader = lib.mkIf (ollama.loadModels != [ ]) {
        after = lib.optionals ((config.my.tunnel.mode or null) == "m2") (
          config.my.tunnel.route.restartUnits or [ ]
        );
        # AI-INF-6/10. После сна Ollama стартует заново, пока сеть ещё поднимается.
        # Обновляем изменяемые теги при каждой загрузке ОС. Маркер в /run переживает
        # остановку службы, но не перезагрузку. При syncModels нужна штатная очистка.
        serviceConfig = lib.mkIf (!ollama.syncModels) {
          RuntimeDirectory = "ollama-model-loader";
          RuntimeDirectoryPreserve = "yes";
        };
        script = lib.mkIf (!ollama.syncModels) (
          lib.mkMerge [
            (lib.mkBefore ''
              if [ -s "$RUNTIME_DIRECTORY/pulled" ]; then
                tags=$(${pkgs.curl}/bin/curl -q -fs --noproxy '*' --max-time 3 \
                  --retry 4 --retry-connrefused --retry-delay 1 --retry-max-time 8 "http://$OLLAMA_HOST/api/tags") \
                  || { echo "ollama server not responding: /api/tags" >&2; exit 1; }
                missing=$(${pkgs.jq}/bin/jq -er --argjson wanted ${lib.escapeShellArg (builtins.toJSON ollama.loadModels)} '
                  .models | if type != "array" then error("invalid model list") else . end
                  | map(select((.remote_host // "") == "" and (.remote_model // "") == "") | .name)
                  | . as $have | ($wanted - $have) | length
                ' <<< "$tags")
                if [ "$missing" = 0 ]; then exit 0; fi
                : > "$RUNTIME_DIRECTORY/pulled"
              fi
            '')
            # Скрипт NixOS использует set -e. При ошибке pull маркера успеха нет.
            (lib.mkAfter ''
              echo ok > "$RUNTIME_DIRECTORY/pulled"
            '')
          ]
        );
      };

      # DevicePolicy=closed применяет DeviceAllow до ExecStartPre. Если загрузить
      # nvidia_uvm внутри юнита Ollama, systemd уже пропустил группу char-nvidia-uvm.
      # Без RemainAfterExit подготовка повторяется и при новом старте после сна.
      systemd.services.inference-gpu-ready = lib.mkIf (gpu.compute == "cuda") {
        description = "Prepare NVIDIA devices before Ollama sandbox setup";
        serviceConfig = {
          Type = "oneshot";
          ExecStart = gpuReady;
          TimeoutStartSec = "45s";
        };
      };
      systemd.services.ollama = lib.mkIf (gpu.compute == "cuda") {
        wants = [ "inference-gpu-ready.service" ];
        after = [ "inference-gpu-ready.service" ];
      };

      # AI-INF-8: каталог моделей лежит на томе данных, а не в состоянии сервиса, поэтому его
      # владелец должен быть известен заранее. При DynamicUser UID выбирается при старте, и
      # создать каталог с нужным владельцем нельзя. Поэтому у сервиса статическая учётная
      # запись: systemd при DynamicUser=yes использует уже существующего пользователя с таким
      # именем, а песочница сервиса (ProtectSystem=strict, ReadWritePaths на models) остаётся.
      # Имя — сервисная учётная запись, не пользователь системы (ARCH-17).
      services.ollama = {
        user = "ollama";
        group = "ollama";
      };

      # Первая строка — каталог моделей (AI-INF-8). Остальное — AI-CMP-4: адрес инференса и
      # роль→модель пишутся в machine.d, не в dotfiles.
      systemd.tmpfiles.rules = [
        "d ${inference.modelsDir} 0750 ollama ollama - -"
      ]
      ++ lib.concatMap (user: [
        "L+ /home/${user}/.config/machine.d/ai-env - - - - ${pkgs.writeText "ai-env" ''
          # Сгенерировано Nix (inference-service-ollama, AI-CMP-4) — не редактируйте руками.
          export AI_INFERENCE_URL="http://${inference.host}:${toString inference.port}"
          export AI_MODEL_LOCAL_FAST="${roles.local-fast or ""}"
          export AI_MODEL_LOCAL_CHAT="${roles.local-chat or ""}"
        ''}"
      ]) config.my.host.users;

      # AI-INF-6: выгрузка до сна, перезапуск после — известный отказ Ollama
      # (после resume вычислительная библиотека теряет устройство GPU).
      systemd.services.inference-pre-sleep = {
        # Раньше драйверных юнитов: nvidia-*.service при включённом PreserveVideoMemoryAllocations
        # сбрасывают занятую VRAM в файл (в журнале 2026-11-06: 1,5 ГБ и +31 с на цикл, когда
        # модель ещё не выгрузилась). Между «до сна» и «до драйвера» порядка не было — гонка.
        before = [
          "sleep.target"
          "nvidia-suspend.service"
          "nvidia-hibernate.service"
          "nvidia-suspend-then-hibernate.service"
        ];
        wantedBy = [ "sleep.target" ];
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "${inferenceRelease}/bin/inference-release";
        };
      };

      systemd.services.inference-post-resume = {
        after = [
          "suspend.target"
          "hibernate.target"
          "hybrid-sleep.target"
          "suspend-then-hibernate.target"
        ];
        wantedBy = [
          "suspend.target"
          "hibernate.target"
          "hybrid-sleep.target"
          "suspend-then-hibernate.target"
        ];
        serviceConfig.Type = "oneshot";
        # Отказ выгрузки модуля не скрывается (R9.24): причина — в журнал, юнит завершается с
        # ошибкой (виден в `systemctl --failed`), но Ollama всё равно запускается — инференс
        # остаётся доступен хотя бы на CPU. Модуль не загружен вовсе — не отказ (нет GPU).
        script = ''
          rc=0
          systemctl stop ollama.service || rc=1
        ''
        + lib.optionalString (gpu.compute == "cuda") ''
          if [ -d /sys/module/nvidia_uvm ] && ! ${pkgs.kmod}/bin/rmmod nvidia_uvm; then
            echo "inference-post-resume: nvidia_uvm не выгрузился (модуль занят?), GPU после resume может быть недоступен" >&2
            rc=1
          fi
          ${pkgs.kmod}/bin/modprobe nvidia_uvm || {
            echo "inference-post-resume: nvidia_uvm не загрузился" >&2
            rc=1
          }
        ''
        + ''
          systemctl start ollama.service || rc=1
          exit $rc
        '';
      };
    };
}
