# R9.12. Проверка A7 и AI-A2/A3 на sgms-laptop для «just check-gpu [quick|self-test]».
"""Проверка CUDA и локального FIM. Режим live дополнительно измеряет p95 и ждёт простоя."""
import argparse
import datetime as dt
import http.client
import json
import math
import os
import re
import stat
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POWER = Path("/sys/bus/pci/devices/0000:01:00.0/power")
MODEL = "qwen2.5-coder:1.5b-base"
SAMPLES = 20


class ProbeError(Exception):
    """Только фиксированные коды. Ответы сервера и вывод команд в отчёт не попадают."""


class Busy(ProbeError):
    """Проба не может установить результат при конкурирующей нагрузке."""


def decode(raw):
    value = json.loads(raw)
    if not isinstance(value, dict) or "error" in value:
        raise ProbeError("api-error")
    return value


def models(endpoint):
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=5)
    try:
        conn.request("GET", "/api/" + endpoint)
        response = conn.getresponse()
        if response.status != 200:
            raise ProbeError("api-status")
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ProbeError("oversized-model-list")
        rows = decode(raw).get("models")
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ProbeError("invalid-model-list")
        return rows
    finally:
        conn.close()


def preflight():
    if not any(row.get("name") == MODEL and not row.get("remote_host") and not row.get("remote_model")
               for row in models("tags")):
        raise ProbeError("local-model-missing")
    if models("ps"):
        raise Busy("model-already-loaded")


def check_cuda_result(result):
    if result.returncode == 100:  # Обёртка nvcc. Сам пример возвращает коды 0…6.
        raise ProbeError("cuda-build")
    if result.returncode == 6 or (result.returncode == 0 and result.stdout.strip() != b"ok"):
        raise ProbeError("cuda-result")
    if result.returncode:
        # У nix develop и check.cu могут совпасть коды выхода. Берём только
        # числовые поля метки примера, сверяем этап с кодом выхода.
        stages = {1: "device", 2: "alloc", 3: "launch", 4: "copy", 5: "free"}
        marker = re.search(rb"^check\.cu: ([1-5]) ([0-9]{1,5}) ", result.stderr, re.MULTILINE)
        if marker and int(marker[1]) == result.returncode:
            raise ProbeError(f"cuda-{stages[result.returncode]}-{int(marker[2])}")
        raise ProbeError("cuda-exec")


def cuda():
    # Не сохраняем вывод -L с UUID. Реальную работу проверяет вычисление на GPU.
    driver = subprocess.run(["nvidia-smi", "-L"], capture_output=True, timeout=15, check=False)
    if driver.returncode or b"GPU 0:" not in driver.stdout:
        raise ProbeError("driver")
    with tempfile.TemporaryDirectory(prefix="check-gpu-") as work:
        result = subprocess.run(
            ["nix", "develop", "--offline", "--no-update-lock-file", "--no-write-lock-file",
             "./templates/ml-cuda", "--command", "bash", "-c",
             'nvcc -arch=sm_75 "$1" -o "$2" >&2 || exit 100\nexec "$2"',
             "check-gpu", "templates/ml-cuda/check.cu", str(Path(work) / "check")],
            cwd=ROOT, timeout=180, capture_output=True, check=False,
        )
    check_cuda_result(result)


def read_stream(response, started):
    first = None
    for _ in range(128):
        raw = response.readline(65537)
        if not raw or len(raw) > 65536:
            break
        item = decode(raw)
        if item.get("model") != MODEL or not isinstance(item.get("response"), str):
            raise ProbeError("invalid-chunk")
        if first is None and item["response"]:
            first = (time.perf_counter_ns() - started) / 1e6
        if item.get("done") is True:
            tokens, duration = item.get("eval_count"), item.get("eval_duration")
            if item.get("done_reason") not in ("stop", "length"):
                raise ProbeError("unexpected-stop")
            if first is None or type(tokens) is not int or type(duration) is not int:
                raise ProbeError("invalid-generation")
            if tokens <= 0 or duration <= 0:
                raise ProbeError("invalid-generation")
            return first, tokens * 1e9 / duration
    raise ProbeError("incomplete-stream")


