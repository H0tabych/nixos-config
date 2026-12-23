# AI-INF-6/10. Проверяем штатный загрузчик NixOS и настоящий ollama pull
# с локальным двойником HTTP API. Внешней сети, моделей и видеокарты в ВМ нет.
{ pkgs, nixosModules, ... }:
let
  server = pkgs.writeText "ollama-api.py" ''
    import json
    import os
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from pathlib import Path

    events = Path("events")
    scenario = Path("/run/scenario")

    class Ollama(BaseHTTPRequestHandler):
        def send_json(self, body, status=200):
            payload = json.dumps(body).encode() + b"\n"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log(self, event):
            with events.open("a") as out:
                print(event, file=out)

        def do_HEAD(self):
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            if self.path != "/api/tags":
                return self.send_json({"version": "0.40.17"})
            self.log("tags")
            mode = scenario.read_text().strip() if scenario.exists() else "local"
            models = [{"name": "one:v1"}, {"name": "two:v2"}]
            if mode == "missing":
                models[1]["name"] = "two:v20"
            elif mode == "remote":
                models[1]["remote_host"] = "https://example.invalid"
            elif mode == "invalid" and not Path("retried").exists():
                Path("retried").touch()
                return self.send_json({"error": "missing model list"})
            self.send_json({"models": models})

        def do_POST(self):
            if self.path != "/api/pull":
                return self.send_error(404)
            item = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            tag = item.get("model") or item["name"]
            if not events.exists():
                self.log("failed")
                return self.send_json({"error": "test retry"}, 500)
            self.log("pull " + tag)
            self.send_json({"status": "success"})

    host, port = os.environ["OLLAMA_HOST"].split(":")
    HTTPServer((host, int(port)), Ollama).serve_forever()
  '';
in
pkgs.testers.runNixOSTest {
  name = "inference-model-loader";
  nodes.machine =
    { lib, ... }:
    {
      imports = [
        nixosModules.host-facts
        nixosModules.ai-facts
        nixosModules.tunnel-facts
        nixosModules.inference-service-ollama
      ];
      my.host = {
        name = "inference-loader-fixture";
        class = "vm";
        stateVersion = "26.11";
      };
      my.ai.inference = {
        keepAlive = "5m";
        port = 11435;
      };
      my.tunnel = {
        mode = "m2";
        route.restartUnits = [ "tunnel-xray.service" ];
      };
      services.ollama.loadModels = [
        "one:v1"
        "two:v2"
      ];
      # Подменяем только сервер. Сохраняем unit, зависимости, CLI и обработчик сна.
      systemd.services.ollama.serviceConfig.ExecStart =
        lib.mkForce "${pkgs.python3}/bin/python3 ${server}";
      # В тесте четыре пробуждения и две ошибки подряд укладываются в 10 секунд.
      systemd.services.ollama-model-loader.unitConfig.StartLimitBurst = 16;
    };

  testScript = ''
    unit = "ollama-model-loader.service"
    events = "/var/lib/ollama/events"

    def wait_done(pattern: str, count: int) -> list[str]:
        machine.wait_until_succeeds(f"test $(grep -cx '{pattern}' {events}) = {count}", timeout=45)
        machine.wait_until_succeeds(f"test $(systemctl show -p ActiveState --value {unit}) = inactive")
        machine.succeed(f"test $(systemctl show -p Result --value {unit}) = success")
        return machine.succeed(f"cat {events}").splitlines()

    def resume(scenario: str) -> None:
        machine.succeed(f"echo {scenario} > /run/scenario", "systemctl start inference-post-resume.service")
        machine.wait_for_unit("ollama.service")

    with subtest("При загрузке обновляются оба тега, первый отказ вызывает повтор"):
        machine.wait_for_unit("multi-user.target")
        machine.succeed(f"systemctl show -p After --value {unit} | grep -Fw tunnel-xray.service")
        history = wait_done("pull .*", 3)
        assert history[0] == "failed" and "tags" not in history, history
        assert set(history[-2:]) == {"pull one:v1", "pull two:v2"}, history

    with subtest("После восстановления локальные модели не обновляются"):
        resume("local")
        assert wait_done("tags", 1) == history + ["tags"]

    with subtest("Сходный тег и облачная модель не заменяют локальную роль"):
        for count, scenario in enumerate(("missing", "remote"), 1):
            resume(scenario)
            history = wait_done("pull .*", 3 + 2 * count)
            assert set(history[-2:]) == {"pull one:v1", "pull two:v2"}, history

    with subtest("Некорректный ответ API вызывает повтор без лишнего pull"):
        resume("invalid")
        assert wait_done("tags", 5) == history + ["tags", "tags"]

    with subtest("При новой загрузке обновление выполняется снова"):
        machine.shutdown()
        machine.start()
        machine.wait_for_unit("multi-user.target")
        history = wait_done("pull .*", 9)
        assert set(history[-2:]) == {"pull one:v1", "pull two:v2"}, history
  '';
}
