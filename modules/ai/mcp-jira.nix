# Фича: mcp-jira · Слот: — · Домен: ai · Классы: N · Для: хоста с ml
# Контракт: AI-GW-14 (инструменты с секретом запускает шлюз под своей учётной записью; агент
# токена не получает), AI-CTX-5 (загрузки кода из сети во время работы нет), AI_SUBSYSTEM.md §3.
# Сервер трекера задач — `mcp-atlassian`. В nixpkgs 26.11 его нет, поэтому пакуем
# колёса PyPI с фиксированными хэшами (AI-CTX-5). Совместимость с зависимостями
# проверяют сборка и tests/mcp-jira.nix (initialize и tools/list через stdio).
# Серверу нужен адрес (`my.ai.gateway.mcp.jira.env.JIRA_URL` — задаёт хост, это адрес во
# внутренней сети) и личный токен (файл от домашнего каталога `secretHomeFile` либо sops
# `ai.gateway.mcpToken.jira`; читает обёртка шлюза).
# Состав доступа ключам агентов — хост (`my.ai.gateway.agents.<агент>.mcp`).
# Зависимости: ai-facts (my.ai.gateway.mcp) — схема my.*, состав — пресетом ml (ARCH-3).
_: {
  flake.modules.nixos.mcp-jira =
    { config, pkgs, ... }:
    let
      # mcp-atlassian 0.23.1 и fastmcp-slim требуют MCP 1.x. Одна версия для
      # всего графа зависимостей этого сервера, включая транзитивные зависимости.
      py = pkgs.python3Packages.overrideScope (_final: prev: { mcp = prev.mcp_1; });
      wheel =
        pname: version: sha256:
        py.fetchPypi {
          inherit pname version sha256;
          format = "wheel";
          dist = "py3";
          python = "py3";
        };

      # mcp-atlassian требует >=2.32.1 и <2.35, в nixpkgs 26.11 уже 2.37.
      fakeRedis = py.buildPythonPackage {
        pname = "fakeredis";
        version = "2.34.1";
        format = "wheel";
        src = wheel "fakeredis" "2.34.1" "0107ec99d48913e7eec2a5e3e2403d1bd5f8aa6489d1a634571b975289c48f12";
        dependencies = [
          py.redis
          py.sortedcontainers
        ];
      };

      markdownToConfluence = py.buildPythonPackage {
        pname = "markdown-to-confluence";
        version = "0.6.0";
        format = "wheel";
        src =
          wheel "markdown_to_confluence" "0.6.0"
            "22a4d74345cc42ebe9733b26cc9cf7c43c9413bc613af24733a229756abc390a";
        dependencies = with py; [
          cattrs
          lxml
          markdown
          orjson
          pymdown-extensions
          pyyaml
          requests
          truststore
        ];
        doCheck = false;
      };

      mcpAtlassian = py.buildPythonApplication {
        pname = "mcp-atlassian";
        version = "0.23.1";
        format = "wheel";
        src =
          wheel "mcp_atlassian" "0.23.1"
            "2c00820dabb6d39d9356025a52689cbc411ec4f7d7dd87a64589099084da471a";
        dependencies =
          (with py; [
            anyio
            atlassian-python-api
            beautifulsoup4
            cachetools
            click
            fastmcp
            httpx
            keyring
            markdown
            markdownify
            mcp
            pydantic
            python-dateutil
            python-dotenv
            requests
            socksio
            starlette
            thefuzz
            trio
            truststore
            unidecode
            urllib3
            uvicorn
          ])
          ++ py.requests.optional-dependencies.socks
          ++ [
            fakeRedis
            markdownToConfluence
          ];
        # Заглушки типов для статической проверки в рантайме не нужны.
        pythonRemoveDeps = [
          "types-cachetools"
          "types-python-dateutil"
        ];
        doCheck = false;
      };
      jira = config.my.ai.gateway.mcp.jira;
    in
    {
      my.ai.gateway.mcp.jira = {
        type = "stdio";
        command = "${mcpAtlassian}/bin/mcp-atlassian";
        secret = true;
        secretEnv = "JIRA_PERSONAL_TOKEN";
        env.FASTMCP_SHOW_SERVER_BANNER = "false";
      };

      assertions = [
        {
          assertion = jira.env ? JIRA_URL;
          message = "my.ai.gateway.mcp.jira.env.JIRA_URL: адрес трекера задаёт хост (mcp-jira).";
        }
      ];
    };
}
