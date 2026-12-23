# AI-INF-6. systemd разрешает группы устройств при создании cgroup службы.
# В ВМ роль динамической группы nvidia-uvm играет ppp из модуля ppp_generic.
{ pkgs, nixosModules, ... }:
let
  base = {
    imports = [
      nixosModules.host-facts
      nixosModules.ai-facts
      nixosModules.inference-service-ollama
    ];
    my.host = {
      name = "inference-ready-fixture";
      class = "vm";
      stateVersion = "26.11";
    };
    my.ai.inference.keepAlive = "5m";
  };
  prepare = pkgs.writeShellScript "register-test-device" ''
    set -eu
    if [ ! -e /run/prepare-count ] && grep -q ' ppp$' /proc/devices; then
      echo "Тест требует отсутствия группы ppp до подготовки" >&2
      exit 1
    fi
    ${pkgs.kmod}/bin/modprobe ppp_generic
    test -c /dev/ppp
    echo ready >> /run/prepare-count
  '';
  # "+" даёт CAP_NET_ADMIN для открытия ppp, но не снимает DevicePolicy юнита.
  probe = pkgs.writeShellScript "open-test-device" ''
    set -eu
    test -c /dev/ppp
    exec 3</dev/ppp
  '';
  denied = pkgs.writeText "check-device-policy.py" ''
    import errno
    import os
    try:
        os.open("/dev/ppp", os.O_RDONLY)
    except OSError as error:
        if error.errno != errno.EPERM:
            raise
    else:
        raise SystemExit("DevicePolicy=closed did not deny access")
  '';
in
pkgs.testers.runNixOSTest {
  name = "inference-gpu-ready";
  nodes.cpu = base;
  nodes.machine =
    { lib, ... }:
    {
      imports = [ base ];
      my.host.gpu.compute = "cuda";
      # Оставляем настоящий юнит Ollama и его песочницу. Видеокарты в ВМ нет.
      services.ollama.package = lib.mkForce pkgs.ollama-cpu;
      systemd.services.inference-gpu-ready.serviceConfig.ExecStart = lib.mkForce prepare;
      systemd.services.ollama.serviceConfig = {
        DeviceAllow = [ "char-ppp" ];
        ExecStartPre = "+${probe}";
      };
    };

  testScript = ''
    with subtest("CPU не зависит от подготовки NVIDIA"):
        cpu.wait_for_unit("ollama.service")
        cpu.succeed("test $(systemctl show -p LoadState --value inference-gpu-ready.service) = not-found")
        cpu.fail("systemctl show -p After -p Wants ollama | grep -F inference-gpu-ready.service")
        cpu.succeed("systemctl start inference-post-resume.service")
        cpu.wait_for_unit("ollama.service")

    with subtest("Группа доступна уже при первом старте в закрытой cgroup"):
        machine.wait_for_unit("ollama.service")
        machine.succeed("test $(systemctl show -p DevicePolicy --value ollama) = closed")
        for prop in ("Wants", "After"):
            machine.succeed(f"systemctl show -p {prop} --value ollama | grep -Fw inference-gpu-ready.service")
        machine.succeed("test $(wc -l </run/prepare-count) = 1")
        machine.succeed("test $(systemctl show -p NRestarts --value ollama) = 0")

    with subtest("Без DeviceAllow тот же доступ запрещён"):
        machine.succeed("systemd-run --wait -p DevicePolicy=closed ${pkgs.python3}/bin/python3 ${denied}")

    with subtest("Подготовка повторяется при следующем запуске"):
        machine.succeed("systemctl restart ollama.service")
        machine.wait_for_unit("ollama.service")
        machine.succeed("test $(wc -l </run/prepare-count) = 2")
  '';
}
