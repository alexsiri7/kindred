import { describe, expect, it } from 'vitest'
import { contentSecurityPolicy } from '../../csp'

const connectSrc = (env: Record<string, string>) =>
  contentSecurityPolicy(env).split('; ').find((d) => d.startsWith('connect-src'))

describe('contentSecurityPolicy', () => {
  it('allows each configured origin, without paths or the DSN key', () => {
    expect(
      connectSrc({
        VITE_API_BASE_URL: 'https://api.test/v1',
        VITE_MCP_BASE_URL: 'https://mcp.test',
        VITE_SUPABASE_URL: 'https://db.test',
        VITE_SENTRY_DSN: 'https://key@o1.ingest.de.sentry.io/2',
      }),
    ).toBe("connect-src 'self' https://api.test https://mcp.test https://db.test https://o1.ingest.de.sentry.io")
  })
  it('uses the app defaults when unset and adds nothing for empty or same-origin values', () => {
    expect(connectSrc({})).toBe("connect-src 'self' http://localhost:8001 https://kindred-mcp.interstellarai.net")
    expect(connectSrc({ VITE_API_BASE_URL: '', VITE_MCP_BASE_URL: '/mcp', VITE_SENTRY_DSN: '' })).toBe("connect-src 'self'")
  })
})