def generate(index):
    # Разные префиксы, фиксированный suffix. Таймаут выгрузки задаёт сама служба.
    payload = json.dumps({"model": MODEL, "prompt": f"def add_{index}(a, b):", "suffix": "\n",
                          "stream": True, "options": {"num_predict": 32}})
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=90)
    try:
        started = time.perf_counter_ns()
        conn.request("POST", "/api/generate", payload, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ProbeError("generate-status")
        return read_stream(response, started)
    finally:
        conn.close()


def gpu_bytes():
    rows = models("ps")
    if not rows:
        raise ProbeError("model-not-resident")
    if len(rows) != 1 or rows[0].get("name") != MODEL:
        raise Busy("model-changed")
    size, vram = rows[0].get("size"), rows[0].get("size_vram")
    if type(size) is not int or type(vram) is not int or size <= 0 or vram != size:
        raise ProbeError("not-fully-on-gpu")
    return size


def benchmark():
    samples = []
    for index in range(1, SAMPLES + 1):
        gpu_bytes()
        samples.append(generate(index))
    latency, speed = zip(*samples)
    # Метод ближайшего ранга, 19-й из 20. Холодный запрос в серию не входит.
    return {"samples": SAMPLES, "median_ms": round(statistics.median(latency), 2),
            "p95_ms": round(sorted(latency)[math.ceil(0.95 * SAMPLES) - 1], 2),
            "tokens_s": round(statistics.median(speed), 2)}


def wait_idle():
    # nvidia-smi здесь сам разбудит GPU. Наблюдаем только API и sysfs.
    start = time.monotonic()
    gpu_bytes()  # После последнего прогретого запроса модель ещё целиком на GPU.
    unloaded = None
    while True:
        rows = models("ps")
        elapsed = time.monotonic() - start
        if elapsed > 360:
            raise Busy("model-still-loaded" if rows else "idle-timeout")
        if not rows:
            if unloaded is None:
                unloaded = round(elapsed, 1)
                if elapsed < 300:  # У хоста keepAlive=5m. Досрочная выгрузка не доказывает AI-A3.
                    raise Busy("early-unload")
            if (POWER / "runtime_status").read_text().strip() == "suspended":
                return {"unloaded_s": unloaded, "suspended_s": round(elapsed, 1)}
        elif unloaded is not None or len(rows) != 1 or rows[0].get("name") != MODEL:
            raise Busy("model-changed")
        if elapsed >= 360:
            raise Busy("model-still-loaded" if rows else "gpu-still-active")
        time.sleep(min(5, 360 - elapsed))


def collect(mode, checks):
    stage = "preflight"
    try:
        preflight()
        stage = "cuda"
        cuda()
        checks[stage] = {"status": "PASS"}
        # При компиляции могла начаться другая сессия. Не вытесняем её и не вызываем pull.
        stage = "inference"
        preflight()
        first, _ = generate(0)
        checks[stage] = {"status": "PASS", "first_ms": round(first, 2), "vram_bytes": gpu_bytes()}
        if mode == "live":
            stage = "fim"
            checks[stage] = {"status": "PASS", **benchmark()}
            print("CUDA и FIM проверены. Жду выгрузки модели и сна GPU до 6 минут.", flush=True)
            stage = "idle"
            checks[stage] = {"status": "PASS", **wait_idle()}
    except Busy as error:
        checks[stage] = {"status": "SKIP" if stage in ("preflight", "inference") else "WARN",
                         "reason": str(error)}
    except ProbeError as error:
        checks[stage] = {"status": "FAIL", "reason": str(error)}
    except (TimeoutError, subprocess.TimeoutExpired):
        checks[stage] = {"status": "FAIL", "reason": "timeout"}
    except (OSError, ValueError, http.client.HTTPException):
        checks[stage] = {"status": "FAIL", "reason": "io-or-format"}
    except KeyboardInterrupt:
        checks[stage] = {"status": "SKIP", "reason": "interrupted"}


def save(mode, checks):
    parent = Path.home() / "g9-probe"
    parent.mkdir(mode=0o700, exist_ok=True)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise OSError("unsafe directory")
    # Не попадает в выборку R9.12-*/report.json для сравнений обычного check-host.
    path = Path(tempfile.mkdtemp(prefix="gpu-R9.12-", dir=parent)) / "report.json"
    with path.open("x", encoding="utf-8") as file:
        json.dump({"collected": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
                   "mode": mode, "checks": checks}, file, indent=2)
        file.write("\n")
    return path


def self_test():
    import io
    from unittest.mock import patch

    def rejected(expected, fn, *args):
        try:
            fn(*args)
        except ProbeError as error:
            assert str(error) == expected
        else:
            raise AssertionError(expected)

    check_cuda_result(subprocess.CompletedProcess([], 0, b"ok\n", b""))
    for code, stderr, reason in (
        (100, b"private", "cuda-build"),
        (1, b"private\ncheck.cu: 1 35 (cudaErrorInsufficientDriver)\n", "cuda-device-35"),
        (1, b"check.cu: 1 100 (cudaErrorNoDevice)\n", "cuda-device-100"),
        (2, b"check.cu: 2 2 (private)\n", "cuda-alloc-2"),
        (1, b"check.cu: 2 2 (private)\n", "cuda-exec"),
        (1, b"private", "cuda-exec"),
        (6, b"", "cuda-result"),
        (0, b"", "cuda-result"),
    ):
        rejected(reason, check_cuda_result, subprocess.CompletedProcess([], code, b"", stderr))

    target = {"name": MODEL, "size": 42, "size_vram": 42}
    for rows, reason in (([], "model-not-resident"), ([{"name": "private"}], "model-changed"),
                         ([target, target], "model-changed"), ([dict(target, size_vram=0)], "not-fully-on-gpu"),
                         ([dict(target, size_vram=41)], "not-fully-on-gpu"),
                         ([dict(target, size=0, size_vram=0)], "not-fully-on-gpu")):
        with patch(__name__ + ".models", return_value=rows):
            rejected(reason, gpu_bytes)

    def chunk(content, **extra):
        return (json.dumps({"model": MODEL, "response": content, **extra}) + "\n").encode()

    text = chunk("private")
    end = chunk("", done=True, done_reason="length", eval_count=8, eval_duration=100_000_000)
    cancelled = chunk("", done=True, done_reason="cancelled", eval_count=1, eval_duration=100)
    rejected("incomplete-stream", read_stream, io.BytesIO(text), 0)
    rejected("invalid-generation", read_stream, io.BytesIO(end), 0)
    for count, duration in ((None, 1), (True, 1), (1, None), (1, 0), (-1, 1)):
        invalid = chunk("", done=True, done_reason="stop", eval_count=count, eval_duration=duration)
        rejected("invalid-generation", read_stream, io.BytesIO(text + invalid), 0)
    rejected("unexpected-stop", read_stream, io.BytesIO(text + cancelled), 0)
    rejected("api-error", read_stream, io.BytesIO(b'{"error":"private"}\n'), 0)
    with patch.object(http.client, "HTTPConnection") as connection, \
            patch.object(time, "perf_counter_ns", side_effect=[0, 3_000_000]):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.readline.side_effect = io.BytesIO(chunk("") + text + end).readline
        assert generate(0) == (3, 80)
        connection.assert_called_once_with("127.0.0.1", 11434, timeout=90)
        method, url, body, _ = connection.return_value.request.call_args.args
        assert (method, url) == ("POST", "/api/generate") and "keep_alive" not in json.loads(body)
        response.status = 302
        rejected("api-status", models, "ps")

    for replies, reason in (([[target], [target]], "model-already-loaded"), ([[]], "local-model-missing"),
                            ([[dict(target, remote_host="private")]], "local-model-missing"),
                            ([[target], [], [target], [target]], "model-already-loaded")):
        with patch(__name__ + ".models", side_effect=replies), patch(__name__ + ".cuda"), \
                patch(__name__ + ".generate") as request:
            result = {}
            collect("quick", result)
            request.assert_not_called()
            assert list(result.values())[-1]["reason"] == reason
            assert "private" not in json.dumps(result)

    with patch(__name__ + ".models", side_effect=[[target], [target], []]), \
            patch.object(time, "monotonic", side_effect=[0, 5, 300]), patch.object(time, "sleep"), \
            patch.object(Path, "read_text", return_value="suspended\n"):
        assert wait_idle() == {"unloaded_s": 300, "suspended_s": 300}
    for elapsed, reason in ((295, "early-unload"), (361, "idle-timeout")):
        with patch(__name__ + ".models", side_effect=[[target], []]), \
                patch.object(time, "monotonic", side_effect=[0, elapsed]):
            rejected(reason, wait_idle)
    with patch(__name__ + ".models", return_value=[target]), \
            patch.object(time, "monotonic", side_effect=[0, 360]):
        rejected("model-still-loaded", wait_idle)
    with patch(__name__ + ".preflight"), patch(__name__ + ".cuda"), \
            patch(__name__ + ".models", return_value=[target]), \
            patch(__name__ + ".generate", side_effect=lambda i: (i or 999, 80)) as request, \
            patch(__name__ + ".wait_idle", return_value={}) as idle, patch("builtins.print"):
        result = {}
        collect("quick", result)
        assert list(result) == ["cuda", "inference"] and request.call_count == 1
        idle.assert_not_called()
        result = {}
        collect("live", result)
        assert result["inference"]["first_ms"] == 999 and result["inference"]["vram_bytes"] == 42
        assert result["fim"] == {"status": "PASS", "samples": 20, "median_ms": 10.5, "p95_ms": 19,
                                 "tokens_s": 80}
        assert result["idle"]["status"] == "PASS"
    print("check-gpu self-test OK")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("live", "quick", "self-test"), nargs="?", default="live")
    mode = parser.parse_args().mode
    if mode == "self-test":
        self_test()
        return 0
    if os.getuid() == 0 or Path("/proc/1/comm").read_text().strip() != "systemd":
        parser.error("нужен обычный терминал хоста от пользователя, вне песочницы")
    os.umask(0o077)
    checks = {}
    collect(mode, checks)
    for name, result in checks.items():
        print(result["status"], name, result.get("reason", ""))
    try:
        print(save(mode, checks))
    except OSError:
        parser.error("нельзя безопасно записать отчёт в ~/g9-probe/")
    statuses = {result["status"] for result in checks.values()}
    return 1 if "FAIL" in statuses else 0 if statuses == {"PASS"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
