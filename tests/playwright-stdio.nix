# AI-A16, AI-SBX-15. Обычный вызов без аргументов, как в общем списке MCP.
# --help не проверяет конфликт isolated с постоянным профилем (R9.12).
{ pkgs, ... }:
let
  server = pkgs.callPackage ../modules/ai/_code-context-playwright.nix { };
in
pkgs.runCommand "playwright-stdio"
  {
    nativeBuildInputs = [
      server
      pkgs.python3
      pkgs.weston
    ];
  }
  ''
    export HOME="$TMPDIR/home" XDG_STATE_HOME="$TMPDIR/state" XDG_RUNTIME_DIR="$TMPDIR/runtime"
    mkdir -p -m 700 "$HOME" "$XDG_RUNTIME_DIR"
    cat > probe.py <<'PY'
    import json
    import os
    from pathlib import Path
    import subprocess

    root = Path.cwd()
    state = Path(os.environ["XDG_STATE_HOME"]) / "playwright-mcp"
    process = subprocess.Popen(
        ["playwright-mcp"], text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )

    def send(method, params, ident=None):
        msg = {"jsonrpc": "2.0", "method": method, "params": params}
        if ident is not None:
            msg["id"] = ident
        print(json.dumps(msg), file=process.stdin, flush=True)
        if ident is None:
            return
        for line in process.stdout:
            reply = json.loads(line)
            if reply.get("id") != ident:
                continue
            assert "error" not in reply, reply
            result = reply["result"]
            assert not result.get("isError"), result
            return result
        raise RuntimeError(f"Playwright exited before {method}")

    send("initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "offline-test", "version": "1"},
    }, 1)
    send("notifications/initialized", {})
    tools = send("tools/list", {}, 2)["tools"]
    assert {"browser_navigate", "browser_snapshot"} <= {tool["name"] for tool in tools}
    send("tools/call", {"name": "browser_navigate", "arguments": {"url": "about:blank"}}, 3)
    send("tools/call", {"name": "browser_snapshot", "arguments": {}}, 4)
    # Только автоматически названные файлы попадают в --output-dir.
    send("tools/call", {"name": "browser_take_screenshot", "arguments": {"type": "png"}}, 5)
    send("tools/call", {"name": "browser_close", "arguments": {}}, 6)
    process.stdin.close()
    assert process.wait(timeout=15) == 0
    assert (state / "profile" / "Default").is_dir()
    shots = list((state / "output").glob("*.png"))
    assert len(shots) == 1 and shots[0].read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert not (root / ".playwright-mcp").exists()
    PY

    # Без сокета нужен headless, даже если в окружении запрошено окно.
    unset DISPLAY WAYLAND_DISPLAY XDG_SESSION_TYPE
    export PLAYWRIGHT_MCP_ISOLATED=1 PLAYWRIGHT_MCP_HEADLESS=0
    timeout 60s python3 -I probe.py

    # Как в MCP-клиенте с очищенным окружением. Единственный сокет доступен,
    # но его имя и тип сеанса до обёртки не дошли. У Weston нет Xwayland.
    WAYLAND_DEBUG=server weston --backend=headless --renderer=pixman --shell=kiosk \
      --no-config --idle-time=0 --socket=wayland-7 2>weston.log &
    weston_pid=$!
    trap 'kill "$weston_pid" 2>/dev/null || true; wait "$weston_pid" || true' EXIT
    for i in {1..100}; do
      [ -S "$XDG_RUNTIME_DIR/wayland-7" ] && break
      kill -0 "$weston_pid" 2>/dev/null || break
      sleep 0.1
    done
    [ -S "$XDG_RUNTIME_DIR/wayland-7" ] || { cat weston.log >&2; exit 1; }
    export XDG_STATE_HOME="$TMPDIR/window-state" PLAYWRIGHT_MCP_HEADLESS=1
    timeout 60s python3 -I probe.py
    # Снимок получился бы и без окна. Проверяем запрос окна у композитора.
    grep -Eq 'xdg_surface.*\.get_toplevel\(' weston.log || {
      echo "AI-SBX-15: Chromium не создал окно Wayland" >&2
      exit 1
    }
    touch "$out"
  ''
