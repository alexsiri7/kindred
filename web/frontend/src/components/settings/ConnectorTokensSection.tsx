import { useEffect, useState } from 'react'
import type { ConnectorToken, ConnectorTokenSummary } from '../../api/client'
import {
  listConnectorTokens,
  reissueConnectorToken,
  revokeConnectorToken,
  tokenStatus,
  type TokenStatus,
} from '../../lib/connectorTokens'
import { Button } from '../Button'

const STATUS_LABEL: Record<TokenStatus, React.ReactNode> = {
  revoked: <span style={{ color: 'var(--rust)' }}>Revoked</span>,
  expired: <span style={{ color: 'var(--ink-3)' }}>Expired</span>,
  active: <span>Active</span>,
}

export function ConnectorTokensSection({
  initialTokens,
}: {
  initialTokens?: Promise<ConnectorTokenSummary[]>
}) {
  const [tokens, setTokens] = useState<ConnectorTokenSummary[]>([])
  const [reissued, setReissued] = useState<ConnectorToken | null>(null)

  useEffect(() => {
    let active = true
    ;(initialTokens ?? listConnectorTokens())
      .then((list) => {
        if (active) setTokens(list)
      })
      .catch(() => {})
    return () => {
      active = false
    }
  }, [initialTokens])

  const revokeToken = async (id: string) => {
    if (
      !window.confirm(
        'Revoke this token? Any AI client using it will get 401 on the next request.',
      )
    )
      return
    setTokens(await revokeConnectorToken(id))
  }

  const reissueToken = async (id: string) => {
    if (
      !window.confirm(
        'Revoke this token and mint a new one? You will need to copy the new value into your AI client.',
      )
    )
      return
    const { token, tokens: updated } = await reissueConnectorToken(id)
    setReissued(token)
    setTokens(updated)
  }

  const now = new Date()

  return (
    <div className="set-section">
      <div>
        <div className="set-label">Connector tokens</div>
        <p className="set-help">
          Tokens you&apos;ve minted from <a href="/app/connect">Connect</a>.
          Revoke any you no longer trust — the next MCP request will get 401.
        </p>
      </div>
      <div className="set-control" style={{ width: '100%' }}>
        {tokens.length === 0 ? (
          <p style={{ color: 'var(--ink-3)', fontSize: 13 }}>
            No tokens yet.
          </p>
        ) : (
          <ul
            style={{
              listStyle: 'none',
              padding: 0,
              margin: 0,
              width: '100%',
            }}
          >
            {tokens.map((t) => {
              const status = tokenStatus(t, now)
              return (
                <li
                  key={t.id}
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                    gap: 8,
                    padding: '8px 0',
                    borderBottom: '1px solid var(--border)',
                  }}
                >
                  <div style={{ fontSize: 13 }}>
                    <div style={{ color: 'var(--ink)' }}>
                      {STATUS_LABEL[status]}
                      {' · created '}
                      {new Date(t.created_at).toLocaleDateString()}
                    </div>
                    <div style={{ color: 'var(--ink-3)', fontSize: 12 }}>
                      Last used{' '}
                      {t.last_used_at
                        ? new Date(t.last_used_at).toLocaleString()
                        : 'never'}
                      {t.expires_at &&
                        ` · expires ${new Date(t.expires_at).toLocaleDateString()}`}
                    </div>
                  </div>
                  {status === 'active' && (
                    <div style={{ display: 'flex', gap: 6 }}>
                      <Button
                        variant="secondary"
                        onClick={() => void revokeToken(t.id)}
                      >
                        Revoke
                      </Button>
                      <Button
                        variant="secondary"
                        onClick={() => void reissueToken(t.id)}
                      >
                        Revoke and reissue
                      </Button>
                    </div>
                  )}
                </li>
              )
            })}
          </ul>
        )}
        {reissued && (
          <div
            role="alert"
            style={{
              marginTop: 12,
              padding: '10px 14px',
              background: 'var(--paper-2)',
              border: '1px solid var(--border)',
              borderRadius: 'var(--r-md)',
              fontSize: 13,
            }}
          >
            <div style={{ marginBottom: 4 }}>
              <strong>
                New token — copy it now, it won&apos;t be shown again:
              </strong>
            </div>
            <code
              style={{
                wordBreak: 'break-all',
                display: 'block',
                fontFamily: 'var(--font-mono)',
              }}
            >
              {reissued.token}
            </code>
          </div>
        )}
      </div>
    </div>
  )
}
