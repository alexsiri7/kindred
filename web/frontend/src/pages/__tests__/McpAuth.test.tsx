import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'

const { signInWithOAuth, onAuthStateChange, getSession } = vi.hoisted(() => ({
  signInWithOAuth: vi.fn(),
  onAuthStateChange: vi.fn(() => ({ data: { subscription: { unsubscribe: vi.fn() } } })),
  getSession: vi.fn(async (): Promise<{ data: { session: { access_token: string } | null } }> => ({
    data: { session: null },
  })),
}))
vi.mock('../../lib/supabase', () => ({
  supabase: { auth: { signInWithOAuth, onAuthStateChange, getSession } },
}))

import { McpAuth, safeRedirect } from '../McpAuth'

function setSearch(search: string) {
  Object.defineProperty(window, 'location', {
    value: { ...window.location, search },
    writable: true,
    configurable: true,
  })
}

function wasFetched(path: string): boolean {
  const mockFetch = fetch as unknown as ReturnType<typeof vi.fn>
  return mockFetch.mock.calls.some((call) => String(call[0]).endsWith(path))
}

describe('safeRedirect', () => {
  it('throws for a javascript: URL', () => {
    expect(() => safeRedirect('javascript:alert(1)')).toThrow()
  })

  it('throws for a data: URL', () => {
    expect(() => safeRedirect('data:text/html,x')).toThrow()
  })

  it('throws for a non-loopback http: URL', () => {
    expect(() => safeRedirect('http://evil.example')).toThrow()
  })

  it('passes through an https: URL', () => {
    expect(safeRedirect('https://claude.ai/cb?code=x')).toBe('https://claude.ai/cb?code=x')
  })

  it('passes through a loopback http: URL', () => {
    expect(safeRedirect('http://127.0.0.1:1234/cb')).toBe('http://127.0.0.1:1234/cb')
  })
})

describe('McpAuth consent screen', () => {
  const flowInfo = { client_name: 'Claude', redirect_host: 'claude.ai' }

  beforeEach(() => {
    sessionStorage.setItem('mcp_flow_id', 'flow-123')
    setSearch('')
    getSession.mockResolvedValue({
      data: { session: { access_token: 'tok-abc' } },
    })
    vi.stubGlobal(
      'fetch',
      vi.fn(async (url: string) => {
        if (url.endsWith('/oauth/flow-info')) {
          return new Response(JSON.stringify(flowInfo), { status: 200 })
        }
        if (url.endsWith('/oauth/code-from-session')) {
          return new Response(
            JSON.stringify({ redirect_url: 'https://claude.ai/cb?code=xyz' }),
            { status: 200 },
          )
        }
        throw new Error(`unexpected fetch to ${url}`)
      }),
    )
  })

  afterEach(() => {
    sessionStorage.clear()
    vi.unstubAllGlobals()
    vi.clearAllMocks()
  })

  it('shows the consent card with the client name and redirect host, without completing the flow', async () => {
    render(<McpAuth />)
    await waitFor(() => expect(screen.getByText('Claude')).toBeInTheDocument())
    expect(screen.getByText('claude.ai')).toBeInTheDocument()

    expect(wasFetched('/oauth/code-from-session')).toBe(false)
  })

  it('does not POST code-from-session when Deny is clicked', async () => {
    render(<McpAuth />)
    await waitFor(() => expect(screen.getByText('Claude')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /deny/i }))

    expect(wasFetched('/oauth/code-from-session')).toBe(false)
    expect(sessionStorage.getItem('mcp_flow_id')).toBeNull()
  })

  it('POSTs code-from-session only after Allow is clicked', async () => {
    render(<McpAuth />)
    await waitFor(() => expect(screen.getByText('Claude')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /allow/i }))

    await waitFor(() => expect(wasFetched('/oauth/code-from-session')).toBe(true))
  })
})
