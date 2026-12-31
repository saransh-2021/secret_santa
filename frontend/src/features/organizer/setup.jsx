import { memo, useDeferredValue, useState } from 'react'
import { Copy, Download, ExternalLink, Upload } from 'lucide-react'
import { routes } from '../../app/router'
import { StatusPill } from '../../shared/ui/status-pill'
import { actions, exportsByKind } from './routes'
import { useUpdateHighlight } from './update-highlight'

export const registrationRowModes = Object.freeze({
  idle: 'idle',
  rename: 'rename',
  remove: 'remove',
})

export const registrationRowActions = Object.freeze({
  rename: 'rename',
  delete: 'delete',
  open: 'open',
  close: 'close',
})

export const RegistrationRow = memo(function RegistrationRow({
  number,
  giverId = null,
  name,
  editable = false,
  busy = false,
  submit,
}) {
  const highlightRef = useUpdateHighlight(`${number}:${name}`)
  const [mode, setMode] = useState(registrationRowModes.idle)
  const [draftName, setDraftName] = useState(name)

  if (!editable || !giverId) {
    return (
      <li ref={highlightRef} className="flex items-center gap-2.5 py-2">
        <span className="w-6 shrink-0 text-xs text-(--organizer-muted)">{number}.</span>
        <span className="font-medium">{name}</span>
      </li>
    )
  }

  if (mode === registrationRowModes.rename) {
    return (
      <li ref={highlightRef} className="flex items-center gap-2.5 py-2">
        <span className="w-6 shrink-0 text-xs text-(--organizer-muted)">{number}.</span>
        <form
          className="flex w-full min-w-0 flex-wrap items-center gap-1.5"
          onSubmit={(event) => {
            event.preventDefault()
            const form = new FormData()
            form.set('action', registrationRowActions.rename)
            form.set('giver_id', giverId)
            form.set('expected_name', name)
            form.set('name', draftName)
            submit(actions.registrationEntry, form)
            setMode(registrationRowModes.idle)
          }}
        >
          <input
            required
            className="min-w-0 flex-1 text-sm"
            aria-label={`New name for ${name}`}
            name="name"
            value={draftName}
            onChange={(event) => setDraftName(event.target.value)}
          />
          <button
            className="secondary min-h-8 px-2 py-1 text-xs"
            disabled={busy}
            aria-label={`Save name for ${name}`}
          >
            Save
          </button>
          <button
            type="button"
            className="secondary min-h-8 px-2 py-1 text-xs"
            aria-label={`Cancel rename for ${name}`}
            onClick={() => setMode(registrationRowModes.idle)}
          >
            Cancel
          </button>
        </form>
      </li>
    )
  }

  if (mode === registrationRowModes.remove) {
    return (
      <li ref={highlightRef} className="flex items-center gap-2.5 py-2">
        <span className="w-6 shrink-0 text-xs text-(--organizer-muted)">{number}.</span>
        <span className="min-w-0 flex-1 break-words font-medium">{name}</span>
        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          <button
            type="button"
            className="secondary min-h-8 px-2 py-1 text-xs"
            disabled={busy}
            aria-label={`Confirm remove ${name}`}
            onClick={() => {
              const form = new FormData()
              form.set('action', registrationRowActions.delete)
              form.set('giver_id', giverId)
              form.set('expected_name', name)
              setMode(registrationRowModes.idle)
              submit(actions.registrationEntry, form)
            }}
          >
            Confirm remove
          </button>
          <button
            type="button"
            className="secondary min-h-8 px-2 py-1 text-xs"
            aria-label={`Cancel remove ${name}`}
            onClick={() => setMode(registrationRowModes.idle)}
          >
            Cancel
          </button>
        </div>
      </li>
    )
  }

  return (
    <li ref={highlightRef} className="flex items-center gap-2.5 py-2">
      <span className="w-6 shrink-0 text-xs text-(--organizer-muted)">{number}.</span>
      <span className="min-w-0 flex-1 break-words font-medium">{name}</span>
      <div className="flex shrink-0 flex-wrap items-center gap-1.5">
        <button
          type="button"
          className="secondary min-h-8 px-2 py-1 text-xs"
          disabled={busy}
          aria-label={`Rename ${name}`}
          onClick={() => {
            setDraftName(name)
            setMode(registrationRowModes.rename)
          }}
        >
          Rename
        </button>
        <button
          type="button"
          className="secondary min-h-8 px-2 py-1 text-xs"
          disabled={busy}
          aria-label={`Remove ${name}`}
          onClick={() => setMode(registrationRowModes.remove)}
        >
          Remove
        </button>
      </div>
    </li>
  )
})

export function Setup({ data, download, submit, busy }) {
  const [copied, setCopied] = useState('')
  const [query, setQuery] = useState('')
  const [confirmingReopen, setConfirmingReopen] = useState(false)
  const deferredQuery = useDeferredValue(query)
  const link = new URL(routes.register, location.origin).href
  const hasSignups = data.registrations.length > 0
  const canEditSignups = hasSignups && Boolean(submit) && (!data.draw_id || data.registration_open)
  const rosterSource = hasSignups
    ? data.registrations.map((name, index) => ({
        key: data.registration_ids?.[index] ?? `${index}:${name}`,
        giverId: data.registration_ids?.[index] ?? null,
        name,
      }))
    : data.entries.map((entry) => ({
        key: entry.giver_id,
        giverId: null,
        name: entry.giver_name,
      }))
  const filtered = rosterSource
    .map((item, index) => ({ ...item, number: index + 1 }))
    .filter((item) => item.name.toLowerCase().includes(deferredQuery.trim().toLowerCase()))
  const force = data.draw_id && (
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
                  if (data.registration_open) {
                    const form = new FormData()
                    form.set('action', registrationRowActions.close)
                    setConfirmingReopen(false)
                    submit(actions.toggle, form)
                  } else if (!data.draw_id) {
                    const form = new FormData()
                    form.set('action', registrationRowActions.open)
                    submit(actions.toggle, form)
                  } else {
                    setConfirmingReopen(true)
                  }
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
          {confirmingReopen && !data.registration_open && Boolean(data.draw_id) && (
            <div
              role="dialog"
              aria-label="Confirm reopening registration"
              className="space-y-2.5 rounded-md border border-rule bg-white p-3 text-xs"
            >
              <p>
                Reopen registration while draw {data.draw_id} is active? Earlier signup PINs stay
                invalid. New or edited signups apply only if the active draw is replaced, which
                reshuffles pairings and issues new reveal PINs.
              </p>
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  className="min-h-8 px-2.5 py-1 text-xs"
                  disabled={busy}
                  onClick={() => {
                    const form = new FormData()
                    form.set('action', registrationRowActions.open)
                    form.set('force_reopen', 'true')
                    setConfirmingReopen(false)
                    submit(actions.toggle, form)
                  }}
                >
                  Confirm reopen
                </button>
                <button
                  type="button"
                  className="secondary min-h-8 px-2.5 py-1 text-xs"
                  onClick={() => setConfirmingReopen(false)}
                >
                  Cancel
                </button>
              </div>
            </div>
          )}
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
                <RegistrationRow
                  key={item.key}
                  number={item.number}
                  giverId={item.giverId}
                  name={item.name}
                  editable={canEditSignups}
                  busy={busy}
                  submit={submit}
                />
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
          <button disabled={busy || !hasSignups}>Initialize from registrations</button>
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
          <button disabled={busy}>
            <Upload />
            Initialize from file
          </button>
        </form>
      </section>
    </div>
  )
}
