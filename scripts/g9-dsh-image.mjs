// Проба Files API без сессии агента. Плагин подключает g9-dsh-image.py из just g9-dsh-image.
import { randomUUID } from 'node:crypto'
import { readFile, writeFile } from 'node:fs/promises'
import { createRequire } from 'node:module'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import assert from 'node:assert/strict'

export const name = 'g9-dsh-image'
const api = 'https://api.deepseek.com/anthropic/v1/'
const model = 'deepseek-flash'
const prompt = 'Read the five colored squares from left to right. Reply with exactly five uppercase letters and no spaces. R red, G green, B blue, M magenta, Y yellow.'

// Пропускаем одну загрузку и одно сообщение с полученным file_id.
// В частности, запрещены очистка квоты, повторная загрузка и откат на base64.
function transport(send) {
  let id
  const state = { stage: 'UPLOAD' }
  state.fetch = async (input, init = {}) => {
    const url = String(input)
    if (url === 'https://api.deepseek.com/models' && (init.method ?? 'GET') === 'GET') {
      return send(input, { ...init, redirect: 'error' })
    }
    if (state.failed) throw new Error(state.stage)
    state.failed = true
    const stage = state.stage
    state.stage = 'PROTOCOL'
    assert.equal(init.method, 'POST')
    assert.equal(init.redirect, 'error')
    const beta = init.headers.get?.('anthropic-beta') ?? init.headers['anthropic-beta']
    assert.equal(beta, 'files-api-2025-04-14')
    if (stage === 'UPLOAD') {
      assert.equal(url, api + 'files')
      assert.equal(init.body.get('expires_after[seconds]'), '3600')
      assert.ok(init.body.get('file').size > 0)
    } else {
      assert.equal(stage, 'MESSAGES')
      assert.equal(url, api + 'messages')
      const body = JSON.parse(init.body)
      assert.equal(body.model, model)
      for (const key of ['tools', 'system', 'dsh_session_log', 'dsh_plugin_packages']) {
        assert.ok(!(key in body))
      }
      assert.equal(body.messages.length, 1)
      const [message] = body.messages
      assert.equal(message.role, 'user')
      // Адаптер dsh добавляет к картинке её контрольную сумму и размеры.
      assert.equal(message.content.length, 3)
      const [text, preview, image] = message.content
      assert.equal(text.type, 'text')
      assert.equal(text.text, prompt)
      assert.equal(preview.type, 'text')
      assert.match(preview.text, /^Image sha256:[0-9a-f]{64}; request preview 576x128px\./)
      assert.ok(!preview.text.includes('/home/'))
      assert.equal(image.type, 'image')
      assert.deepEqual(image.source, { type: 'file', file_id: id })
    }
    state.stage = 'TRANSPORT'
    const response = await send(input, init)
    if (!response.ok) {
      state.stage = stage
      throw new Error(stage)
    }
    if (stage === 'UPLOAD') {
      id = (await response.clone().json()).id
      assert.ok(typeof id === 'string' && id.length > 0)
      state.stage = 'MESSAGES'
    } else {
      state.stage = 'STREAM'
    }
    state.failed = false
    return response
  }
  return state
}

async function probe(ctx, state) {
  await ctx.get('loader')?.await()
  const data = await readFile(new URL('./sample.png', import.meta.url))
  const attachment = await ctx.attachments.saveImage({ data, mediaType: 'image/png' })
  const stream = ctx.llm.stream({
    provider: 'deepseek-official', model, reasoningEffort: 'off', maxTokens: 32,
    messages: [{
      role: 'user', id: randomUUID(), source: { kind: 'user' },
      content: [{ type: 'text', text: prompt }, { type: 'image', attachment }],
    }],
  })
  let answer = ''
  let stopped = false
  for await (const chunk of stream) {
    if (chunk.type === 'text-delta') answer += chunk.text
    if (chunk.type === 'finish') stopped = chunk.reason.kind === 'stop'
  }
  assert.equal(state.stage, 'STREAM')
  assert.ok(!state.failed)
  assert.ok(stopped && /^[RGBYM]{5}$/.test(answer.trim()))
  return answer.trim()
}

