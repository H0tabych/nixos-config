# Runbook — хранилище

Снимки, внешняя копия, восстановление, откат поколения, scrub, гибернация.
Бюджет ёмкости и порог тревоги — в [`../runbook.md`](../runbook.md) (STO-11).

Владельцы механизмов: `storage/swap` (swap и resume), `storage/maintenance`
(scrub), `storage/backup` (снимки и внешняя копия), `storage/layout` (разметка,
лимит записей загрузчика), `base/nix-settings` (GC).

> Все команды ниже выполняет человек. Разметку (`disko`), `mkfs`, `cryptsetup`
> и удаление поколений ассистент не запускает (ROADMAP W10).

---

## 1. Снимки: что делается само

Таймер `btrbk-system.timer` раз в сутки снимает подтома `rootfs` и `home` в
`/mnt/btrfs-top/snapshots`. В `storage/backup` задано `snapshot_create always`,
чтобы гарантировать первый снимок. Снимки создаются и при отсутствии изменений.
Хранение — `14d 8w`, минимум `2d`.

Внешнюю цель таймер **не трогает** (`snapshotOnly = true`): носитель подключается
руками.

```sh
systemctl list-timers btrbk-system.timer
systemctl status btrbk-system.service
sudo btrbk -c /etc/btrbk/system.conf list snapshots
```

## 2. Внешняя копия (STO-8, слой «от потери диска»)

Носитель — отдельный **btrfs**-диск, монтируется в `/mnt/backup` (automount или
вручную). Копия считается существующей только после проверки восстановления.

```sh
# 1. Подключить носитель, убедиться, что он смонтирован
findmnt /mnt/backup

# 2. Пробный прогон — ничего не пишет
sudo btrbk -c /etc/btrbk/system.conf --dry-run resume

# 3. Реальная передача (btrfs send | btrfs receive, инкрементально)
sudo btrbk -c /etc/btrbk/system.conf resume

# 4. Что получилось
sudo btrbk -c /etc/btrbk/system.conf list backups
```

Хранение во внешней копии — `30d 12w 12m`, минимум `latest`.

**Ключи (SEC-13).** Источник age-ключа sops — SSH host-ключ, он лежит в
`/etc/ssh` на подтоме `rootfs`, то есть входит в копию вместе с ним. Проверить:

```sh
sudo btrfs subvolume list /mnt/backup | grep rootfs
```

Ключи пользователя (`~/.config/sops/age`) входят вместе с `home`. Отдельная
офлайн-копия ключей хранится **вне диска** (SEC-13) — не в этой процедуре.

**Если носитель не btrfs** — `btrfs send` неприменим, используйте
`rsync -aHAX` по Приложению A ROADMAP либо копирование с шифрованием. Пробное
восстановление обязательно в любом случае.

## 3. Восстановление из снимка (A11)

Снимки btrbk — **только для чтения**. Восстанавливают не «поверх», а копией.

### 3.1 Отдельные файлы (обычный случай)

```sh
sudo btrbk -c /etc/btrbk/system.conf list snapshots        # выбрать метку
ls /mnt/btrfs-top/snapshots/home.<метка>/<пользователь>/
cp -a /mnt/btrfs-top/snapshots/home.<метка>/<пользователь>/<путь> <куда>
```

### 3.2 Подтом целиком

Выполняется **не из работающей сессии** этого пользователя (для `home`) —
с консоли или из установщика.

```sh
# Создать записываемую копию снимка рядом, не удаляя текущий подтом
sudo btrfs subvolume snapshot /mnt/btrfs-top/snapshots/home.<метка> \
                              /mnt/btrfs-top/home.restored

# Переставить местами: старое оставить до проверки
sudo mv /mnt/btrfs-top/home /mnt/btrfs-top/home.broken
sudo mv /mnt/btrfs-top/home.restored /mnt/btrfs-top/home
sudo reboot
```

Старый подтом (`home.broken`) удалять только после проверки, что система и
данные в порядке.

### 3.3 Проверка восстановления (обязательна, STO-8)

Копия без проверки не считается существующей. Периодичность — не реже раза в
квартал, а также после каждой смены носителя.

По §1 и §2 выберите локальный снимок и внешнюю копию **с одной меткой**.
Для образца возьмите обычный несекретный файл, доступный вашему пользователю.
Подставьте относительный путь от корня снимка `home`.

```sh
snapshot='/mnt/btrfs-top/snapshots/home.<метка>'
backup='/mnt/backup/<хост>/home.<метка>'
sample='<пользователь>/<путь>'
```

