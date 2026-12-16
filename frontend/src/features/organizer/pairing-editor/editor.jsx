import { useState } from 'react'
import { useApi, useTask } from '../../../app/providers'
import { ApiError } from '../../../shared/api/client'
import { pages } from '../routes'
export function Editor({ data, signIn, complete }) {
  const api = useApi()
  const { run, busy, error } = useTask()
  const [giver, setGiver] = useState('')
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState('')
  const [restricted, setRestricted] = useState(false)
  const [shortlist, setShortlist] = useState([])
  const [preview, setPreview] = useState()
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
        if (reason instanceof ApiError && reason.status === 401) return signIn()
        throw reason
      }
    })
  }
  return (
    <fieldset disabled={busy} className="min-w-0 space-y-6">
      {error && <p role="alert">{error.message}</p>}
      {preview ? (
        <>
          <h2>Review three-way swap</h2>
          <table className="table-fixed">
            <thead>
              <tr>
                <th>Giver</th>
                <th>Current recipient</th>
                <th>New recipient</th>
              </tr>
            </thead>
            <tbody>
              {preview.changes.map(([row, next]) => (
                <tr key={row.giver_id}>
                  <td>{row.giver}</td>
                  <td>{row.recipient}</td>
                  <td>{next}</td>
                </tr>
              ))}
            </tbody>
          </table>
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
        </>
      ) : (
        <>
          <h2>Private pairing editor</h2>
          <form
            className="max-w-xl"
            onSubmit={(event) => {
              event.preventDefault()
              request()
            }}
          >
            <label>
              Eligible giver
              <input
                type="search"
                autoComplete="off"
                list="eligible"
                value={giver}
                onChange={(event) => {
                  setGiver(event.target.value)
                  setShortlist([])
                }}
                required
              />
            </label>
            <datalist id="eligible">
              {eligible.map((row) => (
                <option key={row.giver_id} value={row.giver_id}>
                  {row.giver}
                </option>
              ))}
            </datalist>
            <div className="row">
              {[false, true].map((value) => (
                <label key={String(value)} className="flex items-center gap-2">
                  <input
                    type="radio"
                    name="preference"
                    checked={restricted === value}
                    onChange={() => setRestricted(value)}
                  />
                  {value ? 'Shortlist' : 'Anyone eligible'}
                </label>
              ))}
            </div>
            {restricted && (
              <>
                <label>
                  Search recipients
                  <input
                    type="search"
                    value={search}
                    onChange={(event) => setSearch(event.target.value)}
                  />
                </label>
                <div className="max-h-56 space-y-2 overflow-auto">
                  {data.rows
                    .filter(
                      (row) =>
                        row.giver_id !== chosen?.giver_id &&
                        `${row.giver} ${row.giver_id}`.toLowerCase().includes(search.toLowerCase()),
                    )
                    .map((row) => (
                      <label key={row.giver_id} className="flex items-center gap-2">
                        <input
                          type="checkbox"
                          checked={shortlist.includes(row.giver_id)}
                          onChange={(event) =>
                            setShortlist(
                              event.target.checked
                                ? [...shortlist, row.giver_id]
                                : shortlist.filter((id) => id !== row.giver_id),
                            )
                          }
                        />
                        {row.giver} · {row.giver_id}
                      </label>
                    ))}
                </div>
              </>
            )}
            <button disabled={!chosen || (restricted && !shortlist.length)}>
              Generate preview
            </button>
          </form>
          <h3>Current pairings</h3>
          <label className="max-w-md">
            Find a giver or recipient
            <input
              type="search"
              value={filter}
              onChange={(event) => setFilter(event.target.value)}
            />
          </label>
          <table className="table-fixed">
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
                  `${row.giver} ${row.recipient}`.toLowerCase().includes(filter.toLowerCase()),
                )
                .map((row) => (
                  <tr key={row.giver_id}>
                    <td>{row.giver}</td>
                    <td>{row.recipient}</td>
                    <td>{row.eligible ? 'Eligible' : 'Locked'}</td>
                  </tr>
                ))}
            </tbody>
          </table>
        </>
      )}
    </fieldset>
  )
}
