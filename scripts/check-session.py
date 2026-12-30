# R9.12. «just check-session» — A5, A7, A10, A13, AI-A4, AI-A5 и локальные признаки M2 (VPN-A9).
"""Проверка графики и Ollama, наблюдение за игрой, закрытием крышки или тремя гибернациями."""
import argparse
import datetime as dt
import http.client
import json
import os
import pwd
import re
import runpy
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

host = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("check-host.py"))))
gpu = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("check-gpu.py"))))
HIBERNATE = "systemd-hibernate.service"
COMBINED = "systemd-suspend-then-hibernate.service"
POST = "inference-post-resume.service"
LOADER = "ollama-model-loader.service"
OLLAMA = "ollama.service"
# sd-messages.h. Идентификатор конца сна общий для успеха и ошибки.
LID_CLOSED = "b72ea4a2881545a0b50e200e55b9b070"
SLEEP_START = "6bbd95ee977941e497c48be27c254128"
SLEEP_STOP = "8811e6df2a8e40f58a94cea26f8ebf14"
NETWORK = ("NetworkManager.service", "systemd-resolved.service", "nftables.service",
           "tunnel-routes.service", "tunnel-xray.service")


def boot():
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def renderer(offload):
    # Сравниваем GL_RENDERER двух запусков в Wayland. Вход — синтетический
    # ролик без конфигурации, файлов и скриптов пользователя.
    prefix = ["nvidia-offload"] if offload else []
    # В devShell PATH может не содержать профиль Home Manager.
    player = Path("/etc/profiles/per-user") / pwd.getpwuid(os.getuid()).pw_name / "bin/mpv"
    result = subprocess.run(
        [*prefix, str(player) if player.exists() else "mpv", "--no-config", "--load-scripts=no", "--no-audio", "--vo=gpu",
         "--gpu-api=opengl", "--gpu-context=wayland", "--no-msg-color", "--no-input-terminal",
         "--no-osc", "--msg-level=all=warn,vo/gpu=v,cplayer=info", "--frames=6",
         "av://lavfi:color=c=gray:s=320x180:r=12:d=1"],
        env={**os.environ, "LC_ALL": "C"}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, errors="replace", timeout=15,
    )
    log = result.stdout
    if result.returncode or "VO: [gpu]" not in log or "Exiting... (End of file)" not in log:
        return "FAIL", {"reason": "mpv-playback"}
    names = set(re.findall(r"^\[vo/gpu/wayland\] GL_RENDERER='([^'\n]+)'$", log, re.M))
    if len(names) != 1:
        return "SKIP", {"reason": "ambiguous-renderer"}
    name = names.pop().lower()
    if any(key in name for key in ("llvmpipe", "softpipe", "swrast", "software")):
        vendor = "software"
    elif "nvidia" in name:
        vendor = "nvidia"
    elif "intel" in name:
        vendor = "intel"
    else:
        return "SKIP", {"reason": "unknown-renderer"}
    return host.verdict(vendor == ("nvidia" if offload else "intel"), renderer=vendor)


def graphics(checks):
    # check-host фиксирует состояние питания до первого обращения к графике.
    report = host.collect()
    print(host.save(report), flush=True)
    for status in ("FAIL", "WARN", "SKIP"):
        labels = sorted(key for key, item in report.items() if item["status"] == status)
        if labels:
            print(status, *labels)
            if status == "FAIL":
                checks["check-host"] = {"status": "FAIL", "reason": "see-host-report"}
    checks["idle"] = report["gpu"]
    if gpu.models("ps"):
        raise gpu.Busy("model-already-loaded")
    checks["models-empty"] = {"status": "PASS"}
    for label, offload in (("default", False), ("offload", True)):
        host.probe(checks, label, renderer, offload)


def gamemode():
    # GameMode 1.8.2 возвращает 0 в обоих состояниях.
    status = host.run("gamemoded", "-s").strip()
    if status not in ("gamemode is active", "gamemode is inactive"):
        raise host.Unavailable
    return status == "gamemode is active"


def gamemode_pids():
    # В GameMode 1.8.2 ListGames возвращает a(io). У gamemodelist видны только
    # клиенты с libgamemodeauto, поэтому это резерв на случай отказа D-Bus.
    name = "com.feralinteractive.GameMode"
    path = "/com/feralinteractive/GameMode"
    try:
        reply = json.loads(host.run("busctl", "--user", "--auto-start=no", "--json=short",
                                    "call", name, path, name, "ListGames"))
        if isinstance(reply, dict) and reply.get("type") == "a(io)":
            rows, = reply["data"]
            if isinstance(rows, list) and all(type(pid) is int and pid > 0 and obj == f"{path}/Games/{pid}"
                                              for pid, obj in rows):
                return {pid for pid, _ in rows}
    except (host.Unavailable, OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError):
        pass
    clients = host.run("gamemodelist")
    return {int(m[1]) for m in re.finditer(r"^[ \t]*([1-9]\d*)[ \t]+\d+[ \t]+", clients, re.M)}


def game_clients():
    # Сравниваем inode каталога процесса до и после pmon на случай повтора PID.
    clients = {}
    for pid in gamemode_pids():
        try:
            info = (Path("/proc") / str(pid)).stat()
            if info.st_uid == os.getuid():
                clients[pid] = info.st_ino
        except OSError:
            continue
    return clients


def has_mangohud(pid):
    try:
        with (Path("/proc") / str(pid) / "maps").open(errors="replace") as stream:
            return os.fstat(stream.fileno()).st_uid == os.getuid() and any(
                re.search(r"/libMangoHud(?:_opengl)?\.so$", line) for line in stream)
    except OSError:
        return False


def graphics_clients(samples):
    # pmon -s u: gpu pid type sm ... Строка с SM «-» или 0 подтверждает
    # графический контекст, но не подтверждает нагрузку на GPU.
    contexts, busy = set(), set()
    for line in samples.splitlines():
        row = re.match(r"^\s*\d+\s+([1-9]\d*)\s+(?:M\+)?(?:C\+)?G\s+(-|\d{1,3})(?:\s|$)", line)
        if row and (row[2] == "-" or int(row[2]) <= 100):
            contexts.add(int(row[1]))
            if row[2] != "-" and int(row[2]) > 0:
                busy.add(int(row[1]))
    return contexts, busy


