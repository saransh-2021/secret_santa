import { useState } from 'react'
import { RotateCcw, Save, X } from 'lucide-react'
import { actions } from './routes'

const fields = {
  event_name: { group: 'Event', label: 'Event name', type: 'text' },
  event_budget: { group: 'Event', label: 'Gift budget', type: 'number' },
  event_currency: { group: 'Event', label: 'Currency code', type: 'text' },
  dispatch_date: { group: 'Event', label: 'Dispatch date', type: 'date' },
  reveal_date: { group: 'Event', label: 'Reveal date', type: 'date' },
  reveal_day_pairings_enabled: {
    group: 'Features',
    label: 'Reveal day pairings',
    type: 'checkbox',
  },
  pairing_swaps_enabled: { group: 'Features', label: 'Pairing swaps', type: 'checkbox' },
  email_worker_poll_seconds: {
    group: 'Email timing',
    label: 'Worker poll interval',
    type: 'number',
    unit: 'seconds',
  },
  dispatch_email_max_age_seconds: {
    group: 'Email timing',
    label: 'Dispatch email link age',
    type: 'number',
    unit: 'seconds',
  },
  receipt_email_max_age_seconds: {
    group: 'Email timing',
    label: 'Receipt email link age',
    type: 'number',
    unit: 'seconds',
  },
  receipt_min_dispatched_percent: {
    group: 'Email timing',
    label: 'Minimum dispatched before receipt',
    type: 'number',
    unit: '%',
  },
  pin_recovery_minutes: {
    group: 'Recovery limits',
    label: 'PIN recovery link lifetime',
    type: 'number',
    unit: 'minutes',
  },
  recovery_email_cooldown_seconds: {
    group: 'Recovery limits',
    label: 'Recovery email cooldown',
    type: 'number',
    unit: 'seconds',
  },
  recovery_ip_max_requests: {
    group: 'Recovery limits',
    label: 'Recovery requests per IP',
    type: 'number',
  },
}

const groups = ['Event', 'Features', 'Email timing', 'Recovery limits'].map((title) => ({
  title,
  fields: Object.keys(fields).filter((name) => fields[name].group === title),
}))

function editableValue(setting, field) {
  if (field.type === 'checkbox') return Boolean(setting.value)
  return setting.value == null ? '' : String(setting.value)
}

function editableDefault(setting, field) {
  if (field.type === 'checkbox') return Boolean(setting.default)
  return setting.default == null ? '' : String(setting.default)
}

function initialValues(data) {
  return Object.fromEntries(
    Object.entries(fields).map(([name, field]) => [
      name,
      editableValue(data.settings[name], field),
    ]),
  )
}

function SettingRow({ name, setting, value, onChange, resetting }) {
  const field = fields[name]
  const defaultValue = editableDefault(setting, field)
  const isCustom = !resetting && (!setting.is_default || value !== defaultValue)
  if (field.type === 'checkbox')
    return (
      <div className="organizer-setting-row organizer-setting-toggle-row">
        <div>
          <label className="organizer-setting-label" htmlFor={`setting-${name}`}>
            {field.label}
          </label>
          <span className="organizer-setting-state">{isCustom ? 'Custom' : 'Using default'}</span>
        </div>
        <div className="flex items-center gap-2.5">
          <input
            aria-label={field.label}
            checked={Boolean(value)}
            id={`setting-${name}`}
            type="checkbox"
            onChange={(event) => onChange(event.target.checked)}
          />
        </div>
      </div>
    )

  return (
    <div className="organizer-setting-row">
      <label className="organizer-setting-label" htmlFor={`setting-${name}`}>
        <span>{field.label}</span>
        <span className="organizer-setting-state">{isCustom ? 'Custom' : 'Using default'}</span>
      </label>
      <div className="organizer-setting-control">
        <input
          aria-label={field.label}
          id={`setting-${name}`}
          type={field.type}
          value={value}
          required={field.type !== 'date'}
          step={field.type === 'number' ? 'any' : undefined}
          onChange={(event) =>
            onChange(
              name === 'event_currency' ? event.target.value.toUpperCase() : event.target.value,
            )
          }
        />
        {field.unit && <span className="organizer-setting-unit">{field.unit}</span>}
      </div>
    </div>
  )
}

