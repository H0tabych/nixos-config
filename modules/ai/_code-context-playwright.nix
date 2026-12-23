# Приватная часть: code-context · Владелец: modules/ai/code-context.nix (STR-6)
# AI-SBX-15, ADR-53. Браузеры из пакета, профиль и снимки в состоянии каждого агента.
{ writeShellApplication, playwright-mcp }:
writeShellApplication {
  name = "playwright-mcp";
  text = ''
    # Не подмешивать в Chromium библиотеки из обёртки claude-code.
    unset LD_LIBRARY_PATH
    state="''${XDG_STATE_HOME:-$HOME/.local/state}/playwright-mcp"
    mkdir -p "$state/profile" "$state/output"

    # В nixpkgs 26.11 обёртка включает isolated, если переменная пути пуста.
    # Один --user-data-dir не помогает, пакет проверяет окружение до разбора CLI.
    export PLAYWRIGHT_MCP_USER_DATA_DIR="$state/profile"
    export PLAYWRIGHT_MCP_ISOLATED=0

    # Клиент MCP может отфильтровать окружение. В песочнице доступен один
    # сокет (AI-SBX-15). Chromium нужны и его имя, и тип сеанса, иначе он ищет X11.
    runtime="''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    display="''${WAYLAND_DISPLAY:-}"
    if [ -z "$display" ]; then
      for sock in "$runtime"/wayland-*; do
        [ -S "$sock" ] || continue
        # Вне песочницы возможны несколько сеансов. Не выбирать за пользователя.
        if [ -n "$display" ]; then
          display=""
          break
        fi
        display="''${sock##*/}"
      done
    fi
    sock="$display"
    if [[ "$display" != /* ]]; then
      sock="$runtime/$display"
    fi
    if [ -S "$sock" ]; then
      export XDG_RUNTIME_DIR="$runtime" WAYLAND_DISPLAY="$display" XDG_SESSION_TYPE=wayland
      export PLAYWRIGHT_MCP_HEADLESS=0
    else
      export PLAYWRIGHT_MCP_HEADLESS=1
    fi
    exec ${playwright-mcp}/bin/playwright-mcp --output-dir "$state/output" "$@"
  '';
}
