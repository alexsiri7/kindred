import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Mock } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'

const { apiGet, apiPost, apiPatch, apiDelete, signOut } = vi.hoisted(() => ({
  apiGet: vi.fn(),
  apiPost: vi.fn(),
  apiPatch: vi.fn(),
  apiDelete: vi.fn(),
  signOut: vi.fn(),
}))

vi.mock('../../api/client', () => ({
  api: {
    get: apiGet,
    post: apiPost,
    patch: apiPatch,
    delete: apiDelete,
  },
}))

vi.mock('../../lib/supabase', () => ({
  supabase: { auth: { signOut } },
}))

import type { ConnectorTokenSummary } from '../../api/client'
import { Settings } from '../Settings'

const SETTINGS_RESPONSE = {
  timezone: 'UTC',
  transcript_enabled: true,
  crisis_disclaimer_acknowledged_at: null,
}

const ACTIVE_TOKEN: ConnectorTokenSummary = {
  id: 'tok-active-1',
  created_at: '2026-04-01T00:00:00Z',
  last_used_at: null,
  expires_at: '2099-08-01T00:00:00Z',
  revoked_at: null,
}

const REVOKED_TOKEN: ConnectorTokenSummary = {
  id: 'tok-revoked-1',
  created_at: '2026-03-01T00:00:00Z',
  last_used_at: '2026-04-15T12:00:00Z',
  expires_at: '2026-06-01T00:00:00Z',
  revoked_at: '2026-04-20T09:00:00Z',
}

const mockEndpoints = (tokens: ConnectorTokenSummary[] = []) => {
  apiGet.mockImplementation(async (path: string) => {
    if (path === '/settings') return SETTINGS_RESPONSE
    if (path === '/connect/tokens') return tokens
    throw new Error(`unexpected GET ${path}`)
  })
}

describe('Settings — connector tokens section', () => {
  beforeEach(() => {
    apiGet.mockReset()
    apiPost.mockReset()
    apiPatch.mockReset()
    apiDelete.mockReset()
    vi.spyOn(window, 'confirm').mockReturnValue(true)
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('renders the empty state when there are no tokens', async () => {
    mockEndpoints([])
    render(<Settings />)
    expect(await screen.findByText(/no tokens yet/i)).toBeInTheDocument()
  })

  it('renders the spec page title', async () => {
    mockEndpoints([])
    render(<Settings />)
    expect(
      await screen.findByRole('heading', { name: /^Settings$/i }),
    ).toBeInTheDocument()
  })

  it('toggling Save transcripts patches /settings with transcript_enabled', async () => {
    mockEndpoints([])
    apiPatch.mockResolvedValueOnce({
      ...SETTINGS_RESPONSE,
      transcript_enabled: false,
    })

    render(<Settings />)

    const label = await screen.findByText(/On — summary \+ transcript/i)
    fireEvent.click(label.closest('label')!)

    await waitFor(() => {
      expect(apiPatch).toHaveBeenCalledWith('/settings', {
        transcript_enabled: false,
      })
    })
  })

  it('renders an active token row with status, created date, and last used', async () => {
    mockEndpoints([ACTIVE_TOKEN])
    render(<Settings />)
    expect(await screen.findByText(/Active/)).toBeInTheDocument()
    expect(screen.getByText(/Last used never/i)).toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: /^Revoke$/ }),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: /Revoke and reissue/i }),
    ).toBeInTheDocument()
  })

  it('renders a revoked token row without action buttons', async () => {
    mockEndpoints([REVOKED_TOKEN])
    render(<Settings />)
    expect(await screen.findByText(/Revoked/)).toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: /^Revoke$/ }),
    ).not.toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: /Revoke and reissue/i }),
    ).not.toBeInTheDocument()
  })

  it('revokes a token and refreshes the list', async () => {
    mockEndpoints([ACTIVE_TOKEN])
    apiPost.mockResolvedValueOnce({})

    render(<Settings />)
    const revokeButton = await screen.findByRole('button', { name: /^Revoke$/ })

    fireEvent.click(revokeButton)

    await waitFor(() => {
      expect(apiPost).toHaveBeenCalledWith(
        `/connect/tokens/${ACTIVE_TOKEN.id}/revoke`,
      )
    })
    // /settings on initial load + /connect/tokens on initial load + refresh
    await waitFor(() => {
      const tokenCalls = (apiGet as Mock).mock.calls.filter(
        (c) => c[0] === '/connect/tokens',
      )
      expect(tokenCalls.length).toBeGreaterThanOrEqual(2)
    })
  })

  it('reissues a token and surfaces the new value', async () => {
    mockEndpoints([ACTIVE_TOKEN])
    apiPost
      .mockResolvedValueOnce({}) // revoke
      .mockResolvedValueOnce({
        // mint
        token: 'kdr_new_token_value_12345',
        created_at: '2026-05-04T00:00:00Z',
        expires_at: '2099-08-02T00:00:00Z',
      })

    render(<Settings />)
    const reissueButton = await screen.findByRole('button', {
      name: /Revoke and reissue/i,
    })

    fireEvent.click(reissueButton)

    await waitFor(() => {
      expect(apiPost).toHaveBeenNthCalledWith(
        1,
        `/connect/tokens/${ACTIVE_TOKEN.id}/revoke`,
      )
    })
    await waitFor(() => {
      expect(apiPost).toHaveBeenNthCalledWith(2, '/connect/token')
    })
    expect(
      await screen.findByText(/kdr_new_token_value_12345/),
    ).toBeInTheDocument()
  })

  it('surfaces the reissued token without waiting for the follow-up list refresh', async () => {
    let tokenCalls = 0
    apiGet.mockImplementation((path: string) => {
      if (path === '/settings') return Promise.resolve(SETTINGS_RESPONSE)
      if (path === '/connect/tokens') {
        tokenCalls += 1
        if (tokenCalls === 1) return Promise.resolve([ACTIVE_TOKEN])
        return new Promise(() => {})
      }
      return Promise.reject(new Error(`unexpected GET ${path}`))
    })
    apiPost
      .mockResolvedValueOnce({})
      .mockResolvedValueOnce({
        token: 'kdr_new_token_value_12345',
        created_at: '2026-05-04T00:00:00Z',
        expires_at: '2099-08-02T00:00:00Z',
      })

    render(<Settings />)
    const reissueButton = await screen.findByRole('button', {
      name: /Revoke and reissue/i,
    })

    fireEvent.click(reissueButton)

    expect(
      await screen.findByText(/kdr_new_token_value_12345/),
    ).toBeInTheDocument()
    await waitFor(() => {
      expect(tokenCalls).toBe(2)
    })
  })
})