def observe_game(checks):
    # Имена, PID и содержимое maps не сохраняются. Загруженная библиотека
    # не доказывает, что пользователь видит оверлей.
    checks["nvidia-context"] = {"status": "SKIP", "reason": "no-gamemode-client"}
    checks["nvidia"] = {"status": "SKIP", "reason": "no-positive-sm"}
    checks["mangohud-library"] = {"status": "SKIP", "reason": "not-observed"}
    end = time.monotonic() + 90
    while time.monotonic() < end:
        try:
            if not gamemode():
                break
            clients = game_clients()
            hud = {pid for pid in clients if has_mangohud(pid)}
            if hud:
                checks["mangohud-library"] = {"status": "PASS"}
            if clients:
                context = checks["nvidia-context"]
                if context.get("reason") == "no-gamemode-client":
                    context["reason"] = "pmon-unavailable"
                samples = host.run("nvidia-smi", "pmon", "-s", "u", "-c", "2")
                contexts, busy = graphics_clients(samples)
                stable = {pid for pid, inode in game_clients().items() if clients.get(pid) == inode}
                if contexts & stable:
                    checks["nvidia-context"] = {"status": "PASS"}
                elif context["status"] == "SKIP":
                    context["reason"] = "no-matching-gpu-sample"
                if busy & stable:
                    checks["nvidia"] = {"status": "PASS"}
                if busy & stable & hud:
                    return
        except (host.Unavailable, OSError, subprocess.TimeoutExpired):
            # Один сбой команды не отменяет следующие замеры и проверку оверлея.
            pass
        time.sleep(1)
    if checks["nvidia"]["status"] == checks["mangohud-library"]["status"] == "PASS":
        checks["same-client"] = {"status": "SKIP", "reason": "joint-sample-missing"}


def fim(index):
    gpu.preflight()
    first, _ = gpu.generate(index)
    return {"status": "PASS", "first_ms": round(first, 2), "vram_bytes": gpu.gpu_bytes()}


def wait_release(start):
    # Время загрузки тоже входит в лимит. Берём более раннюю границу из
    # expires_at Ollama и штатных 5 минут, оставляем запас до авто-выгрузки.
    initial = gpu.models("ps")
    if len(initial) != 1 or initial[0].get("name") != gpu.MODEL:
        raise gpu.Busy("model-changed")
    expires = dt.datetime.fromisoformat(initial[0]["expires_at"]).timestamp()
    deadline = min(start + 300, boot() + expires - time.time()) - 15
    active = None
    print("FIM на GPU. Запустите игру с GameMode и MangoHud в ближайшие 4 минуты.", flush=True)
    while boot() < deadline:
        if active is None and gamemode():
            active = boot()
        rows = gpu.models("ps")
        now = boot()
        if now >= deadline:
            break
        if active is not None and now - active > 10:
            raise gpu.ProbeError("release-timeout")
        if not rows:
            if active is None:
                raise gpu.Busy("unloaded-before-gamemode")
            if not gamemode():
                raise gpu.Busy("gamemode-ended")
            return {"status": "PASS", "unloaded_by_s": round(now - start, 2),
                    "after_active_s": round(now - active, 2),
                    "before_expiry_s": round(deadline + 15 - now, 2)}
        if len(rows) != 1 or rows[0].get("name") != gpu.MODEL:
            raise gpu.Busy("model-changed")
        time.sleep(0.5)
    raise gpu.Busy("expiry-too-close")


def game(checks):
    if gamemode():
        raise gpu.Busy("gamemode-already-active")
    start = boot()
    checks["before"] = fim(1)
    if gamemode():
        raise gpu.Busy("gamemode-started-too-early")
    checks["release"] = wait_release(start)
    print("Модель выгружена. Проверьте игру и оверлей, затем выйдите из игры.", flush=True)
    observe_game(checks)
    input("После полного выхода из игры нажмите Enter. ")
    if gamemode():
        raise gpu.Busy("gamemode-still-active")
    checks["after"] = fim(2)


def finished(unit, armed, last_awake):
    # oneshot может быть уже выгружен systemd. Тогда проверяем только события
    # менеджера PID 1 о начале и успешном окончании одной новой задачи.
    fields = "Id,Result,ExecMainCode,ExecMainStatus,ExecMainStartTimestampMonotonic,ExecMainExitTimestampMonotonic"
    row = host.unit_properties("system", fields, [unit])[unit]
    start = int(row.get("ExecMainStartTimestampMonotonic", 0)) / 1e6
    end = int(row.get("ExecMainExitTimestampMonotonic", 0)) / 1e6
    if start >= armed and end >= max(start, last_awake):
        if row.get("Result") != "success" or row.get("ExecMainCode") != "1" or row.get("ExecMainStatus") != "0":
            raise gpu.ProbeError("unit-failed")
        return True
    events = host.run("journalctl", "--system", "-b", "-q", "--no-pager", "-n", "16", "-o", "json",
                      "--output-fields=MESSAGE_ID,JOB_ID", "_PID=1", "UNIT=" + unit, empty_ok=True)
    job = None
    completed = False
    for line in events.splitlines():
        event = json.loads(line)
        stamp = int(event["__MONOTONIC_TIMESTAMP"]) / 1e6
        if stamp < armed:
            continue
        if event.get("MESSAGE_ID") == "7d4958e842da4a758f6c1cdc7b36dcc5":
            job = event.get("JOB_ID")
            # Новый запуск отменяет свидетельство успеха предыдущей задачи.
            completed = False
        if job and event.get("JOB_ID") == job and stamp >= last_awake:
            if event.get("MESSAGE_ID") == "be02cf6855d2428ba40df7e9d022f03d":
                raise gpu.ProbeError("unit-failed")
            if event.get("MESSAGE_ID") == "39f53479d3a045ac8e11786248231fbf":
                completed = True
    return completed


def network():
    records = host.unit_properties("system", "Id,ActiveState,Result", NETWORK)
    # Правила и таблица 7777 остаются и без связи. Нужен также маршрут
    # на поднятом физическом интерфейсе, без отправки пакетов наружу.
    routes = json.loads(host.run("ip", "-j", "-4", "route", "show", "table", "main", "default"))
    uplink = any(row.get("dst") == "default" and row.get("dev", "").startswith(("wl", "en", "eth"))
                 and row.get("type", "unicast") == "unicast" and "linkdown" not in row.get("flags", [])
                 for row in routes)
    active = all(records[name].get("ActiveState") == "active" and records[name].get("Result") == "success"
                 for name in NETWORK)
    return uplink and active and host.routes()[0] == "PASS" and host.dns()[0] == "PASS"


def network_sample():
    start = time.monotonic()
    try:
        ready = network()
    except (host.Unavailable, OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError):
        ready = None
    return start, time.monotonic(), ready


def recovery_result(since, samples, external):
    # Время journald и обе границы каждой пробы — CLOCK_MONOTONIC.
    # Не засчитываем запрос, начатый до окончательного возврата.
    valid = [(a, b, ok) for a, b, ok in samples if since <= a <= since + 30 and b >= a]
    if not valid:
        return {"status": "SKIP", "reason": "probe-outside-window"}
    metrics = {"first_probe_s": round(valid[0][0] - since, 3), "attempts": len(valid)}
    if external and any(ok is False for _, _, ok in valid):
        return {"status": "FAIL", "reason": "wrong-exit", **metrics}
    for _, end, ready in valid:
        if ready and end <= since + 30:
            return {"status": "PASS", "ready_by_s": round(end - since, 3), **metrics}
    if all(ok is None for _, _, ok in valid):
        reason = "external-unavailable" if external else "local-probe-unavailable"
        return {"status": "SKIP", "reason": reason, **metrics}
    return {"status": "FAIL", "reason": "m2-not-confirmed-in-30s", **metrics}


