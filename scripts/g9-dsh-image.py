# Проба Files API для AI-A17, вызывается «just g9-dsh-image [self-test]».
"""Создаёт изолированный пример для dsh. Правильный ответ остаётся у проверяющего."""

import argparse
import datetime
import os
from pathlib import Path
import random
import shutil
import struct
import subprocess
import tempfile
import zlib


# Временный слой Cordis. Используем транспорт dsh без запуска цикла агента и инструментов.
# Лимит времени жизни относится только к загружаемому образцу.
PATCH = """\
- id: headless-runner
  disabled: true
- id: headless-startup
  disabled: true
- id: mcp-gateway
  disabled: true
- id: mcp-lsp-python
  disabled: true
- id: mcp-lsp-cpp
  disabled: true
- id: mcp-lsp-rust
  disabled: true
- id: mcp-playwright
  disabled: true
- id: attachment-local
  config:
    dshHome: /tmp/g9-dsh-image
- id: llm-deepseek
  config:
    fileExpiresAfterSeconds: 3600
    fileRefreshMarginSeconds: 0
- insert:
    - id: g9-dsh-image
      name: ./probe.mjs
      inject: [llm, attachments]
"""
COLORS = {
    "R": (230, 20, 20),
    "G": (10, 190, 25),
    "B": (20, 50, 235),
    "Y": (240, 230, 10),
    "M": (225, 15, 225),
}


def chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data)))


def sample(path):
    """Пять квадратов. Оттенки тоже случайны, чтобы исключить повтор из кэша dsh."""
    rng = random.SystemRandom()
    answer = "".join(rng.sample(list(COLORS), len(COLORS)))
    white = b"\xff\xff\xff"
    row = b"".join(
        white * 16 + bytes(c + rng.randrange(-8, 9) for c in COLORS[letter]) * 96
        for letter in answer
    ) + white * 16
    width = len(row) // 3
    border = (b"\0" + white * width) * 16
    pixels = border + (b"\0" + row) * 96 + border
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, 128, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(pixels))
        + chunk(b"IEND", b"")
    )
    return answer


def verdict(rc, output, answer):
    lines = [line for line in output.splitlines() if line.startswith(b"G9_IMAGE ")]
    if rc in (124, 137):
        return "TIMEOUT"
    if len(lines) != 1:
        return "NO_RESULT"
    # Ни диагностические сообщения, ни произвольный ответ из stdout в отчёт не попадают.
    mark = lines[0].removeprefix(b"G9_IMAGE ")
    if rc != 0:
        if mark in (b"UPLOAD", b"TRANSPORT", b"MESSAGES", b"PROTOCOL", b"STREAM"):
            return mark.decode("ascii")
        return "LAUNCHER"
    return "PASS" if mark == answer.encode("ascii") else "WRONG_ANSWER"


def self_test(work):
    # Берём библиотеки из того же flake.lock, что и у agents-tools. Сам агент не запускается.
    expr = """let
      pkgs = (builtins.getFlake (toString ./.)).inputs.nixpkgs.legacyPackages.${builtins.currentSystem};
    in [ pkgs.deepseek-harness pkgs.nodejs_24 ]"""
    paths = subprocess.check_output(
        ["nix", "build", "--no-link", "--no-write-lock-file", "--print-out-paths",
         "--impure", "--expr", expr],
        cwd=Path(__file__).resolve().parents[1], text=True,
    ).splitlines()
    node = next(Path(p) / "bin/node" for p in paths if (Path(p) / "bin/node").exists())
    dsh = next(Path(p) / "libexec/dsh" for p in paths if (Path(p) / "bin/dsh").exists())
    run = subprocess.run(
        [node, "--expose-internals", "--input-type=module", "--eval",
         "import { selfTest } from './probe.mjs'; await selfTest(process.argv[1])", dsh],
        cwd=work, check=True, timeout=60, stdout=subprocess.PIPE,
        env={"HOME": str(work), "DSH_HOME": str(work / "dsh-home"), "PATH": str(node.parent)},
    )
    if verdict(run.returncode, run.stdout, "RGBYM") != "PASS":
        raise RuntimeError("плагин dsh не вернул ожидаемый ответ")
    good = b"G9_IMAGE RGBYM\n"
    for rc, stdout, expected in [
        (0, good, "PASS"), (0, b"", "NO_RESULT"), (0, good * 2, "NO_RESULT"),
        (0, b"G9_IMAGE BGRYM", "WRONG_ANSWER"), (1, good, "LAUNCHER"),
        (124, good, "TIMEOUT"),
    ]:
        if verdict(rc, stdout, "RGBYM") != expected:
            raise RuntimeError("ошибка разбора результата")
    print("AI-A17 self-test OK (локально, без обращения к DeepSeek)")


def prepare_probe(work: Path, *, local: bool) -> str:
    shutil.copyfile(Path(__file__).with_suffix(".mjs"), work / "probe.mjs")
    answer = sample(work / "sample.png")
    # У лаунчера свой tmpfs /tmp. Вне него оставляем все данные под work.
    patch = PATCH.replace("/tmp/g9-dsh-image", "!!js process.cwd()") if local else PATCH
    (work / "probe.yml").write_text(patch, encoding="utf-8")
    return answer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("live", "self-test"))
    if parser.parse_args().mode == "self-test":
        with tempfile.TemporaryDirectory(prefix="g9-image-") as tmp:
            work = Path(tmp)
            prepare_probe(work, local=True)
            return self_test(work)

    # В некоторых песочницах AI_AGENT не задан, хотя /run изолирован.
    if (os.getenv("AI_AGENT") or not Path("/run/secrets").is_dir()
            or not shutil.which("agent-launcher")):
        parser.error("нужен обычный терминал хоста с agent-launcher и /run/secrets")
    parent = Path.home() / "g9-probe"
    parent.mkdir(mode=0o700, exist_ok=True)
    started = datetime.datetime.now().astimezone()
    report_dir = Path(tempfile.mkdtemp(dir=parent, prefix=started.strftime("%Y%m%d-%H%M%S-image-")))

    with tempfile.TemporaryDirectory(dir=report_dir, prefix="g9-image-") as tmp:
        work = Path(tmp)
        answer = prepare_probe(work, local=False)
        run = subprocess.run(
            ["timeout", "--kill-after=5s", "120s", "agent-launcher", "dsh", "--",
             "--profile", "headless", "--patch", "./probe.yml"],
            cwd=work, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        result = verdict(run.returncode, run.stdout, answer)

    report = report_dir / "report.md"
    report.write_text(
        f"# AI-A17 · {started.isoformat(timespec='seconds')}\n\n"
        f"dsh · deepseek-flash · Files API → Messages · {result}\n",
        encoding="utf-8",
    )
    print(f"AI-A17 {result} · {report}")
    return 0 if result == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
