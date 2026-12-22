import { useEffect, useRef, useState } from 'react'
import { DEFAULT_MCP_BASE } from '../lib/origins'
import { supabase } from '../lib/supabase'
import { KindredWordmark } from '../components/Brand'
import { Button } from '../components/Button'

const MCP_BASE = import.meta.env.VITE_MCP_BASE_URL ?? DEFAULT_MCP_BASE

const wrapStyle: React.CSSProperties = {
  minHeight: '100vh',
  display: 'flex',
  alignItems: 'center',
  justifyContent: 'center',
  background: 'var(--paper)',
}

const cardStyle: React.CSSProperties = {
  width: '100%',
  maxWidth: 380,
  background: 'var(--bg-elevated)',
  border: '1px solid var(--border)',
  borderRadius: 'var(--r-xl)',
  padding: 'var(--sp-7)',
  boxShadow: 'var(--shadow-md)',
  textAlign: 'center',
}

type ClientInfo = { client_name: string; redirect_host: string }

export function safeRedirect(raw: string): string {
  const u = new URL(raw)
  const loopback = ['127.0.0.1', 'localhost', '[::1]'].includes(u.hostname)
  if (u.protocol === 'https:' || (u.protocol === 'http:' && loopback)) return u.toString()
  throw new Error('Refusing to redirect to an unsafe URL')
}

