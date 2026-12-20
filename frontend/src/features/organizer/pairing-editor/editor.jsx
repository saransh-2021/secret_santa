import { memo, useCallback, useDeferredValue, useEffect, useState } from 'react'
import { useApi, useTask } from '../../../app/providers'
import { ApiError, UNAUTHORIZED } from '../../../shared/api/client'
import { StatusPill } from '../../../shared/ui/status-pill'
import { pages } from '../routes'
import { useUpdateHighlight } from '../update-highlight'

export const PreviewChangeRow = memo(function PreviewChangeRow({ row, next }) {
  const highlightRef = useUpdateHighlight(`${row.giver_id}:${row.recipient}:${next}`)
  return (
    <tr ref={highlightRef}>
      <td className="font-semibold">{row.giver}</td>
      <td>{row.recipient}</td>
      <td className="font-semibold text-pine">{next}</td>
    </tr>
  )
})

export const ShortlistRecipient = memo(function ShortlistRecipient({ row, checked, onToggle }) {
  const highlightRef = useUpdateHighlight(row)
  return (
    <label
      ref={highlightRef}
      className="flex items-center gap-2 rounded-md border border-rule bg-white px-2.5 py-2 text-sm font-normal"
    >
      <input
        type="checkbox"
        checked={checked}
        onChange={(event) => onToggle(row.giver_id, event.target.checked)}
      />
      <span className="truncate font-medium">{row.giver}</span>
      <code className="ml-auto text-xs text-(--organizer-muted)">{row.giver_id}</code>
    </label>
  )
})

export const PairingEditorRow = memo(function PairingEditorRow({ row }) {
  const highlightRef = useUpdateHighlight(row)
  return (
    <tr ref={highlightRef}>
      <td className="font-semibold">{row.giver}</td>
      <td>{row.recipient}</td>
      <td>
        <StatusPill tone={row.eligible ? 'good' : 'warm'}>
          {row.eligible ? 'Eligible' : 'Locked'}
        </StatusPill>
      </td>
    </tr>
  )
})

