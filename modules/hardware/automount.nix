# Фича: automount · Слот: — · Домен: hardware · Классы: N · Для: всех хостов
# Контракт: — (автомонтирование съёмных носителей, ARCHITECTURE.md §6 — hardware).
# NTFS включается через boot.supportedFilesystems: эта опция добавляет ntfs3g в
# system.fsPackages, то есть mount.ntfs/mount.ntfs-3g появляются там, где их ищет
# udisks2, и одновременно готовит initrd. Прежний вариант (ntfs3g в
# environment.systemPackages) работал, но тащил весь пакет в системный PATH ради
# двух mount-хелперов — штатная опция выражает ту же нужду точнее (ARCH-11).
# Ядровый ntfs3 на проверенном носителе не монтировался на запись, поэтому нужен
# именно ntfs3g.
# Зависимости: —
_: {
  flake.modules.nixos.automount =
    {
      lib,
      options,
      pkgs,
      ...
    }:
    let
      # Сохраняем набор бэкендов штатного пакета NixOS (он отличается от pkgs.gvfs).
      gvfs = options.services.gvfs.package.default;
    in
    {
      services.udisks2.enable = true;
      services.gvfs.enable = true;
      # R9.12, GNOME/gvfs#878. При недоступном gvfsd во время входа
      # gvfsd-fuse должен завершиться без SIGSEGV и зависшего монтирования.
      services.gvfs.package = lib.mkIf (gvfs.version == "1.62.0") (
        gvfs.overrideAttrs (old: {
          patches = (old.patches or [ ]) ++ [
            (pkgs.fetchpatch {
              name = "gvfs-44ad56e.patch";
              url = "https://github.com/GNOME/gvfs/commit/44ad56ed56e48a48636358a1e950c8893ca6eb1c.patch";
              hash = "sha256-vavWXsUBnwArBhiPp729KV5LRhIgQiNBh7VJTcrFq04=";
            })
          ];
        })
      );
      boot.supportedFilesystems.ntfs = true;
    };
}
