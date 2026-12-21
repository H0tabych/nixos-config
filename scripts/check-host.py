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


def unit_result(props, label):
    if props.get("LoadState") != "loaded":
        return "SKIP", {"reason": "unit-not-loaded"}
    active = props.get("ActiveState")
    restarts = int(props.get("NRestarts", 0))
    metrics = {"active": active == "active", "restarts": restarts}
    if active == "failed" or props.get("Result", "success") not in ("", "success"):
        return "FAIL", metrics
    oneshot = label == "ollama-model-loader.service" or label.removesuffix(".service") in TIMERS
    if oneshot and active == "inactive":
        if not int(props.get("ExecMainExitTimestampMonotonic", 0)):
            return "SKIP", {"reason": "not-run-this-boot"}
        metrics["exit"] = int(props["ExecMainStatus"])
        if metrics["exit"] != 0:
            return ("WARN" if label == "btrbk-system.service" and metrics["exit"] == 10 else "FAIL"), metrics
        if label == "ollama-model-loader.service" and restarts:
            metrics["recovered"] = True
    elif active in ("activating", "deactivating", "reloading"):
        return "WARN", metrics
    elif active != "active":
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
    if not metrics["pairing_agent"] or props.get("ActiveState") == "failed":
        return "FAIL", metrics
    # Штатный выход второго экземпляра не означает, что агент сопряжения исчез.
    if owner != "home-manager" or metrics["xdg_loaded"] or metrics["xdg_active"]:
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


def systemd(report, scope, names):
    command = ["systemctl", "--" + scope, "--no-pager"]
    failed = run(*command, "--failed", "--plain", "--no-legend", "list-units").splitlines()
    fields = "Id,LoadState,ActiveState,Result,NRestarts,ExecMainStatus,ExecMainExitTimestampMonotonic,MainPID"
    extra = [XDG_APPLET] if APPLET in names else []
    output = run(*command, "show", "--property=" + fields, *names, *extra)
    records = {}
    for block in output.strip().split("\n\n"):
        props = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in props:
            records[props["Id"]] = props
    if not records:
        raise Unavailable
    for name, label in names.items():
        if name == APPLET:
            probe(report, scope + "/" + label, blueman, records.get(name, {}), records.get(XDG_APPLET, {}))
        else:
            probe(report, scope + "/" + label, unit_result, records.get(name, {}), label)
    return verdict(not failed, failed_count=len(failed))


def journal(scope, names):
    # Проверяем видимость журнала до фильтрации. Пустая выборка при отсутствии доступа обманчива.
    command = ["journalctl", "--" + scope, "-b", "--no-pager", "-o", "json",
               "--output-fields=PRIORITY,_TRANSPORT,_SYSTEMD_UNIT,_SYSTEMD_USER_UNIT,_COMM"]
    if not run(*command, "-n", "1").strip():
        raise Unavailable
    rows = run(*command, "-p", "err", "-n", "500").splitlines()
    counts, processes = Counter(), Counter()
    recent = 0
    cutoff = (time.monotonic() - 300) * 1_000_000
    known = PROCESSES | {"blueman-applet", "bluetoothd", "systemd", "dbus-broker", "dbus-daemon",
                         "wireplumber", "pipewire", "uwsm", "kded6", "xdg-desktop-por", "NetworkManager"}
    field = "_SYSTEMD_USER_UNIT" if scope == "user" else "_SYSTEMD_UNIT"
    for row in rows:
        rec = json.loads(row)
        counts["kernel" if rec.get("_TRANSPORT") == "kernel" else names.get(rec.get(field), "other")] += 1
        comm = rec.get("_COMM")
        if isinstance(comm, str) and comm in known:
            processes[comm] += 1
        if "__MONOTONIC_TIMESTAMP" in rec:
            recent += int(rec["__MONOTONIC_TIMESTAMP"]) >= cutoff
    return ("WARN" if rows else "PASS"), {"errors": dict(counts), "limit_reached": len(rows) == 500,
                                         "last_5min": recent, "processes": dict(processes)}


def journal_hints(scope):
    # Фильтрация MESSAGE выполняется внутри journalctl. В Python приходят только
    # приоритеты, в отчёт попадают лишь счётчики. Категории могут пересекаться.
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
    counts = {}
    for label, pattern in patterns.items():
        hits = run("journalctl", "--" + scope, "-b", "--no-pager", "-q", "-p", "err", "-n", "500",
                   "--case-sensitive=no", "--grep=" + pattern, "-o", "json", "--output-fields=PRIORITY",
                   empty_ok=True)
        if hits.strip():
            counts[label] = len(hits.splitlines())
    return counts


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
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
            values[key] = int(value.split()[0]) // 1024
    vm = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines())
    oom = int(vm["oom_kill"])
    used = values["SwapTotal"] - values.pop("SwapFree")
    status = "FAIL" if oom or not values["SwapTotal"] else "PASS"
    return status, {"mib": {**values, "SwapUsed": used}, "oom_kills": oom}


def pressure():
    psi = {}
    for line in Path("/proc/pressure/memory").read_text().splitlines():
        label, *fields = line.split()
        if label in ("some", "full"):
            psi[label] = float(dict(f.split("=") for f in fields)["avg60"])
    return ("WARN" if psi["full"] > 0 else "PASS"), {"stall_percent_60s": psi}