def watch_network(origin, external=None):
    # Журнал может опоздать. Продолжаем измерять, пока основной поток
    # устанавливает начало окна, затем учитываем и накопленные ответы.
    samples = []
    while True:
        if external is None:
            samples.append(network_sample())
        else:
            start = time.monotonic()
            ready = external()
            samples.append((start, time.monotonic(), ready))
        if not origin.done():
            try:
                origin.result(timeout=0.5)
            except TimeoutError:
                continue
        since = origin.result()
        if since is None:
            return {"status": "SKIP", "reason": "sleep-cycle-unconfirmed"}
        result = recovery_result(since, samples, external is not None)
        if result.get("reason") == "wrong-exit" or result["status"] == "PASS":
            return result
        if time.monotonic() >= since + 30:
            return result
        time.sleep(0.5)
        if time.monotonic() >= since + 30:
            return result


def hibernate_cycle(armed, last):
    events = journal_events(armed, HIBERNATE, "_COMM=systemd-sleep",
                            "MESSAGE_ID=" + SLEEP_START, "MESSAGE_ID=" + SLEEP_STOP)
    if len(events) != 2 or [e.get("MESSAGE_ID") for _, e in events] != [SLEEP_START, SLEEP_STOP]:
        return "SKIP", {"reason": "incomplete-sleep-cycle"}
    (start, first), (end, final) = events
    invocation = first.get("_SYSTEMD_INVOCATION_ID")
    if (not invocation or invocation != final.get("_SYSTEMD_INVOCATION_ID")
            or end < last * 1e6 or end <= start):
        return "SKIP", {"reason": "ambiguous-sleep-cycle"}
    if int(final["PRIORITY"]) <= 3:
        return "FAIL", {"reason": "sleep-operation-failed"}
    if final["PRIORITY"] != "6":
        return "SKIP", {"reason": "sleep-result-unconfirmed"}
    return "PASS", {"resume_us": end}


@contextmanager
def recovery(checks, armed, last, external, *, lid_expected=None):
    origin = Future()
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = {"m2-local": pool.submit(watch_network, origin)}
        if external is not None:
            tasks["m2-exit"] = pool.submit(watch_network, origin, external)
        try:
            unit = HIBERNATE if lid_expected is None else COMBINED
            wait_units(checks, armed, last, (unit,), timeout_from=time.monotonic())
            if lid_expected is None:
                label = "hibernate-cycle"
                host.probe(checks, label, hibernate_cycle, armed, last)
            else:
                label = "lid-cycle"
                host.probe(checks, label, lid_cycle, armed, last, lid_expected)
            cycle = checks[label]
            resumed = cycle["resume_us"] / 1e6 if cycle["status"] == "PASS" else None
            origin.set_result(resumed)
            yield resumed
        finally:
            if not origin.done():
                origin.set_result(None)
            for label, task in tasks.items():
                checks[label] = task.result()


def observe_sleep(checks, prompt):
    if not network():
        raise gpu.Busy("m2-baseline")
    armed = time.monotonic()
    delta = boot() - armed
    last = armed
    print(prompt, "Жду начала сна до 10 минут.", flush=True)
    while time.monotonic() - armed < 600:
        time.sleep(0.2)
        current = boot()
        now = time.monotonic()
        gap = current - now - delta
        if gap >= 1:
            break
        last = now
    else:
        raise gpu.Busy("sleep-not-observed")
    checks["sleep-gap"] = {"status": "PASS", "gap_s": round(gap, 2)}
    return armed, last


def wait_units(checks, armed, last, names, *, timeout_from=None):
    deadline = (last if timeout_from is None else timeout_from) + 90
    for name in names:
        while not finished(name, armed, last):
            if time.monotonic() > deadline:
                raise gpu.Busy("unconfirmed-" + name)
            time.sleep(1)
        checks[name] = {"status": "PASS"}


def resume(checks, external=None):
    armed, last = observe_sleep(checks, "Переведите ноутбук в гибернацию вручную из другого терминала.")
    with recovery(checks, armed, last, external) as resumed:
        if resumed is not None:
            wait_units(checks, armed, resumed, ("nvidia-resume.service", POST))
            gpu.collect("quick", checks)


def journal_events(armed, unit, *filters):
    # journalctl с --grep и -n может возвращать события в обратном порядке.
    # Текст сообщений не запрашиваем, идентификаторы не пишем в отчёт.
    raw = host.run("journalctl", "--system", "-b", "--no-pager", "-q", "-n", "32", "-o", "json",
                   "--output-fields=MESSAGE_ID,PRIORITY,_SYSTEMD_INVOCATION_ID",
                   "_SYSTEMD_UNIT=" + unit, *filters, empty_ok=True)
    events = []
    for line in raw.splitlines():
        event = json.loads(line)
        stamp = int(event["__MONOTONIC_TIMESTAMP"])
        if stamp >= armed * 1e6:
            events.append((stamp, event))
    return sorted(events, key=lambda pair: pair[0])


