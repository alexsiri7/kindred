import {
  api,
  type ConnectorToken,
  type ConnectorTokenSummary,
} from '../api/client'
import { pathSegment } from '../api/path'

export type TokenStatus = 'revoked' | 'expired' | 'active'

/**
 * Derive a connector token's status at `now`. Revocation takes precedence over expiry.
 */
export function tokenStatus(
  token: ConnectorTokenSummary,
  now: Date = new Date(),
): TokenStatus {
  if (token.revoked_at) return 'revoked'
  if (token.expires_at && new Date(token.expires_at) < now) return 'expired'
  return 'active'
}

export function listConnectorTokens(): Promise<ConnectorTokenSummary[]> {
  return api.get<ConnectorTokenSummary[]>('/connect/tokens')
}

export async function revokeConnectorToken(
  id: string,
): Promise<ConnectorTokenSummary[]> {
  await api.post(`/connect/tokens/${pathSegment(id)}/revoke`)
  return listConnectorTokens()
}

export async function reissueConnectorToken(
  id: string,
): Promise<{ token: ConnectorToken; tokens: ConnectorTokenSummary[] }> {
  await api.post(`/connect/tokens/${pathSegment(id)}/revoke`)
  const token = await api.post<ConnectorToken>('/connect/token')
  const tokens = await listConnectorTokens()
  return { token, tokens }
}
