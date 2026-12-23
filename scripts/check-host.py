# R9.12. Локальная диагностика после загрузки для «just check-host [self-test]».
"""Сохраняем только выбранные метрики. Вывод команд и сообщения журнала остаются вне отчёта."""
import argparse
from collections import Counter
import datetime as dt
import http.client
import json
import os
from pathlib import Path
import pwd
import re
import stat
import subprocess
import sys
import tempfile
import time


SYSTEM = """
NetworkManager systemd-resolved nftables tunnel-routes tunnel-xray display-manager
bluetooth docker transmission ollama searx home-manager-{user} llm-gateway-{user}
"""
DESKTOP = """
pipewire pipewire-pulse wireplumber xdg-desktop-portal xdg-desktop-portal-hyprland
hypridle eww eww-bars effects-profile mako hyprpaper udiskie blueman-applet
cliphist hyprpolkitagent swayosd-server
"""
TIMERS = ("btrbk-system", "btrfs-scrub@-", "fstrim", "nix-gc")
APPLET = "blueman-applet.service"
XDG_APPLET = "app-blueman@autostart.service"
APPLET_BUS = "org.blueman.Applet"
PROCESSES = {
    "firefox", "Web Content", "Isolated Web Co", "chrome", "chromium", "code", "zed",
    "steam", "steamwebhelper", "Hyprland", "Xwayland", "ollama", "bifrost-http",
    "codex", "claude", "dsh", "nix", "nix-daemon", "rust-analyzer", "qemu-system-x86",
    "node", "python3", "gopls", "clangd", "Docker", "dockerd", "containerd",
}
# Имена из /proc/PID/status. MainThread — общее имя, не идентификатор приложения.
MEMORY_PROCESSES = PROCESSES | {
    "MainThread", "clangd.main", "mcp-language-se", "nixd", "nil", "nvim", "emacs", "electron",
    "WebExtensions", "Privileged Cont", "Isolated Servic", "QtWebEngineProc", "hyprpaper", "eww",
}
JOURNAL_PROCESSES = PROCESSES | {
    "blueman-applet", "bluetoothd", "systemd", "dbus-broker", "dbus-daemon", "wireplumber",
    "pipewire", "uwsm", "kded6", "xdg-desktop-por", "NetworkManager", "systemd-udevd",
    "systemd-logind", "polkitd", "sddm", "sddm-helper", "wpa_supplicant", "obexd",
    "gamemoded", "gamemoderun", "pkexec", "xkbcomp", "xdg-dbus-proxy", "gamescope",
    "eww", "hypridle", "hyprpaper", "mako", "cliphist", "swayosd-server", "udiskie",
    "pasta", "pasta.avx2",
}
JOURNAL_UNITS = {
    "dbus.service", "dbus-broker.service", "systemd-udevd.service", "systemd-logind.service",
    "polkit.service", "rtkit-daemon.service", "wpa_supplicant.service", "obex.service",
    "xdg-desktop-portal-gtk.service", "xdg-document-portal.service", XDG_APPLET,
    "gamemoded.service", "mpris-proxy.service", "fumon.service", "dconf.service",
    "wayland-wm-app-daemon.service", "wayland-session-waitenv.service",
    "xdg-permission-store.service", "xdg-desktop-portal-rewrite-launchers.service",
}


class Unavailable(Exception):
    """Нет прав, данных или необходимого инструмента."""


def run(*argv, empty_ok=False):
    result = subprocess.run(
        argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        timeout=8, env={**os.environ, "LC_ALL": "C", "SYSTEMD_COLORS": "0", "SYSTEMD_PAGER": "cat"},
    )
    if empty_ok and result.returncode == 1 and not result.stdout and not result.stderr:
        return ""
    if result.returncode:
        raise Unavailable
    return result.stdout


def verdict(ok, **metrics):
    return ("PASS" if ok else "FAIL"), metrics


def probe(report, name, fn, *args):
    try:
        status, metrics = fn(*args)
    except (Unavailable, FileNotFoundError, PermissionError):
        status, metrics = "SKIP", {"reason": "unavailable"}
    except (TimeoutError, subprocess.TimeoutExpired):
        status, metrics = "WARN", {"reason": "timeout"}
    except (OSError, ValueError, IndexError, KeyError, TypeError, http.client.HTTPException):
        status, metrics = "WARN", {"reason": "unreadable"}
    report[name] = {"status": status, **metrics}


def units(user_session):
    if user_session:
        return [s + ".service" for s in DESKTOP.split()] + ["graphical-session.target"]
    return ([s + ".service" for s in SYSTEM.split()] + ["ollama-model-loader.service"]
            + [name + suffix for name in TIMERS for suffix in (".timer", ".service")])


def unit_result(props, label) -> tuple[str, dict[str, bool | int | str]]:
    if props.get("LoadState") != "loaded":
        return "SKIP", {"reason": "unit-not-loaded"}
    active = props.get("ActiveState")
    restarts = int(props.get("NRestarts", 0))
    metrics: dict[str, bool | int | str] = {"active": active == "active", "restarts": restarts}
    if active == "failed" or props.get("Result", "success") not in ("", "success"):
        if props.get("ExecMainStatus"):
            metrics["exit"] = int(props["ExecMainStatus"])
        return "FAIL", metrics
    oneshot = label == "ollama-model-loader.service" or label.removesuffix(".service") in TIMERS
    if oneshot and active == "active":
        # У scrub Type=simple. Активность не подтверждает завершение задания.
        return "WARN", {**metrics, "reason": "in-progress"}
    if oneshot and active == "inactive":
        if not int(props.get("ExecMainExitTimestampMonotonic", 0)):
            return "SKIP", {"reason": "not-run-this-boot"}
        metrics["exit"] = int(props["ExecMainStatus"])
        if metrics["exit"] != 0:
            # В старом поколении systemd считал 10 успехом даже при частичном
            # отказе. В новом это failed, учтённый выше. Снимки сверяем отдельно.
            return ("WARN" if label == "btrbk-system.service" and metrics["exit"] == 10 else "FAIL"), metrics
        if label == "ollama-model-loader.service" and restarts:
            metrics["recovered"] = True
    elif active in ("activating", "deactivating", "reloading"):
        return "WARN", metrics
    elif active != "active":
        return "FAIL", metrics
    if label == "tunnel-xray.service":
        # M2-6. Проверяем эффективные свойства, не сохраняем содержимое юнита.
        required = ("DynamicUser", "NoNewPrivileges", "AmbientCapabilities", "CapabilityBoundingSet")
        if any(key not in props for key in required):
            return "WARN", {**metrics, "reason": "properties-unavailable"}
        metrics["restricted"] = (props["DynamicUser"] == props["NoNewPrivileges"] == "yes"
                                 and props["AmbientCapabilities"] == props["CapabilityBoundingSet"] == "cap_net_admin")
        if not metrics["restricted"]:
            return "FAIL", metrics
    return ("WARN" if restarts else "PASS"), metrics


def bus_call(scope, *args):
    # Не запускать наблюдаемую службу самой проверкой.
    reply = run("busctl", "--" + scope, "--auto-start=no", "--timeout=3", "--json=short", *args)
    data = json.loads(reply)["data"]
    # У get-property в data само значение, у call — список возвращённых аргументов.
    return data if args[0] == "get-property" else data[0]


def blueman(props, xdg):
    status, metrics = unit_result(props, APPLET)
    metrics["xdg_active"] = xdg.get("ActiveState") == "active"
    metrics["xdg_loaded"] = xdg.get("LoadState") == "loaded"
    metrics["started"] = bool(int(props.get("ExecMainExitTimestampMonotonic", 0))) or metrics.get("active", False)
    bus = ("call", "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus")
    if not bus_call("user", *bus, "NameHasOwner", "s", APPLET_BUS):
        return "FAIL", {**metrics, "owner": "none"}
    pid = str(bus_call("user", *bus, "GetConnectionUnixProcessID", "s", APPLET_BUS))
    owner = "other"
    if props.get("MainPID") == pid:
        owner = "home-manager"
    elif xdg.get("MainPID") == pid:
        owner = "xdg"
    metrics["owner"] = owner
    try:
        plugins = bus_call("user", "call", APPLET_BUS, "/org/blueman/Applet", APPLET_BUS, "QueryPlugins")
    except (Unavailable, subprocess.TimeoutExpired):
        return "WARN", {**metrics, "reason": "plugins-unavailable"}
    metrics["pairing_agent"] = "AuthAgent" in plugins
    metrics["auto_connect"] = "AutoConnect" in plugins
    if not metrics["pairing_agent"] or props.get("ActiveState") == "failed":
        return "FAIL", metrics
    # Штатный выход второго экземпляра не означает, что агент сопряжения исчез.
    if owner != "home-manager" or metrics["xdg_loaded"] or metrics["xdg_active"] or metrics["auto_connect"]:
        return "WARN", metrics
    return status, metrics