def lid_cycle(armed, last, expect_hibernate):
    closed = journal_events(armed, "systemd-logind.service", "MESSAGE_ID=" + LID_CLOSED)
    source = "_COMM=systemd-sleep"
    events = journal_events(armed, COMBINED, source, "MESSAGE_ID=" + SLEEP_START, "MESSAGE_ID=" + SLEEP_STOP)
    if not closed or not events or closed[0][0] > events[0][0] or events[-1][0] < last * 1e6:
        return "SKIP", {"reason": "lid-or-sleep-unconfirmed"}
    invocation = events[0][1].get("_SYSTEMD_INVOCATION_ID")
    if not invocation or any(e.get("_SYSTEMD_INVOCATION_ID") != invocation for _, e in events):
        return "SKIP", {"reason": "ambiguous-sleep-cycle"}
    # При неудачной гибернации systemd может снова уснуть и завершить
    # комбинированную службу с кодом 0. Одного Result=success недостаточно.
    match = "_SYSTEMD_INVOCATION_ID=" + invocation
    if (any(e.get("MESSAGE_ID") == SLEEP_STOP and int(e["PRIORITY"]) <= 3 for _, e in events)
            or journal_events(armed, COMBINED, source, match, "--grep=^Couldn't hibernate, will try to suspend again")):
        return "FAIL", {"reason": "sleep-operation-failed"}
    if ([e.get("MESSAGE_ID") for _, e in events] != [SLEEP_START, SLEEP_STOP] * (len(events) // 2)
            or any(e.get("PRIORITY") != "6" for _, e in events[1::2])):
        return "SKIP", {"reason": "incomplete-sleep-cycle"}
    # В systemd 262.2 фактическая операция указана при входе в фазу.
    # На выходе может быть общее название suspend-then-hibernate.
    phases = {}
    for phase in ("suspend", "hibernate"):
        pattern = f"^Performing sleep operation '{phase}'"
        for stamp, _ in journal_events(armed, COMBINED, source, match, "MESSAGE_ID=" + SLEEP_START, "--grep=" + pattern):
            if stamp in phases:
                return "SKIP", {"reason": "ambiguous-sleep-cycle"}
            phases[stamp] = phase
    steps = [phases.get(stamp) for stamp, _ in events[::2]]
    if not all(steps) or steps[0] != "suspend":
        return "SKIP", {"reason": "sleep-phase-unconfirmed"}
    if "hibernate" in steps[:-1]:
        return "FAIL", {"reason": "unexpected-sleep-sequence"}
    hibernated = steps[-1] == "hibernate"
    return host.verdict(hibernated == expect_hibernate, resume_us=events[-1][0], suspends=steps.count("suspend"),
                        hibernated=hibernated, expected_hibernate=expect_hibernate)


def loader_requests(start_us, end_us):
    # DynamicUser + RuntimeDirectoryPreserve скрывают маркер в /run/private.
    # Ищем проверку тегов внутри нового запуска. Поздний GET от самой пробы
    # инференса не учитываем. POST учитываем и при задержке записи в журнал.
    tags = journal_events(start_us / 1e6, OLLAMA, r'--grep=\|\s+200\s+\|.*\|\s+GET\s+"/api/tags"')
    pulls = journal_events(start_us / 1e6, OLLAMA, r'--grep=\|\s+POST\s+"/api/pull"')
    checked = any(stamp <= end_us for stamp, _ in tags)
    if pulls:
        return "WARN", {"reason": "pull-observed", "tags": checked}
    if not checked:
        return "SKIP", {"reason": "tag-check-unconfirmed"}
    return "PASS", {"tags": True, "pull": False}


def loader_after(last):
    # Type=exec: событие успешного старта ещё не означает завершения.
    fields = ("Id,LoadState,ActiveState,Result,ExecMainCode,ExecMainStatus,NRestarts,"
              "ExecMainStartTimestampMonotonic,ExecMainExitTimestampMonotonic")
    while True:
        units = host.unit_properties("system", fields, (OLLAMA, LOADER))
        server, job = units[OLLAMA], units[LOADER]
        api = int(server.get("ExecMainStartTimestampMonotonic", 0))
        start = int(job.get("ExecMainStartTimestampMonotonic", 0))
        end = int(job.get("ExecMainExitTimestampMonotonic", 0))
        if last * 1e6 <= api <= start:
            if job.get("ActiveState") == "failed" or int(job.get("NRestarts", 0)):
                return "FAIL", {"reason": "loader-failed-or-retried"}
            if job.get("ActiveState") == "inactive" and end >= start:
                ok = (server.get("ActiveState") == "active" and server.get("Result") == "success"
                      and job.get("Result") == "success"
                      and job.get("ExecMainCode") == "1" and job.get("ExecMainStatus") == "0"
                      and job.get("NRestarts") == "0")
                return host.verdict(ok, start_us=start, end_us=end, elapsed_ms=round((end - start) / 1000, 2))
        if time.monotonic() - last >= 90:
            return "SKIP", {"reason": "new-loader-exit-unconfirmed"}
        time.sleep(1)


def lid_snapshot(checks, label, embed=False):
    report = host.collect()
    if not embed:
        print(label, host.save(report), flush=True)
    failed = sum(item["status"] == "FAIL" for item in report.values())
    required = ("generation", "sleep/setup", "memory", "display", "system/failed", "user/failed",
                "system/" + OLLAMA, "system/" + LOADER)
    missing = [key for key in required if report.get(key, {}).get("status") != "PASS"]
    checks[label] = {"status": "FAIL" if failed else "SKIP" if missing else "PASS",
                     "failed": failed, "unconfirmed": missing}
    if embed:
        checks[label]["checks"] = report
    return report


def lid(checks, external=None):
    choice = "2"
    if external is None:
        choice = input("Enter — сон на минуту, 2 — дождаться гибернации после 30 минут. Выберите режим: ").strip()
    if choice not in ("", "2"):
        raise gpu.Busy("invalid-lid-mode")
    long_cycle = choice == "2"
    before = lid_snapshot(checks, "before-host", external is not None)
    if checks["before-host"]["status"] != "PASS":
        raise gpu.Busy("see-host-report")
    if before["display"]["monitors"] != 1:
        raise gpu.Busy("disconnect-external-monitor")
    gpu.preflight()
    prompt = ("Дождитесь перехода в гибернацию, затем включите ноутбук." if long_cycle
              else "Откройте крышку через минуту.")
    armed, last = observe_sleep(checks, "Закройте крышку. " + prompt)
    try:
        with recovery(checks, armed, last, external, lid_expected=long_cycle) as resumed:
            if resumed is None:
                return
            wait_units(checks, armed, resumed, ("nvidia-resume.service", POST))
            host.probe(checks, "model-loader", loader_after, resumed)
            if checks["model-loader"]["status"] != "PASS":
                checks["local-models"] = {"status": "SKIP", "reason": "loader-unconfirmed"}
            else:
                loader = checks["model-loader"]
                host.probe(checks, "local-models", loader_requests, loader["start_us"], loader["end_us"])
            try:
                diagnose(checks)
            finally:
                host.probe(checks, "journal-read", gpu_journal)
    finally:
        lid_snapshot(checks, "after-host", external is not None)


def gpu_journal():
    # journalctl фильтрует сообщения сам. В отчёт идут только счётчики
    # за загрузку и время событий, включая предыдущие запуски службы.
    units = ("-u", "ollama.service", "-u", "inference-gpu-ready.service")
    if not host.run("journalctl", "--system", "-b", *units, "-q", "--no-pager",
                    "-n", "1", "-o", "json", "--output-fields=PRIORITY").strip():
        raise host.Unavailable
    counts = host.matches("system", {
        "prepare_warning": "inference-gpu-ready:",
        "cpu": r'inference compute.*(?:library|id)="?cpu\b',
        "cuda": r'inference compute.*library="?cuda\b',
        "discovery_failed": "native GPU discovery failed|cuInit failed|cuDeviceGetCount failed|no compatible GPUs",
        "zero_layers": r"offloaded 0/\d+|layers\.offload=0\b",
        "cuda_error": "CUDA error|failed to initialize CUDA|failed to load.*libcuda|cuda driver.*error",
    }, *units)
    times = {}
    for label, filters in (
        ("prepared", ("_PID=1", "UNIT=inference-gpu-ready.service", "MESSAGE_ID=39f53479d3a045ac8e11786248231fbf")),
        ("ollama", ("_PID=1", "UNIT=ollama.service", "MESSAGE_ID=7d4958e842da4a758f6c1cdc7b36dcc5")),
        ("nvidia", ("-k", "--grep=NVRM: loading")),
        ("uvm", ("-k", "--grep=nvidia[-_]uvm: Loaded")),
    ):
        rows = host.run("journalctl", "--system", "-b", *filters, "-q", "--no-pager",
                        "--case-sensitive=no", "-n", "500", "-o", "json",
                        "--output-fields=PRIORITY", empty_ok=True)
        if rows.strip():
            times[label] = min(int(json.loads(row)["__MONOTONIC_TIMESTAMP"]) for row in rows.splitlines()) // 1000
    return "PASS", {"matches": counts, "first_ms_since_boot": times}


def diagnose(checks):
    # Сначала сама Ollama, чтобы nvidia-smi и проба CUDA не прогрели драйвер.
    # Чужую нагрузку не вытесняем. Если FIM уже в памяти, проверяем её без запроса.
    try:
        if gpu.models("ps"):
            checks["resident"] = {"status": "PASS", "vram_bytes": gpu.gpu_bytes()}
            raise gpu.Busy("model-already-loaded")
        checks["inference"] = fim(0)
    except gpu.Busy as error:
        checks["inference"] = {"status": "SKIP", "reason": str(error)}
        return
    except gpu.ProbeError as error:
        checks["inference"] = {"status": "FAIL", "reason": str(error)}
    try:
        gpu.cuda()
        checks["cuda"] = {"status": "PASS"}
    except gpu.ProbeError as error:
        checks["cuda"] = {"status": "FAIL", "reason": str(error)}


def generation():
    # Только хеши из store, без имён хоста, путей и идентификатора загрузки.
    result = {}
    for label in ("current", "booted"):
        try:
            path = Path("/run", label + "-system").resolve(strict=True)
        except OSError:
            continue
        match = re.fullmatch(r"/nix/store/([a-z0-9]{32})-nixos-system-.+", str(path))
        if match:
            result[label] = match[1]
    return result


def save(path, mode, cycles, initial=None):
    data = {"collected": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "mode": mode, "generation": initial if initial is not None else generation(), "cycles": cycles}
    if mode in ("network", "resume", "lid"):
        data["leaks"] = {"status": "SKIP", "reason": "requires-independent-capture"}
    # Заменяется только наш собственный промежуточный отчёт в каталоге 0700.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf-8") as file:
        json.dump(data, file, indent=2)
        file.write("\n")
    os.replace(file.name, path)


def collect(mode, path, external=None):
    initial = generation()
    cycles = []
    for index in range(3 if mode == "resume" else 1):
        print(f"Проба {index + 1}", flush=True)
        checks = {}
        cycles.append(checks)
        try:
            if external is not None:
                baseline = external()
                if baseline is False:
                    raise gpu.ProbeError("wrong-exit-before-sleep")
                if baseline is None:
                    raise gpu.Busy("external-unavailable-before-sleep")
                checks["exit-before"] = {"status": "PASS"}
            if mode == "resume":
                host.probe(checks, "memory-before", host.memory)
                if checks["memory-before"]["status"] != "PASS":
                    raise gpu.Busy("check-memory-before-sleep")
                # После quick предыдущего цикла наша модель может оставаться
                # в VRAM до штатной выгрузки inference-pre-sleep.
                if index == 0:
                    gpu.preflight()
                elif gpu.models("ps"):
                    gpu.gpu_bytes()
                resume(checks, external)
            elif mode == "graphics":
                graphics(checks)
            elif mode == "lid":
                lid(checks, external)
            elif mode == "diagnose":
                try:
                    diagnose(checks)
                finally:
                    host.probe(checks, "journal-read", gpu_journal)
            else:
                game(checks)
        except gpu.Busy as error:
            checks["stop"] = {"status": "SKIP", "reason": str(error)}
        except gpu.ProbeError as error:
            checks["stop"] = {"status": "FAIL", "reason": str(error)}
        except (EOFError, KeyboardInterrupt):
            checks["stop"] = {"status": "SKIP", "reason": "interrupted"}
        except (host.Unavailable, FileNotFoundError, PermissionError):
            checks["stop"] = {"status": "SKIP", "reason": "unavailable"}
        except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired, http.client.HTTPException):
            checks["stop"] = {"status": "FAIL", "reason": "io-or-format"}
        if initial != generation():
            checks["generation"] = {"status": "SKIP", "reason": "generation-changed"}
        save(path, mode, cycles, initial)
        for label, item in checks.items():
            print(item["status"], label, item.get("reason", item.get("renderer", "")))
        print(path, flush=True)
        states = {item["status"] for item in checks.values()}
        if states != {"PASS"}:
            return 1 if "FAIL" in states else 2
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("diagnose", "graphics", "game", "resume", "lid", "self-test"))
    mode = parser.parse_args().mode
    if mode == "self-test":
        self_test()
        return 0
    if (os.getuid() == 0 or not sys.stdin.isatty() or not sys.stdout.isatty()
            or Path("/proc/1/comm").read_text().strip() != "systemd"):
        parser.error("нужен интерактивный терминал хоста от обычного пользователя")
    os.umask(0o077)
    parent = Path.home() / "g9-probe"
    try:
        parent.mkdir(mode=0o700, exist_ok=True)
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise OSError
        path = Path(tempfile.mkdtemp(prefix="session-R9.12-", dir=parent)) / "report.json"
        return collect(mode, path)
    except OSError:
        parser.error("нельзя безопасно записать отчёт в ~/g9-probe/")


