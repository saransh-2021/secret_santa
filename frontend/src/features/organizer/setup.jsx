import { useState } from 'react'
import { Copy, Download, ExternalLink, Upload } from 'lucide-react'
import { routes } from '../../app/router'
import { actions, exportsByKind } from './routes'
export function Setup({ data, download, submit, busy }) {
  const [copied, setCopied] = useState('')
  const link = new URL(routes.register, location.origin).href
  const force = data.draw_id && (
    <label className="flex items-center gap-2">
      <input type="checkbox" name="force_reinitialize" value="true" />
      Replace the active draw
    </label>
  )
  return (
    <div className="grid gap-8 lg:grid-cols-2">
      <section className="space-y-5">
        <h2>Participant setup</h2>
        <div className="row">
          <button
            className="secondary"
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
            className="inline-flex items-center gap-2 underline"
            target="_blank"
            rel="noopener noreferrer"
            href={routes.register}
          >
            Preview registration form <ExternalLink />
          </a>
        </div>
        {copied && <p role="status">{copied}</p>}
        <h3>
          {data.registrations.length} registered · {data.registration_open ? 'Open' : 'Closed'}
        </h3>
        <div className="row">
          <button
            disabled={busy}
            onClick={() => {
              const form = new FormData()
              form.set('action', data.registration_open ? 'close' : 'open')
              submit(actions.toggle, form)
            }}
          >
            {data.registration_open ? 'Close' : 'Open'} registration
          </button>
          <button className="secondary" onClick={() => download(exportsByKind.registrations)}>
            <Download />
            Export signups
          </button>
        </div>
        <ol className="max-h-60 divide-y divide-rule overflow-y-auto">
          {data.registrations.map((name, index) => (
            <li className="py-2" key={index}>
              {name}
            </li>
          ))}
        </ol>
        <form
          onSubmit={(event) => {
            event.preventDefault()
            submit(actions.fromRoster, new FormData(event.currentTarget))
          }}
        >
          {force}
          <button disabled={busy}>Initialize from registrations</button>
        </form>
      </section>
      <section className="space-y-5 border-rule lg:border-l lg:pl-8">
        <h2>Import participants</h2>
        <button className="secondary" onClick={() => download(exportsByKind.template)}>
          <Download />
          Sample workbook
        </button>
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
          <label>
            Sheet name (optional)
            <input name="sheet_name" />
          </label>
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
