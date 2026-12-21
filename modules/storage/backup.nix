# Фича: backup · Слот: — · Домен: storage · Классы: N · Для: хостов с btrfs
# Контракт: STO-8 (локальные снимки + копия на внешний носитель, проверка
# восстановления, ключи в бэкапе — SEC-13; хранилища моделей и кэши исключены).
# Владеет расписанием снимков, политикой хранения и монтированием верхнего
# уровня btrfs, нужного для работы со подтомами (Приложение A ROADMAP).
#
# В btrbk 0.32.7 даже snapshot читает target и при недоступном диске пропускает
# ротацию. У таймера нет target. Внешняя копия — ручной resume по external.conf.
# Процедура и проверка восстановления — docs/runbook/storage.md (STO-8, A11).
#
# Что входит: подтома rootfs (вместе с /etc/ssh — источник age-ключа sops, SEC-13)
# и home (включая ~/.config/sops/age). Что НЕ входит: подтом data
# (/var/lib/nosnapshot) — модели, игровая библиотека, образы контейнеров: он
# просто не перечислен, поэтому STO-1/STO-8 выполняются составом, а не исключениями.
# ⚠ РАСХОЖДЕНИЕ со STO-8 в части «кэши исключены»: ~/.cache лежит внутри подтома
# home, а btrfs send/receive не умеет исключать подкаталоги. Для локальных снимков
# это почти бесплатно (CoW), но во внешнюю копию кэш уезжает. Снимается только
# выделением ~/.cache в отдельный подтом — это правка layout, то есть разметки
# (PNR-2), поэтому отложено; зафиксировать в реестре отступлений runbook.
# AI-INF-8: каталог моделей (my.ai.inference.modelsDir, если подсистема ML есть на хосте)
# обязан лежать вне перечисленных ниже подтомов. Опция читается только для проверки, путь
# не дублируется: сборка не проходит, если каталог моделей попал в снимаемый подтом.
# Зависимости: layout (btrfs, подтома rootfs/home/snapshots), host-facts
# (my.host.name), ai-facts (my.ai.inference.modelsDir) — через config, без импорта фич
# (ARCH-3).
_: {
  flake.modules.nixos.backup =
    { config, lib, ... }:
    let
      topLevel = "/mnt/btrfs-top";

      # Подтома, которые попадают в снимки (имена из настройки btrbk ниже).
      snapshotted = [
        "rootfs"
        "home"
      ];

      # Таймер и ручная передача используют одни и те же снимки. Во время
      # передачи локальная ротация не должна удалять её исходный подтом.
      lockFile = "/run/btrbk-system.lock";
      localSettings = {
        lockfile = lockFile;
        timestamp_format = "long";
        snapshot_preserve_min = "2d";
        snapshot_preserve = "14d 8w";
        volume.${topLevel} = {
          snapshot_dir = "snapshots";
          # На машине с btrbk 0.32.7 onchange без предыдущего снимка
          # завершался с кодом 0 и оставлял каталог снимков пустым.
          snapshot_create = "always";
          subvolume = lib.genAttrs snapshotted (_: { });
        };
      };

      # Подтом, на котором лежит каталог: монтирование с самым длинным совпадающим префиксом.
      # null — подсистемы ML на хосте нет, проверять нечего.
      modelsDir = lib.attrByPath [ "my" "ai" "inference" "modelsDir" ] null config;
      coveringMounts =
        if modelsDir == null then
          [ ]
        else
          lib.sort (a: b: lib.stringLength a > lib.stringLength b) (
            lib.filter (mp: mp == "/" || modelsDir == mp || lib.hasPrefix "${mp}/" modelsDir) (
              lib.attrNames config.fileSystems
            )
          );
      modelsSubvolume =
        let
          mp = lib.head coveringMounts;
          subvols = lib.filter (lib.hasPrefix "subvol=") (config.fileSystems.${mp}.options or [ ]);
        in
        if coveringMounts == [ ] || subvols == [ ] then
          null
        else
          lib.removePrefix "subvol=/" (lib.head subvols);
      # Опции btrfs действуют на всю ФС и задаются единообразно (STO-1), поэтому
      # берутся у уже описанного корня, а не переписываются литералом: иначе при
      # правке layout набор разъехался бы. Снимаются только привязка к конкретному
      # подтому и initrd-флаг — здесь монтируется верхний уровень (subvolid=5).
      topLevelOptions =
        (lib.filter (
          o: !(lib.hasPrefix "subvol=" o || lib.hasPrefix "subvolid=" o || o == "x-initrd.mount")
        ) config.fileSystems."/".options)
        ++ [ "subvolid=5" ];
    in
    {
      assertions = [
        {
          assertion = config.fileSystems ? "/" && config.fileSystems."/".fsType == "btrfs";
          message = "фича backup требует btrfs на / (фича layout): снимки делаются подтомами";
        }
        {
          assertion = modelsSubvolume == null || !(lib.elem modelsSubvolume snapshotted);
          message =
            "my.ai.inference.modelsDir (${toString modelsDir}) лежит на подтоме ${toString modelsSubvolume}, "
            + "который входит в снимки backup (STO-8, AI-INF-8): модели должны быть на томе данных вне снимков";
        }
      ];

      # Снимки должны лежать вне смонтированных подтомов, иначе попадают сами в
      # себя (Приложение A ROADMAP). Цель внешней копии (/mnt/backup) не
      # объявляется здесь: носитель подключается руками и монтируется automount.
      fileSystems.${topLevel} = {
        device = config.fileSystems."/".device;
        fsType = "btrfs";
        options = topLevelOptions;
      };

      systemd.tmpfiles.rules = [ "f ${lockFile} 0600 btrbk btrbk -" ];
      services.btrbk.instances = {
        system = {
          onCalendar = "daily";
          snapshotOnly = true;
          settings = localSettings;
        };
        external = {
          onCalendar = null;
          settings = lib.recursiveUpdate localSettings {
            volume.${topLevel}.target = "/mnt/backup/${config.my.host.name}";
            target_preserve_min = "latest";
            target_preserve = "30d 12w 12m";
          };
        };
      };

      # Нужен только конфиг для resume. Штатный юнит выполнил бы полный run.
      systemd.services.btrbk-external.enable = false;
    };
}
