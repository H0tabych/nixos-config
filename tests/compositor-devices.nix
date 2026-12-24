# DESK-5, A5. События приходят от настоящего устройства DRM в ВМ.
# Только служба выбора GPU видит вместо sysfs две карты с заданными выходами.
{ pkgs, nixosModules, ... }:
let
  drm = "/run/fixture/drm";
  external = "${drm}/card7-HDMI-A-1/status";
in
pkgs.testers.runNixOSTest {
  name = "compositor-devices";
  nodes.machine =
    { lib, ... }:
    {
      imports = [
        nixosModules.host-facts
        nixosModules.session-hyprland
      ];
      my.host = {
        name = "compositor-fixture";
        class = "vm";
        gpu = {
          integratedBusId = "0000:00:02.0";
          discreteBusId = "0000:03:00.0";
        };
      };
      # Для проверки системного юнита сеанс Wayland не нужен.
      programs.hyprland.enable = lib.mkForce false;
      boot.kernelModules = [ "vkms" ];
      systemd.tmpfiles.rules = [
        "d ${drm}/0000:00:02.0"
        "d ${drm}/0000:03:00.0"
        "L ${drm}/card9/device - - - - ../0000:00:02.0"
        "L ${drm}/card7/device - - - - ../0000:03:00.0"
        "f ${drm}/card9-eDP-1/status - - - - connected"
        "f ${external} - - - - disconnected"
      ];
      systemd.services.compositor-devices.serviceConfig.BindReadOnlyPaths = [
        "/run/fixture:/sys/class"
      ];
    };

  testScript = ''
    machine.wait_for_unit("multi-user.target")
    machine.succeed("test -d /sys/module/vkms")
    devices = "/run/compositor-devices/aq-drm-devices"
    integrated = "/dev/dri/by-host/igpu"
    both = integrated + ":/dev/dri/by-host/dgpu"
    trigger = "udevadm trigger --action=change --settle /sys/class/drm/card[0-9]"

    def expect(expected):
        machine.wait_until_succeeds(f'test "$(cat {devices})" = "{expected}"', timeout=10)
        machine.succeed("systemctl is-active --quiet compositor-devices.path")
        machine.succeed("test $(systemctl show -p Result --value compositor-devices.service) = success")
        machine.succeed(
            ". /etc/xdg/uwsm/env.d/10-compositor-devices && "
            f'test "$AQ_DRM_DEVICES" = "{expected}"'
        )

    with subtest("До входа в сеанс достаточно встроенной карты"):
        expect(integrated)

    with subtest("Серия событий DRM и последнее подключение"):
        machine.succeed(f"set -e; for i in $(seq 1 12); do {trigger}; sleep 0.1; done")
        machine.succeed("echo connected > ${external} && " + trigger)
        expect(both)

    with subtest("После отключения внешнего монитора остаётся только iGPU"):
        machine.succeed("echo disconnected > ${external} && " + trigger)
        expect(integrated)

    with subtest("Событие до запуска наблюдателя сохраняется"):
        machine.succeed("systemctl stop compositor-devices.path")
        machine.succeed("echo connected > ${external} && " + trigger)
        machine.succeed("systemctl start compositor-devices.path")
        expect(both)
  '';
}
