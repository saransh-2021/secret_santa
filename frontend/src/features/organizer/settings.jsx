import { useEffect, useState } from 'react'
import { RotateCcw, Save, X } from 'lucide-react'
import { actions } from './routes'

const fields = {
  event_name: { group: 'Event', label: 'Event name', type: 'text' },
  event_budget: { group: 'Event', label: 'Gift budget', type: 'number' },
  event_currency: { group: 'Event', label: 'Currency code', type: 'text' },
  dispatch_date: { group: 'Event', label: 'Dispatch date', type: 'date' },
  arrival_date: { group: 'Event', label: 'Arrive-by date', type: 'date' },
  reveal_date: { group: 'Event', label: 'Reveal date', type: 'date' },
  automation_enabled: {
    group: 'Automation & Timeline',
    label: 'Automated lifecycle',
    type: 'checkbox',
  },
  event_timezone: {
    group: 'Automation & Timeline',
    label: 'Event timezone',
    type: 'text',
    required: true,
  },
  draw_at: {
    group: 'Automation & Timeline',
    label: null,
    type: 'datetime-local',
  },
  reveal_reminder_at: {
    group: 'Automation & Timeline',
    label: null,
    type: 'datetime-local',
  },
  direct_reveal_at: {
    group: 'Automation & Timeline',
    label: null,
    type: 'datetime-local',
  },
  dispatch_request_at: {
    group: 'Automation & Timeline',
    label: null,
    type: 'datetime-local',
  },
  dispatch_reminder_at: {
    group: 'Automation & Timeline',
    label: null,
    type: 'datetime-local',
  },
  receipt_request_at: {
    group: 'Automation & Timeline',
    label: null,
    type: 'datetime-local',
  },
  receipt_reminder_at: {
    group: 'Automation & Timeline',
    label: null,
    type: 'datetime-local',
  },
  reveal_day_at: {
    group: 'Automation & Timeline',
    label: null,
    type: 'datetime-local',
  },
  thank_you_at: {
    group: 'Automation & Timeline',
    label: null,
    type: 'datetime-local',
  },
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

const groups = ['Event', 'Automation & Timeline', 'Email timing', 'Recovery limits'].map(
  (title) => ({
    title,
    fields: Object.keys(fields).filter((name) => fields[name].group === title),
  }),
)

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

function displaySettingValue(value, type) {
  if (value === '' || value == null) return 'Not set'
  if (type === 'checkbox') return value ? 'On' : 'Off'
  return String(value)
}

function SettingRow({ name, label, setting, value, onChange, resetting }) {
  const field = fields[name]
  const defaultValue = editableDefault(setting, field)
  const isCustom = !resetting && (!setting.is_default || value !== defaultValue)
  if (field.type === 'checkbox')
    return (
      <div className="organizer-setting-row organizer-setting-toggle-row">
        <div>
          <label className="organizer-setting-label" htmlFor={`setting-${name}`}>
            {label}
          </label>
          <span className="organizer-setting-state">{isCustom ? 'Custom' : 'Using default'}</span>
        </div>
        <div className="flex items-center gap-2.5">
          <input
            aria-label={label}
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
        <span>{label}</span>
        <span className="organizer-setting-state">{isCustom ? 'Custom' : 'Using default'}</span>
      </label>
      <div className="organizer-setting-control">
        <input
          aria-label={label}
          id={`setting-${name}`}
          type={field.type}
          value={value}
          required={field.required ?? ['text', 'number'].includes(field.type)}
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

export function Settings({ data, submit, busy, onDraftChange }) {
  const [values, setValues] = useState(() => initialValues(data))
  const [resetNames, setResetNames] = useState(() => new Set())
  const [resetDialogOpen, setResetDialogOpen] = useState(false)
  const [selectedNames, setSelectedNames] = useState(() => new Set())
  const [liveConfirmation, setLiveConfirmation] = useState('')
  const baseline = initialValues(data)
  const changedNames = Object.keys(fields).filter((name) => values[name] !== baseline[name])
  const pendingCount = new Set([...changedNames, ...resetNames]).size
  const dirty = pendingCount > 0
  useEffect(() => {
    onDraftChange?.(dirty || resetDialogOpen || Boolean(liveConfirmation))
  }, [dirty, liveConfirmation, onDraftChange, resetDialogOpen])
  useEffect(() => () => onDraftChange?.(false), [onDraftChange])
  const liveConfirmed = data.environment !== 'live' || liveConfirmation === 'live'
  const customNames = Object.keys(fields).filter((name) => {
    const field = fields[name]
    return (
      !resetNames.has(name) &&
      (!data.settings[name].is_default ||
        values[name] !== editableDefault(data.settings[name], field))
    )
  })
  const customGroups = groups.filter((group) =>
    group.fields.some((name) => customNames.includes(name)),
  )
  const labelFor = (name) => fields[name].label ?? data.automation_milestone_labels?.[name] ?? name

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

  function toggleNames(names, checked) {
    setSelectedNames((current) => {
      const next = new Set(current)
      for (const name of names) {
        if (checked) next.add(name)
        else next.delete(name)
      }
      return next
    })
  }

  function restoreSelectedDefaults() {
    for (const name of selectedNames) restoreDefault(name)
    setResetDialogOpen(false)
    setSelectedNames(new Set())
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
      <h2>Event &amp; runtime settings</h2>
      <p className="mt-1 mb-5 text-sm text-(--organizer-muted)">
        Configure event dates, automated schedules, email timing, and recovery limits.
      </p>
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
                    label={labelFor(name)}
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
            <div className="mt-4 organizer-reset-list">
              <label className="organizer-reset-choice organizer-reset-choice-all">
                <input
                  checked={customNames.length > 0 && selectedNames.size === customNames.length}
                  type="checkbox"
                  onChange={(event) => toggleNames(customNames, event.target.checked)}
                />
                <span>All custom settings</span>
              </label>
              {customGroups.map((group) => {
                const names = group.fields.filter((name) => customNames.includes(name))
                return (
                  <section className="organizer-reset-group" key={group.title}>
                    <label className="organizer-reset-group-choice">
                      <input
                        aria-label={`Select ${group.title} settings`}
                        checked={names.length > 0 && names.every((name) => selectedNames.has(name))}
                        type="checkbox"
                        onChange={(event) => toggleNames(names, event.target.checked)}
                      />
                      <span>{group.title}</span>
                    </label>
                    <div>
                      {names.map((name) => {
                        const field = fields[name]
                        return (
                          <label className="organizer-reset-choice" key={name}>
                            <input
                              aria-label={`Restore ${labelFor(name)}`}
                              checked={selectedNames.has(name)}
                              type="checkbox"
                              onChange={(event) => toggleNames([name], event.target.checked)}
                            />
                            <span className="organizer-reset-name">{labelFor(name)}</span>
                            <span className="organizer-reset-values">
                              <span className="organizer-reset-current">
                                {displaySettingValue(values[name], field.type)}
                              </span>
                              <span aria-hidden="true">→</span>
                              <span className="organizer-reset-default">
                                {displaySettingValue(
                                  editableDefault(data.settings[name], field),
                                  field.type,
                                )}
                              </span>
                            </span>
                          </label>
                        )
                      })}
                    </div>
                  </section>
                )
              })}
            </div>
            <div className="mt-5 flex justify-end gap-2">
              <button className="secondary" type="button" onClick={() => setResetDialogOpen(false)}>
                Cancel
              </button>
              <button
                disabled={selectedNames.size === 0}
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
