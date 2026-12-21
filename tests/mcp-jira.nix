# AI-GW-14, AI-CTX-5. Проверяем команду, которую запускает шлюз, через stdio.
# В песочнице сборки нет сети, адрес и токен фиктивные. Инструменты не вызываем.
{
  pkgs,
  inputs,
  nixosModules,
  ...
}:
let
  host = inputs.nixpkgs.lib.nixosSystem {
    system = pkgs.stdenv.hostPlatform.system;
    modules = [
      nixosModules.ai-facts
      nixosModules.mcp-jira
      { my.ai.gateway.mcp.jira.env.JIRA_URL = "https://jira.invalid"; }
    ];
  };
  jira = host.config.my.ai.gateway.mcp.jira;
  client = pkgs.python3.withPackages (py: [ py.mcp_1 ]);
in
assert jira.type == "stdio" && jira.secret && jira.secretEnv == "JIRA_PERSONAL_TOKEN";
pkgs.runCommand "mcp-jira" { } ''
  export HOME="$TMPDIR"
  timeout 60s ${client}/bin/python - <<'PY'
  import asyncio
  import os

  from mcp import ClientSession, StdioServerParameters
  from mcp.client.stdio import stdio_client

  async def check():
      server = StdioServerParameters(
          command=${builtins.toJSON jira.command},
          args=${builtins.toJSON jira.args},
          env={
              **${builtins.toJSON jira.env},
              "HOME": os.environ["HOME"],
              "JIRA_PERSONAL_TOKEN": "<fixture>",
          },
      )
      async with stdio_client(server) as streams, ClientSession(*streams) as session:
          await session.initialize()
          tools = await session.list_tools()
          names = {tool.name for tool in tools.tools}
          assert {"jira_search", "jira_get_issue"} <= names, names
          print(f"MCP Jira: initialize, tools/list OK ({len(names)})")

  asyncio.run(check())
  PY
  touch "$out"
''
