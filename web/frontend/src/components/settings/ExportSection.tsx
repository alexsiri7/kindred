import { useState } from 'react'
import { api } from '../../api/client'
import { Button } from '../Button'

function DownloadIcon() {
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
      <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
      <path d="M7 10l5 5 5-5" />
      <path d="M12 15V3" />
    </svg>
  )
}

export function ExportSection() {
  const [exportError, setExportError] = useState<string | null>(null)

  const exportData = async () => {
    setExportError(null)
    try {
      const data = await api.get<unknown>('/export')
      const blob = new Blob([JSON.stringify(data, null, 2)], {
        type: 'application/json',
      })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = 'kindred-export.json'
      a.click()
      URL.revokeObjectURL(url)
    } catch {
      setExportError(
        "The export didn't finish, so nothing was downloaded. Please try again.",
      )
    }
  }

  return (
    <div className="set-section">
      <div>
        <div className="set-label">Export everything</div>
        <p className="set-help">
          A JSON file of your journal, profile, settings and connections.
          Token values and search vectors are left out. Yours to take.
        </p>
      </div>
      <div className="set-control">
        <Button variant="secondary" onClick={() => void exportData()}>
          <DownloadIcon /> Export as JSON
        </Button>
        {exportError && (
          <p role="alert" style={{ color: 'var(--rust)', fontSize: 13 }}>
            {exportError}
          </p>
        )}
      </div>
    </div>
  )
}