def adapters():
    root = Path("/sys/class/bluetooth")
    devices = [p.name for p in root.iterdir() if re.fullmatch(r"hci[0-9]+", p.name)]
    flags = {"adapters": len(devices), "soft_blocked": False, "hard_blocked": False}
    for radio in Path("/sys/class/rfkill").glob("rfkill*"):
        if (radio / "type").read_text().strip() == "bluetooth":
            for mode in ("soft", "hard"):
                flags[mode + "_blocked"] |= (radio / mode).read_text().strip() == "1"
    flags["powered"] = sum(bus_call("system", "get-property", "org.bluez", "/org/bluez/" + device,
                                    "org.bluez.Adapter1", "Powered") for device in devices)
    if not devices:
        return "FAIL", flags
    if flags["soft_blocked"] or flags["hard_blocked"] or not flags["powered"]:
        return "WARN", flags
    return "PASS", flags


def unit_properties(scope, fields, names):
    output = run("systemctl", "--" + scope, "--no-pager", "show", "--property=" + fields, *names)
    records = {}
    for block in output.strip().split("\n\n"):
        props = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in props:
            records[props["Id"]] = props
    if not records:
        raise Unavailable
    return records


def systemd(report, scope, names):
    failed = run("systemctl", "--" + scope, "--no-pager", "--failed", "--plain", "--no-legend",
                 "list-units").splitlines()
    fields = "Id,LoadState,ActiveState,Result,NRestarts,ExecMainStatus,ExecMainExitTimestampMonotonic,MainPID"
    if "tunnel-xray.service" in names:
        fields += ",DynamicUser,NoNewPrivileges,AmbientCapabilities,CapabilityBoundingSet"
    extra = [XDG_APPLET] if APPLET in names else []
    records = unit_properties(scope, fields, [*names, *extra])
    for name, label in names.items():
        if name == APPLET:
            probe(report, scope + "/" + label, blueman, records.get(name, {}), records.get(XDG_APPLET, {}))
        else:
            probe(report, scope + "/" + label, unit_result, records.get(name, {}), label)
    return verdict(not failed, failed_count=len(failed))


def sleep_setup():
    # Только читаем граф systemd. Успех здесь не заменяет проверку сна на ноутбуке.
    combined = "systemd-suspend-then-hibernate.service"
    prepare = "nvidia-suspend-then-hibernate.service"
    resume = "nvidia-resume.service"
    pre = "inference-pre-sleep.service"
    post = "inference-post-resume.service"
    target = "suspend-then-hibernate.target"
    units = (combined, prepare, resume, pre, post, "sleep.target", target)
    records = unit_properties("system", "Id,LoadState,Requires,Wants,Before,After", units)

    def deps(name, field):
        return set(records.get(name, {}).get(field, "").split())

    flags = {
        "loaded": all(records.get(name, {}).get("LoadState") == "loaded" for name in units),
        "hook": os.access("/etc/systemd/system-sleep/nvidia", os.X_OK),
        "prepare": prepare in deps(combined, "Requires") & deps(combined, "After"),
        "resume": resume in deps(combined, "Requires") & deps(combined, "Before") & deps(target, "After"),
        "inference": (pre in deps("sleep.target", "Wants") & deps(prepare, "After")
                      and post in deps(target, "Wants") & deps(target, "Before")),
    }
    return verdict(all(flags.values()), **flags)


def other_origin(rec, field):
    # Не сохраняем произвольные имена приложений, экземпляров юнитов и идентификаторы сеансов.
    unit = rec.get(field)
    if isinstance(unit, str) and unit in JOURNAL_UNITS:
        return unit
    if isinstance(unit, str) and field == "_SYSTEMD_USER_UNIT":
        if unit.startswith(("wayland-wm@", "wayland-wm-env@")):
            return "compositor"
        if unit.startswith("gvfs-"):
            return "gvfs"
    for key in ("_COMM", "SYSLOG_IDENTIFIER"):
        value = rec.get(key)
        if isinstance(value, str) and value in JOURNAL_PROCESSES:
            return value
    if isinstance(unit, str):
        if unit.startswith(("user@", "session-", "wayland-session")):
            return "session"
        if unit.startswith("app-"):
            return "application"
        return "other-unit"
    transport = rec.get("_TRANSPORT")
    return transport if transport in ("audit", "driver", "journal", "stdout", "syslog") else "unknown"


def journal(scope, names):
    # Проверяем видимость журнала до фильтрации. Пустая выборка при отсутствии доступа обманчива.
    command = ["journalctl", "--" + scope, "-b", "--no-pager", "-o", "json",
               "--output-fields=PRIORITY,_TRANSPORT,_SYSTEMD_UNIT,_SYSTEMD_USER_UNIT,_COMM,SYSLOG_IDENTIFIER"]
    if not run(*command, "-n", "1").strip():
        raise Unavailable
    rows = run(*command, "-p", "err", "-n", "500").splitlines()
    counts, processes = Counter(), Counter()
    recent, first = Counter(), Counter()
    other = {}
    bluetooth_times = []
    cutoff = (time.monotonic() - 300) * 1_000_000
    field = "_SYSTEMD_USER_UNIT" if scope == "user" else "_SYSTEMD_UNIT"
    for row in rows:
        rec = json.loads(row)
        unit = rec.get(field)
        source = names.get(unit, "other") if isinstance(unit, str) else "other"
        if rec.get("_TRANSPORT") == "kernel":
            source = "kernel"
        counts[source] += 1
        comm = rec.get("_COMM")
        if isinstance(comm, str) and comm in JOURNAL_PROCESSES:
            processes[comm] += 1
        timestamp = int(rec.get("__MONOTONIC_TIMESTAMP", -1))
        early = 0 <= timestamp < 60_000_000
        fresh = timestamp >= 0 and timestamp >= cutoff
        if early:
            first[source] += 1
        if fresh:
            recent[source] += 1
        if source == "bluetooth.service" and timestamp >= 0:
            bluetooth_times.append(timestamp)
        if source == "other":
            bucket = other.setdefault(other_origin(rec, field), {"total": 0, "first_minute": 0, "last_5min": 0})
            bucket["total"] += 1
            bucket["first_minute"] += early
            bucket["last_5min"] += fresh
    bluetooth_times.sort()
    intervals = [b - a for a, b in zip(bluetooth_times, bluetooth_times[1:])]
    return ("WARN" if rows else "PASS"), {"errors": dict(counts), "limit_reached": len(rows) == 500,
                                         "first_minute_by_source": dict(first), "other_sources": other,
                                         "last_5min": recent.total(), "recent_by_source": dict(recent),
                                         "processes": dict(processes), "bluetooth_gaps": len(intervals),
                                         "bluetooth_1min": sum(58e6 <= d <= 62e6 for d in intervals)}


def matches(scope, patterns, *filters):
    # Фильтрация MESSAGE выполняется внутри journalctl. В Python приходят только
    # приоритеты, в отчёт попадают лишь счётчики. Категории могут пересекаться.
    counts = {}
    for label, pattern in patterns.items():
        hits = run("journalctl", "--" + scope, "-b", *filters, "--no-pager", "-q", "-n", "500",
                   "--case-sensitive=no", "--grep=" + pattern, "-o", "json", "--output-fields=PRIORITY",
                   empty_ok=True)
        if hits.strip():
            counts[label] = len(hits.splitlines())
    return counts


