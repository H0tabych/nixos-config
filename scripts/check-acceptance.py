# R9.12. «just check-acceptance» — локальная диагностика и измерения M2 на ноутбуке.
"""Диагностика без активации. Внешние запросы в network, resume и lid. Применение отдельно через just ops3."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import errno
import getpass
import ipaddress
import json
import os
from pathlib import Path
import pwd
import re
import runpy
import socket
import stat
import statistics
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

session = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("check-session.py"))))
host = session.host
# sd-messages.h. UNIT_STARTED бывает и у долгих заданий до завершения работы.
STARTING = "7d4958e842da4a758f6c1cdc7b36dcc5"
SUCCESS = "7ad2d189f7e94e70a38c781354912448"
FAILED = "be02cf6855d2428ba40df7e9d022f03d"
COREDUMP = "fc2e22bc6ee647b6b90729ab34a250b1"
XRAY = "tunnel-xray.service"
ROUTE = Path("/run/tunnel/route")
IP_URL = "https://api.ipify.org"
DOWNLOAD = "https://speed.cloudflare.com/__down?bytes="


def events(*filters, system=True, fields="MESSAGE_ID,_BOOT_ID"):
    # journalctl сам отбирает записи. Не запрашиваем MESSAGE, COREDUMP или командную строку.
    scope = ["--system"] if system else []
    rows = host.run("journalctl", *scope, "--since=-45days", "-q", "--no-pager", "-n", "500",
                    "-o", "json", "--output-fields=" + fields, *filters, empty_ok=True)
    return [json.loads(row) for row in rows.splitlines()]


def history(unit, boot_id):
    rows = events("_PID=1", "UNIT=" + unit + ".service", *("MESSAGE_ID=" + key for key in
                                                           (STARTING, SUCCESS, FAILED)))
    if not rows:
        raise host.Unavailable
    codes = [row["MESSAGE_ID"] for row in rows]
    metrics = {"completed": codes.count(SUCCESS), "failed": codes.count(FAILED),
               "limit_reached": len(rows) == 500, "latest_this_boot": rows[-1]["_BOOT_ID"] == boot_id}
    if codes[-1] == STARTING:
        return "SKIP", {**metrics, "reason": "completion-unconfirmed"}
    if codes[-1] == FAILED:
        return "FAIL", metrics
    return ("WARN" if FAILED in codes else "PASS"), metrics


def crashes(boot_id):
    # События сеанса видны в объединённом журнале. Учитываем владельца
    # упавшего процесса, а не UID службы, которая записала событие.
    uid = str(os.getuid())
    rows = events("MESSAGE_ID=" + COREDUMP, "COREDUMP_UID=" + uid, system=False,
                  fields="MESSAGE_ID,_BOOT_ID,COREDUMP_UID,COREDUMP_COMM,COREDUMP_EXE,COREDUMP_SIGNAL")
    # В NixOS gvfsd-fuse запускает .gvfsd-fuse-wrapped. Имя потока может
    # быть усечено. Пути, идентификаторы и текст стека не попадают в отчёт.
    wrapped = ".gvfsd-fuse-wrapped"
    matched = []
    wrapped_count = uncertain = 0
    for row in rows:
        if row.get("MESSAGE_ID") != COREDUMP or row.get("COREDUMP_UID") != uid:
            continue
        exe = row.get("COREDUMP_EXE")
        name = os.path.basename(exe) if isinstance(exe, str) else ""
        comm = row.get("COREDUMP_COMM")
        if name in ("gvfsd-fuse", wrapped) or comm == "gvfsd-fuse":
            matched.append(row)
            wrapped_count += name == wrapped
        elif not name and comm == wrapped[:15]:
            uncertain += 1
    current = [row for row in matched if row["_BOOT_ID"] == boot_id]
    stamps = [int(row["__MONOTONIC_TIMESTAMP"]) for row in current
              if str(row.get("__MONOTONIC_TIMESTAMP", "")).isdigit()]
    limit = len(rows) == 500
    return ("WARN" if matched or limit or uncertain else "PASS"), {
        "this_boot": len(current), "previous_boots": len(matched) - len(current), "limit_reached": limit,
        "wrapped": wrapped_count, "unconfirmed": uncertain,
        "segv_this_boot": sum(row.get("COREDUMP_SIGNAL") == "11" for row in current),
        "segv_previous_boots": sum(row["_BOOT_ID"] != boot_id and row.get("COREDUMP_SIGNAL") == "11"
                                   for row in matched),
        "last_record_uptime_s": max(stamps) // 1_000_000 if stamps else None,
    }


def gvfs():
    unit = "gvfs-daemon.service"
    active = host.unit_properties("user", "Id,ActiveState", [unit])[unit]["ActiveState"] == "active"
    mount = f"/run/user/{os.getuid()}/gvfs"
    mounted = host.run("findmnt", "-rn", "-M", mount, "-o", "FSTYPE", empty_ok=True).strip() == "fuse.gvfsd-fuse"
    accessible = False
    if mounted:
        try:
            accessible = host.run("timeout", "3", "stat", "-c", "%F", mount).strip() == "directory"
        except host.Unavailable:
            return "FAIL", {"reason": "mount-inaccessible", "active": active, "mounted": True}
    return host.verdict(active and mounted and accessible, active=active, mounted=mounted, accessible=accessible)


def snapshot_pairs():
    # Метаданные доступны и до первого запуска таймера после перезагрузки.
    # Совпадение меток не доказывает успешное завершение конкретного задания.
    path = "/.snapshots"
    if host.run("findmnt", "-rn", "-M", path, "-o", "FSTYPE,FSROOT").split() != ["btrfs", "/snapshots"]:
        raise host.Unavailable
    labels = {"home": set(), "rootfs": set()}
    with os.scandir(path) as entries:
        for entry in entries:
            match = re.fullmatch(r"(home|rootfs)\.([0-9]{8}T[0-9]{4})(?:_([0-9]+))?", entry.name)
            if match and entry.is_dir(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_ino == 256:
                stamp = dt.datetime.strptime(match[2], "%Y%m%dT%H%M").timestamp()
                labels[match[1]].add((stamp, int(match[3] or 0)))
    pairs = labels["home"] & labels["rootfs"]
    if not pairs:
        return "FAIL", {"reason": "no-snapshot-pair"}
    latest = max(pairs)
    age = int((time.time() - latest[0]) // 60)
    aligned = latest == max(labels["home"]) == max(labels["rootfs"])
    return ("PASS" if aligned and age >= 0 else "WARN"), {
        "pairs": len(pairs), "latest_aligned": aligned, "pair_age_minutes": age}


def generations():
    # Проверка сохранённого пути не заменяет пробную загрузку через systemd-boot.
    profiles = Path("/nix/var/nix/profiles")
    current = Path("/run/current-system").resolve(strict=True)
    available = {}
    for link in profiles.iterdir():
        match = re.fullmatch(r"system-([0-9]+)-link", link.name)
        if match and link.is_symlink() and os.access(link / "bin/switch-to-configuration", os.X_OK):
            available[int(match[1])] = link.resolve(strict=True)
    active = max((n for n, path in available.items() if path == current), default=None)
    if active is None:
        return "SKIP", {"reason": "active-profile-unconfirmed"}
    previous = max((n for n, path in available.items() if n < active and path != current), default=None)
    return ("PASS" if previous is not None else "WARN"), {"active": active, "previous_distinct": previous}


def tunnel_listeners():
    # VPN-A3. В M2 остаются оба входа из my.tunnel.local. ss -e показывает
    # UID и без доступа к чужим процессам. Не сохраняем строки ss и адреса.
    uid = pwd.getpwnam("tunnel-xray").pw_uid
    # На Xray 26.11.9 в ВМ оба TCP-входа постоянны. UDP проверяем при наличии.
    required = {("tcp", 10808), ("tcp", 10809)}
    seen = set()
    for line in host.run("ss", "-HlnteuO").splitlines():
        fields = line.split()
        if f"uid:{uid}" not in fields:
            continue
        address, port = fields[4].rsplit(":", 1)
        if address == "*":
            return host.verdict(False, loopback_only=False)
        ip = ipaddress.ip_address(address.strip("[]").split("%", 1)[0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if not ip.is_loopback:
            return host.verdict(False, loopback_only=False)
        seen.add((fields[0], int(port)))
    return host.verdict(required <= seen, loopback_only=bool(seen), matched=len(required & seen))


def local():
    report = host.collect()
    host.probe(report, "tunnel/listeners", tunnel_listeners)
    host.probe(report, "gvfs", gvfs)
    host.probe(report, "snapshot-pairs", snapshot_pairs)
    host.probe(report, "profiles", generations)
    # Отсутствие доступа к системному журналу не означает отсутствие падений.
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")
    if "errors" in report["system/journal"] and "errors" in report["user/journal"]:
        host.probe(report, "gvfs/crashes", crashes, boot_id)
    else:
        report["gvfs/crashes"] = {"status": "SKIP", "reason": "journal-unavailable"}
    if "errors" in report["system/journal"]:
        for unit in host.TIMERS:
            host.probe(report, "history/" + unit, history, unit, boot_id)
        # У 26.05 для / было другое имя юнита. Не переносим успех на 26.11.
        host.probe(report, "history/legacy-scrub", history, "btrfs-scrub--", boot_id)
    else:
        for unit in host.TIMERS:
            report["history/" + unit] = {"status": "SKIP", "reason": "journal-unavailable"}
    host.probe(report, "memory/after", host.memory)
    host.probe(report, "pressure/after", host.pressure)
    return report


def route():
    try:
        value = ROUTE.read_text().strip()
    except FileNotFoundError:
        return "tunnel"
    if value not in ("tunnel", "direct"):
        raise host.Unavailable
    return value


def expected_ip(label, optional=False):
    # Эталон берётся у владельца независимо от ответа сервиса, без argv и shell history.
    for _ in range(3):
        raw = getpass.getpass(f"Ожидаемый публичный IPv4 ({label}, скрытый ввод): ").strip()
        if optional and not raw:
            return None
        try:
            value = ipaddress.IPv4Address(raw)
            if value.is_global and not value.is_multicast:
                return value
        except ValueError:
            pass
        print("Нужен публичный IPv4 без порта. Для отмены нажмите Ctrl+C.")
    raise ValueError


def curl(url, seconds, *options):
    return subprocess.run(
        ["curl", "--disable", "--noproxy", "*", "--ipv4", "--silent", "--fail", "--proto", "=https",
         "--max-time", str(seconds), *options, url],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=seconds + 1, check=True,
        env={**os.environ, "LC_ALL": "C"},
    ).stdout


def exit_ip(url):
    return ipaddress.IPv4Address(curl(url, 3, "--max-filesize", "64").decode("ascii").strip())


def exit_sample(expected, target):
    try:
        if route() != target:
            return "route-changed"
        try:
            answer = exit_ip(IP_URL)
        except (OSError, ValueError, subprocess.SubprocessError):
            return "external-unavailable"
        if route() != target:
            return "route-changed"
        return "match" if answer == expected else "wrong-exit"
    except (OSError, ValueError, host.Unavailable):
        return "route-unavailable"


def exit_matches(expected, target):
    # После сна смена маршрута тоже нарушает условие пробы.
    result = exit_sample(expected, target)
    return None if result in ("external-unavailable", "route-unavailable") else result == "match"


def verify_exit(expected, target):
    answers = []
    for url in (IP_URL, "https://ifconfig.me/ip"):
        try:
            answers.append(exit_ip(url))
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    metrics = {"route": target, "answers": len(answers), "independent_reference": expected is not None}
    if route() != target:
        return "SKIP", {**metrics, "reason": "route-changed"}
    if len(set(answers)) > 1 or expected is not None and any(a != expected for a in answers):
        return "FAIL", {**metrics, "reason": "exit-mismatch"}
    if len(answers) < 2:
        return "SKIP", {**metrics, "reason": "external-unavailable"}
    if expected is None:
        return "SKIP", {**metrics, "reason": "matching-answers-without-reference"}
    return "PASS", metrics


def ipv6_route():
    # connect() без send() на UDP проверяет выбор пути ядром, не посылая пакетов.
    # При наличии пути ещё нужен независимый контроль фактического запрета.
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as sock:
            sock.connect(("2606:4700:4700::1111", 53))
    except OSError as error:
        if error.errno in (errno.ENETUNREACH, errno.EAFNOSUPPORT, errno.EACCES):
            return "PASS", {"routable": False}
        raise
    return "SKIP", {"reason": "ipv6-route-needs-capture"}


def xray_counters():
    row = host.unit_properties("system", "Id,InvocationID,CPUUsageNSec", [XRAY])[XRAY]
    cpu = int(row["CPUUsageNSec"])
    if not row["InvocationID"] or not 0 <= cpu < 2**64 - 1:
        raise host.Unavailable
    return row["InvocationID"], cpu


def tcp_rtt(expected):
    # RTT уже установленного соединения Xray с выходом. Не измеряем путь
    # до CDN вместо выхода. При неоднозначности или другом адресе пропускаем.
    uid = pwd.getpwnam("tunnel-xray").pw_uid
    rows = host.run("ss", "-HntieO", "state", "established")
    values = []
    for line in rows.splitlines():
        fields = line.split()
        if len(fields) < 4 or f"uid:{uid}" not in fields:
            continue
        peer = fields[3].rsplit(":", 1)[0]
        if peer in (str(expected), f"[::ffff:{expected}]"):
            match = re.search(r"\brtt:(\d+(?:\.\d+)?)/", line)
            if match:
                values.append(float(match[1]))
    return statistics.median(values) if values else None


def download(rtt_peer, target, size):
    # После закрытия curl завершается и TCP-сеанс выхода. Берём образец во
    # время передачи. Для дозамера RTT достаточно 1 МБ с ограничением скорости.
    limit = ("--limit-rate", "500000") if size == 1_000_000 else ()
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(curl, DOWNLOAD + str(size), 120, "--output", os.devnull,
                           "--max-filesize", str(size), "--speed-limit", "1024", "--speed-time", "5",
                           *limit, "--write-out", "%{response_code} %{size_download} %{time_starttransfer} %{time_total}")
        rtt = None
        if target == "tunnel":
            for _ in range(10):
                time.sleep(0.25)
                if task.done():
                    break
                try:
                    rtt = tcp_rtt(rtt_peer)
                except (host.Unavailable, OSError, KeyError, subprocess.TimeoutExpired):
                    break
                if rtt is not None:
                    break
        return task.result(), rtt


def transfer(target, size, rtt_peer):
    before, counter = xray_counters()
    started = time.monotonic()
    # У сервера могут быть разные адреса для входящих и исходящих соединений.
    # Отдельный адрес служит только фильтром ss, эталон HTTPS не меняется.
    raw, rtt = download(rtt_peer, target, size)
    elapsed = time.monotonic() - started
    after, current = xray_counters()
    code, received, ttfb, total = raw.split()
    if (code != b"200" or int(received) != size or not 0 < float(ttfb) <= float(total)
            or before != after or current < counter or route() != target):
        raise host.Unavailable
    result = {"ttfb_ms": float(ttfb) * 1000, "mbit_s": size * 8 / 1e6 / float(total),
              "cpu_one_core_pct": (current - counter) / 1e7 / elapsed}
    if rtt is not None:
        result["rtt_ms"] = rtt
    return result


def performance(expected, target, size=50_000_000, rtt_peer=None):
    runs = []
    for _ in range(3):
        result = exit_sample(expected, target)
        if result != "match":
            status = "FAIL" if result == "wrong-exit" else "SKIP"
            return status, {"reason": result, "completed": len(runs), "route": target}
        try:
            runs.append(transfer(target, size, rtt_peer or expected))
        except (subprocess.SubprocessError, host.Unavailable, OSError, KeyError, ValueError):
            return "SKIP", {"reason": "incomplete-series", "completed": len(runs), "route": target}
    keys = set.intersection(*(set(run) for run in runs))
    if size == 1_000_000:
        keys &= {"rtt_ms"}
    medians = {k: round(statistics.median(run[k] for run in runs), 3) for k in sorted(keys)}
    metrics = {"route": target, "completed": 3, "bytes_each": size, "median": medians}
    if target == "tunnel" and "rtt_ms" not in medians:
        return "SKIP", {**metrics, "reason": "exit-rtt-unconfirmed"}
    return "PASS", metrics


def fail_fast(target):
    # Новое TCP-соединение по уже проверенному адресу, без времени DNS.
    # Скрипт не останавливает клиент. Падение сервера не равно проверке kill switch.
    address = socket.gethostbyname("api.ipify.org")
    with socket.create_connection((address, 443), timeout=3):
        pass

    def state():
        row = host.unit_properties("system", "Id,ActiveState,InactiveEnterTimestampMonotonic", [XRAY])[XRAY]
        return row["ActiveState"], int(row["InactiveEnterTimestampMonotonic"])

    if state()[0] != "active" or route() != target:
        return "SKIP", {"reason": "client-baseline-changed"}
    armed = time.monotonic()
    try:
        print("Остановите клиент вручную в другом терминале. Жду до 60 с.", flush=True)
        while time.monotonic() < armed + 60:
            active, stopped = state()
            if active == "inactive" and stopped / 1e6 >= armed:
                break
            time.sleep(0.2)
        else:
            return "SKIP", {"reason": "stop-unconfirmed"}
        if route() != target:
            return "SKIP", {"reason": "route-changed"}
        started = time.monotonic()
        try:
            with socket.create_connection((address, 443), timeout=2):
                result = "FAIL", {"reason": "tcp-connected"}
        except OSError as error:
            elapsed = time.monotonic() - started
            rejected = error.errno in (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ECONNREFUSED, errno.EACCES)
            result = host.verdict(rejected and elapsed <= 2, rejected=rejected, elapsed_ms=round(elapsed * 1000, 2))
        if state() != ("inactive", stopped) or route() != target:
            return "SKIP", {"reason": "stop-window-changed"}
        return result
    finally:
        print("Если остановили клиент, сразу выполните sudo systemctl start tunnel-xray.service "
              "и проверьте сеть.", flush=True)


def switch(target, expected):
    if route() == target:
        raise host.Unavailable
    input(f"Подготовьте переключение в {target}. Нажмите Enter здесь ПЕРЕД подтверждением в другом окне. ")
    start = time.monotonic()
    # route-switch записывает файл до перезапуска клиента. Ответ старого
    # клиента в этом промежутке ничего не говорит о новом выходе.
    finished = False
    while time.monotonic() - start < 5:
        if not finished:
            try:
                finished = session.finished(f"route-switch@{target}.service", start, start)
            except session.gpu.ProbeError:
                return "FAIL", {"reason": "switch-unit-failed", "route": target}
        if finished and time.monotonic() - start < 5:
            result = exit_sample(expected, target)
            if result in ("wrong-exit", "route-changed", "route-unavailable"):
                return ("FAIL" if result == "wrong-exit" else "SKIP"), {"reason": result, "route": target}
            if result == "match":
                elapsed = time.monotonic() - start
                if elapsed <= 5:
                    return "PASS", {"route": target, "upper_bound_ms": round(elapsed * 1000, 2)}
                break
        time.sleep(0.1)
    # Ручная задержка до подтверждения неизвестна. Превышение верхней
    # границы само по себе не доказывает нарушение VPN-A16.
    return "SKIP", {"reason": "switch-not-confirmed-in-5s", "route": target}


def network(report):
    host.probe(report, "dns", host.dns)
    host.probe(report, "ipv6-route", ipv6_route)
    host.probe(report, "killswitch", host.killswitch)
    target = route()
    host.probe(report, "m2-local", lambda: host.verdict(session.network(), route=target))
    print("Маршрут", target, flush=True)
    print("Если независимого эталона нет, нажмите Enter. Проверю совпадение двух ответов.")
    expected = expected_ip(target, optional=True)
    host.probe(report, "exit", verify_exit, expected, target)
    if expected is None or any(report[k]["status"] != "PASS" for k in ("m2-local", "exit")):
        return
    choice = input("Enter — завершить, 1 — 3 × 50 МБ, 2 — смена маршрута, 3 — отказ клиента, "
                   "4 — RTT в tunnel (3 × 1 МБ): ").strip()
    if choice == "1" or (choice == "4" and target == "tunnel"):
        peer = None
        if target == "tunnel":
            print("Если адрес подключения отличается от выхода и известен, введите его. "
                  "Enter — искать соединение с адресом выхода.")
            peer = expected_ip("сервер Xray для RTT", optional=True)
        name, size = ("performance", 50_000_000) if choice == "1" else ("rtt", 1_000_000)
        host.probe(report, name, performance, expected, target, size, peer)
    elif choice == "2":
        other = "direct" if target == "tunnel" else "tunnel"
        other_ip = expected_ip(other)
        if expected == other_ip:
            raise ValueError
        host.probe(report, "switch/" + other, switch, other, other_ip)
    elif choice == "3":
        host.probe(report, "fail-fast", fail_fast, target)
    elif choice:
        raise ValueError


def report_path():
    parent = Path.home() / "g9-probe"
    parent.mkdir(mode=0o700, exist_ok=True)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise host.Unavailable
    return Path(tempfile.mkdtemp(prefix="acceptance-R9.12-", dir=parent)) / "report.json"


def collect(mode, path):
    initial = session.generation()
    if set(initial) != {"current", "booted"}:
        raise host.Unavailable
    checks = {}
    try:
        if mode == "live":
            checks = local()
        elif mode == "network":
            network(checks)
        else:
            expected = expected_ip("tunnel")
            print("Начните независимый контроль утечек до сна. Сама проба его не подтверждает.", flush=True)
            return session.collect(mode, path, lambda: exit_matches(expected, "tunnel"))
    except (KeyboardInterrupt, EOFError):
        checks["stop"] = {"status": "SKIP", "reason": "interrupted"}
    except ValueError:
        checks["stop"] = {"status": "SKIP", "reason": "invalid-input"}
    except (host.Unavailable, OSError):
        checks["stop"] = {"status": "SKIP", "reason": "probe-unavailable"}
    if initial != session.generation():
        checks["generation"] = {"status": "SKIP", "reason": "generation-changed"}
    session.save(path, mode, [checks], initial)
    for label, item in checks.items():
        if mode != "live" or item["status"] != "PASS":
            print(item["status"], label, item.get("reason", ""))
    print(path)
    return summary(checks)


def summary(checks):
    states = [item["status"] for item in checks.values()]
    print("Итого", ", ".join(f"{states.count(s)} {s}" for s in ("PASS", "FAIL", "WARN", "SKIP")))
    if "FAIL" in states:
        return 1
    if states and all(s == "PASS" for s in states):
        return 0
    print("Код 2 — проверка неполная. См. WARN и SKIP в отчёте.")
    return 2



# Только явный вызов «just ops3». Ни один режим диагностики сюда не попадает.
SUDO = "/run/wrappers/bin/sudo"
PROFILE = Path("/nix/var/nix/profiles/system")
RESULT = Path(__file__).resolve().parents[1] / "result"


def ops_paths():
    return tuple(p.resolve(strict=True) for p in (
        Path("/run/current-system"), Path("/run/booted-system"), PROFILE, RESULT))


def pool_reserve(usage):
    size = re.search(r"^\s*Device size:\s*(\d+)\s*$", usage, re.M)
    free = re.search(r"^\s*Free \(estimated\):\s*(\d+)\s+\(min:\s*(\d+)\)\s*$", usage, re.M)
    if not size or not free or not 0 <= int(free[2]) <= int(free[1]) <= int(size[1]) or not int(size[1]):
        raise host.Unavailable
    return 100 * int(free[2]) / int(size[1])


def ops_firewall(read):
    # Проверяем вывод nft -nn из 26.11. Числа 2 и 10 означают IPv4 и IPv6.
    # Непредусмотренные разрешающие правила требуют ручного разбора.
    def rules(table, chain):
        return [" ".join(line.split()) for line in read(table, chain).splitlines()
                if line.strip() and line.strip() != "}" and not line.strip().endswith(" {")]

    def lan(line, family, expected):
        match = re.fullmatch(family + r" daddr \{ ([^{}]+) \} accept", line)
        return match and set(match[1].split(", ")) == set(expected.split())

    for chain in ("output", "forward"):
        lines = rules("killswitch", chain)
        prefix = [f"type filter hook {chain} priority 0; policy drop;"]
        if chain == "output":
            prefix.append('oifname "lo" accept')
        prefix.extend(['oifname "tunnel0" accept', 'oifname "tun0" accept'])
        if chain == "output":
            prefix.extend(["meta mark 0x000000ff accept", "meta nfproto 2 udp sport 68 udp dport 67 accept"])
        tail = lines[len(prefix):]
        if (lines[:len(prefix)] != prefix or len(tail) != 5
                or not re.fullmatch(r"meta l4proto \{ (6, 17|17, 6) \} th dport \{ (53, 853|853, 53) \} "
                                    r"reject with icmpx 3", tail[0])
                or not lan(tail[1], "ip", "10.0.0.0/8 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 224.0.0.0/4")
                or not lan(tail[2], "ip6", "fc00::/7 fe80::/10 ff00::/8")
                or tail[3:] != ["meta nfproto 10 reject with icmpx 3", "reject with icmpx 3"]):
            return False
    rp = rules("nixos-fw", "rpfilter")
    return (len(rp) == 4 and rp[0] == "type filter hook prerouting priority -140; policy drop;"
            and rp[1].startswith("meta nfproto 2 udp sport . udp dport { 67 . 68, 68 . 67 } accept")
            and rp[2:] == ["fib saddr . mark . iif check 1 accept", "jump rpfilter-allow"])


def ops_network(previous, target, expected):
    def read(table, chain):
        return host.run(SUDO, "-n", str(previous / "sw/bin/nft"), "-nn", "list", "chain", "inet", table, chain)

    if not session.network() or route() != target:
        return "services-routes-dns"
    if not ops_firewall(read):
        return "killswitch-rpfilter"
    if not host.run("resolvectl", "query", "--type=A", "ifconfig.me").strip():
        return "dns-query"
    answer = curl("https://ifconfig.me/ip", 10, "--max-filesize", "64").decode("ascii").strip()
    if ipaddress.IPv4Address(answer) != expected or route() != target:
        return "https-exit"
    return None


def ops_root(previous, program, *args):
    # Сохраняем stdin терминала только для sudo -v до постановки таймера.
    subprocess.run([SUDO, "-n", str(previous / "sw/bin" / program), *args], check=True,
                   stdin=subprocess.DEVNULL, umask=0o022)


def ops_state(unit, prop):
    return host.run("systemctl", "show", "m2-revert." + unit, "-p", prop, "--value").strip()


def ops3(path):
    checks = {}
    stage = "preflight"
    previous = None
    armed = stopping = False
    try:
        previous, booted, profile, candidate = ops_paths()
        if (previous != booted or profile != previous or not RESULT.is_symlink()
                or not os.access(previous / "bin/switch-to-configuration", os.X_OK)):
            print("Проверьте активную систему, загрузчик и профиль. Повторять test нельзя.")
            raise host.Unavailable
        stage = "candidate"
        attr = ".#nixosConfigurations.sgms-laptop.config.system.build.toplevel.outPath"
        evaluated = subprocess.run(["nix", "eval", "--offline", "--no-write-lock-file", "--raw", attr],
                                   stdout=subprocess.PIPE, text=True, check=True, timeout=120).stdout
        if str(candidate) != evaluated or not os.access(candidate / "bin/switch-to-configuration", os.X_OK):
            print("Сборка result не соответствует конфигурации.")
            raise host.Unavailable
        if previous == candidate:
            print("Эта сборка уже загружена и активна. Повторная активация не нужна.")
            return 0
        subprocess.run(["nvd", "diff", str(previous), str(candidate)], check=True)
        stage = "storage"
        reserve = pool_reserve(host.run("btrfs", "filesystem", "usage", "--raw", "/"))
        status, pairs = snapshot_pairs()
        if reserve < 15 or status != "PASS" or host.storage("/boot")[0] != "PASS":
            print("Проверьте резерв Btrfs, снимки и ESP.")
            raise host.Unavailable
        print(f"Резерв Btrfs по нижней оценке {reserve:.1f} %. Возраст пары снимков {pairs['pair_age_minutes']} мин.")
        checks[stage] = {"status": "PASS", "min_percent": round(reserve, 2), **pairs}
        stage = "reference"
        target = route()
        print("Сверьте разницу, свежесть снимков и наличие инструкции отката. Ctrl+C отменяет запуск.")
        expected = expected_ip(target)
        stage = "sudo"
        subprocess.run([SUDO, "-v"], check=True)
        stage = "before-test"
        problem = ops_network(previous, target, expected)
        if problem or ops_paths() != (previous, previous, previous, candidate):
            stage = problem or "generation-changed"
            raise host.Unavailable
        checks[stage] = {"status": "PASS", "route": target}
        stage = "timer"
        start = time.monotonic()
        ops_root(previous, "systemd-run", "--unit=m2-revert", "--on-active=5min",
                 "--timer-property=AccuracySec=1s", str(previous / "bin/switch-to-configuration"), "test")
        armed = True
        if ops_state("timer", "SubState") != "waiting":
            raise host.Unavailable
        checks[stage] = {"status": "PASS"}
        stage = "test"
        print("Таймер возврата запущен. Пробная активация проверенной сборки.")
        ops_root(previous, "nixos-rebuild", "test", "--store-path", str(candidate))
        tested = (candidate, previous, previous, candidate)
        if ops_paths() != tested:
            raise host.Unavailable
        checks[stage] = {"status": "PASS"}
        stage = "after-test"
        problem = ops_network(previous, target, expected)
        if problem:
            stage = problem
            raise host.Unavailable
        checks[stage] = {"status": "PASS", "route": target}
        stage = "cancel-timer"
        # Оставляем 30 с запаса. При любой ошибке до stop таймер остаётся вооружён.
        if (ops_paths() != tested or ops_state("timer", "SubState") != "waiting"
                or time.monotonic() - start >= 270):
            raise host.Unavailable
        stopping = True
        ops_root(previous, "systemctl", "stop", "m2-revert.timer")
        armed = False
        if ops_state("service", "ActiveState") != "inactive" or ops_paths() != tested:
            raise host.Unavailable
        checks[stage] = {"status": "PASS"}
        stage = "boot"
        print("Сеть и выход проверены. Закрепляю ту же сборку в загрузчике.")
        ops_root(previous, "nixos-rebuild", "boot", "--store-path", str(candidate))
        if ops_paths() != (candidate, previous, candidate, candidate):
            raise host.Unavailable
        checks[stage] = {"status": "PASS"}
    except (KeyboardInterrupt, EOFError, OSError, ValueError, KeyError, host.Unavailable, subprocess.SubprocessError):
        print("Стоп на этапе", stage)
        checks[stage] = {"status": "FAIL"}
        if stopping:
            print("Проверьте таймер и профиль system. До сверки не перезагружайтесь.")
            print(f"Для возврата после завершения активации: sudo {previous}/bin/switch-to-configuration test")
        elif armed:
            print("Дождитесь автоотката. Не запускайте boot. Путь возврата", previous)
        else:
            print("Пробная активация не запускалась.")
    else:
        print("OPS-3 выполнен. Перезагрузитесь после сохранения работы. При сбое выберите прежнее поколение.")
    try:
        session.save(path, "ops3", [checks])
        print(path)
    except OSError:
        print("Не удалось сохранить отчёт OPS-3.")
    return 0 if checks.get("boot", {}).get("status") == "PASS" else 1


def main():
    if sys.argv[1:] == ["--apply-ops3", "sgms-laptop"]:
        if (os.getuid() == 0 or Path("/proc/1/comm").read_text().strip() != "systemd"
                or not sys.stdin.isatty() or not sys.stdout.isatty() or os.getenv("SSH_CONNECTION")):
            print("Запускайте just ops3 из локального терминала ноутбука от обычного пользователя.")
            return 2
        try:
            return ops3(report_path())
        except (OSError, host.Unavailable):
            print("Невозможно подготовить отчёт OPS-3.")
            return 2
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", nargs="?", default="live", choices=("live", "network", "resume", "lid", "self-test"))
    mode = parser.parse_args().mode
    if mode == "self-test":
        self_test()
        return 0
    if (os.getuid() == 0 or Path("/proc/1/comm").read_text().strip() != "systemd"
            or mode != "live" and not (sys.stdin.isatty() and sys.stdout.isatty())):
        parser.error("запускайте от обычного пользователя в терминале ноутбука")
    os.umask(0o077)
    try:
        return collect(mode, report_path())
    except (OSError, host.Unavailable):
        parser.error("не удалось подтвердить поколение или записать отчёт в ~/g9-probe/")


def ops_self_test():
    from unittest.mock import patch

    usage = "Device size: 1000\nFree (estimated): 300 (min: 160)\n"
    assert pool_reserve(usage) == 16
    try:
        pool_reserve("Free (statfs, df): 300")
    except host.Unavailable:
        pass
    else:
        raise AssertionError("нет нижней оценки")
    # nft -nn, NixOS 26.11. Удаление или перестановка правил должны блокировать boot.
    dhcp = "meta nfproto 2 udp sport 68 udp dport 67 accept\n"
    dns = "meta l4proto { 6, 17 } th dport { 53, 853 } reject with icmpx 3\n"
    lan = ("ip daddr { 10.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4 } accept\n"
           "ip6 daddr { fc00::/7, fe80::/10, ff00::/8 } accept\n")
    rules = {"rpfilter": ("type filter hook prerouting priority -140; policy drop;\n"
                          "meta nfproto 2 udp sport . udp dport { 67 . 68, 68 . 67 } accept\n"
                          "fib saddr . mark . iif check 1 accept\njump rpfilter-allow\n")}
    for chain in ("output", "forward"):
        rules[chain] = (f"type filter hook {chain} priority 0; policy drop;\n"
                        + ('oifname "lo" accept\n' if chain == "output" else "")
                        + 'oifname "tunnel0" accept\noifname "tun0" accept\n'
                        + ("meta mark 0x000000ff accept\n" + dhcp if chain == "output" else "")
                        + dns + lan + "meta nfproto 10 reject with icmpx 3\nreject with icmpx 3\n")
    assert ops_firewall(lambda _, key: rules[key])
    for chain, old, new in (("output", dhcp, ""), ("forward", dns, dhcp + dns), ("rpfilter", ". iif ", ""),
                            ("forward", dns + lan, lan + dns), ("output", "6, 17", "6"),
                            ("forward", "10.0.0.0/8", "0.0.0.0/0"), ("output", "policy drop", "policy accept")):
        wrong = {**rules, chain: rules[chain].replace(old, new)}
        assert not ops_firewall(lambda _, key: wrong[key])

    prev, cand = Path("/old"), Path("/candidate")
    ip = ipaddress.IPv4Address("192.0.2.1")
    with patch.object(session, "network", return_value=True), patch(__name__ + ".route", return_value="tunnel"), \
            patch.object(host, "run", side_effect=lambda *args: rules.get(args[-1], "A")), \
            patch(__name__ + ".curl", return_value=str(ip).encode()) as fetch:
        assert ops_network(prev, "tunnel", ip) is None
        fetch.return_value = b"192.0.2.2"
        assert ops_network(prev, "tunnel", ip) == "https-exit"
        assert ops_network(prev, "direct", ip) == "services-routes-dns"

    before = (prev, prev, prev, cand)
    tested = (cand, prev, prev, cand)
    done = (cand, prev, cand, cand)
    for case in ("ok", "profile", "stale", "space", "timer", "test", "network", "expired", "changed",
                 "race", "interrupt", "boot"):
        states = [before, before, tested, tested, tested, done]
        if case == "profile":
            states[0] = done
        if case == "changed":
            states[3] = before
        timer = ["failed" if case == "timer" else "waiting", "waiting",
                 "activating" if case == "race" else "inactive"]
        network = [None, "https-exit" if case == "network" else KeyboardInterrupt() if case == "interrupt" else None]
        actions = []

        def command(argv, **kwargs):
            if argv[0] == "nix":
                return SimpleNamespace(stdout="/stale" if case == "stale" else str(cand))
            if argv[0] == "nvd" or argv == [SUDO, "-v"]:
                return
            assert argv[:2] == [SUDO, "-n"]
            program = Path(argv[2]).name
            if program == "nixos-rebuild":
                assert argv[4:] == ["--store-path", str(cand)]
                actions.append(argv[3])
                if case == argv[3]:
                    raise subprocess.CalledProcessError(1, argv)
            else:
                actions.append(program)
                if program == "systemd-run":
                    assert "--on-active=5min" in argv and argv[-2:] == ["/old/bin/switch-to-configuration", "test"]

        with patch.object(subprocess, "run", side_effect=command), patch("builtins.print"), \
                patch(__name__ + ".ops_paths", side_effect=states), patch.object(Path, "is_symlink", return_value=True), \
                patch.object(os, "access", return_value=True), patch(__name__ + ".route", return_value="tunnel"), \
                patch(__name__ + ".expected_ip", return_value=ip), patch.object(session, "save") as save, \
                patch.object(host, "run", return_value=usage.replace("160", "140") if case == "space" else usage), \
                patch.object(host, "storage", return_value=("PASS", {})), \
                patch(__name__ + ".snapshot_pairs", return_value=("PASS", {"pair_age_minutes": 60})), \
                patch(__name__ + ".ops_network", side_effect=network), \
                patch(__name__ + ".ops_state", side_effect=timer), \
                patch.object(time, "monotonic", side_effect=[0, 275 if case == "expired" else 20]):
            assert ops3(Path("/fixture")) == (0 if case == "ok" else 1)
            assert str(ip) not in json.dumps(save.call_args.args[2])
        if case in ("profile", "stale", "space"):
            assert not actions
        elif case == "timer":
            assert actions == ["systemd-run"]
        elif case == "race":
            assert actions == ["systemd-run", "test", "systemctl"]
        elif case in ("ok", "boot"):
            assert actions == ["systemd-run", "test", "systemctl", "boot"]
        else:
            assert actions == ["systemd-run", "test"]


def self_test():
    from unittest.mock import patch

    ops_self_test()
    # Переиспользуемые пробы имеют свои наборы фикстур и свой __main__.
    for script in ("check-host.py", "check-gpu.py", "check-session.py"):
        subprocess.run([sys.executable, "-I", str(Path(__file__).with_name(script)), "self-test"], check=True)

    def event(code, boot="previous"):
        return json.dumps({"_BOOT_ID": boot, "MESSAGE_ID": code})

    with patch.object(host, "run") as run:
        run.return_value = "\n".join([event(STARTING), event(SUCCESS), event(FAILED), event(SUCCESS, "current")])
        status, values = history("nix-gc", "current")
        assert status == "WARN" and values["completed"] == 2 and values["failed"] == 1
        assert values["latest_this_boot"] and "previous" not in json.dumps(values)
        assert "--output-fields=MESSAGE_ID,_BOOT_ID" in run.call_args.args
        run.return_value = event(STARTING)
        assert history("fstrim", "current")[0] == "SKIP"
        run.return_value = event(FAILED)
        assert history("fstrim", "current")[0] == "FAIL"
        run.return_value = event(SUCCESS)
        assert history("fstrim", "current") == ("PASS", {"completed": 1, "failed": 0,
                                                       "limit_reached": False, "latest_this_boot": False})
        # Предыдущая фикстура — успешное завершение задания, не падение GVfs.
        assert crashes("current")[0] == "PASS"
        uid = str(os.getuid())
        args = run.call_args.args
        assert "--system" not in args and "MESSAGE_ID=" + COREDUMP in args and "COREDUMP_UID=" + uid in args
        fields = next(arg for arg in args if arg.startswith("--output-fields=")).split("=")[1].split(",")
        assert not {"MESSAGE", "COREDUMP", "COREDUMP_CMDLINE"}.intersection(fields)
        crash = {"_BOOT_ID": "current", "MESSAGE_ID": COREDUMP, "COREDUMP_UID": uid,
                 "COREDUMP_COMM": "gvfsd-fuse", "COREDUMP_SIGNAL": "11", "__MONOTONIC_TIMESTAMP": "23456789"}
        run.return_value = "\n".join(json.dumps(row) for row in [
            crash, {**crash, "_BOOT_ID": "previous", "__MONOTONIC_TIMESTAMP": "90000000"},
            {**crash, "COREDUMP_COMM": "thread", "COREDUMP_EXE": "/private/gvfsd-fuse",
             "__MONOTONIC_TIMESTAMP": "6000000", "COREDUMP_SIGNAL": "6"},
            {**crash, "COREDUMP_COMM": ".gvfsd-fuse-wra", "COREDUMP_EXE": "/libexec/.gvfsd-fuse-wrapped"},
            {**crash, "COREDUMP_COMM": ".gvfsd-fuse-wra", "COREDUMP_EXE": "/libexec/.gvfsd-fuse-wrapped-other"},
            {**crash, "COREDUMP_COMM": "other", "COREDUMP_EXE": [255]},
            {**crash, "COREDUMP_COMM": "other", "COREDUMP_EXE": "/private/not-gvfsd-fuse",
             "MESSAGE": "gvfsd-fuse"},
            {**crash, "MESSAGE_ID": SUCCESS}, {**crash, "COREDUMP_UID": "other"},
        ])
        assert crashes("current") == ("WARN", {"this_boot": 3, "previous_boots": 1, "limit_reached": False,
                                               "wrapped": 1, "unconfirmed": 0,
                                               "segv_this_boot": 2, "segv_previous_boots": 1,
                                               "last_record_uptime_s": 23})
        run.return_value = json.dumps({**crash, "COREDUMP_COMM": ".gvfsd-fuse-wra"})
        status, metrics = crashes("current")
        assert status == "WARN" and metrics["unconfirmed"] == 1 and metrics["this_boot"] == 0
        run.return_value = json.dumps({**crash, "_BOOT_ID": "previous"})
        status, metrics = crashes("current")
        assert status == "WARN" and metrics["this_boot"] == 0 and metrics["last_record_uptime_s"] is None
        run.return_value = "\n".join([json.dumps({**crash, "COREDUMP_COMM": "other"})] * 500)
        status, metrics = crashes("current")
        assert status == "WARN" and metrics["limit_reached"] and metrics["this_boot"] == 0
        run.return_value = ""
        missing = {}
        host.probe(missing, "gc", history, "nix-gc", "current")
        assert missing["gc"]["status"] == "SKIP"
        with patch.object(host, "unit_properties", return_value={"gvfs-daemon.service": {"ActiveState": "active"}}):
            assert gvfs()[0] == "FAIL"
            run.side_effect = ["fuse.gvfsd-fuse", "directory"]
            assert gvfs()[0] == "PASS"

    with patch("builtins.print") as output:
        assert summary({"test": {"status": "PASS"}}) == 0
        assert summary({"first": {"status": "FAIL"}, "second": {"status": "SKIP"}}) == 1
        assert summary({"first": {"status": "WARN"}, "second": {"status": "SKIP"}}) == 2
        assert "Код 2" in output.call_args.args[0]
        assert summary({}) == 2

    def snapshot(name, inode=256):
        return SimpleNamespace(name=name, is_dir=lambda **kw: True,
                               stat=lambda **kw: SimpleNamespace(st_ino=inode))

    with patch.object(host, "run", return_value="btrfs /snapshots"), patch.object(os, "scandir") as scan, \
            patch.object(time, "time", return_value=dt.datetime(2026, 1, 1, 2).timestamp()):
        entries = [snapshot("home.20260101T0100"), snapshot("rootfs.20260101T0100", 1)]
        scan.return_value.__enter__.return_value = entries
        assert snapshot_pairs()[0] == "FAIL"
        entries.append(snapshot("rootfs.20260101T0100"))
        assert snapshot_pairs() == ("PASS", {"pairs": 1, "latest_aligned": True, "pair_age_minutes": 60})
        entries.append(snapshot("home.20260101T0100_1"))
        assert snapshot_pairs()[0] == "WARN"
    with patch.object(Path, "iterdir", return_value=[Path(f"system-{n}-link") for n in (1, 2, 3)]), \
            patch.object(Path, "is_symlink", return_value=True), patch.object(os, "access", return_value=True), \
            patch.object(Path, "resolve", side_effect=["current", "old", "current", "current"]):
        assert generations() == ("PASS", {"active": 3, "previous_distinct": 1})

    ip = ipaddress.IPv4Address("192.0.2.1")
    peer = ipaddress.IPv4Address("192.0.2.2")
    with patch.object(getpass, "getpass", return_value=""), patch("builtins.print"):
        assert expected_ip("test", optional=True) is None
        try:
            expected_ip("test")
        except ValueError:
            pass
        else:
            raise AssertionError("Пустой обязательный эталон")
    with patch(__name__ + ".route", return_value="tunnel") as state, \
            patch(__name__ + ".curl", return_value=b"192.0.2.1\n") as fetch:
        assert exit_matches(ip, "tunnel") is True
        assert verify_exit(None, "tunnel")[1]["reason"] == "matching-answers-without-reference"
        assert verify_exit(ip, "tunnel")[0] == "PASS"
        fetch.return_value = b"192.0.2.2"
        assert exit_matches(ip, "tunnel") is False
        assert verify_exit(ip, "tunnel")[0] == "FAIL"
        fetch.return_value = b"bad"
        assert exit_matches(ip, "tunnel") is None
        fetch.side_effect = subprocess.TimeoutExpired("private", 1)
        assert exit_matches(ip, "tunnel") is None
        state.return_value = "direct"
        assert exit_matches(ip, "tunnel") is False
        state.side_effect = host.Unavailable
        fetch.reset_mock()
        assert exit_sample(ip, "tunnel") == "route-unavailable"
        assert exit_matches(ip, "tunnel") is None
        fetch.assert_not_called()
    with patch("pwd.getpwnam", return_value=SimpleNamespace(pw_uid=42)), patch.object(host, "run") as run:
        sockets = ("tcp LISTEN 0 10 127.0.0.1:10808 *:* uid:42\n"
                   "udp UNCONN 0 0 [::ffff:127.0.0.1]:10808 *:* uid:42\n"
                   "tcp LISTEN 0 10 [::1]:10809 *:* uid:42\n")
        run.return_value = sockets + "tcp LISTEN 0 10 *:9000 *:* uid:142"
        assert tunnel_listeners() == ("PASS", {"loopback_only": True, "matched": 2})
        run.return_value = "\n".join(line for line in sockets.splitlines() if line.startswith("tcp"))
        assert tunnel_listeners()[0] == "PASS"
        run.return_value = sockets.replace("uid:42", "uid:142", 1)
        assert tunnel_listeners()[0] == "FAIL"
        for address in ("*", "0.0.0.0", "[::]", "192.0.2.1", "[::ffff:192.0.2.1]"):
            run.return_value = sockets + f"udp UNCONN 0 0 {address}:9000 *:* uid:42"
            assert tunnel_listeners() == ("FAIL", {"loopback_only": False})
    with patch("pwd.getpwnam", return_value=SimpleNamespace(pw_uid=42)), \
            patch.object(host, "run", return_value="0 0 local 192.0.2.1:443 uid:42 rtt:23.1/2.5") as run:
        assert tcp_rtt(ip) == 23.1
        assert tcp_rtt(peer) is None
        run.return_value = "0 0 local [::ffff:192.0.2.1]:443 uid:42 rtt:22/1"
        assert tcp_rtt(ip) == 22
        run.return_value = "0 0 local 192.0.2.1:443 uid:142 rtt:23.1/2.5"
        assert tcp_rtt(ip) is None
    with patch(__name__ + ".transfer") as download, patch(__name__ + ".exit_sample", return_value="match") as check:
        download.side_effect = [{"rtt_ms": n, "mbit_s": 10*n} for n in (4, 10, 1)]
        status, metrics = performance(ip, "tunnel")
        assert status == "PASS" and metrics["median"] == {"rtt_ms": 4, "mbit_s": 40}
        download.side_effect = [{"rtt_ms": n, "mbit_s": 10*n} for n in (4, 10, 1)]
        assert performance(ip, "tunnel", 1_000_000)[1]["median"] == {"rtt_ms": 4}
        download.side_effect = [{"rtt_ms": 1}, {}, {"rtt_ms": 3}]
        assert performance(ip, "tunnel")[0] == "SKIP"
        download.side_effect = [host.Unavailable()]
        assert performance(ip, "direct")[0] == "SKIP"
        for reason, status in (("wrong-exit", "FAIL"), ("route-changed", "SKIP"), ("external-unavailable", "SKIP")):
            check.side_effect = ["match", reason]
            download.side_effect = [{"rtt_ms": 1}]
            assert performance(ip, "tunnel") == (status, {"reason": reason, "completed": 1, "route": "tunnel"})
    with patch(__name__ + ".exit_sample", return_value="match"), patch(__name__ + ".route", return_value="direct"), \
            patch(__name__ + ".curl", return_value=b"200 50000000 0.9 10") as curl_mock, \
            patch(__name__ + ".xray_counters", side_effect=[("same", 1), ("same", 1000000001)] * 4), \
            patch.object(time, "monotonic", side_effect=[0, 10] * 4):
        assert transfer("direct", 50_000_000, ip) == {"ttfb_ms": 900, "mbit_s": 40, "cpu_one_core_pct": 10}
        for data in (b"200 20000 0.1 1", b"302 50000000 1 1", b"200 50000000 0 0"):
            curl_mock.return_value = data
            assert performance(ip, "direct")[0] == "SKIP"
    with patch("builtins.input"), patch(__name__ + ".route") as state, \
            patch(__name__ + ".exit_ip") as answer, patch.object(session, "finished") as finished, \
            patch.object(time, "monotonic") as clock, patch.object(time, "sleep"):
        for elapsed, expected in ((5, "PASS"), (5.01, "SKIP")):
            # Файл уже заменён при первом опросе, но старый выход ещё отвечает.
            state.side_effect = ["direct", "tunnel", "tunnel"]
            finished.reset_mock()
            finished.side_effect = [False, True]
            answer.side_effect = lambda _: ip if finished.call_count == 2 else peer
            clock.side_effect = [0, 1, 2, 2, elapsed]
            assert switch("tunnel", ip)[0] == expected
            finished.assert_called_with("route-switch@tunnel.service", 0, 0)
        state.side_effect = ["tunnel", "direct", "direct"]
        clock.side_effect = [0, 1, 1]
        finished.side_effect = [True]
        answer.side_effect = [peer]
        assert switch("direct", ip) == ("FAIL", {"reason": "wrong-exit", "route": "direct"})
        state.side_effect = ["direct"]
        clock.side_effect = [0, 1, 5.01, 6]
        finished.side_effect = [True]
        answer.reset_mock()
        assert switch("tunnel", ip)[0] == "SKIP"
        answer.assert_not_called()
    active = {XRAY: {"ActiveState": "active", "InactiveEnterTimestampMonotonic": "0"}}
    inactive = {XRAY: {"ActiveState": "inactive", "InactiveEnterTimestampMonotonic": "1000000"}}
    with patch.object(socket, "gethostbyname", return_value=str(ip)), patch.object(socket, "create_connection") as tcp, \
            patch.object(host, "unit_properties") as unit, patch(__name__ + ".route", return_value="tunnel") as state, \
            patch("builtins.print") as output, patch.object(time, "sleep"):
        for elapsed, error, expected in ((2, OSError(errno.ENETUNREACH, "private"), "PASS"),
                                         (2.01, OSError(errno.EHOSTUNREACH, "private"), "FAIL"),
                                         (0.1, TimeoutError(), "FAIL"), (0.1, tcp.return_value, "FAIL")):
            tcp.side_effect = [tcp.return_value, error]
            unit.side_effect = [active, inactive, inactive]
            with patch.object(time, "monotonic", side_effect=[0, 0, 1, 1 + elapsed]):
                assert fail_fast("tunnel")[0] == expected
        tcp.side_effect = [tcp.return_value, OSError(errno.ECONNREFUSED, "private")]
        unit.side_effect = [active, inactive, active]
        with patch.object(time, "monotonic", side_effect=[0, 0, 1, 1.1]):
            assert fail_fast("tunnel")[1]["reason"] == "stop-window-changed"
        tcp.side_effect = None
        unit.side_effect = [inactive]
        assert fail_fast("tunnel")[1]["reason"] == "client-baseline-changed"
        unit.side_effect = [active, inactive]
        state.side_effect = ["tunnel", "direct"]
        with patch.object(time, "monotonic", side_effect=[0, 0]):
            assert fail_fast("tunnel")[1]["reason"] == "route-changed"
        state.side_effect = None
        unit.side_effect = [active, inactive]
        with patch.object(time, "monotonic", side_effect=[2, 3, 62]):
            assert fail_fast("tunnel")[1]["reason"] == "stop-unconfirmed"
        assert "sudo systemctl start tunnel-xray.service" in output.call_args.args[0]
        output.reset_mock()
        unit.side_effect = [active, KeyboardInterrupt()]
        try:
            fail_fast("tunnel")
        except KeyboardInterrupt:
            assert "sudo systemctl start tunnel-xray.service" in output.call_args.args[0]
        else:
            raise AssertionError("Прерывание должно попасть в отчёт")
    generation = {"booted": "a" * 32, "current": "a" * 32}
    with tempfile.TemporaryDirectory() as work, patch.object(Path, "home", return_value=Path(work)), \
            patch.object(session, "generation", return_value=generation), patch("builtins.print"), \
            patch(__name__ + ".expected_ip", return_value=ip), patch.object(session, "network", return_value=True), \
            patch(__name__ + ".route", return_value="tunnel"), patch.object(host, "dns", return_value=("PASS", {})), \
            patch(__name__ + ".ipv6_route", return_value=("PASS", {})), \
            patch.object(host, "killswitch", return_value=("PASS", {})), patch("builtins.input", return_value=""), \
            patch(__name__ + ".curl", return_value=b"192.0.2.1") as fetch:
        path = report_path()
        assert collect("network", path) == 0
        data = json.loads(path.read_text())
        assert data["leaks"]["status"] == "SKIP" and data["generation"] == generation
        assert str(ip) not in path.read_text() and IP_URL not in path.read_text()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        with patch("builtins.input", side_effect=["2", ""]), \
                patch(__name__ + ".expected_ip", side_effect=[ip, peer]), \
                patch.object(session, "finished", side_effect=session.gpu.ProbeError("unit-failed")):
            assert collect("network", path) == 1
            raw = path.read_text()
            assert json.loads(raw)["cycles"][0]["switch/direct"] == {
                "status": "FAIL", "reason": "switch-unit-failed", "route": "direct"}
            assert str(ip) not in raw and str(peer) not in raw
        for choice, supplied, size, key in (("4", None, 1_000_000, "rtt"), ("4", peer, 1_000_000, "rtt"),
                                            ("1", peer, 50_000_000, "performance")):
            with patch("builtins.input", return_value=choice), \
                    patch(__name__ + ".expected_ip", side_effect=[ip, supplied]), \
                    patch(__name__ + ".xray_counters", return_value=("same", 1)), \
                    patch(__name__ + ".download", return_value=(f"200 {size} 0.1 2".encode(), 28.5)) as sample:
                # Ответ HTTPS совпадает только с ip. Для ss выбирается отдельный адрес.
                assert collect("network", path) == 0
                assert sample.call_count == 3
                sample.assert_called_with(supplied or ip, "tunnel", size)
                raw = path.read_text()
                assert json.loads(raw)["cycles"][0][key]["median"]["rtt_ms"] == 28.5
                assert str(ip) not in raw and str(peer) not in raw
        with patch("builtins.input", return_value="1"), patch(__name__ + ".route", return_value="direct"), \
                patch(__name__ + ".expected_ip", side_effect=[ip]), \
                patch(__name__ + ".performance", return_value=("PASS", {})) as measure:
            assert collect("network", path) == 0
            measure.assert_called_once_with(ip, "direct", 50_000_000, None)
        fetch.reset_mock()
        with patch(__name__ + ".local", return_value={"test": {"status": "PASS"}}):
            assert collect("live", report_path()) == 0
        fetch.assert_not_called()
        with patch.object(session, "collect", return_value=2) as sleep:
            for mode in ("resume", "lid"):
                assert collect(mode, path) == 2 and sleep.call_args.args[0] == mode
                assert sleep.call_args.args[2]() is True
    print("check-acceptance self-test OK")


if __name__ == "__main__":
    sys.exit(main())
