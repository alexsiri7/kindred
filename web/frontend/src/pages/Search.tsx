import { useEffect, useRef, useState } from 'react'
import { Link, Navigate, useLocation, useNavigate, useSearchParams } from 'react-router'
import { api, ApiError, type SearchHit } from '../api/client'

function SearchIcon() {
  return (
    <svg
      width={20}
      height={20}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      style={{ color: 'var(--ink-3)', flexShrink: 0 }}
    >
      <circle cx="11" cy="11" r="7" />
      <path d="M21 21l-5-5" />
    </svg>
  )
}

// MAX_QUERY_LENGTH in lib/services/entries.py; the server rejects anything longer.
const MAX_QUERY_LENGTH = 2000

function errorText(e: Error) {
  return e instanceof ApiError && e.status === 429
    ? 'Too many searches. Wait a minute, then search again.'
    : e.message
}

export function Search() {
  const navigate = useNavigate()
  const location = useLocation()
  const [params] = useSearchParams()
  // Search text stays in history state, never in the address: URLs reach
  // browser history and server logs (SEC-010).
  const q = (location.state as { q?: string } | null)?.q ?? ''
  const linkedQ = params.get('q')
  const [inputVal, setInputVal] = useState(q)
  const [hits, setHits] = useState<SearchHit[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const debounceRef = useRef<ReturnType<typeof setTimeout> | null>(null)

  // Sync inputVal when the current history entry changes
  useEffect(() => {
    setInputVal(q)
  }, [q])

  useEffect(() => {
    setError(null)
    if (!q.trim()) {
      setHits([])
      return
    }
    setHits(null)
    let current = true
    api
      .post<SearchHit[]>('/search', { q })
      .then((found) => {
        if (current) setHits(found)
      })
      .catch((e: Error) => {
        if (current) setError(errorText(e))
      })
    return () => {
      current = false
    }
  }, [q])

  // A pending search must not pull the user back here after they leave.
  useEffect(
    () => () => {
      if (debounceRef.current) clearTimeout(debounceRef.current)
    },
    [],
  )

  const handleChange = (val: string) => {
    setInputVal(val)
    if (debounceRef.current) clearTimeout(debounceRef.current)
    debounceRef.current = setTimeout(() => {
      const trimmed = val.trim()
      void navigate('/app/search', { state: { q: trimmed } })
    }, 300)
  }

  // Links saved before SEC-010 still carry ?q=; run them from a clean address.
  if (linkedQ !== null) {
    return <Navigate to="/app/search" replace state={{ q: linkedQ }} />
  }

  return (
    <>
      <div className="page-head">
        <div className="page-eye">
          <span className="glyph">◈</span> Search
        </div>
        <h1 className="page-title">
          <em>Search</em> the archive
        </h1>
        <p className="page-sub">
          Semantic search over your entry summaries. Try phrases — &quot;the bracing feeling&quot;,
          &quot;afternoon slump&quot;, &quot;something about my dad&quot;.
        </p>
      </div>

      <div className="readonly-banner">
        <span className="lock">🔒</span>
        <span>
          <strong>Read-only.</strong> Entries are written through the journaling conversation in
          your AI assistant — not from here.
        </span>
      </div>

      <div className="search-bar">
        <SearchIcon />
        <input
          value={inputVal}
          onChange={(e) => handleChange(e.target.value)}
          maxLength={MAX_QUERY_LENGTH}
          placeholder="What are you looking for?"
          autoFocus
        />
        {hits !== null && (
          <span className="hint">{hits.length} {hits.length === 1 ? 'match' : 'matches'}</span>
        )}
      </div>

      {error && <p style={{ color: 'var(--rust)' }}>{error}</p>}
      {hits === null && q && !error && <p style={{ color: 'var(--ink-3)' }}>Searching…</p>}

      {!q && hits !== null && (
        <div
          style={{
            textAlign: 'center',
            padding: 'var(--sp-7) 0',
            color: 'var(--ink-3)',
          }}
        >
          <div
            className="eyebrow"
            style={{ marginBottom: 'var(--sp-3)' }}
          >
            <span className="glyph">◇</span> Try a phrase
          </div>
          <p style={{ margin: 0, fontSize: 15, color: 'var(--ink-3)' }}>
            Search by feeling, not by date.
          </p>
        </div>
      )}

      {q && hits !== null && hits.length === 0 && (
        <p style={{ color: 'var(--ink-3)' }}>Nothing found for &quot;{q}&quot;.</p>
      )}

      {hits?.map((h) => {
        const date = new Date(h.content.slice(0, 10) + 'T12:00')
        const isValidDate = !isNaN(date.getTime())
        return (
          <Link
            key={h.entry_id}
            to={`/app/entries/${h.entry_id}`}
            style={{ textDecoration: 'none', color: 'inherit' }}
          >
            <div className="search-result">
              <div className="search-result-head">
                <span className="search-result-date">
                  {isValidDate
                    ? date.toLocaleDateString('en-US', {
                        weekday: 'short',
                        month: 'short',
                        day: 'numeric',
                      })
                    : 'Entry'}
                </span>
                <span className="search-result-score">
                  {(h.similarity * 100).toFixed(0)}% match
                </span>
              </div>
              <p className="search-result-snippet">{h.content}</p>
            </div>
          </Link>
        )
      })}
    </>
  )
}