WIFI_EVENTS = {
    "scan_failed": r"CTRL-EVENT-SCAN-FAILED|bgscan simple: Failed",
    "auth_failed": r"CTRL-EVENT-(AUTH-REJECT|ASSOC-REJECT|SSID-TEMP-DISABLED)|4-Way Handshake failed",
    "disconnected": r"CTRL-EVENT-DISCONNECTED",
    "connected": r"CTRL-EVENT-CONNECTED",
}


def journal_hints(scope, other_sources):
    patterns = {
        "bluetooth": r"bluetooth|bluez|blueman|btusb|btmtk|hci[0-9]",
        "firmware": r"firmware|ACPI BIOS|microcode",
        "usb": r"usb [0-9]|xhci|device descriptor",
        "graphics": r"nvidia|NVRM|i915|\bdrm\b|hyprland",
        "storage": r"nvme|btrfs|I/O error|read-only file system",
        "network": r"mt79|wlan|wi-fi|networkmanager|tunnel-xray",
        "timeouts": r"timed out|timeout|error -110\b",
        "audio": r"pipewire|wireplumber|alsa|a2dp|avdtp|headset",
        "pairing": r"authentication|pairing|auth failed|link key",
        "connection": r"connect(ion)? (failed|refused|reset)|failed to connect|disconnected",
        "startup": r"failed to (start|activate)|already running|already owned|name.*taken",
    }
    if scope == "system":
        patterns.update({
            "acpi_ecav": r"ACPI BIOS Error.*HEC\.ECAV",
            "acpi_fan": r"acpi-fan.*failed to restore",
        })
    elif scope == "user":
        patterns.update({
            "permission": r"permission denied|access denied|operation not permitted|not authorized",
            "missing_file": r"no such file or directory|file not found",
            "session_bus": r"org\.freedesktop\.DBus\.Error|failed to (?:connect to|acquire).*bus",
            "display": r"xkbcomp|xwayland|wayland display|wl_display",
        })
    counts = matches(scope, patterns, "-p", "err")
    if scope == "user":
        # pasta может наследовать юнит сеанса. Уточняем источник по идентификатору syslog.
        counts.update(matches(scope, {
            "pasta_udp_socket": r"\(UDP flow\): Couldn't open flow specific socket",
            "pasta_address_busy": r"Address already in use",
        }, "-p", "err", "-t", "pasta", "-t", "pasta.avx2"))
    if scope == "user" and "gamemoded.service" in other_sources:
        counts.update(matches(scope, {
            "game_power": r"governor|RAPL|CPU and iGPU power|energy used|gpuclockctl",
            "game_priority": r"ioprio|IO priority|renice|getpriority|SCHED_ISO|pin thread",
            "game_client": r"known client|register client|unknown process|executable for|wine loader|process environment",
            "game_helper": r"external process|script \[|split_lock_mitigate|pkexec",
            "game_inhibit": r"\b(?:Un)?Inhibit\b|org\.freedesktop\.ScreenSaver",
        }, "-p", "err", "_SYSTEMD_USER_UNIT=gamemoded.service"))
    if "dbus-broker.service" in other_sources:
        field = "_SYSTEMD_USER_UNIT" if scope == "user" else "_SYSTEMD_UNIT"
        counts.update(matches(scope, {
            "dbus_duplicate": r"Ignoring duplicate name",
        }, "-p", "err", field + "=dbus-broker.service"))
    if scope == "system" and "wpa_supplicant.service" in other_sources:
        counts.update(matches(scope, {
            "wifi_scan": WIFI_EVENTS["scan_failed"],
            "wifi_auth": WIFI_EVENTS["auth_failed"],
            "wifi_disconnect": WIFI_EVENTS["disconnected"],
            "wifi_driver": r"nl80211:|kernel reports:",
            "wifi_roaming": r"\b(RRM|WNM):",
        }, "-p", "err", "_SYSTEMD_UNIT=wpa_supplicant.service"))
    if scope == "system":
        counts.update(matches(scope, {
            "kernel_acpi_bios": r"ACPI BIOS (?:Error|Warning)",
            "kernel_acpi_error": r"ACPI Error",
            "kernel_acpi_duplicate": r"\bAE_ALREADY_EXISTS\b",
            "kernel_acpi_missing": r"\bAE_NOT_FOUND\b",
            "kernel_firmware_load": r"failed to (?:load|request) .*firmware|firmware.*(?:failed|not found)",
            "kernel_microcode": r"microcode",
            "kernel_graphics": r"nvidia|NVRM|i915|\bdrm\b",
            "kernel_bluetooth": r"bluetooth|btusb|btmtk|hci[0-9]",
        }, "-k", "-p", "err"))
        counts.update(matches(scope, {
            "bt_unreachable": r"Host is down|Host is unreachable|Unable to get .*SDP record",
            "bt_retry": r"Reconnecting services failed|Timed out waiting for reply from agent",
            "bt_connection": patterns["connection"],
            "bt_audio": r"avdtp|a2dp|profiles/audio/",
        }, "-p", "err", "-u", "bluetooth.service"))
    return counts


def job_hints(report):
    for unit, filters, patterns in (
        ("btrbk-system.service", ["-I"], {
            "created_home": r"\+\+\+ .*/home\.[0-9]{8}T[0-9]{4}",
            "created_rootfs": r"\+\+\+ .*/rootfs\.[0-9]{8}T[0-9]{4}",
            "target_aborted": r"Skipping target |!!! Target .* aborted",
            "rotation_skipped": r"Skipping cleanup of snapshots",
            "rotation_failed": r"Failed to delete subvolume",
            "source_error": r"Failed to create snapshot|Skipping (sub)?volume |!!! (Sub)?volume .* aborted",
        }),
        ("ollama-model-loader.service", [], {
            "api_unavailable": r"connection refused|could not connect to ollama|ollama server not responding",
            "network": r"dial tcp|no such host|i/o timeout|network is unreachable|TLS handshake timeout",
            "storage": r"no space left|read-only file system|permission denied",
        }),
    ):
        entry = report.get("system/" + unit, {})
        if entry.get("exit") or entry.get("restarts"):
            try:
                entry["matches"] = matches("system", patterns, "-u", unit, *filters)
            except (OSError, Unavailable, subprocess.TimeoutExpired):
                entry["hints_unavailable"] = True


def snapshots(job):
    # Берём время именно последнего запуска. Метка btrbk long — местное
    # время с точностью до минуты. Между запусками в одну минуту возможен _N.
    output = run("systemctl", "--system", "show", "--timestamp=unix", "btrbk-system.service",
                 "--property=ExecMainStartTimestamp,ExecMainExitTimestamp")
    times = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    stamps = [times.get("ExecMain" + key + "Timestamp", "") for key in ("Start", "Exit")]
    if not all(re.fullmatch(r"@[1-9][0-9]*", s) for s in stamps):
        return "SKIP", {"reason": "no-completed-run"}
    start, end = (dt.datetime.fromtimestamp(int(s[1:])).replace(second=0) for s in stamps)
    if start > end:
        raise Unavailable
    path = "/.snapshots"
    if run("findmnt", "-rn", "-M", path, "-o", "FSTYPE,FSROOT").split() != ["btrfs", "/snapshots"]:
        raise Unavailable
    # Читаем только метаданные верхнего уровня. Корень подтома имеет inode 256.
    found = {"home": set(), "rootfs": set()}
    with os.scandir(path) as entries:
        for entry in entries:
            match = re.fullmatch(r"(home|rootfs)\.([0-9]{8}T[0-9]{4})(?:_[0-9]+)?", entry.name)
            if not match or not entry.is_dir(follow_symlinks=False):
                continue
            stamp = dt.datetime.strptime(match[2], "%Y%m%dT%H%M")
            if start <= stamp <= end and entry.stat(follow_symlinks=False).st_ino == 256:
                found[match[1]].add(stamp)
    metrics = {name: bool(times) for name, times in found.items()}
    if not found["home"] & found["rootfs"]:
        return "FAIL", metrics
    # Второй запуск в ту же минуту мог завершиться лишь частично. По одним
    # именам нельзя отличить старую пару от созданной этим запуском.
    if job.get("status") != "PASS":
        hints = job.get("matches", {})
        if hints.get("source_error"):
            return "FAIL", {**metrics, "reason": "source-error"}
        if not (hints.get("created_home") and hints.get("created_rootfs")):
            return "WARN", {**metrics, "reason": "creation-unconfirmed"}
    return "PASS", metrics


