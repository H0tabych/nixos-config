# Проверка свойства (STRUCTURE 5.1): слот `web-search` (AI-CTX-4, R9.23) — SearXNG слушает
# только loopback, отвечает JSON (по нему работает MCP-сервер), секрет службы создан юнитом
# и недоступен пользователю, а команда `web-search-mcp` из политики шлюза — настоящий
# MCP-сервер по stdio. В ВМ нет выхода в интернет, поэтому проверяем доступ MCP к
# локальному /config и ответ службы на запрос, выдачу поисковых движков не проверяем.
{
  pkgs,
  nixosModules,
  ...
}:
let
  n = nixosModules;
  client = pkgs.python3.withPackages (py: [ py.mcp_1 ]);
in
pkgs.testers.runNixOSTest {
  name = "web-search";

  # nix-settings задаёт system.stateVersion и настраивает nixpkgs как на хосте.
  node.pkgsReadOnly = false;

  nodes.machine =
    { config, ... }:
    {
      imports = [
        n.host-facts
        n.nix-settings
        n.ai-facts
        n.web-search-searxng
      ];

      my.host = {
        name = "web-search-fixture";
        class = "vm";
        stateVersion = "26.11";
        users = [ ];
      };

      environment.systemPackages = [
        pkgs.curl
        client
      ];
      # tools/list работает даже без SEARXNG_URL. Проверяем, что через команду
      # из политики шлюза MCP-сервер действительно видит локальную службу.
      environment.etc."web-search-mcp-probe.py".text = ''
        import asyncio
        import json
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def check():
            server = StdioServerParameters(command=${builtins.toJSON config.my.ai.gateway.mcp.web-search.command})
            async with stdio_client(server) as streams, ClientSession(*streams) as session:
                await session.initialize()
                tools = await session.list_tools()
                assert "searxng_web_search" in {tool.name for tool in tools.tools}
                reply = await session.call_tool("searxng_instance_info", {})
                assert not reply.isError, reply
                info = json.loads(reply.content[0].text)
                assert info["available"] and info["instancesReachable"] == ["http://127.0.0.1:8888"], info

        asyncio.run(check())
      '';
      users.users.alice = {
        isNormalUser = true;
        uid = 2001;
      };
    };

  testScript = ''
    import json

    machine.wait_for_unit("searx.service")
    machine.wait_for_open_port(8888)

    # Слушает только loopback (NET-4): ни 0.0.0.0, ни внешнего адреса.
    listen = machine.succeed("ss -ltnH 'sport = :8888' | awk '{print $4}'").split()
    assert listen == ["127.0.0.1:8888"], f"SearXNG слушает не только loopback: {listen}"

    # JSON-API отвечает (формат включён) — разбираемый JSON с полем results, хотя движки недоступны.
    out = machine.succeed("curl -s -m 60 'http://127.0.0.1:8888/search?q=test&format=json'")
    assert "results" in json.loads(out), out[:200]

    # Секрет службы: создан юнитом, root 0600, пользователю недоступен.
    machine.succeed("test -s /var/lib/searx-secret/env")
    assert machine.succeed("stat -c %U:%a /var/lib/searx-secret/env").strip() == "root:600"
    machine.succeed("su alice -c 'test ! -r /var/lib/searx-secret/env'")

    machine.succeed("timeout 30 ${client}/bin/python /etc/web-search-mcp-probe.py")
  '';
}
