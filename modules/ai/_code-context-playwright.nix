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

    # Playwright ориентируется на DISPLAY, а песочница передаёт только Wayland.
    sock="''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/''${WAYLAND_DISPLAY:-wayland-1}"
    if [ -S "$sock" ]; then
      export PLAYWRIGHT_MCP_HEADLESS=0
    else
      export PLAYWRIGHT_MCP_HEADLESS=1
    fi
    exec ${playwright-mcp}/bin/playwright-mcp --output-dir "$state/output" "$@"
  '';
}
