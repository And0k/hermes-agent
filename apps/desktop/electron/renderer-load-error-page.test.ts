import assert from 'node:assert/strict'

import { test } from 'vitest'

import {
  buildRendererLoadErrorPage,
  installRendererRecoveryReload,
  loadRendererLoadErrorPage
} from './renderer-load-error-page'

test('error page names the failure and carries a Reload button', () => {
  const html = buildRendererLoadErrorPage({
    errorCode: -6,
    errorDescription: 'The desktop renderer bundle is incomplete after the last update (2 missing file(s)).',
    missingAssets: ['assets/app-C0ffee.js', 'assets/shiki-block-DeadBeef.js'],
    repairHint: 'hermes desktop --force-build'
  })

  assert.match(html, /incomplete after the last update \(2 missing file\(s\)\)/)
  assert.match(html, /-6/)
  assert.match(html, /assets\/app-C0ffee\.js/)
  assert.match(html, /assets\/shiki-block-DeadBeef\.js/)
  assert.match(html, /hermes desktop --force-build/)
  assert.match(html, /location\.reload\(\)/)
})

test('error page reload button asks main instead of navigating to file: itself', () => {
  const html = buildRendererLoadErrorPage({
    errorDescription: 'load failed',
    reloadUrl: 'file:///C:/Hermes%20Agent/dist/index.html'
  })

  // A data: page cannot recover with location.reload() (it would re-render
  // the error page) and Chromium blocks a data: → file: navigation, so the
  // button may only ASK main for the load (see installRendererRecoveryReload).
  assert.match(
    html,
    /location\.replace\("hermes-recover:\/\/reload" \+ "\?target=" \+ encodeURIComponent\("file:\/\/\/C:\/Hermes%20Agent\/dist\/index\.html"\)\)/
  )
  assert.doesNotMatch(html, /location\.replace\("file:/)
  assert.doesNotMatch(html, /location\.reload\(\)/)
})

test('error page escapes HTML in failure details', () => {
  const html = buildRendererLoadErrorPage({
    errorDescription: '<script>alert("pwned")</script>',
    url: 'file:///C:/x/index.html?<b>',
    missingAssets: ['assets/<img src=x onerror=alert(1)>.js']
  })

  assert.doesNotMatch(html, /<script>alert\("pwned"\)<\/script>/)
  assert.match(html, /&lt;script&gt;alert/)
})

test('reloadUrl cannot break out of the inline script block', () => {
  // JSON.stringify alone does not escape '<' — a reloadUrl containing a
  // script-tag sequence would otherwise terminate the inline <script>
  // element and inject markup/script into the error page.
  const html = buildRendererLoadErrorPage({
    errorDescription: 'load failed',
    reloadUrl: 'file:///C:/x/index.html</script><script>alert("pwned")</script>'
  })

  assert.doesNotMatch(html, /<\/script><script>/)
  assert.doesNotMatch(html, /alert\("pwned"\)/)
  // The payload is preserved as inert \u003c escapes inside the JS string.
  assert.match(html, /\\u003c\/script/)
  assert.match(html, /\\u003cscript\\u003ealert/)
})

test('loadRendererLoadErrorPage loads a data: URL and swallows loadURL rejections', async () => {
  const loads: string[] = []

  const win = {
    loadURL: async (url: string) => {
      loads.push(url)
    }
  }

  await loadRendererLoadErrorPage(win, { errorCode: -6, errorDescription: 'torn bundle' })

  assert.equal(loads.length, 1)
  assert.ok(loads[0].startsWith('data:text/html;charset=utf-8,'))
  assert.ok(decodeURIComponent(loads[0]).includes('torn bundle'))

  // A rejected loadURL must not become an unhandled rejection — the white
  // screen is strictly better than a crashed recovery path.
  const rejectingWin = {
    loadURL: async () => {
      throw new Error('boom')
    }
  }

  await assert.doesNotReject(() => loadRendererLoadErrorPage(rejectingWin))
})

function fakeContents() {
  const listeners = new Map<string, ((event: unknown, legacyUrl?: string) => void)[]>()
  const loads: string[] = []

  return {
    loads,
    contents: {
      on(event: string, listener: (event: unknown, legacyUrl?: string) => void) {
        listeners.set(event, [...(listeners.get(event) ?? []), listener])

        return this
      },
      removeListener(event: string, listener: (event: unknown, legacyUrl?: string) => void) {
        listeners.set(
          event,
          (listeners.get(event) ?? []).filter(l => l !== listener)
        )

        return this
      },
      async loadURL(url: string) {
        loads.push(url)
      }
    },
    emit(event: string, payload: unknown, legacyUrl?: string) {
      for (const listener of listeners.get(event) ?? []) {
        listener(payload, legacyUrl)
      }
    },
    count(event: string) {
      return (listeners.get(event) ?? []).length
    }
  }
}

const tick = () => new Promise(resolve => setImmediate(resolve))

test('a recovery reload request loads the renderer bundle instead of being dropped', async () => {
  const fake = fakeContents()
  const logs: string[] = []
  installRendererRecoveryReload(fake.contents, { log: line => logs.push(line) })

  // Exactly what the recovery page does on click.
  const requested = 'hermes-recover://reload?target=' + encodeURIComponent('file:///opt/hermes/dist/index.html')

  let prevented = false

  fake.emit('will-navigate', { url: requested, preventDefault: () => (prevented = true) })
  await tick()

  assert.equal(prevented, true)
  assert.deepEqual(fake.loads, ['file:///opt/hermes/dist/index.html'])
  assert.match(logs.join('\n'), /reloading|loading .*index\.html/)
})

test('a reload request to something other than the bundle is refused', async () => {
  const fake = fakeContents()
  const logs: string[] = []
  installRendererRecoveryReload(fake.contents, { log: line => logs.push(line) })

  fake.emit('will-navigate', {
    url: 'hermes-recover://reload?target=' + encodeURIComponent('http://evil.example/x.html'),
    preventDefault: () => {}
  })
  fake.emit('will-navigate', { url: 'hermes-recover://reload', preventDefault: () => {} })
  await tick()

  assert.deepEqual(fake.loads, [])
  assert.match(logs.join('\n'), /refused/)
})

test('the bridge leaves ordinary navigation alone', async () => {
  const fake = fakeContents()
  installRendererRecoveryReload(fake.contents, {})

  let prevented = false

  fake.emit('will-navigate', {
    url: 'file:///opt/hermes/dist/index.html',
    preventDefault: () => (prevented = true)
  })
  await tick()

  assert.equal(prevented, false)
  assert.deepEqual(fake.loads, [])
})

test('disposing the bridge stops it answering reload requests', async () => {
  const fake = fakeContents()
  const dispose = installRendererRecoveryReload(fake.contents, {})

  assert.equal(fake.count('will-navigate'), 1)
  dispose()
  assert.equal(fake.count('will-navigate'), 0)

  fake.emit('will-navigate', {
    url: 'hermes-recover://reload?target=' + encodeURIComponent('file:///opt/hermes/dist/index.html'),
    preventDefault: () => {}
  })
  await tick()

  assert.deepEqual(fake.loads, [])
})
