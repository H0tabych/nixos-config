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
    set --
    ${adapter.shell}
    for arg in "''${extra_env[@]}"; do
      if [[ "$arg" != --env ]]; then export "$arg"; fi
    done
    # У тестовой службы только loopback. У каждого сервера свой свободный порт.
    test "''${extra_bin_args[-2]}" = --port
    extra_bin_args[-1]=0

    timeout 300s node --expose-internals --input-type=module - "$bin" "''${extra_bin_args[@]}" <<'JS'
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
    const [bin, ...args] = process.argv.slice(2)
    const browser = await chromium.launch({ headless: true })
    let stage
    async function check(tool, decision, saved) {
      stage = 'setup'
      const dir = mkdtempSync(process.env.TMPDIR + '/project-')
      const file = dir + '/proof'
      const tag = crypto.randomUUID()
      const home = process.env.DSH_HOME + '-' + tag
      const profile = home + '/profiles/web'
      const patch = profile + '/cordis.patch.yml'
      if (saved) {
        mkdirSync(profile, { recursive: true })
        writeFileSync(patch, saved)
      }
      const input = tool === 'write'
        ? { file_path: 'proof', content: tag }
        : { command: 'echo START-' + tag + '; printf %s ' + tag + ' > proof', description: 'Write a test marker' }
      if (decision) Object.assign(input, { sandbox_permissions: 'workspace-write', justification: 'Test ' + tag })
      const mock = await startMockLlmServer({
        host: '127.0.0.1', port: 0, sequence: ['tool_call_success', 'success'], repeatLast: true,
        toolName: tool, toolArguments: JSON.stringify(input),
      })
      const server = spawn(bin, args, {
        cwd: dir, stdio: ['ignore', 'pipe', 'pipe'],
        env: { ...process.env, HOME: dir, DSH_HOME: home, DEEPSEEK_BASE_URL: mock.baseURL },
      })
      const exited = once(server, 'exit')
      let page
      try {
        stage = 'start'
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
        page = await browser.newPage({ locale: 'en-US', viewport: { width: 1680, height: 1000 } })
        page.setDefaultTimeout(15000)
        // Увидев offline, dsh останавливает даже локальный
        // канал подтверждений. Сообщаем браузеру состояние обычного сеанса хоста.
        await page.addInitScript(() => {
          Object.defineProperty(navigator, 'onLine', { get: () => true })
        })
        await page.goto(url)
        stage = 'workspace'
        await page.getByRole('button', { name: 'Continue', exact: true }).click()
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
              payload: { args: { request: { sessionId, timeoutMs: 15000 } } },
            }),
          })
          return (await response.json()).result.value.reason
        }, sessionId)
        if (decision) {
          stage = 'pending approval'
          assert.equal(await wait(), 'input-required')
          const panel = page.locator('[data-approval-key]')
          await panel.waitFor()
          assert((await panel.textContent()).includes(tag))
          assert(!existsSync(file))
          await panel.getByRole('button', { name: decision, exact: true }).click()
          await panel.waitFor({ state: 'detached' })
        }
        stage = 'idle'
        assert.equal(await wait(), 'idle')
        stage = 'missing tool result'
        const reply = mock.requests.flatMap(r => r.body.messages).flatMap(m => m.content)
          .find(c => c.type === 'tool_result' && c.tool_use_id === 'mock-call-1')
        assert(reply)
        if (decision === 'Allow once') {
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
          } else {
            stage = 'missing tool output'
            const output = typeof reply.content === 'string' ? reply.content
              : reply.content.map(c => c.text).join('\n')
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
        server.kill()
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
      for (const tool of ['write', 'bash']) {
        for (const decision of [null, 'Reject', 'Allow once']) {
          const label = [saved ? 'saved' : 'fresh', tool, decision ?? 'no request'].join(' ')
          try {
            await check(tool, decision, saved)
            console.log('PASS', label)
          } catch {
            // URL, cookie и содержимое запросов в журнал сборки не попадают.
            console.error('FAIL', label, stage)
            process.exit(1)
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
        timeout=timedelta(minutes=6),
    ))
  '';
}
