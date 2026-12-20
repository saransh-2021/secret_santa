import { useEffect, useRef } from 'react'
import { Check, X } from 'lucide-react'

export function ConfirmDialog({ title, answer, busy, onCancel, onConfirm }) {
  const dialog = useRef(null)
  useEffect(() => {
    const element = dialog.current
    if (!element) return
    if (!element.open) {
      if (typeof element.showModal === 'function') element.showModal()
      else element.setAttribute('open', '')
    }
    function cancel(event) {
      event.preventDefault()
      if (!busy) onCancel()
    }
    element.addEventListener('cancel', cancel)
    return () => element.removeEventListener('cancel', cancel)
  }, [busy, onCancel])

  return (
    <dialog
      ref={dialog}
      aria-modal="true"
      aria-labelledby="dispatch-confirm-title"
      className="app-dialog"
    >
      <div className="app-dialog-heading">
        <h3 id="dispatch-confirm-title">{title}</h3>
        <button
          type="button"
          className="icon-button"
          aria-label="Close confirmation"
          title="Close confirmation"
          disabled={busy}
          onClick={onCancel}
        >
          <X />
        </button>
      </div>
      <p>
        Confirm that your gift status is{' '}
        <strong>{answer ? 'dispatched' : 'not yet dispatched'}</strong>.
      </p>
      <div className="flex justify-end gap-2">
        <button type="button" className="secondary-button" disabled={busy} onClick={onCancel}>
          Cancel
        </button>
        <button type="button" disabled={busy} onClick={onConfirm}>
          <Check />
          {busy ? 'Saving...' : title}
        </button>
      </div>
    </dialog>
  )
}