export function Editor({ data, signIn, complete, onDraftChange }) {
  const api = useApi()
  const { run, busy, error } = useTask()
  const [giver, setGiver] = useState('')
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState('')
  const deferredSearch = useDeferredValue(search)
  const deferredFilter = useDeferredValue(filter)
  const [restricted, setRestricted] = useState(false)
  const [shortlist, setShortlist] = useState([])
  const [preview, setPreview] = useState()
  useEffect(() => {
    onDraftChange?.(Boolean(giver || shortlist.length || preview))
  }, [giver, onDraftChange, preview, shortlist.length])
  useEffect(() => () => onDraftChange?.(false), [onDraftChange])
  const toggleShortlist = useCallback((giverId, checked) => {
    setShortlist((current) =>
      checked ? [...current, giverId] : current.filter((id) => id !== giverId),
    )
  }, [])
  const eligible = data.rows.filter((row) => row.eligible)
  const selected = eligible.filter((row) => [row.giver_id, row.giver].includes(giver))
  const chosen = selected.length === 1 ? selected[0] : undefined
  function request(action) {
    if (!chosen) return
    const form = new URLSearchParams({
      giver_id: chosen.giver_id,
      preference: restricted ? 'shortlist' : 'any',
    })
    if (restricted) shortlist.forEach((id) => form.append('recipients', id))
    if (action && preview) form.set(action, preview.confirmation)
    void run(async () => {
      try {
        if (action === 'confirmation') complete((await api.submit(pages.editor, form)).destination)
        else setPreview(await api.submit(pages.editor, form))
      } catch (reason) {
        setPreview(undefined)
        if (reason instanceof ApiError && reason.status === UNAUTHORIZED) return signIn()
        throw reason
      }
    })
  }
  return (
    <fieldset disabled={busy} aria-busy={busy || undefined} className="min-w-0 space-y-6">
      {error && <p role="alert">{error.message}</p>}
      {preview ? (
        <section className="organizer-card space-y-5">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h2>Review three-way swap</h2>
            <span className="text-xs text-(--organizer-muted)">
              One valid loop · PINs unchanged · No email sent
            </span>
          </div>
          <div className="organizer-table-wrap">
            <table className="reveal-table table-fixed">
              <thead>
                <tr>
                  <th>Giver</th>
                  <th>Current recipient</th>
                  <th>New recipient</th>
                </tr>
              </thead>
              <tbody>
                {preview.changes.map(([row, next]) => (
                  <PreviewChangeRow key={row.giver_id} row={row} next={next} />
                ))}
              </tbody>
            </table>
          </div>
          <div className="row">
            <button onClick={() => request('confirmation')}>Confirm swap</button>
            <button
              className="secondary"
              disabled={preview.only_option}
              onClick={() => request('previous')}
            >
              Reroll again
            </button>
            <button className="link" onClick={() => setPreview(undefined)}>
              Cancel
            </button>
          </div>
        </section>
      ) : (
        <>
          <section className="organizer-card space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="space-y-0.5">
                <h2>Private pairing editor</h2>
                <p className="text-sm text-(--organizer-muted)">
                  Rotate three pending assignments in one loop while keeping participant PINs
                  intact.
                </p>
              </div>
              <StatusPill tone="good">
                {eligible.length} of {data.rows.length} eligible
              </StatusPill>
            </div>
            <form
              className="gap-4"
              onSubmit={(event) => {
                event.preventDefault()
                request()
              }}
            >
              <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_auto_auto] lg:items-end">
                <label>
                  Eligible giver
                  <input
                    type="search"
                    autoComplete="off"
                    list="eligible"
                    placeholder="Select or type an eligible participant..."
                    value={giver}
                    onChange={(event) => {
                      setGiver(event.target.value)
                      setShortlist([])
                    }}
                    required
                  />
                </label>
                <div className="grid gap-1.5">
                  <span className="text-left text-[0.92rem] font-[650] text-[#432c25]">
                    Recipient pool
                  </span>
                  <div className="segmented-toggle">
                    {[false, true].map((value) => (
                      <label key={String(value)} className="segmented-option">
                        <input
                          type="radio"
                          name="preference"
                          className="absolute inset-0 m-0 h-full w-full cursor-pointer opacity-0"
                          checked={restricted === value}
                          onChange={() => setRestricted(value)}
                        />
                        {value ? 'Shortlist' : 'Anyone eligible'}
                      </label>
                    ))}
                  </div>
                </div>
                <button className="lg:px-6" disabled={!chosen || (restricted && !shortlist.length)}>
                  Generate preview
                </button>
              </div>
              <datalist id="eligible">
                {eligible.map((row) => (
                  <option key={row.giver_id} value={row.giver_id}>
                    {row.giver}
                  </option>
                ))}
              </datalist>
              {restricted && (
                <div className="space-y-3 rounded-lg border border-rule bg-cream/55 p-3.5">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-xs font-semibold text-[#5c463b]">
                      Allowed recipients ({shortlist.length} selected)
                    </span>
                    <input
                      type="search"
                      aria-label="Search recipients"
                      placeholder="Search recipients..."
                      className="sm:max-w-xs"
                      value={search}
                      onChange={(event) => setSearch(event.target.value)}
                    />
                  </div>
                  <div className="grid max-h-52 gap-2 overflow-auto sm:grid-cols-2 lg:grid-cols-3">
                    {data.rows
                      .filter(
                        (row) =>
                          row.giver_id !== chosen?.giver_id &&
                          `${row.giver} ${row.giver_id}`
                            .toLowerCase()
                            .includes(deferredSearch.toLowerCase()),
                      )
                      .map((row) => (
                        <ShortlistRecipient
                          key={row.giver_id}
                          row={row}
                          checked={shortlist.includes(row.giver_id)}
                          onToggle={toggleShortlist}
                        />
                      ))}
                  </div>
                </div>
              )}
            </form>
          </section>
          <section className="organizer-card space-y-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <h3>Current pairings</h3>
              <input
                type="search"
                aria-label="Find a giver or recipient"
                placeholder="Find a giver or recipient..."
                className="sm:max-w-xs"
                value={filter}
                onChange={(event) => setFilter(event.target.value)}
              />
            </div>
            <div className="organizer-table-wrap">
              <table className="reveal-table table-fixed">
                <thead>
                  <tr>
                    <th>Giver</th>
                    <th>Recipient</th>
                    <th>Eligibility</th>
                  </tr>
                </thead>
                <tbody>
                  {data.rows
                    .filter((row) =>
                      `${row.giver} ${row.recipient}`
                        .toLowerCase()
                        .includes(deferredFilter.toLowerCase()),
                    )
                    .map((row) => (
                      <PairingEditorRow key={row.giver_id} row={row} />
                    ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}
    </fieldset>
  )
}
