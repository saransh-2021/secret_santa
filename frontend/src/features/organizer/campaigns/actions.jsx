import { useState } from 'react'
import { actions } from '../routes'
import { participantStatus } from '../status'

const resetScope = Object.freeze({
  single: 'single',
  fallbackOnly: 'fallback_only',
  all: 'all',
})
const scopes = {
  [resetScope.single]: 'One participant',
  [resetScope.fallbackOnly]: 'Fallback only',
  [resetScope.all]: 'Everyone',
}

function ParticipantSelect({ entries }) {
  return (
    <label>
      Participant
      <select name="giver_id" required defaultValue="">
        <option disabled value="">
          Choose a participant
        </option>
        {entries.map((entry) => (
          <option key={entry.giver_id} value={entry.giver_id}>
            {entry.giver_name} · {entry.giver_id}
          </option>
        ))}
      </select>
    </label>
  )
}

export function Actions({ data, submit }) {
  const [scope, setScope] = useState('')
  if (!data.draw_id) return <p role="status">No active draw.</p>
  const pending = data.entries.filter((entry) => entry.status === participantStatus.pending)
  const draw = data.draw_id

  return (
    <div className="grid items-start gap-6 lg:grid-cols-2">
      <form
        className="organizer-card content-start"
        onSubmit={(event) => {
          event.preventDefault()
          submit(actions.manual, new FormData(event.currentTarget))
        }}
      >
        <div className="space-y-0.5">
          <h3>Manual direct reveal</h3>
          <p className="text-xs text-(--organizer-muted)">
            Mark a pending participant after sharing their match outside the app.
          </p>
        </div>
        <input type="hidden" name="draw_id" value={draw} />
        <ParticipantSelect entries={pending} />
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" name="confirmed" value="yes" required />I sent this participant
          their match outside the app.
        </label>
        <button disabled={!pending.length} className="secondary">
          Record manual send
        </button>
      </form>
      <form
        className="organizer-card content-start"
        onSubmit={(event) => {
          event.preventDefault()
          submit(actions.reset, new FormData(event.currentTarget))
        }}
      >
        <div className="space-y-0.5">
          <h3>Reset reveal status</h3>
          <p className="text-xs text-(--organizer-muted)">
            Reset reveal badges without changing pairings or PINs.
          </p>
        </div>
        <label>
          Reset scope
          <select
            name="reset_scope"
            required
            value={scope}
            onChange={(event) => setScope(event.target.value)}
          >
            <option disabled value="">
              Select scope
            </option>
            {Object.entries(scopes).map(([key, title]) => (
              <option key={key} value={key}>
                {title}
              </option>
            ))}
          </select>
        </label>
        {scope === resetScope.single && <ParticipantSelect entries={data.entries} />}
        <button className="secondary">Reset status</button>
      </form>
    </div>
  )
}