def lid_self_test():
    from unittest.mock import patch

    def event(stamp, code, invocation="private", priority=6):
        return json.dumps({"__MONOTONIC_TIMESTAMP": str(stamp * 1_000_000), "MESSAGE_ID": code,
                           "_SYSTEMD_INVOCATION_ID": invocation, "PRIORITY": str(priority)})

    close = event(11, LID_CLOSED)
    slept = event(13, SLEEP_STOP)
    restored = event(15, SLEEP_STOP)
    short = event(12, SLEEP_START) + "\n" + slept
    long = short + "\n" + event(14, SLEEP_START) + "\n" + restored

    def cycle(rows, lid_event=close, suspend=event(12, SLEEP_START), hibernate="", fallback="", expect=False):
        with patch.object(host, "run", side_effect=[lid_event, rows, fallback, suspend, hibernate]) as journal:
            result = lid_cycle(10, 11, expect)
        if journal.call_count == 5:
            for call, phase in zip(journal.call_args_list[-2:], ("suspend", "hibernate")):
                assert "MESSAGE_ID=" + SLEEP_START in call.args
                assert f"--grep=^Performing sleep operation '{phase}'" in call.args
        assert "private" not in json.dumps(result)
        return result

    assert cycle(short) == ("PASS", {"resume_us": 13000000, "suspends": 1, "hibernated": False,
                                     "expected_hibernate": False})
    assert cycle(short, expect=True)[0] == "FAIL"
    assert cycle(long, hibernate=event(14, SLEEP_START), expect=True) == (
        "PASS", {"resume_us": 15000000, "suspends": 1, "hibernated": True, "expected_hibernate": True})
    assert cycle(long, hibernate=event(12, SLEEP_START))[0] == "SKIP"
    assert cycle(short, lid_event=event(9, LID_CLOSED))[0] == "SKIP"
    assert cycle(short, lid_event=event(14, LID_CLOSED))[0] == "SKIP"
    assert cycle(short, suspend="")[0] == "SKIP"
    assert cycle(short + "\n" + event(14, SLEEP_START))[0] == "SKIP"
    assert cycle(long.replace(restored, event(15, SLEEP_STOP, "other")))[0] == "SKIP"
    assert cycle(long.replace(restored, event(15, SLEEP_STOP, priority=3)))[0] == "FAIL"
    assert cycle(short, fallback=event(14, ""))[0] == "FAIL"
    assert cycle(long + "\n" + event(16, SLEEP_START) + "\n" + event(17, SLEEP_STOP),
                 suspend=event(16, SLEEP_START) + "\n" + event(12, SLEEP_START),
                 hibernate=event(14, SLEEP_START))[0] == "FAIL"

    server = {"ActiveState": "active", "Result": "success", "ExecMainStartTimestampMonotonic": "12000000"}
    job = {"ActiveState": "inactive", "ExecMainStartTimestampMonotonic": "13000000",
           "ExecMainExitTimestampMonotonic": "14000000", "ExecMainCode": "1",
           "ExecMainStatus": "0", "Result": "success", "NRestarts": "0"}
    with patch.object(host, "unit_properties") as props, patch.object(time, "monotonic", return_value=200):
        props.return_value = {OLLAMA: server, LOADER: job}
        assert loader_after(11)[0] == "PASS" and loader_after(13)[0] == "SKIP"
        for change, expected in (({"ActiveState": "active"}, "SKIP"), ({"ExecMainStatus": "1"}, "FAIL"),
                                 ({"NRestarts": "1"}, "FAIL"), ({"ExecMainStartTimestampMonotonic": "0"}, "SKIP")):
            props.return_value = {OLLAMA: server, LOADER: {**job, **change}}
            assert loader_after(11)[0] == expected

    # Старые обращения к реестру не мешают, а поздняя проверка тегов
    # от самой диагностики не подтверждает работу загрузчика.
    for tags, pulls, expected in ((13, 9, "PASS"), (13, 14, "WARN"), (13, 15, "WARN"),
                                  (12, 9, "SKIP"), (15, 9, "SKIP")):
        with patch.object(host, "run", side_effect=[event(tags, ""), event(pulls, "")]) as query:
            assert loader_requests(13000000, 14000000)[0] == expected
            assert all("_SYSTEMD_UNIT=ollama.service" in call.args for call in query.call_args_list)

    delayed = cycle(long.replace(restored, event(47, SLEEP_STOP)), hibernate=event(14, SLEEP_START), expect=True)
    incomplete = cycle(long.replace(restored, ""), hibernate=event(14, SLEEP_START), expect=True)
    report: dict[str, dict] = {key: {"status": "PASS"} for key in (
        "generation", "sleep/setup", "memory", "system/failed", "user/failed", "system/" + OLLAMA, "system/" + LOADER)}
    report["display"] = {"status": "PASS", "monitors": 1}
    with patch.object(host, "collect", return_value=report), patch.object(host, "save") as snapshot, \
            patch.object(gpu, "preflight"), patch(__name__ + ".loader_requests", return_value=("PASS", {})) as api, \
            patch(__name__ + ".observe_sleep", return_value=(10, 11)) as observe, \
            patch(__name__ + ".network_sample", return_value=(14, 14.1, True)) as sample, \
            patch(__name__ + ".wait_units") as units, patch(__name__ + ".lid_cycle", return_value=cycle(short)) as phases, \
            patch(__name__ + ".loader_after", return_value=("PASS", {"start_us": 13, "end_us": 14})) as loader, \
            patch(__name__ + ".diagnose") as probe, patch("builtins.input", return_value="") as choice, \
            patch(__name__ + ".gpu_journal", return_value=("PASS", {})), \
            patch(__name__ + ".save") as save_session, patch("builtins.print"):
        assert collect("lid", None) == 0 and snapshot.call_count == 2 and probe.call_count == 1
        assert save_session.call_args.args[2][0]["m2-local"]["ready_by_s"] == 1.1
        loader.assert_called_once_with(13)
        api.assert_called_once_with(13, 14)
        units.side_effect = gpu.ProbeError("unit-failed")
        assert collect("lid", None) == 1 and snapshot.call_count == 4 and probe.call_count == 1
        report["display"]["monitors"] = 2
        assert collect("lid", None) == 2 and snapshot.call_count == 5 and observe.call_count == 2
        report["display"]["monitors"] = 1
        units.side_effect = None
        loader.return_value = ("SKIP", {})
        assert collect("lid", None) == 2
        assert save_session.call_args.args[2][0]["local-models"]["status"] == "SKIP"
        api.assert_called_once()
        # Подготовка гибернации заняла свыше 30 с. Первую пробу сохраняем,
        # даже если журнал был прочитан уже после истечения срока.
        choice.return_value = "2"
        phases.return_value = delayed
        sample.return_value = (49, 50, True)
        loader.return_value = ("PASS", {"start_us": 51000000, "end_us": 52000000})
        with patch.object(time, "monotonic", return_value=80):
            assert collect("lid", None) == 0
        assert save_session.call_args.args[2][0]["m2-local"] == {
            "status": "PASS", "first_probe_s": 2, "ready_by_s": 3, "attempts": 1}
        assert units.call_args.args[2] == 47
        loader.assert_called_with(47)
        phases.return_value = incomplete
        assert collect("lid", None) == 2
        assert save_session.call_args.args[2][0]["m2-local"]["reason"] == "sleep-cycle-unconfirmed"
        report["display"]["status"] = "SKIP"
        checks = {}
        lid_snapshot(checks, "after-host")
        assert checks["after-host"]["status"] == "SKIP"
        observe.reset_mock()
        report["display"]["status"] = "PASS"
        report["other"] = {"status": "FAIL"}
        assert collect("lid", None) == 1
        del report["other"], report["display"]
        assert collect("lid", None) == 2
        assert "display" in save_session.call_args.args[2][0]["before-host"]["unconfirmed"]
        observe.assert_not_called()


