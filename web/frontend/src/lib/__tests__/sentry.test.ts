import * as Sentry from '@sentry/react'
import { afterEach, expect, it, vi } from 'vitest'
import { scrubOptions } from '../sentry'

// Assembled at runtime so no stack frame or source line can contain it.
const SECRET = ['canary', 'journal', 'text'].join('-')

afterEach(async () => {
  await Sentry.close()
  vi.unstubAllGlobals()
  window.history.replaceState({}, '', '/')
})

it('sends errors and traces to Sentry without journal content or search text', async () => {
  const sent: string[] = []
  vi.stubGlobal('fetch', async () => new Response('{}', { status: 400 }))
  window.history.replaceState({}, '', `/app/search?q=${SECRET}`)
  Sentry.init({
    dsn: 'https://key@o1.ingest.sentry.io/1',
    integrations: [Sentry.browserTracingIntegration()],
    tracesSampleRate: 1,
    transport: (options) =>
      Sentry.createTransport(options, async (request) => {
        sent.push(String(request.body))
        return {}
      }),
    ...scrubOptions,
  })

  await fetch(`http://api.test/search?q=${SECRET}`)
  window.history.pushState({}, '', `/app/search?q=${SECRET}#${SECRET}`)
  console.error(SECRET)
  Sentry.startSpan({ name: `GET /search?q=${SECRET}`, attributes: { 'http.query': SECRET } }, () => {})
  Sentry.captureException(new TypeError(SECRET))
  Sentry.captureException({ detail: SECRET })
  Sentry.getActiveSpan()?.end()
  await vi.waitFor(() => expect(sent.join('\n')).toContain('"type":"transaction"'), 3000)
  await Sentry.flush(1000)

  const payload = sent.join('\n')
  expect(payload).toContain('"type":"TypeError"')
  expect(payload).toContain('http://api.test/search')
  expect(payload).toContain('"frames"')
  expect(payload).not.toContain(SECRET)
})
