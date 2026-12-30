import { describe, expect, it } from 'vitest'
import type { ConnectorTokenSummary } from '../../api/client'
import { tokenStatus } from '../connectorTokens'

const NOW = new Date('2026-06-01T12:00:00Z')

const makeToken = (
  overrides: Partial<ConnectorTokenSummary> = {},
): ConnectorTokenSummary => ({
  id: 'tok-1',
  created_at: '2026-01-01T00:00:00Z',
  last_used_at: null,
  expires_at: '2026-07-01T00:00:00Z',
  revoked_at: null,
  ...overrides,
})

describe('tokenStatus', () => {
  it('returns revoked for a revoked token with future expiry', () => {
    const token = makeToken({
      revoked_at: '2026-05-01T00:00:00Z',
      expires_at: '2026-07-01T00:00:00Z',
    })
    expect(tokenStatus(token, NOW)).toBe('revoked')
  })

  it('returns expired for an unrevoked token past expiry', () => {
    const token = makeToken({
      revoked_at: null,
      expires_at: '2026-06-01T11:59:59Z',
    })
    expect(tokenStatus(token, NOW)).toBe('expired')
  })

  it('returns active for an unrevoked token before expiry', () => {
    const token = makeToken({
      revoked_at: null,
      expires_at: '2026-06-01T12:00:01Z',
    })
    expect(tokenStatus(token, NOW)).toBe('active')
  })

  it('returns active at the exact expiry instant', () => {
    const token = makeToken({
      revoked_at: null,
      expires_at: NOW.toISOString(),
    })
    expect(tokenStatus(token, NOW)).toBe('active')
  })

  it('returns active for an unrevoked token with no expiry', () => {
    const token = makeToken({
      revoked_at: null,
      expires_at: null,
    })
    expect(tokenStatus(token, NOW)).toBe('active')
  })

  it('returns revoked when a token is both revoked and expired', () => {
    const token = makeToken({
      revoked_at: '2026-04-01T00:00:00Z',
      expires_at: '2026-05-01T00:00:00Z',
    })
    expect(tokenStatus(token, NOW)).toBe('revoked')
  })
})
