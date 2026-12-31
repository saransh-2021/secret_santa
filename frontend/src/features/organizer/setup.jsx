import { memo, useDeferredValue, useState } from 'react'
import { Copy, Download, ExternalLink, Upload } from 'lucide-react'
import { routes } from '../../app/router'
import { StatusPill } from '../../shared/ui/status-pill'
import { hasPermission, organizerPermission } from './permissions'
import { actions, exportsByKind } from './routes'
import { useUpdateHighlight } from './update-highlight'

export const RegistrationRow = memo(function RegistrationRow({ number, name }) {
  const highlightRef = useUpdateHighlight(`${number}:${name}`)
  return (
    <li ref={highlightRef} className="flex items-center gap-2.5 py-2">
      <span className="w-6 shrink-0 text-xs text-(--organizer-muted)">{number}.</span>
      <span className="font-medium">{name}</span>
    </li>
  )
})

export function Setup({ data, download, submit, busy }) {
  const [copied, setCopied] = useState('')
  const [query, setQuery] = useState('')
  const deferredQuery = useDeferredValue(query)
  const link = new URL(routes.register, location.origin).href
  const hasSignups = data.registrations.length > 0
  const canReplaceDraw = hasPermission(data.viewer, organizerPermission.forceReinitializeDraw)
  const activeDrawBlocked = Boolean(data.draw_id) && !canReplaceDraw
  const rosterSource = hasSignups
    ? data.registrations.map((name, index) => ({
        key: data.registration_ids?.[index] ?? `${index}:${name}`,
        name,
      }))
    : data.entries.map((entry) => ({ key: entry.giver_id, name: entry.giver_name }))
  const filtered = rosterSource
    .map((item, index) => ({ ...item, number: index + 1 }))
    .filter((item) => item.name.toLowerCase().includes(deferredQuery.trim().toLowerCase()))
  const force = data.draw_id && canReplaceDraw && (
    <label className="flex items-center gap-2 text-sm">
      <input type="checkbox" name="force_reinitialize" value="true" />
      Replace active draw ({data.draw_id})
    </label>
  )
  return (
    <div className="grid items-start gap-6 lg:grid-cols-2">
      <section className="organizer-card space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2>Participant setup</h2>
          <StatusPill tone={data.registration_open ? 'good' : 'warm'}>
            {data.registration_open ? 'Open' : 'Closed'}
          </StatusPill>
        </div>
        <div className="flex flex-wrap items-center gap-3">
          <button
            className="secondary min-h-9 px-3 py-1.5 text-xs"
            onClick={async () => {
              try {
                await navigator.clipboard.writeText(link)
                setCopied('Copied')
              } catch {
                setCopied(link)
              }
            }}
          >
            <Copy />
            Copy registration link
          </button>
          <a
            className="inline-flex items-center gap-1 text-xs underline underline-offset-4"
            target="_blank"
            rel="noopener noreferrer"
            href={routes.register}
          >
            Preview registration form <ExternalLink />
          </a>
        </div>
        {copied && <p role="status">{copied}</p>}
        <div className="space-y-3 rounded-lg border border-rule bg-cream/45 p-3.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-base">
                {hasSignups
                  ? `${data.registrations.length} registered`
                  : data.entries.length > 0
                    ? `${data.entries.length} in active draw`
                    : '0 registered'}
              </h3>
              {!hasSignups && data.entries.length > 0 && (
                <p className="text-xs text-(--organizer-muted)">
                  Loaded from active draw · 0 new form signups
                </p>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <button
                className="secondary min-h-9 px-3 py-1.5 text-xs"
                disabled={busy}
                onClick={() => {
                  const form = new FormData()
                  form.set('action', data.registration_open ? 'close' : 'open')
                  submit(actions.toggle, form)
                }}
              >
                {data.registration_open ? 'Close' : 'Open'} registration
              </button>
              <button
                className="secondary min-h-9 px-3 py-1.5 text-xs"
                disabled={busy || !hasSignups}
                onClick={() => download(exportsByKind.registrations)}
              >
                <Download />
                Export signups
              </button>
            </div>
          </div>
          {rosterSource.length > 8 && (
            <input
              type="search"
              aria-label="Filter registered participants"
              placeholder={`Search ${rosterSource.length} participants...`}
              value={query}
              onChange={(event) => setQuery(event.target.value)}
            />
          )}
          {rosterSource.length > 0 && (
            <ol className="max-h-56 divide-y divide-rule overflow-y-auto rounded-md border border-rule bg-white px-3 text-sm">
              {filtered.map((item) => (
                <RegistrationRow key={item.key} number={item.number} name={item.name} />
              ))}
            </ol>
          )}
        </div>
        <form
          onSubmit={(event) => {
            event.preventDefault()
            submit(actions.fromRoster, new FormData(event.currentTarget))
          }}
        >
          {force}
          <button disabled={busy || !hasSignups || activeDrawBlocked}>
            Initialize from registrations
          </button>
        </form>
      </section>
      <section className="organizer-card space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2>Import participants</h2>
          <button
            className="secondary min-h-9 px-3 py-1.5 text-xs"
            onClick={() => download(exportsByKind.template)}
          >
            <Download />
            Sample workbook
          </button>
        </div>
        <p className="text-sm text-(--organizer-muted)">
          Upload an <code>.xlsx</code> or <code>.csv</code> roster to generate encrypted pairings.
        </p>
        <form
          onSubmit={(event) => {
            event.preventDefault()
            submit(actions.upload, new FormData(event.currentTarget))
          }}
        >
          <label>
            Participant file
            <input type="file" name="excel_file" accept=".xlsx,.csv" required />
          </label>
          <details className="text-sm text-(--organizer-muted)">
            <summary className="cursor-pointer font-semibold text-[#5c463b]">
              Worksheet options (optional)
            </summary>
            <label className="mt-2.5">
              Sheet name (optional)
              <input name="sheet_name" placeholder="Defaults to active sheet" />
            </label>
          </details>
          {force}
          <button disabled={busy || activeDrawBlocked}>
            <Upload />
            Initialize from file
          </button>
        </form>
      </section>
    </div>
  )
}
