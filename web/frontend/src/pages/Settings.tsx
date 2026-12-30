import { useEffect, useState } from 'react'
import {
  api,
  type ConnectorTokenSummary,
  type UserSettings,
} from '../api/client'
import { TimezoneInput } from '../components/TimezoneInput'
import { Toggle } from '../components/Toggle'
import { ConnectorTokensSection } from '../components/settings/ConnectorTokensSection'
import { DeleteAccountSection } from '../components/settings/DeleteAccountSection'
import { ExportSection } from '../components/settings/ExportSection'
import { listConnectorTokens } from '../lib/connectorTokens'

export function Settings() {
  const [settings, setSettings] = useState<UserSettings | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [initialTokens, setInitialTokens] =
    useState<Promise<ConnectorTokenSummary[]>>()

  useEffect(() => {
    api
      .get<UserSettings>('/settings')
      .then((s) => {
        if (!s.timezone) {
          const detected = Intl.DateTimeFormat().resolvedOptions().timeZone
          const next = { ...s, timezone: detected }
          setSettings(next)
          void api
            .patch<UserSettings>('/settings', { timezone: detected })
            .then(setSettings)
            .catch((e: Error) => setError(e.message))
        } else {
          setSettings(s)
        }
      })
      .catch((e: Error) => setError(e.message))
  }, [])

  useEffect(() => {
    const p = listConnectorTokens()
    p.catch(() => {})
    setInitialTokens(p)
  }, [])

  const save = async (patch: Partial<UserSettings>) => {
    setSaving(true)
    try {
      const next = await api.patch<UserSettings>('/settings', patch)
      setSettings(next)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setSaving(false)
    }
  }

  if (error) return <p style={{ color: 'var(--rust)' }}>{error}</p>
  if (!settings || !initialTokens)
    return <p style={{ color: 'var(--ink-3)' }}>Loading…</p>

  return (
    <>
      <div className="page-head">
        <div className="page-eye">
          <span className="glyph">◈</span> Settings
        </div>
        <h1 className="page-title">
          <em>Settings</em>
        </h1>
        <p className="page-sub">A few small toggles. Nothing else hidden behind submenus.</p>
      </div>

      <div className="set-section">
        <div>
          <div className="set-label">Timezone</div>
          <p className="set-help">Used for the &quot;user-local date&quot; of each entry.</p>
        </div>
        <div className="set-control">
          <TimezoneInput
            value={settings.timezone ?? ''}
            onSave={(tz) => void save({ timezone: tz })}
          />
          {saving && (
            <span
              style={{
                fontFamily: 'var(--font-mono)',
                fontSize: 11,
                color: 'var(--ink-3)',
              }}
            >
              Saving…
            </span>
          )}
        </div>
      </div>

      <div className="set-section">
        <div>
          <div className="set-label">Save transcripts</div>
          <p className="set-help">
            Stores the full conversation alongside the summary.
          </p>
        </div>
        <div className="set-control">
          <Toggle
            checked={settings.transcript_enabled}
            onChange={(val) => void save({ transcript_enabled: val })}
            label={
              settings.transcript_enabled
                ? 'On — summary + transcript'
                : 'Off — summary only'
            }
          />
        </div>
      </div>

      <ConnectorTokensSection initialTokens={initialTokens} />
      <ExportSection />
      <DeleteAccountSection />
    </>
  )
}
