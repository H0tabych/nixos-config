# R9.12, AI-A12. Настоящий Codex и Python MCP внутри agents-sandbox-exec.
# Локальная заглушка Responses выдаёт по одному действию за запрос.
{ pkgs, ... }:
let
  adapter = pkgs.callPackage ../modules/ai/_agents-tools-codex.nix { codexCode = pkgs.codex; };
  sandbox = pkgs.callPackage ../modules/ai/_agents-tools-sandbox.nix {
    gitTool = pkgs.callPackage ../modules/ai/_agents-tools-git.nix { };
    mounts = import ../modules/ai/_agents-tools-sandbox-mounts.nix;
  };
  lsp = pkgs.writeShellScript "test-python-mcp" ''
    exec ${pkgs.lib.getExe pkgs.mcp-language-server} --workspace "$PWD" \
      --lsp ${pkgs.pyright}/bin/pyright-langserver -- --stdio
  '';
  client = pkgs.writeText "codex-approvals.py" ''
    import json
    import os
    import subprocess
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path

    scenario, *command = sys.argv[1:]
    controlled = scenario != "auto"
    allow = scenario in ("accept", "auto")
    decision = "accept" if allow else "decline"
    config = Path(os.environ["CODEX_HOME"]) / "config.toml"
    # В личном профиле фикстуры разрешён даже MCP. Адаптер не должен менять файл.
    original = 'approval_policy="on-request"\nmcp_servers.lsp-python.default_tools_approval_mode="approve"\n'
    original += f'projects."{Path.cwd()}".trust_level="trusted"\n'
    config.write_text(original)
    Path("AGENTS.md").write_text("instruction-marker-ai-a15")
    Path("read.txt").write_text("read-marker-ai-a12\n")
    sample = Path("sample.py")
    sample.write_text("answer = 41\n")
    patch = "*** Begin Patch\n*** Add File: edit.txt\n+sample\n*** End Patch"
    commands = [
        f"apply_patch <<'PATCH'\n{patch}\nPATCH",
        r"printf 'sample\n' > command.txt",
        "cat read.txt",
    ]
    edit = {"filePath": str(sample.resolve()),
            "edits": [{"startLine": 1, "endLine": 1, "newText": "answer = 42"}]}
    bodies = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def event(self, name, **payload):
            data = json.dumps({"type": name, **payload})
            self.wfile.write(f"event: {name}\ndata: {data}\n\n".encode())
            self.wfile.flush()

        def do_POST(self):
            n = len(bodies)
            bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            rid = f"resp_{n}"
            self.event("response.created", response={"id": rid, "status": "in_progress"})
            if n < 4:
                tool = ({"name": "exec_command", "arguments": json.dumps({"cmd": commands[n]})}
                        if n < 3 else {"namespace": "mcp__lsp_python", "name": "edit_file",
                                       "arguments": json.dumps(edit)})
                item = dict(type="function_call", id=f"fc_{n}", call_id=f"call_{n}",
                            status="completed", **tool)
            else:
                item = dict(type="message", id="msg_1", role="assistant", status="completed",
                            content=[dict(type="output_text", text="done")])
            self.event("response.output_item.done", item=item)
            self.event("response.completed", response={"id": rid, "status": "completed",
                       "usage": {"input_tokens": 80, "output_tokens": 15, "total_tokens": 95}})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for option in [
        'model_provider="fixture"', 'model_providers.fixture.name="Fixture"',
        f'model_providers.fixture.base_url="http://127.0.0.1:{server.server_port}/v1"',
        'model_providers.fixture.wire_api="responses"', 'model="gpt-5.4"',
    ]:
        command.extend(["-c", option])

    def send(**message):
        print(json.dumps(message), file=proc.stdin, flush=True)

    expected = [
        "item/fileChange/requestApproval",
        "item/commandExecution/requestApproval",
        "item/commandExecution/requestApproval",
        "mcpServer/elicitation/request",
    ] if controlled else []
    approvals = []
    statuses = []
    executed = []
    diffs = []

    def answer(msg):
        step = len(approvals)
        assert step < len(expected) and msg["method"] == expected[step], (step, msg["method"])
        assert len(bodies) == step + 1
        approvals.append(msg["method"])
        if step < 2:
            assert not Path(["edit.txt", "command.txt"][step]).exists()
        if step == 3:
            assert sample.read_text() == "answer = 41\n"
            assert msg["params"]["serverName"] == "lsp-python"
            send(id=msg["id"], result=dict(action=decision, content={}))
        else:
            send(id=msg["id"], result=dict(decision=decision))

    def receive(request_id=None):
        for line in proc.stdout:
            msg = json.loads(line)
            method = msg.get("method")
            if not method and request_id is not None and msg.get("id") == request_id:
                assert "result" in msg, msg.get("error")
                return msg["result"]
            if method and "id" in msg:
                answer(msg)
            elif method == "item/completed":
                item = msg["params"]["item"]
                if item["type"] in ("fileChange", "commandExecution", "mcpToolCall"):
                    statuses.append((item["type"], item["status"]))
                if item["type"] == "commandExecution":
                    executed.append(item["command"])
            elif method == "turn/diff/updated":
                diffs.append(msg["params"]["diff"])
            elif method == "turn/completed":
                assert request_id is None
                return msg["params"]["turn"]["status"]
        raise RuntimeError("Codex closed the connection")

    if scenario == "exec":
        # Даже при коде завершения 0 без диалога ни одно действие не должно пройти.
        subprocess.run([*command, "exec", "--ephemeral", "Run fixture"],
                       stdin=subprocess.DEVNULL, check=True)
    else:
        proc = subprocess.Popen([*command, "app-server"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)
        send(id=1, method="initialize", params=dict(clientInfo=dict(name="fixture", version="1")))
        receive(1)
        send(method="initialized", params={})
        send(id=2, method="thread/start", params=dict(cwd=os.getcwd(), ephemeral=True))
        thread = receive(2)
        assert thread["approvalPolicy"] == ("untrusted" if controlled else "on-request")
        assert thread["approvalsReviewer"] == "user"
        assert thread["sandbox"]["type"] == ("workspaceWrite" if controlled else "dangerFullAccess")
        send(id=3, method="turn/start", params=dict(threadId=thread["thread"]["id"],
                                                   input=[dict(type="text", text="Run fixture")]))
        receive(3)
        assert receive() == "completed"
        proc.stdin.close()
        assert proc.wait(timeout=30) == 0
        assert approvals == expected, approvals
        assert "command.txt" in executed[0] and "cat read.txt" in executed[1], executed
        status = "completed" if allow else "declined"
        assert statuses == [("fileChange", status), ("commandExecution", status),
                            ("commandExecution", status), ("mcpToolCall", "completed" if allow else "failed")], statuses
        assert any("edit.txt" in diff and "+sample" in diff for diff in diffs) == allow
    server.shutdown()
    assert len(bodies) == 5, len(bodies)
    assert "instruction-marker-ai-a15" in str(bodies[0])
    read = [x["output"] for x in bodies[3]["input"]
            if x.get("type") == "function_call_output" and x.get("call_id") == "call_2"]
    assert len(read) == 1 and ("read-marker-ai-a12" in str(read[0])) == allow
    for path in (Path("edit.txt"), Path("command.txt")):
        assert path.exists() == allow
        if allow:
            assert path.read_text() == "sample\n"
    assert sample.read_text().strip() == ("answer = 42" if allow else "answer = 41")
    assert config.read_text() == original
    print(scenario, "OK", len(approvals), "approvals")
  '';
  check = pkgs.writeShellScript "codex-controlled" ''
    set -eu
    export PATH=${
      pkgs.lib.makeBinPath [
        pkgs.git
        pkgs.coreutils
        pkgs.bash
        pkgs.python3
      ]
    }:$PATH
    test "$(id -u)" != 0
    for scenario in decline accept exec auto; do
      agent_mode=controlled
      if [ "$scenario" = auto ]; then agent_mode=autonomous; fi
      HOME=$(mktemp -d /home/tester/fixture.XXXXXXXX)
      export HOME CODEX_HOME="$HOME/.codex"
      mkdir -p "$CODEX_HOME" "$HOME/project" "$HOME/state" "$HOME/.config/ai/generated/codex"
      # required устраняет гонку между первым запросом и запуском Pyright.
      printf '%s\n' 'mcp_servers.lsp-python.required=true' 'mcp_servers.lsp-python.command="${lsp}"' \
        > "$HOME/.config/ai/generated/codex/local.overrides"
      cd "$HOME/project"
      git init -q
      gw_key=
      sandbox_opts=()
      ${adapter.shell}
      timeout 4m ${sandbox}/bin/agents-sandbox-exec "$PWD" "$HOME/state" online \
        --cwd "$PWD" "''${sandbox_opts[@]}" --env "CODEX_HOME=$CODEX_HOME" -- \
        python3 -I -u ${client} "$scenario" "$bin" "''${extra_bin_args[@]}"
      test ! -e /etc/codex
    done
  '';
in
pkgs.testers.runNixOSTest {
  name = "codex-controlled";
  nodes.machine = {
    users.users.tester.isNormalUser = true;
    virtualisation = {
      memorySize = 2048;
      cores = 2;
    };
  };
  testScript = ''
    from datetime import timedelta

    machine.wait_for_unit("multi-user.target")
    print(machine.succeed(
        "systemd-run --quiet --pipe --wait --property=PrivateNetwork=yes "
        "--uid=tester --working-directory=/home/tester ${check}",
        timeout=timedelta(minutes=17),
    ))
  '';
}