export function apply(ctx) {
  const exit = ctx.get('appExit')
  const state = transport(globalThis.fetch)
  globalThis.fetch = state.fetch
  const finish = (code, mark) => process.stdout.write('G9_IMAGE ' + mark + '\n', () => exit(code))
  void probe(ctx, state).then(answer => finish(0, answer), () => finish(1, state.stage))
}

// Только self-test. Настоящие адаптер и хранилище вложений, транспорт полностью локальный.
export async function selfTest(root) {
  const require = createRequire(join(root, 'package.json'))
  const load = name => import(pathToFileURL(require.resolve('@deepseek-ai/' + name)))
  const calls = []
  const mock = async (url, init) => {
    if (String(url) === 'https://api.deepseek.com/models') {
      return Response.json({ data: [{
        id: model, input_modalities: ['text', 'image'], api_capabilities: { anthropic_messages: {} },
      }] })
    }
    calls.push([url, init])
    if (String(url) === api + 'files') {
      const file = init.body.get('file')
      return Response.json({
        id: 'file-test', type: 'file', filename: file.name, size_bytes: file.size,
        mime_type: file.type, created_at: new Date().toISOString(),
      })
    }
    assert.equal(String(url), api + 'messages')
    const events = [
      { type: 'message_start', message: { id: 'msg_1', model, usage: { input_tokens: 12, output_tokens: 1 } } },
      { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } },
      { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: 'RGBYM' } },
      { type: 'content_block_stop', index: 0 },
      { type: 'message_delta', delta: { stop_reason: 'end_turn' }, usage: { output_tokens: 5 } },
      { type: 'message_stop' },
    ]
    return new Response(events.map(e => 'event: ' + e.type + '\ndata: ' + JSON.stringify(e) + '\n\n').join(''),
      { headers: { 'content-type': 'text/event-stream' } })
  }
  globalThis.fetch = mock
  process.env.DEEPSEEK_API_KEY = '<test>'
  const { boot, loadOverlayPatches } = await load('dsh-app-boot')
  const config = join(process.cwd(), 'cordis.yml')
  await writeFile(config, [
    '- id: llm', "  name: '@deepseek-ai/dsh-llm'",
    '- id: llm-deepseek', "  name: '@deepseek-ai/dsh-llm-deepseek-api-key'",
    '- id: attachment-local', "  name: '@deepseek-ai/dsh-attachment-local'",
  ].join('\n'))
  const patches = loadOverlayPatches('g9', join(process.cwd(), 'probe.yml'))
  const exit = Promise.withResolvers()
  const ctx = await boot('g9', config, patches, host => host.provide('appExit', exit.resolve),
    pathToFileURL(join(root, 'package.json')).href)
  try {
    assert.equal(await exit.promise, 0)
    assert.equal(calls.length, 2)
    const [upload, messages] = calls
    await assert.rejects(transport(mock).fetch(...messages))
    await assert.rejects(transport(mock).fetch(api + 'files/file-test', { method: 'DELETE' }))
    const full = transport(async () => new Response(null, { status: 413 }))
    await assert.rejects(full.fetch(...upload))
    await assert.rejects(full.fetch(...messages))
    assert.equal(full.stage, 'UPLOAD')
    const [url, init] = messages
    const unavailable = transport((input, options) => String(input) === api + 'files'
      ? mock(input, options) : new Response(null, { status: 503 }))
    await unavailable.fetch(...upload)
    await assert.rejects(unavailable.fetch(...messages))
    assert.equal(unavailable.stage, 'MESSAGES')
    for (const source of [{ type: 'base64', data: 'test' }, { type: 'file', file_id: 'other' }]) {
      const guard = transport(mock)
      await guard.fetch(...upload)
      const body = JSON.parse(init.body)
      body.messages[0].content[2].source = source
      await assert.rejects(guard.fetch(url, { ...init, body: JSON.stringify(body) }))
    }
    assert.equal(calls.length, 5)
  } finally {
    await ctx.fiber.dispose()
  }
}
