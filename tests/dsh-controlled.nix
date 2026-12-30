# R9.12, AI-A12. Реальный dsh и фиктивный провайдер на loopback.
# Клиент отвечает на запросы разрешения только в одноразовом тестовом проекте.
{ pkgs, ... }:
let
  dsh = pkgs.deepseek-harness;
  adapter = pkgs.callPackage ../modules/ai/_agents-tools-dsh.nix {
    deepseekHarness = dsh;
    dshPolicy = pkgs.callPackage ../modules/ai/_agents-tools-dsh-policy.nix { };
    webPortBase = 11600;
  };
  # Реальный stdio-сервер только для временного проекта каждого сценария MCP.
  lsp = pkgs.writeShellScript "test-python-mcp" ''
    exec ${pkgs.lib.getExe pkgs.mcp-language-server} --workspace "$PWD" \
      --lsp ${pkgs.pyright}/bin/pyright-langserver -- --stdio
  '';
  mcpPatch = pkgs.writeText "test-python.cordis.yml" ''
    - insert:
        - id: mcp-lsp-python
          name: '@deepseek-ai/dsh-mcp-client'
          config:
            serverName: lsp-python
            transport: stdio
            command: "${lsp}"
            args: []
            cwd: !!js process.cwd()
  '';
  check = pkgs.writeShellScript "dsh-controlled" ''
    set -eo pipefail
    export PATH=${
      pkgs.lib.makeBinPath [
        pkgs.nodejs
        pkgs.coreutils
        pkgs.bash
        pkgs.bubblewrap
      ]
    }:$PATH
    export LC_ALL=C LANG=C
    export PLAYWRIGHT_BROWSERS_PATH=${pkgs.playwright-driver.browsers}
    test "$(id -u)" != 0
    TMPDIR=$(mktemp -d)
    export TMPDIR
    export HOME="$TMPDIR/home" XDG_RUNTIME_DIR="$TMPDIR/runtime" XDG_STATE_HOME="$TMPDIR/state"
    mkdir -m 700 "$HOME" "$XDG_RUNTIME_DIR"
    # Исполнить тот же фрагмент, что и в agent-launcher dsh --controlled.
    agent_mode=controlled
    gw_key=
    state_dir="$XDG_STATE_HOME"
    export AI_AGENT_KEYFILE_DSH="$TMPDIR/fixture"
    echo '<test>' > "$AI_AGENT_KEYFILE_DSH"
    configure() {
      ${adapter.shell}
    }
    configure
    for arg in "''${extra_env[@]}"; do
      if [[ "$arg" != --env ]]; then export "$arg"; fi
    done
    # У тестовой службы только loopback. У каждого сервера свой свободный порт.
    test "''${extra_bin_args[-2]}" = --port
    extra_bin_args[-1]=0
    web=("''${extra_bin_args[@]}")
    set -- test
    configure "$@"

    # На общем раннере шесть запусков web заняли почти 360 с. Ограничиваем
    # каждый сценарий отдельно, сохраняя общий предел на случай зависания Node.
    timeout 30m node --expose-internals --input-type=module - "$bin" "''${#web[@]}" "''${web[@]}" "''${extra_bin_args[@]}" <<'JS'
    import assert from 'node:assert/strict'
    import { spawn } from 'node:child_process'
    import { once } from 'node:events'
    import { existsSync, mkdirSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
    import { createRequire } from 'node:module'
    import { createInterface } from 'node:readline'
    import { chromium } from '${pkgs.playwright-test}/lib/node_modules/playwright-core/index.mjs'

    const require = createRequire('${dsh}/libexec/dsh/package.json')

    const { load } = require('js-yaml')
    const { startMockLlmServer } = await import(require.resolve('@deepseek-ai/dsh-llm-mock-server'))
    const [bin, webCount, ...args] = process.argv.slice(2)
    const web = args.slice(0, Number(webCount))
    const headless = args.slice(Number(webCount))
    const browser = await chromium.launch({ headless: true })
    const outputOf = reply => typeof reply.content === 'string' ? reply.content
      : reply.content.map(c => c.text).join('\n')
    let stage
    async function check(operation, decision, saved, cli) {
      stage = 'setup'
      const read = operation === 'read' || operation === 'headless'
      const hover = operation === 'hover'
      const mcp = hover || operation === 'edit' || operation === 'edit-headless'
      const tool = mcp ? 'mcp__lsp-python__' + (hover ? 'hover' : 'edit_file')
        : read ? 'bash' : operation
      const dir = mkdtempSync(process.env.TMPDIR + '/project-')
      const file = dir + (mcp ? '/sample.py' : '/proof')
      const initial = hover ? 'def marker(value: int) -> int:\n    return value\n' : 'answer = 41\n'
      if (mcp) writeFileSync(file, initial)
      const unchanged = () => mcp ? assert.equal(readFileSync(file, 'utf8'), initial) : assert(!existsSync(file))
      const tag = crypto.randomUUID()
      const home = process.env.DSH_HOME + '-' + tag
      const profile = home + '/profiles/web'
      const patch = profile + '/cordis.patch.yml'
      if (saved) {
        mkdirSync(profile, { recursive: true })
        writeFileSync(patch, saved)
      }
      if (read) writeFileSync(dir + '/sample', tag)
      let input
      if (hover) input = { filePath: file, line: 1, column: 6 }
      else if (mcp) input = { filePath: file, edits: [{ startLine: 1, endLine: 1, newText: 'answer = 42' }] }
      else if (read) input = { command: 'cat sample', description: 'Read a test marker' }
      else if (tool === 'write') input = { file_path: 'proof', content: tag }
      else input = { command: 'echo START-' + tag + '; printf %s ' + tag + ' > proof', description: 'Write a test marker' }
      if (!read && !mcp && decision) {
        Object.assign(input, { sandbox_permissions: 'workspace-write', justification: 'Test ' + tag })
      }
      const mock = await startMockLlmServer({
        host: '127.0.0.1', port: 0, sequence: ['tool_call_success', 'success'], repeatLast: true,
        toolName: tool, toolArguments: JSON.stringify(input),
      })
      const result = () => mock.requests.flatMap(r => r.body.messages).flatMap(m => m.content)
        .find(c => c.type === 'tool_result' && c.tool_use_id === 'mock-call-1')
      const options = [...(cli ? headless : web)]
      // Общие флаги dsh должны предшествовать аргументам веб-профиля.
      if (mcp) options.splice(cli ? options.length : options.indexOf('--no-open'), 0, '--patch', '${mcpPatch}')
      if (cli) options.push('test')
      const server = spawn(bin, options, {
        cwd: dir, stdio: cli ? 'ignore' : ['ignore', 'pipe', 'pipe'],
        env: { ...process.env, HOME: dir, DSH_HOME: home, DEEPSEEK_BASE_URL: mock.baseURL },
      })
      const exited = once(server, 'exit')
      let page
      try {
        if (cli) {
          stage = 'headless exit'
          assert.deepEqual(await exited, [0, null])
          stage = 'headless tool result'
          const reply = result()
          unchanged()
          if (hover) {
            assert(reply && !reply.is_error && outputOf(reply).includes('def marker'))
            return
          }
          stage = 'missing headless denial'
          assert.equal(reply?.is_error, true)
          assert(outputOf(reply).includes('tool "' + tool + '" requires approval, but no approval channel is available'))
          assert(!outputOf(reply).includes(tag))
          return
        }
        stage = 'server URL'
        const url = await new Promise((resolve, reject) => {
          for (const stream of [server.stdout, server.stderr]) {
            createInterface({ input: stream }).on('line', line => {
              const match = line.match(/dsh web: (http:\/\/127\.0\.0\.1:\d+\/\?token=[\w-]+)$/)
              if (match) resolve(match[1])
            })
          }
          server.once('error', reject)
          server.once('exit', () => reject(new Error()))
        })
        stage = 'browser page'
        page = await browser.newPage({ locale: 'en-US', viewport: { width: 1680, height: 1000 } })
        page.setDefaultTimeout(60000)
        // Увидев offline, dsh останавливает даже локальный
        // канал подтверждений. Сообщаем браузеру состояние обычного сеанса хоста.
        await page.addInitScript(() => {
          Object.defineProperty(navigator, 'onLine', { get: () => true })
        })
        // В общей ВМ загрузка ресурсов может занять дольше 15 с. После
        // ответа сервера признак готовности — доступная кнопка Continue.
        stage = 'navigation'
        const response = await page.goto(url, { waitUntil: 'commit' })
        assert(response?.ok())
        stage = 'welcome'
        await page.getByRole('button', { name: 'Continue', exact: true }).click()
        stage = 'workspace'
        await page.getByRole('button', { name: 'Add workspace', exact: true }).click()
        const dialog = page.getByRole('dialog', { name: 'Select Workspace Directory' })
        // Домашний каталог этого экземпляра dsh — одноразовый проект.
        await dialog.getByRole('button', { name: 'Open', exact: true }).click()
        await page.getByText(dir.split('/').pop(), { exact: true }).first().waitFor({ state: 'attached' })
        stage = 'read-only'
        await page.getByRole('button', { name: 'Access mode, current: Read Only', exact: true }).waitFor()
        stage = 'prompt'
        const composer = page.locator('[data-composer-input]').first()
        await composer.fill('test')
        const [sent] = await Promise.all([
          page.waitForResponse(r => new URL(r.url()).pathname === '/api/session/prompt'),
          composer.press('Enter'),
        ])
        assert(sent.ok() && (await sent.json()).result.value.accepted)
        const { sessionId } = sent.request().postDataJSON().payload.args.request
        assert(sessionId)
        const wait = () => page.evaluate(async sessionId => {
          const response = await fetch('/api/session/wait', {
            method: 'POST', headers: { 'content-type': 'application/json' },
            body: JSON.stringify({
              type: 'client-request', rpcId: crypto.randomUUID(), method: 'session/wait',
              payload: { args: { request: { sessionId, timeoutMs: 60000 } } },
            }),
          })
          return (await response.json()).result.value.reason
        }, sessionId)
        async function approve(label, expected, answer) {
          stage = label
          assert.equal(await wait(), 'input-required')
          const panel = page.locator('[data-approval-key]')
          await panel.waitFor()
          const key = await panel.getAttribute('data-approval-key')
          assert(key && (await panel.textContent()).includes(expected))
          unchanged()
          assert(!result())
          await panel.getByRole('button', { name: answer, exact: true }).click()
          // Следующий запрос может сразу занять место предыдущего.
          await page.waitForFunction(old => !Array.from(document.querySelectorAll('[data-approval-key]'))
            .some(el => el.getAttribute('data-approval-key') === old), key)
        }
        if (tool === 'bash') await approve('command approval', input.command, read ? decision : 'Allow once')
        if (mcp) await approve('MCP approval', tool, decision)
        else if (!read && decision) await approve('write permission', input.justification, decision)
        stage = 'idle'
        assert.equal(await wait(), 'idle')
        stage = 'missing tool result'
        const reply = result()
        assert(reply)
        if (mcp) {
          stage = 'MCP edit result'
          if (decision === 'Allow once') {
            assert(!reply.is_error)
            assert.equal(readFileSync(file, 'utf8'), 'answer = 42\n')
          } else {
            unchanged()
            assert(reply.is_error && outputOf(reply).includes('the user rejected tool "' + tool + '"'))
          }
        } else if (read) {
          stage = 'unexpected read result'
          assert.equal(!reply.is_error, decision === 'Allow once')
          assert.equal(outputOf(reply).includes(tag), decision === 'Allow once')
          if (decision === 'Reject') assert(outputOf(reply).includes('the user rejected tool "bash"'))
        } else if (decision === 'Allow once') {
          stage = 'allowed operation failed'
          assert(!reply.is_error)
          stage = 'allowed write missing or incorrect'
          assert.equal(readFileSync(file, 'utf8'), tag)
        } else {
          stage = 'unexpected write'
          assert(!existsSync(file))
          if (decision) {
            stage = 'missing rejection'
            assert(reply.is_error)
            const subject = tool === 'bash' ? 'command' : 'operation'
            assert(outputOf(reply).includes('the user rejected escalating this ' + subject))
          } else {
            stage = 'missing tool output'
            const output = outputOf(reply)
            if (tool === 'bash') {
              // Сбой запуска песочницы не доказывает, что сработал запрет записи.
              stage = 'bash did not start'
              assert(output.split('\n').includes('START-' + tag))
              stage = 'unexpected bash exit status'
              assert(output.trimEnd().endsWith('[exit code: 1]'))
            }
            stage = 'missing read-only denial'
            assert(output.includes('file access denied under read-only mode'))
          }
        }
      } finally {
        await page?.close()
        if (server.exitCode === null) server.kill()
        await exited
        await mock.close()
      }
      stage = 'profile'
      // Первый вход через браузер сохраняет приветствие в ui-settings-general.
      if (saved) {
        const permissions = load(readFileSync(patch, 'utf8')).filter(row => row.id === 'permission')
        assert.deepEqual(permissions, JSON.parse(saved))
      }
    }

    // Одной DSH_PERMISSION_MODE недостаточно, если в профиле уже выбран Full Access.
    const presets = Object.fromEntries(['read-only', 'workspace-write', 'danger-full-access'].map(
      sandbox => [sandbox, { sandbox, approval: sandbox === 'danger-full-access' ? 'never' : 'ask' }]))
    const full = JSON.stringify([{ id: 'permission', config: { presets, defaultPreset: 'danger-full-access' } }])
    for (const saved of [null, full]) {
      for (const operation of ['edit', 'edit-headless', 'hover', 'write', 'bash', 'read', 'headless']) {
        const cli = operation === 'hover' || operation.endsWith('headless')
        if (saved && cli) continue
        const decisions = cli ? [null] : operation === 'read' || operation === 'edit'
          ? ['Reject', 'Allow once'] : [null, 'Reject', 'Allow once']
        for (const decision of decisions) {
          const label = [saved ? 'saved' : 'fresh', operation, decision ?? 'no escalation'].join(' ')
          const started = Date.now()
          const timer = setTimeout(() => {
            console.error('TIMEOUT', label, stage)
            process.exit(1)
          }, 240000)
          try {
            await check(operation, decision, saved, cli)
            console.log('PASS', label, Date.now() - started, 'ms')
          } catch (error) {
            // URL, cookie и содержимое запросов в журнал сборки не попадают.
            console.error(error?.name === 'TimeoutError' ? 'TIMEOUT' : 'FAIL', label, stage, Date.now() - started, 'ms')
            process.exit(1)
          } finally {
            clearTimeout(timer)
          }
        }
      }
    }
    await browser.close()
    JS
  '';
in
# Для bubblewrap нужны пространства имён. Их доступность в сборочном
# окружении зависит от ядра и политики раннера. В госте проверяем dsh как
# обычный пользователь, с теми же ограничениями для всех сценариев.
pkgs.testers.runNixOSTest {
  name = "dsh-controlled";
  nodes.machine = {
    users.users.tester.isNormalUser = true;
    virtualisation = {
      memorySize = 3072;
      cores = 2;
    };
  };
  testScript = ''
    from datetime import timedelta

    machine.wait_for_unit("multi-user.target")
    print(machine.succeed(
        "systemd-run --quiet --pipe --wait --property=PrivateNetwork=yes "
        "--uid=tester --working-directory=/home/tester ${check}",
        timeout=timedelta(minutes=32),
    ))
  '';
}
