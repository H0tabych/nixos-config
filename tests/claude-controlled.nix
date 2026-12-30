# R9.12, AI-A12. В CI проверяем аргументы адаптера без сборки unfree-клиента
# (AI-OPS-1). С realClient запускаем и сам Claude Code с провайдером на loopback.
# Команда для локальной проверки — docs/runbook/acceptance.md, «Исправление подтверждений Bash в Claude Code».
{
  pkgs,
  realClient ? false,
  ...
}:
let
  adapter = pkgs.callPackage ../modules/ai/_agents-tools-claude.nix {
    claudeCode = if realClient then pkgs.claude-code else pkgs.writeShellScriptBin "claude" "exit 1";
  };
  argv = pkgs.writeShellScript "claude-argv" ''
    set -eu
    agent_mode=$1
    shift
    gw_key=
    extra_bin_args=()
    tail_args=()
    ${adapter.shell}
    printf '%s\0' "$bin" "''${extra_bin_args[@]}" "$@" "''${tail_args[@]}"
  '';
in
pkgs.runCommand "claude-controlled"
  {
    nativeBuildInputs = [
      pkgs.python3
      pkgs.git
      pkgs.bash
      pkgs.coreutils
    ];
  }
  ''
    export HOME="$TMPDIR/home"
    mkdir -p "$HOME" "$out"
    cd "$TMPDIR"
    timeout 4m python3 -I -u - ${argv} ${if realClient then "real" else "args"} <<'PY'
    import json
    import os
    import subprocess
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path

    def launch(mode, *args):
        raw = subprocess.check_output([sys.argv[1], mode, *args])
        return raw.decode().removesuffix("\0").split("\0")

    controlled = launch("controlled")
    exe, *flags = controlled
    assert flags[:3] == ["--permission-mode", "manual", "--settings"] and len(flags) == 4
    assert json.loads(flags[3]) == {"permissions": {"ask": ["Bash"]}}
    assert launch("autonomous") == [exe]
    assert launch("controlled", "attach", "abc") == [exe, "attach", "abc", *flags]
    assert launch("controlled", "--", "--settings") == [*controlled, "--", "--settings"]
    assert launch("controlled", "-p", "--", "a b") == [exe, "-p", *flags, "--", "a b"]
    for custom in [["--settings", "policy.json"], ["--settings=policy.json"]]:
        assert launch("autonomous", *custom) == [exe, *custom]
        r = subprocess.run([sys.argv[1], "controlled", *custom], capture_output=True)
        assert r.returncode == 1 and b"--settings" in r.stderr and not r.stdout
    if sys.argv[2] == "args":
        sys.exit(0)

    # В каждом ходе выдаём по одному инструменту и сохраняем только итоги.
    class Provider(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.startswith("/v1/messages/count_tokens"):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"input_tokens":14}')
                return
            if not self.path.startswith("/v1/messages"):
                self.send_error(404)
                return
            data = {"type": "text", "text": "done"}
            if "fixture-ai-a12" in str(req["messages"]):
                results = [v for m in req["messages"] if isinstance(m["content"], list)
                           for v in m["content"] if v["type"] == "tool_result"]
                n = len(results)
                if n:
                    last = results[-1]
                    outcomes.append((not last.get("is_error"), "read-marker-912" in str(last)))
                if n < len(actions):
                    name, args = actions[n]
                    data = dict(type="tool_use", id=f"toolu_test_{n}", name=name, input=args)
            call = data["type"] == "tool_use"
            reason = "tool_use" if call else "end_turn"
            msg = dict(type="message", id=f"msg_{len(outcomes)}", role="assistant", model=req["model"],
                       content=[], usage=dict(input_tokens=20, output_tokens=0),
                       stop_reason=None, stop_sequence=None)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def emit(kind, **fields):
                body = json.dumps(dict(type=kind, **fields))
                self.wfile.write(f"event: {kind}\ndata: {body}\n\n".encode())

            emit("message_start", message=msg)
            if call:
                emit("content_block_start", index=0, content_block={**data, "input": {}})
                emit("content_block_delta", index=0,
                     delta=dict(type="input_json_delta", partial_json=json.dumps(data["input"])))
            else:
                emit("content_block_start", index=0, content_block=dict(type="text", text=""))
                emit("content_block_delta", index=0, delta=dict(type="text_delta", text="done"))
            emit("content_block_stop", index=0)
            emit("message_delta", delta=dict(stop_reason=reason, stop_sequence=None), usage=dict(output_tokens=8))
            emit("message_stop")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    for scenario in ["once", "headless", "deny", "autonomous"]:
        home = Path.cwd() / scenario
        repo = home / "project"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "read.txt").write_text("read-marker-912\n")
        config = home / ".claude"
        config.mkdir()
        rule = "deny" if scenario == "deny" else "allow"
        settings = json.dumps({"permissions": {rule: ["Bash(cat:*)", "Bash(pwd:*)"]}})
        (config / "settings.json").write_text(settings)
        env = dict(os.environ, HOME=str(home), CLAUDE_CONFIG_DIR=str(config),
                   DISABLE_TELEMETRY="1", DISABLE_ERROR_REPORTING="1", DISABLE_AUTOUPDATER="1",
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", ANTHROPIC_API_KEY="test-fixture",
                   ANTHROPIC_BASE_URL=f"http://127.0.0.1:{server.server_port}")
        actions = [("Write", {"file_path": str(repo / "hello.txt"), "content": "ok\n"})]
        actions += [("Bash", {"command": cmd}) for cmd in
                    ["printf done > second.txt", "cat read.txt", "cat read.txt", "pwd", "git status --porcelain"]]
        cli = ["-p", "--verbose", "--no-session-persistence", "--input-format", "stream-json",
               "--output-format", "stream-json"]
        if scenario == "headless":
            cli += ["--permission-prompts", "none"]
        else:
            cli += ["--permission-prompts", "host", "--permission-prompt-tool", "stdio"]
        mode = "autonomous" if scenario == "autonomous" else "controlled"
        outcomes, asked = [], []
        proc = subprocess.Popen(launch(mode, *cli), cwd=repo, env=env, text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE)

        def send(**message):
            print(json.dumps(message), file=proc.stdin, flush=True)

        send(type="user", message=dict(role="user", content="fixture-ai-a12"),
             parent_tool_use_id=None, session_id="")
        for line in proc.stdout:
            msg = json.loads(line)
            if msg["type"] == "control_request":
                step = len(outcomes)
                request = msg["request"]
                assert request["subtype"] == "can_use_tool"
                assert request["tool_name"] == actions[step][0]
                if step:
                    assert request["input"]["command"] == actions[step][1]["command"]
                if step < 2:
                    assert not (repo / ["hello.txt", "second.txt"][step]).exists()
                asked.append(step)
                # Первый cat разрешаем один раз. Повтор без нового запроса — регрессия.
                if scenario == "once" and step in (0, 1, 2):
                    decision = dict(behavior="allow", updatedInput=request["input"])
                else:
                    decision = dict(behavior="deny", message="Declined by fixture")
                send(type="control_response", response=dict(subtype="success",
                     request_id=msg["request_id"], response=decision))
            elif msg["type"] == "result":
                assert msg["subtype"] == "success" and not msg["is_error"]
                break
        else:
            raise RuntimeError("Claude closed the connection")
        proc.stdin.close()
        assert proc.wait(timeout=30) == 0
        expected = {"once": [0, 1, 2, 3, 4, 5], "headless": [], "deny": [0, 1, 5],
                    "autonomous": [0, 1]}
        assert asked == expected[scenario], (scenario, asked)
        passed = {"once": [0, 1, 2], "autonomous": [2, 3, 4, 5]}.get(scenario, [])
        assert outcomes == [(i in passed, i in passed and i in (2, 3)) for i in range(6)], outcomes
        if scenario == "once":
            assert (repo / "hello.txt").read_text() == "ok\n"
            assert (repo / "second.txt").read_text() == "done"
        else:
            assert not (repo / "hello.txt").exists()
            assert not (repo / "second.txt").exists()
        assert (config / "settings.json").read_text() == settings
        print(scenario, "OK", len(asked), "prompts")
    server.shutdown()
    PY
  ''
