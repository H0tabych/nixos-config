# R9.12, AI-A16, AI-A17. Интерфейс загружается даже при сломанном пресете.
# До первого запроса к модели нужно пройти ещё и session/create.
{ pkgs, ... }:
let
  policy = pkgs.callPackage ../modules/ai/_agents-tools-dsh-policy.nix { };
  dsh = pkgs.deepseek-harness;
in
pkgs.runCommand "dsh-web-session"
  {
    nativeBuildInputs = [ pkgs.nodejs ];
    PLAYWRIGHT_BROWSERS_PATH = pkgs.playwright-driver.browsers;
  }
  ''
    export HOME="$TMPDIR/home" XDG_RUNTIME_DIR="$TMPDIR/runtime" XDG_STATE_HOME="$TMPDIR/state"
    export DSH_HOME="$TMPDIR/profile" DSH_AGENTS_HOME="$TMPDIR/agents"
    mkdir -m 700 "$HOME" "$XDG_RUNTIME_DIR" "$TMPDIR/project"
    cd "$TMPDIR/project"

    timeout 120s node --expose-internals --input-type=module <<'JS'
    import assert from 'node:assert/strict'
    import { spawn } from 'node:child_process'
    import { createRequire } from 'node:module'
    import { createInterface } from 'node:readline'
    import { chromium } from '${pkgs.playwright-test}/lib/node_modules/playwright-core/index.mjs'

    const require = createRequire('${dsh}/libexec/dsh/package.json')
    const { startMockLlmServer } = await import(require.resolve('@deepseek-ai/dsh-llm-mock-server'))
    const mock = await startMockLlmServer({
      host: '127.0.0.1', port: 0, sequence: ['success'], repeatLast: true, successText: 'session-ok',
    })
    const child = spawn('${dsh}/bin/dsh', [
      '--profile', 'web', '--patch', '${policy}', '--no-open', '--port', '0',
    ], {
      env: { ...process.env, DEEPSEEK_BASE_URL: mock.baseURL, DEEPSEEK_API_KEY: '<test>' },
      stdio: ['ignore', 'pipe', 'pipe'],
    })

    // Ссылка с одноразовым токеном остаётся внутри процесса проверки.
    let stage = 'start'
    let browser
    try {
      const url = await new Promise((resolve, reject) => {
        for (const input of [child.stdout, child.stderr]) {
          createInterface({ input }).on('line', line => {
            const match = line.match(/dsh web: (http:\/\/127\.0\.0\.1:\d+\/\?token=[\w-]+)$/)
            if (match) resolve(match[1])
          })
        }
        child.once('error', reject)
        child.once('exit', () => reject(new Error()))
      })
      stage = 'web UI'
      browser = await chromium.launch({ headless: true })
      const page = await browser.newPage({ locale: 'en-US', viewport: { width: 1680, height: 1000 } })
      let pageErrors = 0
      page.on('pageerror', () => pageErrors++)
      await page.goto(url)
      await page.getByRole('button', { name: 'New session', exact: true }).first().waitFor()

      const rpc = (method, request) => page.evaluate(async ({ method, request }) => {
        const response = await fetch('/api/' + method, {
          method: 'POST', headers: { 'content-type': 'application/json' },
          body: JSON.stringify({
            type: 'client-request', rpcId: crypto.randomUUID(), method, payload: { args: { request } },
          }),
        })
        const { result } = await response.json()
        if (!response.ok || !result.ok) throw new Error()
        return result.value
      }, { method, request })

      for (const agentPreset of [undefined, 'standard', 'ptc', 'minimal', 'cordis']) {
        const label = agentPreset ?? 'default'
        stage = 'session/create (' + label + ')'
        const created = await rpc('session/create', agentPreset ? { agentPreset } : {})
        assert(created.sessionId)
        assert.equal(created.agentPreset, agentPreset ?? 'standard')
        // Запрос к заглушке нужен в обоих пресетах, которых касается патч.
        if (agentPreset !== undefined && agentPreset !== 'cordis') continue
        const { sessionId } = created
        const start = mock.requests.length
        stage = 'session/prompt (' + label + ')'
        const result = await rpc('session/prompt', {
          sessionId, requestId: crypto.randomUUID(), mode: 'queue', content: [{ type: 'text', text: 'test' }],
        })
        assert(result.accepted)
        stage = 'session/wait (' + label + ')'
        const { reason, output } = await rpc('session/wait', { sessionId, timeoutMs: 20000 })
        assert.equal(reason, 'idle')
        assert(JSON.stringify(output.records).includes('session-ok'))

        // Помимо основного запроса возможен отдельный запрос заголовка.
        stage = 'tools (' + label + ')'
        const main = mock.requests.slice(start).find(r => r.body.tools?.length)
        assert(main)
        const names = new Set(main.body.tools.map(tool => tool.name))
        assert(names.has('web_search') && names.has('web_fetch'))
        assert(!names.has('plugin_manager') && !names.has('plugin_market'))
      }
      stage = 'privacy'
      for (const { body } of mock.requests) {
        assert(!('dsh_session_log' in body) && !('dsh_plugin_packages' in body))
      }
      stage = 'page errors'
      assert.equal(pageErrors, 0)
    } catch {
      console.error('dsh-web-session: ошибка на этапе ' + stage)
      process.exitCode = 1
    } finally {
      if (browser) await browser.close()
      child.kill()
      await mock.close()
    }
    JS
    touch "$out"
  ''