def storage(mount):
    if not os.path.ismount(mount):
        raise Unavailable
    fs = os.statvfs(mount)
    pct = 100 * fs.f_bavail / max(1, fs.f_blocks)
    free = fs.f_bavail * fs.f_frsize // 2**20
    # Для Btrfs statvfs даёт ориентир, точный резерв пула проверяется отдельно (STO-11).
    status = "FAIL" if not free else "WARN" if mount == "/" and pct < 15 else "PASS"
    return status, {"available_mib": free, "available_percent": round(pct, 1)}


def memory():
    kib = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree", "AnonPages", "Shmem"):
            kib[key] = int(value.split()[0])
    vm = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines())
    oom = int(vm["oom_kill"])
    total, free = kib["SwapTotal"], kib["SwapFree"]
    if not 0 <= free <= total:
        raise ValueError
    kib["SwapUsed"] = total - free
    metrics = {"mib": {k: v // 1024 for k, v in kib.items()}, "swap_free_kib": free, "oom_kills": oom}
    if oom or not total:
        return "FAIL", {**metrics, "reason": "oom-kill" if oom else "no-swap"}
    # Локальный порог предупреждения. Сравниваем до округления до МиБ.
    if free * 100 <= total * 5:
        return "WARN", {**metrics, "reason": "low-swap"}
    return "PASS", metrics


def oom_details(entry):
    # Дополняем уже установленный FAIL. Недоступный журнал не отменяет счётчик ядра.
    if not entry.get("oom_kills"):
        return
    pattern = (r"^(Out of memory(?: \(oom_kill_allocating_task\))?|Memory cgroup out of memory)"
               r": Killed process [0-9]+ \((.{1,64})\) total-vm:[0-9]+kB, anon-rss:([0-9]+)kB,")
    try:
        # Только последняя строка о завершении процесса, без дампа задач и путей cgroup.
        raw = run("journalctl", "--system", "-b", "-k", "--no-pager", "-q", "-n", "1",
                  "--grep=" + pattern, "-o", "json", "--output-fields=MESSAGE")
        row = json.loads(raw)
        match = re.match(pattern, row["MESSAGE"])
        if not match:
            raise Unavailable
        stamp = dt.datetime.fromtimestamp(int(row["__REALTIME_TIMESTAMP"]) // 1_000_000, dt.timezone.utc)
        entry["last_oom"] = {
            "time": stamp.astimezone().isoformat(timespec="seconds"),
            "scope": "memcg" if match[1] == "Memory cgroup out of memory" else "system",
            "victim": match[2] if match[2] in MEMORY_PROCESSES else "other",
            "anon_mib": int(match[3]) // 1024,
        }
    except (Unavailable, OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError, OverflowError):
        entry["oom_details_unavailable"] = True


def pressure():
    psi = {}
    for line in Path("/proc/pressure/memory").read_text().splitlines():
        label, *fields = line.split()
        if label in ("some", "full"):
            psi[label] = float(dict(f.split("=") for f in fields)["avg60"])
    return ("WARN" if psi["full"] > 0 else "PASS"), {"stall_percent_60s": psi}


def thread_usage(threads, lineage, codex, terminal_pids):
    # Сначала складываем КиБ, чтобы не терять доли МиБ у отдельных процессов.
    def summary(rows):
        return {"processes": len(rows), "anon_mib": sum(a for a, _ in rows) // 1024,
                "swap_mib": sum(s for _, s in rows) // 1024,
                "max_swap_mib": max((s for _, s in rows), default=0) // 1024}

    groups, by_instance = {}, {pid: [] for pid in codex}
    for parent, anon, swap in threads:
        name, ancestor = lineage.get(parent, ("unknown", None))
        client = lineage.get(ancestor, ("unknown", None))[0]
        groups.setdefault((name, client), []).append((anon, swap))
        if name == "mcp-language-se" and ancestor in by_instance:
            by_instance[ancestor].append((anon, swap))

    parents = [{"parent": name, "grandparent": client, **summary(rows)}
               for (name, client), rows in sorted(groups.items())]
    instances = []
    for pid, rows in by_instance.items():
        anon, swap = codex[pid]
        instances.append((pid, {"anon_mib": anon // 1024, "swap_mib": swap // 1024,
                                "main_threads": summary(rows)}))
    instances.sort(key=lambda pair: (pair[1]["main_threads"]["swap_mib"],
                                     pair[1]["main_threads"]["anon_mib"]), reverse=True)
    # Список для терминала отделён от данных, которые получит save().
    if terminal_pids is not None:
        terminal_pids.extend(pid for pid, _ in instances)
    return {"main_thread_parents": parents, "codex_instances": [row for _, row in instances]}


def show_codex_instances(instances, pids):
    if not instances or not sys.stdout.isatty():
        return
    print("Память в МиБ (анонимная RAM / swap)")
    for pid, row in zip(pids, instances, strict=True):
        group = row["main_threads"]
        print(f"Codex PID {pid} — {row['anon_mib']} / {row['swap_mib']}   "
              f"MainThread через MCP ({group['processes']}) — {group['anon_mib']} / {group['swap_mib']}   "
              f"максимум swap одного процесса — {group['max_swap_mib']}")


def consumers(terminal_pids=None):
    # Только status. Не читаем аргументы, окружение и пути программ.
    rss, anon, swap, counts = Counter(), Counter(), Counter(), Counter()
    largest_other = largest_other_swap = 0
    lineage, threads, codex = {}, [], {}
    for path in Path("/proc").glob("[0-9]*/status"):
        try:
            fields = dict(line.split(":", 1) for line in path.read_text(errors="replace").splitlines()
                          if line.startswith(("Name:", "PPid:", "VmRSS:", "RssAnon:", "VmSwap:")))
            name = fields["Name"].strip()
            parent = fields.get("PPid", "").strip()
            lineage[path.parent.name] = (name if name in MEMORY_PROCESSES else "other", parent)
            resident = int(fields["VmRSS"].split()[0])
            anonymous = int(fields.get("RssAnon", "0").split()[0])
            swapped = int(fields.get("VmSwap", "0").split()[0])
        except (OSError, ValueError, KeyError, IndexError):
            continue
        if name == "MainThread":
            threads.append((parent, anonymous, swapped))
        elif name == "codex":
            codex[path.parent.name] = (anonymous, swapped)
        if name not in MEMORY_PROCESSES:
            name = "other"
            largest_other = max(largest_other, resident)
            largest_other_swap = max(largest_other_swap, swapped)
        counts[name] += 1
        rss[name] += resident
        anon[name] += anonymous
        swap[name] += swapped
    if not counts:
        raise Unavailable

    def top(counter):
        return {k: v // 1024 for k, v in counter.most_common(8) if v >= 1024}

    # Процесс с большим VmSwap может почти не занимать физическую память.
    metrics = {"rss_mib": top(rss), "anon_mib": top(anon), "swap_mib": top(swap)}
    names = set().union(*metrics.values())
    return "PASS", {**metrics, "processes": {k: counts[k] for k in sorted(names)},
                    **thread_usage(threads, lineage, codex, terminal_pids),
                    "largest_other_mib": largest_other // 1024,
                    "largest_other_swap_mib": largest_other_swap // 1024}


def graphics():
    # До hyprctl и любых запросов к драйверу. Активность dGPU сама по себе не означает сбой.
    path = Path("/sys/bus/pci/devices/0000:01:00.0/power")
    state = (path / "runtime_status").read_text().strip()
    if state not in ("active", "suspended", "resuming", "suspending"):
        raise Unavailable
    auto = (path / "control").read_text().strip() == "auto"
    return ("PASS" if auto and state == "suspended" else "WARN"), {"runtime": state, "auto": auto}


def display():
    monitors = json.loads(run("hyprctl", "-j", "monitors"))
    errors = run("hyprctl", "configerrors").strip()
    return verdict(bool(monitors) and not errors, monitors=len(monitors), config_errors=bool(errors))


def audio():
    # wpctl status не перечисляет секреты, в отчёт не попадают даже имена устройств.
    return verdict(bool(run("wpctl", "status").strip()))


def routes():
    rules = run("ip", "-4", "rule", "show").splitlines()
    table = run("ip", "-4", "route", "show", "table", "7777")

    def unique(priority, pattern):
        rows = [line.split(":", 1)[1].strip() for line in rules if line.startswith(f"{priority}:")]
        return len(rows) == 1 and re.fullmatch(pattern, " ".join(rows[0].split())) is not None

    flags = {
        "main": unique(32000, r"from all lookup main suppress_prefixlength 0"),
        "tunnel": unique(32001, r"not from all fwmark (?:0x0*ff|255)(?:/0xffffffff)? lookup 7777"),
        "default": bool(re.search(r"^default dev tunnel0\b", table, re.M)),
        "fallback_blocked": bool(re.search(r"^unreachable default\b", table, re.M)),
    }
    return verdict(all(flags.values()), **flags)


def dns():
    lines = run("resolvectl", "dns").splitlines()
    global_dns = [s.split()[1:] for s in lines if s.startswith("Global:")]
    if len(global_dns) != 1:
        raise Unavailable
    global_ok = global_dns[0] == ["198.18.0.2"]
    scoped = False
    unparsed = False
    unexpected = Counter()
    for line in lines:
        if not line.strip() or line.startswith("Global:"):
            continue
        link = re.fullmatch(r"Link \d+ \(([^)]+)\):\s*(.*)", line)
        if not link:
            unparsed = True
            continue
        if not link[2]:
            continue
        if link[1] == "tun0" and not scoped:
            scoped = True
            continue
        # Префикс даёт подсказку о типе линка. Имена, адреса и зоны не сохраняем.
        if link[1].startswith("wl"):
            unexpected["wifi"] += 1
        elif link[1].startswith(("en", "eth")):
            unexpected["ethernet"] += 1
        elif link[1].startswith(("tun", "tap")):
            unexpected["tunnel"] += 1
        else:
            unexpected["other"] += 1
    if unexpected:
        return verdict(False, reason="unexpected-link-dns", global_ok=global_ok, unexpected_links=dict(unexpected))
    if not global_ok:
        return verdict(False, reason="unexpected-global-dns")
    if unparsed:
        raise Unavailable
    if scoped:
        # Корпоративный резолвер не должен обслуживать глобальные запросы.
        default = run("resolvectl", "default-route", "tun0").split(":", 1)[-1].strip()
        domains = run("resolvectl", "domain", "tun0").split(":", 1)[-1].split()
        if default != "no" or not domains or any(not d.startswith("~") or d == "~." for d in domains):
            return verdict(False, reason="unscoped-link-dns")
    return verdict(True, scoped=scoped)


def killswitch():
    # VPN-KS-5. Проверяется форма правила из modules/network/killswitch.nix.
    # Совпадения по номеру порта недостаточно: возможен запрет только для TCP.
    block = re.compile(r"meta l4proto \{ (?:tcp, udp|udp, tcp|6, 17|17, 6) \} "
                       r"th dport \{ (?:53, 853|853, 53) \} reject(?: with icmpx (?:type )?(?:3|admin-prohibited))?")
    for chain in ("output", "forward"):
        rules = run("nft", "-nn", "list", "chain", "inet", "killswitch", chain)
        if not rules.strip():
            raise Unavailable
        blocked = False
        seen = set()
        for line in rules.splitlines():
            rule = " ".join(line.split())
            if block.fullmatch(rule):
                blocked = True
            if rule.endswith(" accept") and rule.startswith(("ip daddr ", "ip6 daddr ")):
                if not blocked:
                    return verdict(False, chain=chain, reason="lan-before-dns")
                seen.update(prefix for prefix in ("192.168.0.0/16", "fc00::/7") if prefix in rule)
        if not blocked or len(seen) != 2:
            return verdict(False, chain=chain, reason="incomplete-rules")
    return verdict(True)


def listeners():
    ports = {"8888", "11434", "11500"}
    seen = set()
    for line in run("ss", "-H", "-ltn").splitlines():
        address, port = line.split()[3].rsplit(":", 1)
        if port in ports:
            if address not in ("127.0.0.1", "[::1]"):
                return verdict(False, loopback_only=False)
            seen.add(port)
    return verdict(seen == ports, loopback_only=True, found=len(seen))


def endpoint(port, path, expected):
    # Без редиректов, прокси, авторизации, загрузки моделей и внешних запросов.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", path)
        code = conn.getresponse().status
        return verdict(code == expected, http=code)
    except ConnectionRefusedError:
        return verdict(False, reason="connection-refused")
    finally:
        conn.close()


def generation():
    current = Path("/run/current-system").resolve(strict=True)
    booted = Path("/run/booted-system").resolve(strict=True)
    result = Path(__file__).resolve().parents[1] / "result"
    metrics = {"booted_matches_active": current == booted}
    if result.is_symlink():
        metrics["result_matches_active"] = current == result.resolve()
    return ("PASS" if all(metrics.values()) else "WARN"), metrics


def collect(terminal_pids=None):
    report = {}
    probe(report, "gpu", graphics)
    probe(report, "bluetooth", adapters)
    probe(report, "generation", generation)
    probe(report, "root", storage, "/")
    probe(report, "esp", storage, "/boot")
    probe(report, "memory", memory)
    oom_details(report["memory"])
    probe(report, "pressure", pressure)
    probe(report, "consumers", consumers, terminal_pids)
    probe(report, "sleep/setup", sleep_setup)
    user = pwd.getpwuid(os.getuid()).pw_name
    for scope in ("system", "user"):
        names = {label.format(user=user): label.replace("{user}", "user") for label in units(scope == "user")}
        probe(report, scope + "/failed", systemd, report, scope, names)
        probe(report, scope + "/journal", journal, scope, names)
        entry = report[scope + "/journal"]
        if scope == "system" and "errors" in entry:
            try:
                entry["wifi_events"] = matches(scope, WIFI_EVENTS, "_SYSTEMD_UNIT=wpa_supplicant.service")
            except (OSError, Unavailable, subprocess.TimeoutExpired):
                entry["wifi_events_unavailable"] = True
        if entry.get("errors"):
            try:
                entry["matches"] = journal_hints(scope, entry["other_sources"])
            except (OSError, Unavailable, subprocess.TimeoutExpired):
                entry["hints_unavailable"] = True
    job_hints(report)
    probe(report, "snapshots", snapshots, report.get("system/btrbk-system.service", {}))
    for name, fn in (("display", display), ("audio", audio), ("routes", routes), ("dns", dns),
                     ("killswitch", killswitch), ("listeners", listeners)):
        probe(report, name, fn)
    for label, port, path, code in (
        ("searx", 8888, "/healthz", 200), ("ollama", 11434, "/api/version", 200),
        ("gateway", 11500, "/health", 200), ("gateway-auth", 11500, "/v1/models", 401),
    ):
        probe(report, label, endpoint, port, path, code)
    return report


def save(report):
    parent = Path.home() / "g9-probe"
    parent.mkdir(mode=0o700, exist_ok=True)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise Unavailable
    directory = Path(tempfile.mkdtemp(prefix="R9.12-", dir=parent))
    path = directory / "report.json"
    with path.open("x", encoding="utf-8") as file:
        json.dump({"collected": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                   "checks": report}, file, indent=2)
        file.write("\n")
    return path


def self_test():
    from unittest.mock import MagicMock, patch

    for total, free, oom, status, reason in (
        (20480, 1025, 0, "PASS", None),
        (20480, 1024, 0, "WARN", "low-swap"),
        (20480, 1, 0, "WARN", "low-swap"),
        (20480, 0, 0, "WARN", "low-swap"),
        (20480, 0, 1, "FAIL", "oom-kill"),
        (0, 0, 0, "FAIL", "no-swap"),
    ):
        meminfo = f"SwapTotal: {total} kB\nSwapFree: {free} kB\n"
        with patch.object(Path, "read_text", side_effect=[meminfo, f"oom_kill {oom}\n"]):
            actual, details = memory()
            assert (actual, details.get("reason")) == (status, reason)
            assert details["swap_free_kib"] == free
            assert details["mib"]["SwapUsed"] == (total - free) // 1024

    with patch(__name__ + ".run") as query:
        oom_details({"oom_kills": 0})
        query.assert_not_called()
    for prefix, scope, name, victim in (
        ("Out of memory", "system", "MainThread", "MainThread"),
        ("Out of memory (oom_kill_allocating_task)", "system", "nix", "nix"),
        ("Memory cgroup out of memory", "memcg", "private", "other"),
    ):
        msg = (f"{prefix}: Killed process 123456 ({name}) total-vm:12345678kB, "
               "anon-rss:8192kB, file-rss:4kB, shmem-rss:0kB, UID:123456")
        raw = json.dumps({"MESSAGE": msg, "__REALTIME_TIMESTAMP": "1797937200123456"})
        entry = {"status": "FAIL", "oom_kills": 1}
        with patch(__name__ + ".run", return_value=raw) as query:
            oom_details(entry)
            args = query.call_args.args
            assert "-b" in args and "-k" in args and any(a.startswith("--grep=") for a in args)
        event = entry["last_oom"]
        assert (event["scope"], event["victim"], event["anon_mib"]) == (scope, victim, 8)
        assert dt.datetime.fromisoformat(event["time"]).timestamp() == 1797937200
        assert "private" not in json.dumps(entry) and "123456" not in json.dumps(entry)
    for bad in (Unavailable(), subprocess.TimeoutExpired("journalctl", 8), "", '{"MESSAGE":"private"}'):
        entry = {"status": "FAIL", "oom_kills": 1}
        with patch(__name__ + ".run", side_effect=[bad]):
            oom_details(entry)
        assert entry == {"status": "FAIL", "oom_kills": 1, "oom_details_unavailable": True}

    def process(name, rss, anon, swap, pid="1", parent="0"):
        path = MagicMock()
        path.parent.name = pid
        path.read_text.return_value = (f"Name: {name}\nPPid: {parent}\nVmRSS: {rss} kB\nRssAnon: {anon} kB\n"
                                       f"VmSwap: {swap} kB\n")
        return path

    gone = MagicMock()
    gone.read_text.side_effect = FileNotFoundError
    paths = [gone, process("private", 3072, 1024, 4096), process("hidden", 2048, 1024, 1024),
             process("nix", 512, 512, 8192), process("nix", 512, 512, 1024)]
    with patch.object(Path, "glob", return_value=paths):
        status, details = consumers()
        assert status == "PASS" and details["processes"] == {"nix": 2, "other": 2}
        assert details["rss_mib"] == {"other": 5, "nix": 1}
        assert details["anon_mib"] == {"other": 2, "nix": 1}
        assert details["swap_mib"] == {"nix": 9, "other": 5}
        assert details["largest_other_mib"] == 3 and details["largest_other_swap_mib"] == 4
        assert details["codex_instances"] == []
        assert "private" not in json.dumps(details) and "hidden" not in json.dumps(details)
    paths = [process("MainThread", 0, 0, 4096, "10005", "10002"),
             process("MainThread", 1024, 1024, 2048, "10004", "10002"),
             process("MainThread", 0, 0, 1024, "10003", "10006"),
             process("mcp-language-se", 0, 0, 0, "10002", "10001"),
             process("codex", 0, 0, 0, "10001"), process("private", 0, 0, 0, "10006")]
    with patch.object(Path, "glob", return_value=paths):
        _, details = consumers()
        group, unknown = details["main_thread_parents"]
        assert group == {"parent": "mcp-language-se", "grandparent": "codex", "processes": 2,
                         "anon_mib": 1, "swap_mib": 6, "max_swap_mib": 4}
        assert unknown["parent"] == "other" and unknown["grandparent"] == "unknown"
        assert "private" not in json.dumps(details) and "1000" not in json.dumps(details)
    # Второй клиент с двумя MCP, третий без потоков. Не смешивать с чужими
    # MainThread, даже если у них совпадает имя одного из предков.
    paths.extend([process("codex", 2048, 1024, 3072, "20001"),
                  process("mcp-language-se", 0, 0, 0, "20002", "20001"),
                  process("mcp-language-se", 0, 0, 0, "20003", "20001"),
                  process("MainThread", 512, 512, 8192, "20004", "20002"),
                  process("MainThread", 512, 512, 1024, "20005", "20003"),
                  process("codex", 1024, 1024, 0, "30001"),
                  process("private", 0, 0, 0, "30002", "30001"),
                  process("MainThread", 0, 0, 16384, "30003", "30002"),
                  process("mcp-language-se", 0, 0, 0, "40002", "40001"),
                  process("MainThread", 0, 0, 32768, "40003", "40002")])
    pids = []
    with patch.object(Path, "glob", return_value=paths):
        _, details = consumers(pids)
    instances = details["codex_instances"]
    assert pids == ["20001", "10001", "30001"]
    assert instances[0] == {"anon_mib": 1, "swap_mib": 3,
                            "main_threads": {"processes": 2, "anon_mib": 1, "swap_mib": 9, "max_swap_mib": 8}}
    assert [row["main_threads"]["swap_mib"] for row in instances] == [9, 6, 0]
    assert instances[2]["main_threads"]["processes"] == 0
    encoded = json.dumps(details)
    assert "private" not in encoded and not any(p.parent.name in encoded for p in paths)
    with patch.object(sys, "stdout") as output:
        output.isatty.return_value = False
        show_codex_instances(instances, pids)
        output.write.assert_not_called()
        output.isatty.return_value = True
        show_codex_instances(instances, pids)
        lines = "".join(call.args[0] for call in output.write.call_args_list).splitlines()
        assert "PID 20001" in lines[1] and "1 / 9" in lines[1] and "PID 10001" in lines[2]
    with patch.object(Path, "glob", return_value=[gone]):
        result = {}
        probe(result, "consumers", consumers)
        assert result["consumers"]["status"] == "SKIP"

    state = {"LoadState": "loaded", "ActiveState": "active"}
    assert unit_result(state, "demo.service")[0] == "PASS"
    assert unit_result({**state, "NRestarts": 2}, "demo.service")[0] == "WARN"
    assert unit_result({**state, "Result": "exit-code"}, "demo.service")[0] == "FAIL"
    assert unit_result({**state, "ActiveState": "inactive"}, "fstrim.service")[0] == "SKIP"
    ended = {**state, "ActiveState": "inactive", "ExecMainExitTimestampMonotonic": 10, "ExecMainStatus": 0}
    for timer in TIMERS:
        assert unit_result(state, timer + ".timer")[0] == "PASS"
        status, details = unit_result({**state, "ExecMainExitTimestampMonotonic": 0}, timer + ".service")
        assert status == "WARN" and details["reason"] == "in-progress"
        assert unit_result(ended, timer + ".service")[0] == "PASS"
    tunnel = {**state, "DynamicUser": "yes", "NoNewPrivileges": "yes",
              "AmbientCapabilities": "cap_net_admin", "CapabilityBoundingSet": "cap_net_admin"}
    assert unit_result(tunnel, "tunnel-xray.service")[0] == "PASS"
    assert unit_result(state, "tunnel-xray.service")[0] == "WARN"
    for prop in ("DynamicUser", "NoNewPrivileges", "AmbientCapabilities", "CapabilityBoundingSet"):
        assert unit_result({**tunnel, prop: "no"}, "tunnel-xray.service")[0] == "FAIL"
    sleep_units = {
        "systemd-suspend-then-hibernate.service": {
            "Requires": "nvidia-suspend-then-hibernate.service nvidia-resume.service sleep.target",
            "After": "nvidia-suspend-then-hibernate.service", "Before": "nvidia-resume.service"},
        "nvidia-suspend-then-hibernate.service": {"After": "inference-pre-sleep.service"},
        "nvidia-resume.service": {}, "inference-pre-sleep.service": {}, "inference-post-resume.service": {},
        "sleep.target": {"Wants": "inference-pre-sleep.service"},
        "suspend-then-hibernate.target": {"Wants": "inference-post-resume.service",
                                         "Before": "inference-post-resume.service", "After": "nvidia-resume.service"},
    }
    for fields in sleep_units.values():
        fields["LoadState"] = "loaded"
    with patch(__name__ + ".unit_properties", return_value=sleep_units), patch.object(os, "access") as executable:
        executable.return_value = True
        assert sleep_setup()[0] == "PASS"
        executable.return_value = False
        assert sleep_setup()[0] == "FAIL"
        executable.return_value = True
        for unit, key in (("systemd-suspend-then-hibernate.service", "Requires"),
                          ("nvidia-suspend-then-hibernate.service", "After"),
                          ("suspend-then-hibernate.target", "After"), ("nvidia-resume.service", "LoadState")):
            with patch.dict(sleep_units[unit], {key: ""}):
                assert sleep_setup()[0] == "FAIL"
    loader = "ollama-model-loader.service"
    status, metrics = unit_result({**ended, "NRestarts": 1}, loader)
    assert status == "WARN" and metrics["recovered"] and metrics["exit"] == 0
    assert unit_result({**ended, "NRestarts": 2}, loader)[0] == "WARN"
    assert unit_result({**ended, "ExecMainStatus": 1}, loader)[0] == "FAIL"
    backup = {**ended, "ExecMainStatus": "10"}
    assert unit_result(backup, "btrbk-system.service")[0] == "WARN"
    status, metrics = unit_result({**backup, "ActiveState": "failed"}, "btrbk-system.service")
    assert status == "FAIL" and metrics["exit"] == 10
    start = int(dt.datetime(2026, 12, 21, 23, 59, 59).timestamp())
    run_times = f"ExecMainStartTimestamp=@{start}\nExecMainExitTimestamp=@{start+2}\n"
    with patch(__name__ + ".run", side_effect=[run_times, "btrfs /snapshots"] * 6), \
            patch.object(os, "scandir") as scan:
        entries = [MagicMock() for _ in range(3)]
        for item, name in zip(entries, ("home.20261222T0000_1", "rootfs.20261222T0000", "rootfs.20261220T0000")):
            item.name = name
            item.is_dir.return_value = True
            item.stat.return_value.st_ino = 256
        scan.return_value.__enter__.return_value = entries
        ok = {"status": "PASS"}
        assert snapshots(ok)[0] == "PASS"
        hints = {"created_home": 1}
        partial = {"status": "WARN", "exit": 10, "matches": hints}
        assert snapshots(partial)[0] == "WARN"
        hints["created_rootfs"] = 1
        assert snapshots(partial)[0] == "PASS"
        hints["source_error"] = 1
        assert snapshots(partial)[0] == "FAIL"
        entries[1].stat.return_value.st_ino = 300
        assert snapshots(ok)[0] == "FAIL"
        entries[1].is_dir.return_value = False
        assert snapshots(ok)[0] == "FAIL"
        entries[1].is_dir.assert_called_with(follow_symlinks=False)
    with patch(__name__ + ".run", return_value="ExecMainStartTimestamp=\n"):
        assert snapshots({})[0] == "SKIP"
    active = {**state, "MainPID": "42"}
    with patch(__name__ + ".run", side_effect=['{"data":true}', '{"data":[false]}']):
        assert bus_call("system", "get-property") is True
        assert bus_call("user", "call") is False
    for hm, xdg, owner, expected in (
        (active, {}, "home-manager", "PASS"),
        (active, ended, "home-manager", "WARN"),
        (ended, active, "xdg", "WARN"),
        (ended, {}, "other", "WARN"),
    ):
        with patch(__name__ + ".bus_call", side_effect=[True, 42, ["AuthAgent"]]):
            status, details = blueman(hm, xdg)
            assert status == expected and details["owner"] == owner
            assert "42" not in json.dumps(details)
    with patch(__name__ + ".bus_call", return_value=False):
        assert blueman(ended, {})[0] == "FAIL"
    with patch(__name__ + ".bus_call", side_effect=[True, 42, []]):
        assert blueman(active, {})[0] == "FAIL"
    with patch(__name__ + ".bus_call", side_effect=[True, 42, ["AuthAgent", "AutoConnect"]]):
        assert blueman(active, {})[0] == "WARN"
    with patch.object(Path, "glob", return_value=[]), patch.object(Path, "iterdir") as devices:
        devices.return_value = []
        assert adapters()[0] == "FAIL"
        devices.return_value = [Path("hci0")]
        with patch(__name__ + ".bus_call", side_effect=[False, True]):
            assert adapters()[0] == "WARN"
            assert adapters()[0] == "PASS"
    result = {}
    names = {"demo.service": "demo.service"}
    records = "Id=demo.service\nLoadState=loaded\nActiveState=active\nNRestarts=0\n"
    with patch(__name__ + ".run", side_effect=["private.service private", records]):
        probe(result, "failed", systemd, result, "system", names)
    assert result["failed"]["failed_count"] == 1 and result["system/demo.service"]["status"] == "PASS"
    with patch(__name__ + ".run", side_effect=["{}", '{"_SYSTEMD_UNIT":"private","MESSAGE":"private"}']):
        probe(result, "journal", journal, "system", names)
    assert result["journal"]["errors"] == {"other": 1}
    with patch(__name__ + ".run", return_value=""):
        probe(result, "missing-journal", journal, "system", names)
    assert result["missing-journal"]["status"] == "SKIP"
    assert "private" not in json.dumps(result)
    rows = "\n".join(json.dumps({"_SYSTEMD_UNIT": "bluetooth.service", "__MONOTONIC_TIMESTAMP": t})
                     for t in (1000000, 61000000, 121000000, 129000000))
    with patch(__name__ + ".run", side_effect=["{}", rows]), patch.object(time, "monotonic", return_value=400):
        source = "bluetooth.service"
        _, details = journal("system", {source: source})
        assert details["bluetooth_1min"] == 2 and details["bluetooth_gaps"] == 3
        assert details["recent_by_source"] == {source: 2} and details["last_5min"] == 2
        assert details["first_minute_by_source"] == {source: 1} and not details["other_sources"]

    records = [
        {"_TRANSPORT": "kernel", "__MONOTONIC_TIMESTAMP": "0"},
        {"_SYSTEMD_UNIT": "polkit.service", "__MONOTONIC_TIMESTAMP": "59999999"},
        {"SYSLOG_IDENTIFIER": "uwsm", "__MONOTONIC_TIMESTAMP": "60000000"},
        {"_SYSTEMD_UNIT": "session-private.scope", "__MONOTONIC_TIMESTAMP": "100000000"},
        {"_COMM": "private", "SYSLOG_IDENTIFIER": ["private"], "_TRANSPORT": "syslog"},
    ]
    rows = "\n".join(map(json.dumps, records))
    with patch(__name__ + ".run", side_effect=["{}", rows]), patch.object(time, "monotonic", return_value=400):
        _, details = journal("system", {})
        assert details["errors"] == {"kernel": 1, "other": 4}
        assert details["first_minute_by_source"] == {"kernel": 1, "other": 1}
        assert details["recent_by_source"] == {"other": 1}
        assert details["other_sources"] == {
            "polkit.service": {"total": 1, "first_minute": 1, "last_5min": 0},
            "uwsm": {"total": 1, "first_minute": 0, "last_5min": 0},
            "session": {"total": 1, "first_minute": 0, "last_5min": 1},
            "syslog": {"total": 1, "first_minute": 0, "last_5min": 0},
        }
        assert "private" not in json.dumps(details)
    rows = json.dumps({"_SYSTEMD_USER_UNIT": "app-private.scope", "__MONOTONIC_TIMESTAMP": "2000000"})
    with patch(__name__ + ".run", side_effect=["{}", rows]), patch.object(time, "monotonic", return_value=42):
        _, details = journal("user", {})
        assert details["other_sources"] == {"application": {"total": 1, "first_minute": 1, "last_5min": 1}}

    records = [
        {"_SYSTEMD_USER_UNIT": "gamemoded.service", "_COMM": "gamemoded"},
        {"_SYSTEMD_USER_UNIT": "wayland-wm@private.service", "_COMM": "pasta.avx2"},
        {"_SYSTEMD_USER_UNIT": "gvfs-private.service", "SYSLOG_IDENTIFIER": "private"},
        {"_SYSTEMD_USER_UNIT": "private.service", "_COMM": "private", "MESSAGE": "private"},
    ]
    with patch(__name__ + ".run", side_effect=["{}", "\n".join(map(json.dumps, records))]):
        _, details = journal("user", {})
        assert set(details["other_sources"]) == {"gamemoded.service", "compositor", "gvfs", "other-unit"}
        assert details["processes"] == {"gamemoded": 1, "pasta.avx2": 1}
        assert "private" not in json.dumps(details)

    def filtered(*args, **kwargs):
        assert "--output-fields=PRIORITY" in args
        if any(s.startswith("--grep=governor") for s in args):
            assert "--user" in args and "_SYSTEMD_USER_UNIT=gamemoded.service" in args and "err" in args
            return "{}\n"
        if any(s.startswith("--grep=Address already in use") for s in args):
            assert "--user" in args and "err" in args and "pasta" in args and "pasta.avx2" in args
            assert args.count("-t") == 2
            return ""
        if any(s.startswith("--grep=Ignoring duplicate name") for s in args):
            field = "_SYSTEMD_USER_UNIT" if "--user" in args else "_SYSTEMD_UNIT"
            assert field + "=dbus-broker.service" in args
            return "{}\n"
        if any(s.startswith("--grep=CTRL-EVENT-DISCONNECTED") for s in args):
            assert "--system" in args and "_SYSTEMD_UNIT=wpa_supplicant.service" in args
            return "{}\n"
        if "-k" in args:
            assert "--system" in args and "-p" in args and "err" in args
            return "{}\n" if any(s.startswith("--grep=ACPI BIOS") for s in args) else ""
        return "{}\n{}\n" if any(s.startswith("--grep=bluetooth") for s in args) else ""

    with patch(__name__ + ".run", side_effect=filtered):
        assert matches("system", WIFI_EVENTS, "_SYSTEMD_UNIT=wpa_supplicant.service") == {"disconnected": 1}
        assert journal_hints("user", {}) == {"bluetooth": 2}
        assert journal_hints("user", {"gamemoded.service"}) == {"bluetooth": 2, "game_power": 1}
        services = {"dbus-broker.service", "wpa_supplicant.service"}
        assert journal_hints("user", services) == {"bluetooth": 2, "dbus_duplicate": 1}
        assert journal_hints("system", services) == {
            "bluetooth": 2, "kernel_acpi_bios": 1, "dbus_duplicate": 1, "wifi_disconnect": 1,
        }
    with patch(__name__ + ".run", return_value="LISTEN 0 128 0.0.0.0:8888 *:*"):
        assert listeners()[0] == "FAIL"
    policy = "32000: from all lookup main suppress_prefixlength 0\n32001: not from all fwmark 0xff lookup 7777\n"
    table = "default dev tunnel0 metric 1\nunreachable default metric 4294967295"
    for mark, expected in (("0xff", "PASS"), ("255", "PASS"), ("0xff/0xff", "FAIL"), ("0x7b", "FAIL")):
        with patch(__name__ + ".run", side_effect=[policy.replace("0xff", mark), table]):
            assert routes()[0] == expected
    with patch(__name__ + ".run", side_effect=[policy * 2, table]):
        assert routes()[0] == "FAIL"
    global_only = "Global: 198.18.0.2\nLink 2 (demo0):\n"
    scoped = global_only + "Link 3 (tun0): 192.0.2.1"
    for values, expected in (
        ([global_only], "PASS"), ([global_only.rstrip() + " 192.0.2.1"], "FAIL"),
        ([global_only.replace("198.18.0.2", "192.0.2.1")], "FAIL"),
        ([scoped + "\nLink 4 (tun0): 192.0.2.1"], "FAIL"),
        ([scoped, "Link 3 (tun0): no", "Link 3 (tun0): ~corp.test"], "PASS"),
        ([scoped, "yes", "~corp.test"], "FAIL"), ([scoped, "no", "~."], "FAIL"),
    ):
        with patch(__name__ + ".run", side_effect=values):
            status, details = dns()
            assert status == expected and "192.0.2.1" not in json.dumps(details)
    extra_dns = (
        "Link 4 (wlp0s1): 192.0.2.1 2001:db8::1\nLink 5 (enp2s0): 192.0.2.2\n"
        "Link 6 (private0): 192.0.2.3\nLink 7 (tun1): 192.0.2.4\n"
    )
    with patch(__name__ + ".run", side_effect=[global_only + extra_dns + "unparsed"]):
        assert dns() == ("FAIL", {
            "reason": "unexpected-link-dns", "global_ok": True,
            "unexpected_links": {"wifi": 1, "ethernet": 1, "other": 1, "tunnel": 1},
        })
    with patch(__name__ + ".run", return_value=global_only + "unparsed"):
        dns_report = {}
        probe(dns_report, "dns", dns)
        assert dns_report["dns"]["status"] == "SKIP"
    block = "meta l4proto { tcp, udp } th dport { 53, 853 } reject with icmpx type admin-prohibited\n"
    v4 = "ip daddr { 192.168.0.0/16 } accept\n"
    v6 = "ip6 daddr { fc00::/7 } accept\n"
    both = block + v4 + v6
    numeric = both.replace("tcp, udp", "6, 17").replace("type admin-prohibited", "3")
    with patch(__name__ + ".run", side_effect=[both, numeric]):
        assert killswitch()[0] == "PASS"
    for wrong in (v6 + block + v4, v4 + block + v6, block + v4, block + v6,
                  both.replace(", 853", ""), both.replace("meta l4proto { tcp, udp } th", "tcp"),
                  both.replace("meta l4proto { tcp, udp } th", "udp")):
        with patch(__name__ + ".run", side_effect=[both, wrong]):
            assert killswitch()[0] == "FAIL"
    with patch(__name__ + ".run", side_effect=Unavailable):
        result = {}
        probe(result, "killswitch", killswitch)
        assert result["killswitch"]["status"] == "SKIP"
    print("check-host self-test OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("live", "self-test"), nargs="?", default="live")
    args = parser.parse_args()
    if args.mode == "self-test":
        self_test()
        return 0
    if os.getuid() == 0 or Path("/proc/1/comm").read_text().strip() != "systemd":
        parser.error("нужен обычный терминал хоста от пользователя, вне песочницы")
    os.umask(0o077)
    terminal_pids = []
    report = collect(terminal_pids)
    try:
        path = save(report)
    except (OSError, Unavailable):
        parser.error("нельзя безопасно записать отчёт в ~/g9-probe/")
    counts = Counter(item["status"] for item in report.values())
    print(" ".join(f"{key}={counts[key]}" for key in ("PASS", "FAIL", "WARN", "SKIP")))
    for status in ("FAIL", "WARN", "SKIP"):
        if counts[status]:
            print(status, *sorted(name for name, item in report.items() if item["status"] == status))
    if report["memory"].get("reason") == "low-swap":
        print(f"low-swap — свободно {report['memory']['swap_free_kib']} КиБ swap")
    if report["memory"].get("oom_kills"):
        mem = report["memory"]
        print(f"oom-kill — за текущую загрузку {mem['oom_kills']}, "
              f"сейчас доступно {mem['mib']['MemAvailable']} МиБ RAM, "
              f"свободно {mem['mib']['SwapFree']} МиБ swap")
        if event := mem.get("last_oom"):
            print(f"Последняя запись OOM — {event['time']}, {event['scope']}, "
                  f"{event['victim']}, анонимная RAM {event['anon_mib']} МиБ")
        else:
            print("Подробности OOM в журнале ядра недоступны.")
    show_codex_instances(report["consumers"].get("codex_instances", []), terminal_pids)
    print(path)
    return int(bool(counts["FAIL"]))


if __name__ == "__main__":
    raise SystemExit(main())
