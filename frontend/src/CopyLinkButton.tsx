import { useState } from 'react'
import { copyCurrentUrl } from './routes'

export default function CopyLinkButton() {
  const [copied, setCopied] = useState(false)

  async function handleCopy() {
    const ok = await copyCurrentUrl()
    if (ok) {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1600)
    }
  }

  return (
    <button
      type="button"
      className="action-btn"
      onClick={handleCopy}
      title="Copy shareable link to this view"
    >
      {copied ? 'Copied ✓' : 'Copy link'}
    </button>
  )
}