def self_test():
    from threading import Barrier
    from unittest.mock import patch

    lid_self_test()

    def rejected(reason, fn, *args):
        try:
            fn(*args)
        except gpu.ProbeError as error:
            assert str(error) == reason
        else:
            raise AssertionError(reason)

    def playback(name, code=0):
        log = f"[vo/gpu/wayland] GL_RENDERER='{name}'\nVO: [gpu] 320x180 yuv420p\nExiting... (End of file)\n"
        return subprocess.CompletedProcess([], code, log)

    with patch.object(subprocess, "run") as mpv:
        mpv.return_value = playback("Mesa Intel(R) UHD Graphics")
        assert renderer(False) == ("PASS", {"renderer": "intel"})
        normal = mpv.call_args.args[0]
        assert Path(normal[0]).name == "mpv"
        assert renderer(True)[0] == "FAIL" and mpv.call_args.args[0] == ["nvidia-offload", *normal]
        mpv.return_value = playback("NVIDIA GeForce GTX 1650/PCIe/SSE2")
        assert renderer(True) == ("PASS", {"renderer": "nvidia"}) and renderer(False)[0] == "FAIL"
        mpv.return_value = playback("llvmpipe (LLVM)")
        assert renderer(False) == ("FAIL", {"renderer": "software"})
        mpv.return_value = playback("unknown")
        assert renderer(True)[0] == "SKIP"
        mpv.return_value = playback("NVIDIA", 2)
        assert renderer(True)[0] == "FAIL"
        mpv.return_value = playback("NVIDIA")
        mpv.return_value.stdout += playback("Intel").stdout
        assert renderer(True)[0] == "SKIP"
    report = {"gpu": {"status": "PASS", "runtime": "suspended"}}
    with patch.object(host, "collect", return_value=report), patch.object(host, "save") as save_host, \
            patch.object(gpu, "models", return_value=[]), patch("builtins.print"), \
            patch.object(subprocess, "run", side_effect=[playback("Intel"), playback("NVIDIA")]) as mpv:
        checks = {}
        graphics(checks)
        save_host.assert_called_once_with(report)
        assert set(checks) == {"idle", "models-empty", "default", "offload"}
        assert all(item["status"] == "PASS" for item in checks.values())
        with patch.object(gpu, "models", return_value=[{}]):
            rejected("model-already-loaded", graphics, {})
        assert mpv.call_count == 2
    with patch.object(host, "run", side_effect=["gamemode is inactive\n", "gamemode is active\n"]):
        assert not gamemode() and gamemode()
    games = '{"type":"a(io)","data":[[[123,"/com/feralinteractive/GameMode/Games/123"]]]}'
    with patch.object(host, "run", side_effect=[games, '{"type":"a(io)","data":[[]]}']) as run:
        assert gamemode_pids() == {123} and not gamemode_pids()
        assert run.call_count == 2
    fallback = "  PID PPID USER NI PSR COMMAND\n 234 1 private 0 2 private"
    for failure in (host.Unavailable(), "{}", games.replace("Games/123", "Games/234")):
        with patch.object(host, "run", side_effect=[failure, fallback]) as run:
            assert gamemode_pids() == {234}
            run.assert_called_with("gamemodelist")
    sample = "0 123 G 3 1 - private"
    assert graphics_clients(sample + "\n0 234 M+C+G 100 -") == ({123, 234}, {123, 234})
    assert graphics_clients("0 1 C 10 -\n0 2 G - -\n0 3 C+G 0 -\n0 4 G 101 -") == ({2, 3}, set())

    def observe(samples, after=None):
        clients = {123: 1, 234: 2}
        checks = {}
        with patch(__name__ + ".gamemode", return_value=True), \
                patch(__name__ + ".game_clients", side_effect=[clients, after or clients] * len(samples)), \
                patch(__name__ + ".has_mangohud", side_effect=lambda pid: pid == 123), \
                patch.object(host, "run", side_effect=samples), patch.object(time, "sleep"), \
                patch.object(time, "monotonic", side_effect=[0, *range(len(samples)), 90]):
            observe_game(checks)
        assert checks["mangohud-library"]["status"] == "PASS"
        assert "123" not in json.dumps(checks) and "private" not in json.dumps(checks)
        return checks

    assert observe([host.Unavailable()])["nvidia-context"]["reason"] == "pmon-unavailable"
    checks = observe(["0 123 G - -"])
    assert checks["nvidia-context"]["status"] == "PASS" and checks["nvidia"]["status"] == "SKIP"
    assert observe([sample], {123: 3})["nvidia"]["status"] == "SKIP"
    assert observe(["0 234 G 7 -"])["same-client"]["status"] == "SKIP"
    assert all(item["status"] == "PASS" for item in observe([host.Unavailable(), sample]).values())
    target = {"name": gpu.MODEL, "expires_at": "1970-01-01T00:05:00Z"}
    for active, now, reason in ((True, 5, ""), (True, 285, "expiry-too-close"),
                                (False, 5, "unloaded-before-gamemode"), (True, 16, "release-timeout")):
        with patch.object(gpu, "models", side_effect=[[target], []]), patch("builtins.print"), \
                patch(__name__ + ".gamemode", return_value=active), patch.object(time, "time", return_value=0), \
                patch(__name__ + ".boot", side_effect=[0, 4, 5, now] if active else [0, 4, now]):
            if reason:
                rejected(reason, wait_release, 0)
            else:
                assert wait_release(0)["before_expiry_s"] == 295
    row = {"ExecMainStartTimestampMonotonic": "11000000", "ExecMainExitTimestampMonotonic": "13000000",
           "ExecMainCode": "1", "ExecMainStatus": "0", "Result": "success"}
    with patch.object(host, "unit_properties", return_value={HIBERNATE: row}), \
            patch.object(host, "run", return_value="") as journal:
        assert finished(HIBERNATE, 10, 12)
        assert not finished(HIBERNATE, 12, 12) and not finished(HIBERNATE, 10, 14)
        row["Result"] = "exit-code"
        rejected("unit-failed", finished, HIBERNATE, 10, 12)
        row.clear()
        start = '{"__MONOTONIC_TIMESTAMP":"11000000","JOB_ID":"1","MESSAGE_ID":"7d4958e842da4a758f6c1cdc7b36dcc5"}'
        end = '{"__MONOTONIC_TIMESTAMP":"13000000","JOB_ID":"1","MESSAGE_ID":"39f53479d3a045ac8e11786248231fbf"}'
        journal.return_value = start + "\n" + end
        assert finished(HIBERNATE, 10, 12)
        journal.return_value = start + "\n" + end.replace('"1"', '"2"')
        assert not finished(HIBERNATE, 10, 12)
        failed = end.replace("39f53479d3a045ac8e11786248231fbf", "be02cf6855d2428ba40df7e9d022f03d")
        journal.return_value = start + "\n" + failed
        rejected("unit-failed", finished, HIBERNATE, 10, 12)
        assert not finished(HIBERNATE, 12, 12)
        journal.return_value = start + "\n" + failed.replace('"1"', '"2"')
        assert not finished(HIBERNATE, 10, 12)
        second = start.replace('"1"', '"2"').replace("11000000", "14000000")
        journal.return_value = "\n".join([start, end, second])
        assert not finished(HIBERNATE, 10, 12)
        journal.return_value += "\n" + failed.replace('"1"', '"2"').replace("13000000", "15000000")
        rejected("unit-failed", finished, HIBERNATE, 10, 12)
    units = {name: {"ActiveState": "active", "Result": "success"} for name in NETWORK}
    with patch.object(host, "unit_properties", return_value=units), patch.object(host, "run") as ip, \
            patch.object(host, "routes", return_value=("PASS", {})), patch.object(host, "dns", return_value=("PASS", {})):
        ip.return_value = '[{"dst":"default","dev":"wlan0","flags":["linkdown"]}]'
        assert not network()
        ip.return_value = '[{"dst":"default","dev":"tunnel0"}]'
        assert not network()
        ip.return_value = '[{"dst":"default","dev":"enp4s0"}]'
        assert network()
    assert recovery_result(10, [(10, 40, True)], False)["ready_by_s"] == 30
    assert recovery_result(10, [(10, 40.001, True)], False)["status"] == "FAIL"
    assert recovery_result(10, [(9, 11, True), (12, 14, True)], False)["ready_by_s"] == 4
    assert recovery_result(10, [(41, 42, True)], False)["status"] == "SKIP"
    assert recovery_result(10, [(11, 12, None), (13, 14, True)], True) == {
        "status": "PASS", "first_probe_s": 1, "ready_by_s": 4, "attempts": 2}
    assert recovery_result(10, [(11, 12, False)], False)["reason"] == "m2-not-confirmed-in-30s"
    assert recovery_result(10, [(11, 12, None)], True)["status"] == "SKIP"
    assert recovery_result(10, [(11, 12, False), (13, 15, True)], True)["reason"] == "wrong-exit"
    assert recovery_result(10, [(11, 12, True), (13, 15, False)], True)["status"] == "FAIL"
    # Обе пробы должны начаться до ожидания служб и работать параллельно с GPU.
    barrier = Barrier(3, timeout=5)

    def concurrent_probe():
        barrier.wait()
        barrier.wait()
        return True

    def wait_for_probes(_checks, _armed, _last, names, **kwargs):
        if names == (HIBERNATE,):
            barrier.wait()

    with patch(__name__ + ".network", side_effect=concurrent_probe), \
            patch(__name__ + ".observe_sleep", return_value=(1, 2)), \
            patch(__name__ + ".wait_units", side_effect=wait_for_probes), \
            patch(__name__ + ".hibernate_cycle", return_value=("PASS", {"resume_us": 47000000})), \
            patch.object(time, "monotonic", return_value=49), \
            patch.object(gpu, "collect", side_effect=lambda mode, checks: barrier.wait()):
        measurements = {}
        resume(measurements, concurrent_probe)
        assert all(measurements[key]["ready_by_s"] == 2 for key in ("m2-local", "m2-exit"))
    start_event = {"MESSAGE_ID": SLEEP_START, "_SYSTEMD_INVOCATION_ID": "one"}
    end_event = {**start_event, "MESSAGE_ID": SLEEP_STOP, "PRIORITY": "6"}
    with patch(__name__ + ".journal_events") as events:
        events.return_value = [(11000000, start_event), (47000000, end_event)]
        assert hibernate_cycle(10, 12) == ("PASS", {"resume_us": 47000000})
        assert hibernate_cycle(10, 48)[0] == "SKIP"
        end_event["PRIORITY"] = "3"
        assert hibernate_cycle(10, 12)[0] == "FAIL"
        end_event["_SYSTEMD_INVOCATION_ID"] = "other"
        assert hibernate_cycle(10, 12)[0] == "SKIP"
        events.return_value = []
        assert hibernate_cycle(10, 12)[0] == "SKIP"
    with patch(__name__ + ".resume") as cycle, patch.object(gpu, "preflight"), \
            patch.object(gpu, "models", return_value=[target]), patch.object(gpu, "gpu_bytes"), \
            patch.object(host, "memory", return_value=("PASS", {})) as memory, \
            patch(__name__ + ".save") as write, patch("builtins.print"):
        cycle.side_effect = lambda data, external: data.update({"quick": {"status": "PASS"}})
        assert collect("resume", None) == 0 and write.call_count == cycle.call_count == 3
        cycle.side_effect = gpu.ProbeError("unit-failed")
        assert collect("resume", None) == 1 and write.call_count == cycle.call_count == 4
        cycle.reset_mock()
        memory.return_value = ("FAIL", {"reason": "no-swap"})
        assert collect("resume", None) == 1 and not cycle.called
        memory.side_effect = [("PASS", {}), ("WARN", {"reason": "low-swap"})]
        cycle.side_effect = lambda data, external: data.update({"quick": {"status": "PASS"}})
        assert collect("resume", None) == 2 and cycle.call_count == 1
        assert write.call_args.args[2][1]["memory-before"]["reason"] == "low-swap"
    event = '{"__MONOTONIC_TIMESTAMP":"19005","PRIORITY":"6"}'
    with patch.object(host, "run", side_effect=[event, "", event + "\n" + event.replace("19005", "12004"), "", event]), \
            patch.object(host, "matches", return_value={"cpu": 1}):
        assert gpu_journal() == ("PASS", {"matches": {"cpu": 1}, "first_ms_since_boot": {"ollama": 12, "uvm": 19}})
    with patch.object(host, "run", return_value=""):
        checks = {}
        host.probe(checks, "journal-read", gpu_journal)
        assert checks["journal-read"]["status"] == "SKIP"
    with patch.object(gpu, "models") as models, patch.object(gpu, "cuda") as cuda, \
            patch.object(gpu, "generate") as generate, patch.object(gpu, "gpu_bytes") as vram:
        checks = {}
        models.return_value = [target]
        vram.side_effect = gpu.ProbeError("not-fully-on-gpu")
        diagnose(checks)
        assert checks["inference"]["status"] == "FAIL" and checks["cuda"]["status"] == "PASS"
        generate.assert_not_called()
        vram.side_effect = gpu.Busy("model-changed")
        checks = {}
        diagnose(checks)
        assert checks["inference"]["status"] == "SKIP" and cuda.call_count == 1
        generate.assert_not_called()
    print("check-session self-test OK")


if __name__ == "__main__":
    raise SystemExit(main())
