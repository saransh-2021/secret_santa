import { useState } from 'react'
import { Download, Eye, EyeOff, Gift } from 'lucide-react'
import { exportsByKind } from '../routes'
export function Board({ data, download }) {
  const [visible, setVisible] = useState(new Set())
  const rows = data.pairs
    .map((pair, id) => ({ ...pair, id }))
    .sort((left, right) => left.recipient.localeCompare(right.recipient) || left.id - right.id)
  const all = rows.length > 0 && visible.size === rows.length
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
            onClick={() => setVisible(new Set(all ? [] : rows.map((row) => row.id)))}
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
          <button
            className="min-h-10 px-4 py-2 text-sm"
            onClick={() => download(exportsByKind.board)}
          >
            <Download />
            Export pairings
          </button>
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
              {rows.map((row) => {
                const shown = visible.has(row.id)
                return (
                  <tr key={row.id}>
                    <td className="font-semibold text-[#2b1d19]">{row.recipient}</td>
                    <td className="text-xs text-(--organizer-muted)">{row.recipient_email}</td>
                    <td>
                      <button
                        className={`masked-pairing-btn ${shown ? 'is-revealed' : ''}`}
                        aria-label={`${shown ? 'Hide' : 'Reveal'} ${row.recipient}`}
                        onClick={() => {
                          const next = new Set(visible)
                          if (shown) next.delete(row.id)
                          else next.add(row.id)
                          setVisible(next)
                        }}
                      >
                        {shown ? (
                          <>
                            <Gift className="size-4" />
                            <span className="truncate">{row.giver}</span>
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
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
