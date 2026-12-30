import { api } from '../../api/client'
import { supabase } from '../../lib/supabase'
import { Button } from '../Button'

function TrashIcon() {
  return (
    <svg
      width={14}
      height={14}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
    >
      <path d="M3 6h18" />
      <path d="M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
      <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" />
    </svg>
  )
}

export function DeleteAccountSection() {
  const deleteAccount = async () => {
    if (
      !window.confirm(
        'Delete your account and all journal data? This cannot be undone.',
      )
    )
      return
    await api.delete('/account')
    await supabase.auth.signOut()
    window.location.href = '/login'
  }

  return (
    <div className="set-section">
      <div>
        <div className="set-label">Delete account</div>
        <p className="set-help">
          Hard delete, cascading across all tables.
        </p>
      </div>
      <div className="set-control">
        <Button variant="danger" onClick={() => void deleteAccount()}>
          <TrashIcon /> Delete everything
        </Button>
      </div>
    </div>
  )
}
