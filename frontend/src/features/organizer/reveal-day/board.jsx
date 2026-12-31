import { memo, useCallback, useEffect, useRef, useState } from 'react'
import { Clock3, Download, Eye, EyeOff, Gift } from 'lucide-react'
import { exportsByKind } from '../routes'
import { useUpdateHighlight } from '../update-highlight'

function countdownParts(milliseconds) {
  const seconds = Math.max(0, Math.ceil(milliseconds / 1000))
  const days = Math.floor(seconds / 86400)
  const hours = Math.floor((seconds % 86400) / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  const remainingSeconds = seconds % 60
  return `${days}d ${String(hours).padStart(2, '0')}h ${String(minutes).padStart(2, '0')}m ${String(remainingSeconds).padStart(2, '0')}s`
}

export const PairingRow = memo(function PairingRow({
  giver,
  recipient,
  recipientEmail,
  shown,
  onToggle,
}) {
  const highlightRef = useUpdateHighlight(`${giver}:${recipient}`)
  return (
    <tr ref={highlightRef}>
      <td className="font-semibold text-[#2b1d19]">{recipient}</td>
      <td className="text-xs text-(--organizer-muted)">{recipientEmail}</td>
      <td>
        <button
          className={`masked-pairing-btn ${shown ? 'is-revealed' : ''}`}
          aria-label={`${shown ? 'Hide' : 'Reveal'} ${recipient}`}
          onClick={() => onToggle(giver)}
        >
          {shown ? (
            <>
              <Gift className="size-4" />
              <span className="truncate">{giver}</span>
            </>
          ) : (
            <>
              <Eye className="size-4" />
              Reveal
            </>
          )}
        </button>
      </td>
    </tr>
  )
})

export function Board({ data, download, reload }) {
  const [visible, setVisible] = useState(new Set())
  const reloadRef = useRef(reload)
  reloadRef.current = reload
  const revealAt = Date.parse(data.reveal_at_utc ?? '')
  const serverNow = Date.parse(data.server_now_utc ?? '')
  const initialRemaining = Math.max(
    0,
    Number.isFinite(revealAt) && Number.isFinite(serverNow) ? revealAt - serverNow : 0,
  )
  const [remaining, setRemaining] = useState(initialRemaining)
  useEffect(() => {
    if (!data.locked || !data.reveal_at_utc || !data.server_now_utc) return undefined
    const deadline = Date.now() + initialRemaining
    const interval = window.setInterval(() => {
      const next = Math.max(0, deadline - Date.now())
      setRemaining(next)
      if (next === 0) {
        window.clearInterval(interval)
        reloadRef.current?.()
      }
    }, 1000)
    return () => window.clearInterval(interval)
  }, [data.locked, data.reveal_at_utc, data.server_now_utc, initialRemaining])

  const rows = [...data.pairs].sort(
    (left, right) =>
      left.recipient.localeCompare(right.recipient) || left.giver.localeCompare(right.giver),
  )
  const all = rows.length > 0 && rows.every((row) => visible.has(row.giver))
  const togglePairing = useCallback((giver) => {
    setVisible((current) => {
      const next = new Set(current)
      if (next.has(giver)) next.delete(giver)
      else next.add(giver)
      return next
    })
  }, [])

  if (data.locked)
    return (
      <section className="reveal-countdown organizer-card" aria-live="polite">
        <Clock3 className="size-9 text-[#b45309]" aria-hidden="true" />
        <div>
          <h2>Reveal Day is still locked</h2>
          <p>Pairings unlock {data.reveal_at_label}.</p>
        </div>
        <time role="timer" dateTime={data.reveal_at_utc}>
          {countdownParts(remaining)}
        </time>
      </section>
    )

  return (
    <section className="space-y-5">
      <div className="reveal-banner flex flex-wrap items-center justify-between gap-4">
        <div className="space-y-1">
          <h2 className="flex items-center gap-2 text-xl text-[#92400e] sm:text-2xl">
            <Gift className="size-5 shrink-0 text-[#b45309]" aria-hidden="true" />
            Reveal day ({rows.length} participants)
          </h2>
          <p className="text-sm text-[#78350f]">
            Ask each recipient to guess their Secret Santa, then click <strong>Reveal</strong> on
            their row — or use <strong>Reveal all</strong>.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2.5">
          <button
            className="reveal-forest-btn min-h-10 px-4 py-2 text-sm"
            disabled={!rows.length}
            onClick={() => setVisible(new Set(all ? [] : rows.map((row) => row.giver)))}
          >
            {all ? (
              <>
                <EyeOff />
                Hide all
              </>
            ) : (
              <>
                <Eye />
                Reveal all
              </>
            )}
          </button>
          {data.can_export !== false && data.can_export_pairings !== false && (
            <button
              className="min-h-10 px-4 py-2 text-sm"
              onClick={() => download(exportsByKind.board)}
            >
              <Download />
              Export pairings
            </button>
          )}
        </div>
      </div>
      {!rows.length ? (
        <p className="organizer-card text-sm text-(--organizer-muted)">No active draw.</p>
      ) : (
        <div className="organizer-table-wrap">
          <table className="reveal-table table-fixed">
            <thead>
              <tr>
                <th>Participant (Recipient)</th>
                <th>Email</th>
                <th>Secret Santa</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <PairingRow
                  key={row.giver}
                  giver={row.giver}
                  recipient={row.recipient}
                  recipientEmail={row.recipient_email}
                  shown={visible.has(row.giver)}
                  onToggle={togglePairing}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
