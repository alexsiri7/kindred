import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Session } from '@supabase/supabase-js'
import { api, ApiError } from '../client'
import { useAuth } from '../../store/auth'

const fetchMock = vi.fn<typeof fetch>()

const sentHeaders = () => new Headers(fetchMock.mock.calls[0][1]?.headers)

describe('api client', () => {
  beforeEach(() => {
    fetchMock.mockReset()
    fetchMock.mockResolvedValue(new Response('{}'))
    vi.stubGlobal('fetch', fetchMock)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
    useAuth.setState({ session: null })
  })

  it('sends the access token when signed in', async () => {
    useAuth.setState({
      session: { access_token: 'tok' } as unknown as Session,
    })

    await api.get('/entries')

    expect(sentHeaders().get('Authorization')).toBe('Bearer tok')
  })

  it('sends no Authorization header when signed out', async () => {
    await api.get('/entries')

    expect(sentHeaders().has('Authorization')).toBe(false)
  })

  it('posts the body as JSON', async () => {
    await api.post('/search', { q: 'x' })

    const [url, init] = fetchMock.mock.calls[0]
    expect(String(url).endsWith('/search')).toBe(true)
    expect(init?.method).toBe('POST')
    expect(init?.body).toBe('{"q":"x"}')
    expect(sentHeaders().get('Content-Type')).toBe('application/json')
  })

  it('rejects with the status and body of a failed response', async () => {
    fetchMock.mockResolvedValue(new Response('slow down', { status: 429 }))

    const error = await api.get('/entries').catch((e: unknown) => e)

    expect(error).toBeInstanceOf(ApiError)
    expect(error).toMatchObject({ status: 429, message: 'slow down' })
  })

  it('resolves to undefined for an empty 204 response', async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }))

    await expect(api.delete('/entries/e1')).resolves.toBeUndefined()
  })
})