def consumers():
    # Только фиксированные имена. Не читаем cmdline, environ и файлы процессов.
    totals = Counter()
    largest_other = 0
    for path in Path("/proc").glob("[0-9]*/status"):
        try:
            fields = dict(line.split(":", 1) for line in path.read_text(errors="replace").splitlines()
                          if line.startswith(("Name:", "VmRSS:")))
            rss = int(fields.get("VmRSS", "0").split()[0])
            name = fields["Name"].strip()
        except (OSError, ValueError, KeyError, IndexError):
            continue
        if name in PROCESSES:
            totals[name] += rss
        else:
            largest_other = max(largest_other, rss)
    return "PASS", {"rss_mib": {k: v // 1024 for k, v in totals.most_common(8)},
                    "largest_other_mib": largest_other // 1024}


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
    rules = run("ip", "-4", "rule", "show")
    table = run("ip", "-4", "route", "show", "table", "7777")
    flags = {
        "main": bool(re.search(r"^32000:\s+.*lookup main suppress_prefixlength 0\b", rules, re.M)),
        "tunnel": bool(re.search(r"^32001:\s+.*not .*fwmark .*lookup 7777\b", rules, re.M)),
        "default": bool(re.search(r"^default dev tunnel0\b", table, re.M)),
        "fallback_blocked": bool(re.search(r"^unreachable default\b", table, re.M)),
    }
    return verdict(all(flags.values()), **flags)


def dns():
    global_dns = [s for s in run("resolvectl", "dns").splitlines() if s.startswith("Global:")]
    if not global_dns:
        raise Unavailable
    return verdict(global_dns[0].split()[1:] == ["198.18.0.2"])


def killswitch():
    for chain in ("output", "forward"):
        rules = run("nft", "-n", "list", "chain", "inet", "killswitch", chain)
        if "192.168.0.0/16" not in rules:
            raise Unavailable
        before_lan = rules.split("192.168.0.0/16", 1)[0].splitlines()
        for port in (53, 853):
            if not any("reject" in line and "dport" in line and
                       re.search(rf"\b{port}\b", line.split("dport", 1)[1]) for line in before_lan):
                return verdict(False, chain=chain, port=port)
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


def collect():
    report = {}
    probe(report, "gpu", graphics)
    probe(report, "bluetooth", adapters)
    probe(report, "generation", generation)
    probe(report, "root", storage, "/")
    probe(report, "esp", storage, "/boot")
    probe(report, "memory", memory)
    probe(report, "pressure", pressure)
    probe(report, "consumers", consumers)
    user = pwd.getpwuid(os.getuid()).pw_name
    for scope in ("system", "user"):
        names = {label.format(user=user): label.replace("{user}", "user") for label in units(scope == "user")}
        probe(report, scope + "/failed", systemd, report, scope, names)
        probe(report, scope + "/journal", journal, scope, names)
        entry = report[scope + "/journal"]
        if entry.get("errors"):
            try:
                entry["matches"] = journal_hints(scope)
            except (OSError, Unavailable, subprocess.TimeoutExpired):
                entry["hints_unavailable"] = True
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
    from unittest.mock import patch

    state = {"LoadState": "loaded", "ActiveState": "active"}
    assert unit_result(state, "demo.service")[0] == "PASS"
    assert unit_result({**state, "NRestarts": 2}, "demo.service")[0] == "WARN"
    assert unit_result({**state, "Result": "exit-code"}, "demo.service")[0] == "FAIL"
    assert unit_result({**state, "ActiveState": "inactive"}, "fstrim.service")[0] == "SKIP"
    ended = {**state, "ActiveState": "inactive", "ExecMainExitTimestampMonotonic": 10, "ExecMainStatus": 0}
    loader = "ollama-model-loader.service"
    status, metrics = unit_result({**ended, "NRestarts": 1}, loader)
    assert status == "WARN" and metrics["recovered"] and metrics["exit"] == 0
    assert unit_result({**ended, "NRestarts": 2}, loader)[0] == "WARN"
    assert unit_result({**ended, "ExecMainStatus": 1}, loader)[0] == "FAIL"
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

    def filtered(*args, **kwargs):
        assert "--output-fields=PRIORITY" in args
        return "{}\n{}\n" if any(s.startswith("--grep=bluetooth") for s in args) else ""

    with patch(__name__ + ".run", side_effect=filtered):
        assert journal_hints("user") == {"bluetooth": 2}
    with patch(__name__ + ".run", return_value="LISTEN 0 128 0.0.0.0:8888 *:*"):
        assert listeners()[0] == "FAIL"
    both = "th dport { 53, 853 } reject\nip daddr { 192.168.0.0/16 } accept"
    with patch(__name__ + ".run", side_effect=[both, both.replace(", 853", "")]):
        assert killswitch()[0] == "FAIL"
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
    report = collect()
    try:
        path = save(report)
    except (OSError, Unavailable):
        parser.error("нельзя безопасно записать отчёт в ~/g9-probe/")
    counts = Counter(item["status"] for item in report.values())
    print(" ".join(f"{key}={counts[key]}" for key in ("PASS", "FAIL", "WARN", "SKIP")))
    for status in ("FAIL", "WARN", "SKIP"):
        if counts[status]:
            print(status, *sorted(name for name, item in report.items() if item["status"] == status))
    print(path)
    return int(bool(counts["FAIL"]))


if __name__ == "__main__":
    raise SystemExit(main())