Сравните деревья в обе стороны, чтобы обнаружить и пропущенные, и лишние файлы.
`rsync` сверяет содержимое по контрольным суммам. Даже при различиях он может
вернуть 0, поэтому проверяются и код выхода, и пустота списка изменений.

```sh
(
  set -eu
  findmnt --mountpoint /mnt/backup >/dev/null
  compare_snapshot_tree() {
    changes=$(sudo rsync --dry-run -rlDci --out-format='%i' -- "$1/" "$2/")
    if [ -n "$changes" ]; then
      printf '%s\n' "$changes" >&2
      return 1
    fi
  }
  compare_snapshot_tree "$snapshot" "$backup"
  compare_snapshot_tree "$backup" "$snapshot"

  for tree in "$snapshot" "$backup"; do
    [ -f "$tree/$sample" ] && [ ! -L "$tree/$sample" ] || exit 1
  done
  restore_dir=$(mktemp -d)
  cp -- "$backup/$sample" "$restore_dir/sample"
  cmp -s -- "$snapshot/$sample" "$restore_dir/sample"
  printf 'OK — образец восстановлен в %s/sample\n' "$restore_dir"
)
```

Успех — код 0 и сообщение `OK`. Рабочие файлы и оба снимка остаются без изменений.
В журнал внесите дату, общее описание носителя и результат без личных путей.

| Дата | Что проверено | Носитель | Результат |
|---|---|---|---|
| 2026-10-13 | Пробное восстановление R5.2 (`5d4d867`) | Внешний, тип не записан | Успешно. A11 принят на G5 ([ADR-35](../adr/ADR-035-g5-scope-split.md)). 2026-12-21 владелец подтвердил источник копии, повторного прогона не было |

## 4. Откат поколения (OPS-5, A11)

Перед обновлением запишите номер рабочего поколения и проверьте свободное место
на ESP. В 26.11 systemd-boot автоматически меняет имена файлов записей при
`boot`. Выбирайте поколение по номеру и дате в меню загрузчика.

Если после обновления испорчен профиль приложения или изменился формат базы,
верните и соответствующие данные из снимка до обновления (§3). Откат системы
сам по себе сохраняет текущие данные. Это особенно важно для профилей Firefox
при [переходе на 26.11](https://nixos.org/manual/nixos/stable/release-notes.html#sec-release-26.11-incompatibilities).

```sh
# Из меню systemd-boot: выбрать предыдущее поколение (в меню их до 10 —
# boot.loader.systemd-boot.configurationLimit в storage/layout)

# Из работающей системы — посмотреть список и откатиться загрузкой
nixos-rebuild list-generations
sudo nixos-rebuild boot --rollback && sudo reboot
```

После [PNR-3](../runbook.md#pnr-3) значение `nix.gc.options` осталось пустым,
поэтому еженедельная сборка мусора сохраняет поколения. Лимит в 10 записей
касается только меню загрузчика. В течение недели после крупных изменений
чистить поколения запрещено (OPS-5). При нехватке места см.
[порог тревоги](../runbook.md#порог-тревоги).

## 5. Scrub (STO-9)

Раз в месяц, автоматически (`storage/maintenance`). Покрывает всю файловую
систему разом. С 26.11 точке монтирования `/` соответствует экземпляр
`btrfs-scrub@-.timer`.

```sh
systemctl list-timers --all 'btrfs-scrub@*.timer'
sudo btrfs scrub status /
```

Ошибки в выводе scrub — признак проблем с накопителем: снять свежую внешнюю
копию (раздел 2) **до** любых дальнейших действий, затем смотреть SMART.

## 6. Гибернация (STO-5, R5.1)

Смещение swap-файла нужно пересчитывать **при каждом пересоздании файла**
(смена размера, переразметка).

```sh
# 1. Посчитать смещение по уже созданному файлу
just hibernate-offset

# 2. Вписать в modules/hosts/<хост>.nix: my.host.resume.offset = <значение>;
# 3. Применить по OPS-3
just build <хост> && nvd diff /run/current-system result
just test <хост> && just boot <хост>
```

Пока `resume.offset = null`, гибернация недоступна осознанно: политика крышки
остаётся обычным `suspend`, а критический заряд — `PowerOff`
(`flake.lib.host.hibernationReady`, L-12).

**Откат:** вернуть `resume.offset = null` и пересобрать — пункт Hibernate
исчезнет, swap продолжит работать как обычный swap. Либо загрузиться прежним
поколением (раздел 4).