export function McpAuth() {
  const [status, setStatus] = useState<
    'starting' | 'completing' | 'consent' | 'done' | 'error'
  >('starting')
  const [errorMsg, setErrorMsg] = useState('')
  const [clientInfo, setClientInfo] = useState<ClientInfo | null>(null)
  const ran = useRef(false)
  const tokenRef = useRef('')
  const completeFlowRef = useRef<(accessToken: string) => void>(() => {})

  useEffect(() => {
    if (ran.current) return
    ran.current = true

    const params = new URLSearchParams(window.location.search)
    const flowId = params.get('flow')

    if (flowId) {
      sessionStorage.setItem('mcp_flow_id', flowId)
      void supabase.auth.signInWithOAuth({
        provider: 'google',
        options: { redirectTo: `${window.location.origin}/mcp-auth` },
      })
      return
    }

    const storedFlowId = sessionStorage.getItem('mcp_flow_id')
    if (!storedFlowId) {
      setStatus('error')
      setErrorMsg('No OAuth session in progress. Please restart the connection from your MCP client.')
      return
    }

    setStatus('completing')

    let completing = false
    async function completeFlow(accessToken: string) {
      if (completing) return
      completing = true
      try {
        const resp = await fetch(`${MCP_BASE}/oauth/code-from-session`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ flow_id: storedFlowId, access_token: accessToken }),
        })
        if (!resp.ok) {
          const text = await resp.text()
          throw new Error(`Server error ${resp.status}: ${text}`)
        }
        const { redirect_url } = (await resp.json()) as { redirect_url: string }
        const target = safeRedirect(redirect_url)
        sessionStorage.removeItem('mcp_flow_id')
        setStatus('done')
        setTimeout(() => {
          window.location.assign(target)
        }, 600)
      } catch (err) {
        setStatus('error')
        setErrorMsg(String(err))
      }
    }
    completeFlowRef.current = (accessToken: string) => void completeFlow(accessToken)

    async function showConsent(accessToken: string) {
      tokenRef.current = accessToken
      try {
        const resp = await fetch(`${MCP_BASE}/oauth/flow-info`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ flow_id: storedFlowId }),
        })
        if (!resp.ok) {
          const text = await resp.text()
          throw new Error(`Server error ${resp.status}: ${text}`)
        }
        setClientInfo((await resp.json()) as ClientInfo)
        setStatus('consent')
      } catch (err) {
        setStatus('error')
        setErrorMsg(String(err))
      }
    }

    const {
      data: { subscription },
    } = supabase.auth.onAuthStateChange((_event, session) => {
      if (session) {
        subscription.unsubscribe()
        void showConsent(session.access_token)
      }
    })

    void supabase.auth.getSession().then(({ data }) => {
      if (data.session) {
        subscription.unsubscribe()
        void showConsent(data.session.access_token)
      }
    })

    return () => subscription.unsubscribe()
  }, [])

  const brandRow = (
    <div style={{ display: 'flex', justifyContent: 'center', marginBottom: 'var(--sp-5)' }}>
      <KindredWordmark markSize={32} />
    </div>
  )

  if (status === 'consent' && clientInfo) {
    return (
      <div style={wrapStyle}>
        <div style={cardStyle}>
          {brandRow}
          <p style={{ fontSize: 'var(--fs-sm)', margin: '0 0 var(--sp-5)' }}>
            <strong>{clientInfo.client_name}</strong> wants access to your Kindred journal:
            entries, transcripts, patterns and search.
            <br />
            After you approve, you&apos;ll be sent to <strong>{clientInfo.redirect_host}</strong>.
          </p>
          <p style={{ color: 'var(--ink-3)', fontSize: 'var(--fs-sm)', margin: '0 0 var(--sp-5)' }}>
            Only continue if you started this connection from your AI app. Unfamiliar app?
            Don&apos;t allow.
          </p>
          <div style={{ display: 'flex', gap: 'var(--sp-3)', justifyContent: 'center' }}>
            <Button
              variant="secondary"
              onClick={() => {
                sessionStorage.removeItem('mcp_flow_id')
                window.location.href = '/app/connect'
              }}
            >
              Deny
            </Button>
            <Button
              variant="primary"
              onClick={() => {
                setStatus('completing')
                completeFlowRef.current(tokenRef.current)
              }}
            >
              Allow
            </Button>
          </div>
        </div>
      </div>
    )
  }

  if (status === 'error') {
    return (
      <div style={wrapStyle}>
        <div style={{ ...cardStyle, borderColor: 'var(--rust)', borderLeftWidth: 3 }}>
          {brandRow}
          <h2
            style={{
              fontFamily: 'var(--font-display)',
              fontWeight: 400,
              fontSize: 'var(--fs-h3)',
              color: 'var(--rust)',
              margin: '0 0 var(--sp-3)',
            }}
          >
            Connection failed
          </h2>
          <p style={{ color: 'var(--ink-3)', fontSize: 'var(--fs-sm)', margin: 0 }}>
            {errorMsg}
          </p>
          <div style={{ marginTop: 'var(--sp-5)' }}>
            <Button
              variant="secondary"
              onClick={() => {
                window.location.href = '/app/connect'
              }}
            >
              Try again
            </Button>
          </div>
        </div>
      </div>
    )
  }

  if (status === 'done') {
    return (
      <div style={wrapStyle}>
        <div style={cardStyle}>
          {brandRow}
          <div
            style={{
              color: 'var(--moss)',
              fontSize: 36,
              lineHeight: 1,
              marginBottom: 'var(--sp-3)',
            }}
            aria-hidden="true"
          >
            ✓
          </div>
          <p
            style={{
              fontFamily: 'var(--font-display)',
              fontSize: 'var(--fs-h3)',
              fontWeight: 400,
              margin: 0,
            }}
          >
            Connected.
          </p>
          <p
            style={{
              color: 'var(--ink-3)',
              fontSize: 'var(--fs-sm)',
              margin: 'var(--sp-2) 0 0',
            }}
          >
            Returning to your AI assistant…
          </p>
        </div>
      </div>
    )
  }

  return (
    <div style={wrapStyle}>
      <div style={cardStyle}>
        {brandRow}
        <p
          style={{
            fontFamily: 'var(--font-mono)',
            fontSize: 12,
            color: 'var(--ink-3)',
            letterSpacing: '0.08em',
            textTransform: 'uppercase',
            margin: '0 0 var(--sp-3)',
          }}
        >
          {status === 'completing' ? 'Completing authentication…' : 'Connecting…'}
        </p>
        <span
          className="typing"
          style={{ justifyContent: 'center' }}
          aria-hidden="true"
        >
          <span />
          <span />
          <span />
        </span>
      </div>
    </div>
  )
}