describe('Settings — delete account', () => {
  beforeEach(() => {
    apiGet.mockReset()
    apiDelete.mockReset()
    signOut.mockReset()
    vi.spyOn(window, 'confirm').mockReturnValue(true)
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('ends the local session after deleting the account', async () => {
    mockEndpoints([])
    apiDelete.mockResolvedValueOnce(undefined)
    render(<Settings />)

    fireEvent.click(
      await screen.findByRole('button', { name: /Delete everything/i }),
    )

    await waitFor(() => expect(signOut).toHaveBeenCalled())
    expect(apiDelete).toHaveBeenCalledWith('/account')
    // The delete request is authenticated by the session signOut() ends.
    expect(apiDelete.mock.invocationCallOrder[0]).toBeLessThan(
      signOut.mock.invocationCallOrder[0],
    )
  })
})

describe('Settings — export', () => {
  const createObjectURL = vi.fn()

  beforeEach(() => {
    apiGet.mockReset()
    createObjectURL.mockReset()
    // jsdom has no URL.createObjectURL.
    Object.assign(URL, { createObjectURL })
  })

  afterEach(() => {
    Reflect.deleteProperty(URL, 'createObjectURL')
  })

  it('says so and downloads nothing when the export fails', async () => {
    mockEndpoints([]) // GET /export rejects
    render(<Settings />)

    fireEvent.click(
      await screen.findByRole('button', { name: /Export as JSON/i }),
    )

    expect(await screen.findByRole('alert')).toHaveTextContent(
      /nothing was downloaded/i,
    )
    expect(createObjectURL).not.toHaveBeenCalled()
    expect(
      screen.getByRole('heading', { name: /^Settings$/i }),
    ).toBeInTheDocument()
  })
})

describe('Settings — request timing and section mount order', () => {
  beforeEach(() => {
    apiGet.mockReset()
  })

  it('starts the token request on page mount before settings resolve and mounts sections only after', async () => {
    let resolveSettings!: (value: typeof SETTINGS_RESPONSE) => void
    const settingsPending = new Promise<typeof SETTINGS_RESPONSE>((resolve) => {
      resolveSettings = resolve
    })

    apiGet.mockImplementation((path: string) => {
      if (path === '/settings') return settingsPending
      if (path === '/connect/tokens') return Promise.resolve([ACTIVE_TOKEN])
      throw new Error(`unexpected GET ${path}`)
    })

    render(<Settings />)

    expect(screen.getByText(/Loading…/)).toBeInTheDocument()
    expect(apiGet).toHaveBeenNthCalledWith(1, '/settings')
    expect(apiGet).toHaveBeenNthCalledWith(2, '/connect/tokens')
    expect(screen.queryByText(/Connector tokens/i)).not.toBeInTheDocument()
    expect(screen.queryByText(/Export everything/i)).not.toBeInTheDocument()
    expect(screen.queryByText(/Delete account/i)).not.toBeInTheDocument()

    resolveSettings(SETTINGS_RESPONSE)

    expect(await screen.findByText(/Active/)).toBeInTheDocument()
    expect(screen.getByText(/Export everything/i)).toBeInTheDocument()
    expect(screen.getByText(/Delete account/i)).toBeInTheDocument()
    const tokenCalls = (apiGet as Mock).mock.calls.filter(
      (c) => c[0] === '/connect/tokens',
    )
    expect(tokenCalls).toHaveLength(1)
  })
})
