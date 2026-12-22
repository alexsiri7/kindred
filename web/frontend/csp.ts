import type { Plugin } from 'vite'
import { DEFAULT_API_BASE, DEFAULT_MCP_BASE } from './src/lib/origins'

type Env = Record<string, string | undefined>

export function contentSecurityPolicy(env: Env): string {
  const connect = new Set(["'self'"])
  for (const value of [
    // Each entry must fall back exactly as the app code reading it does.
    env.VITE_API_BASE_URL ?? DEFAULT_API_BASE,
    env.VITE_MCP_BASE_URL ?? DEFAULT_MCP_BASE,
    env.VITE_SUPABASE_URL,
    env.VITE_SENTRY_DSN,
  ]) {
    if (!value || value.startsWith('/')) continue
    const { protocol, origin } = new URL(value)
    if (protocol !== 'https:' && protocol !== 'http:') throw new Error(`Not an http(s) URL: ${value}`)
    connect.add(origin)
  }
  return [
    "default-src 'self'",
    `connect-src ${[...connect].join(' ')}`,
    "style-src 'self' https://fonts.googleapis.com",
    "font-src https://fonts.gstatic.com",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
  ].join('; ')
}

/**
 * Writes the policy to `dist/csp.txt`, which the web backend sends as a header.
 * It is computed here because the origins are compiled into the bundle, so only
 * the build knows which ones the app will contact.
 */
export function cspPlugin(): Plugin {
  let policy = ''
  return {
    name: 'kindred-csp',
    apply: 'build',
    configResolved(config) {
      policy = contentSecurityPolicy(config.env)
    },
    generateBundle() {
      this.emitFile({ type: 'asset', fileName: 'csp.txt', source: policy })
    },
  }
}