export function Settings({ data, submit, busy }) {
  const [values, setValues] = useState(() => initialValues(data))
  const [resetNames, setResetNames] = useState(() => new Set())
  const [resetDialogOpen, setResetDialogOpen] = useState(false)
  const [selectedGroups, setSelectedGroups] = useState(() => new Set())
  const [liveConfirmation, setLiveConfirmation] = useState('')
  const baseline = initialValues(data)
  const changedNames = Object.keys(fields).filter((name) => values[name] !== baseline[name])
  const pendingCount = new Set([...changedNames, ...resetNames]).size
  const dirty = pendingCount > 0
  const liveConfirmed = data.environment !== 'live' || liveConfirmation === 'live'
  const customNames = Object.keys(fields).filter((name) => {
    const field = fields[name]
    return (
      !data.settings[name].is_default ||
      values[name] !== editableDefault(data.settings[name], field)
    )
  })
  const customGroups = groups.filter((group) =>
    group.fields.some((name) => customNames.includes(name)),
  )

  function update(name, value) {
    if (
      fields[name].type === 'date' &&
      value === '' &&
      editableDefault(data.settings[name], fields[name]) === ''
    ) {
      restoreDefault(name)
      return
    }
    setValues((current) => ({ ...current, [name]: value }))
    setResetNames((current) => {
      if (!current.has(name)) return current
      const next = new Set(current)
      next.delete(name)
      return next
    })
  }

  function restoreDefault(name) {
    const field = fields[name]
    setValues((current) => ({
      ...current,
      [name]: editableDefault(data.settings[name], field),
    }))
    setResetNames((current) => new Set(current).add(name))
  }

  function toggleGroup(group, checked) {
    setSelectedGroups((current) => {
      const next = new Set(current)
      if (checked) next.add(group)
      else next.delete(group)
      return next
    })
  }

  function restoreSelectedDefaults() {
    const restoreAll = selectedGroups.has('All custom settings')
    const names = customNames.filter((name) => restoreAll || selectedGroups.has(fields[name].group))
    for (const name of names) restoreDefault(name)
    setResetDialogOpen(false)
    setSelectedGroups(new Set())
  }

  function save(event) {
    event.preventDefault()
    if (!dirty || !liveConfirmed) return
    const form = new FormData()
    form.set('expected_updated_at', data.expected_updated_at ?? '')
    for (const name of changedNames) {
      if (!resetNames.has(name)) form.set(name, String(values[name]))
    }
    for (const name of resetNames) form.append('reset_name', name)
    if (data.environment === 'live') form.set('confirmed_environment', 'live')
    submit(actions.settings, form)
  }

  return (
    <div className="organizer-settings-page">
      <form aria-label="Settings configuration" onSubmit={save}>
        <div className="organizer-settings-grid">
          {groups.map((group) => (
            <section className="organizer-settings-section" key={group.title}>
              <h3>{group.title}</h3>
              <div>
                {group.fields.map((name) => (
                  <SettingRow
                    key={name}
                    name={name}
                    setting={data.settings[name]}
                    value={values[name]}
                    resetting={resetNames.has(name)}
                    onChange={(value) => update(name, value)}
                  />
                ))}
              </div>
            </section>
          ))}
        </div>
        {data.environment === 'live' && (
          <label className="mt-5 max-w-md">
            Type LIVE to confirm
            <input
              autoComplete="off"
              name="live_confirmation"
              value={liveConfirmation}
              onChange={(event) => setLiveConfirmation(event.target.value.toLowerCase())}
            />
          </label>
        )}
        <div className="organizer-settings-footer">
          <span className="text-xs text-(--organizer-muted)">
            {dirty ? `${pendingCount} pending change(s)` : 'No pending changes'}
          </span>
          <div className="flex flex-wrap items-center justify-end gap-2">
            <button
              className="secondary"
              disabled={busy || customNames.length === 0}
              type="button"
              onClick={() => setResetDialogOpen(true)}
            >
              <RotateCcw aria-hidden="true" />
              Restore defaults
            </button>
            <button disabled={busy || !dirty || !liveConfirmed}>
              <Save aria-hidden="true" />
              Save settings
            </button>
          </div>
        </div>
      </form>
      {resetDialogOpen && (
        <div
          aria-label="Restore defaults"
          aria-modal="true"
          className="organizer-settings-dialog-backdrop"
          role="dialog"
        >
          <div className="organizer-settings-dialog">
            <div className="flex items-center justify-between gap-3">
              <h3>Restore defaults</h3>
              <button
                aria-label="Close restore dialog"
                className="organizer-settings-dialog-close"
                type="button"
                onClick={() => setResetDialogOpen(false)}
              >
                <X aria-hidden="true" />
              </button>
            </div>
            <p className="mt-2 text-sm text-(--organizer-muted)">
              Choose which custom settings to return to their built-in defaults.
            </p>
            <div className="mt-4 space-y-2">
              <label className="organizer-reset-choice">
                <input
                  checked={selectedGroups.has('All custom settings')}
                  type="checkbox"
                  onChange={(event) => toggleGroup('All custom settings', event.target.checked)}
                />
                <span>All custom settings</span>
              </label>
              {customGroups.map((group) => (
                <label className="organizer-reset-choice" key={group.title}>
                  <input
                    checked={
                      selectedGroups.has('All custom settings') || selectedGroups.has(group.title)
                    }
                    disabled={selectedGroups.has('All custom settings')}
                    type="checkbox"
                    onChange={(event) => toggleGroup(group.title, event.target.checked)}
                  />
                  <span>{group.title}</span>
                </label>
              ))}
            </div>
            <div className="mt-5 flex justify-end gap-2">
              <button className="secondary" type="button" onClick={() => setResetDialogOpen(false)}>
                Cancel
              </button>
              <button
                disabled={selectedGroups.size === 0}
                type="button"
                onClick={restoreSelectedDefaults}
              >
                Restore selected
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
