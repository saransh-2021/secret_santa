import { useState } from 'react'
import { RotateCcw, Save, SlidersHorizontal } from 'lucide-react'
import { actions } from './routes'

const groups = [
  {
    title: 'Event',
    fields: ['event_name', 'event_budget', 'event_currency', 'dispatch_date', 'reveal_date'],
  },
  {
    title: 'Features',
    fields: ['reveal_day_pairings_enabled', 'pairing_swaps_enabled'],
  },
  {
    title: 'Email timing',
    fields: [
      'email_worker_poll_seconds',
      'dispatch_email_max_age_seconds',
      'receipt_email_max_age_seconds',
      'receipt_min_dispatched_percent',
    ],
  },
  {
    title: 'Recovery limits',
    fields: ['pin_recovery_minutes', 'recovery_email_cooldown_seconds', 'recovery_ip_max_requests'],
  },
]

const fields = {
  event_name: { label: 'Event name', type: 'text' },
  event_budget: { label: 'Gift budget', type: 'number', min: 0.01, step: '0.01' },
  event_currency: {
    label: 'Currency code',
    type: 'text',
    minLength: 3,
    maxLength: 3,
    pattern: '[A-Za-z]{3}',
  },
  dispatch_date: { label: 'Dispatch date', type: 'date' },
  reveal_date: { label: 'Reveal date', type: 'date' },
  reveal_day_pairings_enabled: { label: 'Reveal day pairings', type: 'checkbox' },
  pairing_swaps_enabled: { label: 'Pairing swaps', type: 'checkbox' },
  email_worker_poll_seconds: {
    label: 'Worker poll interval',
    type: 'number',
    min: 5,
    max: 3600,
    unit: 'seconds',
  },
  dispatch_email_max_age_seconds: {
    label: 'Dispatch email link age',
    type: 'number',
    min: 1,
    unit: 'seconds',
  },
  receipt_email_max_age_seconds: {
    label: 'Receipt email link age',
    type: 'number',
    min: 1,
    unit: 'seconds',
  },
  receipt_min_dispatched_percent: {
    label: 'Minimum dispatched before receipt',
    type: 'number',
    min: 0,
    max: 100,
    unit: '%',
  },
  pin_recovery_minutes: {
    label: 'PIN recovery link lifetime',
    type: 'number',
    min: 1,
    max: 240,
    unit: 'minutes',
  },
  recovery_email_cooldown_seconds: {
    label: 'Recovery email cooldown',
    type: 'number',
    min: 1,
    max: 3600,
    unit: 'seconds',
  },
  recovery_ip_max_requests: {
    label: 'Recovery requests per IP',
    type: 'number',
    min: 1,
    max: 100,
  },
}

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

function SettingRow({ name, setting, value, onChange, onDefault, resetting }) {
  const field = fields[name]
  const defaultValue = editableDefault(setting, field)
  const isCustom = !setting.is_default || value !== defaultValue || resetting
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
          <button
            aria-label={`Use default for ${field.label}`}
            className="secondary organizer-setting-reset"
            disabled={!isCustom}
            title="Use default"
            type="button"
            onClick={onDefault}
          >
            <RotateCcw aria-hidden="true" />
          </button>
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
          min={field.min}
          max={field.max}
          minLength={field.minLength}
          maxLength={field.maxLength}
          pattern={field.pattern}
          required={field.type !== 'date'}
          step={field.step ?? (field.type === 'number' ? 1 : undefined)}
          onChange={(event) =>
            onChange(
              name === 'event_currency' ? event.target.value.toUpperCase() : event.target.value,
            )
          }
        />
        {field.unit && <span className="organizer-setting-unit">{field.unit}</span>}
        <button
          aria-label={`Use default for ${field.label}`}
          className="secondary organizer-setting-reset"
          disabled={!isCustom}
          title="Use default"
          type="button"
          onClick={onDefault}
        >
          <RotateCcw aria-hidden="true" />
        </button>
      </div>
    </div>
  )
}

export function Settings({ data, submit, busy }) {
  const [values, setValues] = useState(() => initialValues(data))
  const [resetNames, setResetNames] = useState(() => new Set())
  const [liveConfirmation, setLiveConfirmation] = useState('')
  const baseline = initialValues(data)
  const changedNames = Object.keys(fields).filter((name) => values[name] !== baseline[name])
  const pendingCount = new Set([...changedNames, ...resetNames]).size
  const dirty = pendingCount > 0
  const liveConfirmed = data.environment !== 'live' || liveConfirmation === 'live'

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
      <div className="flex flex-wrap items-start justify-between gap-3">
        <h2>Configuration</h2>
        <SlidersHorizontal className="size-5 text-(--organizer-muted)" aria-hidden="true" />
      </div>
      <form className="mt-5" onSubmit={save}>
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
                    onDefault={() => restoreDefault(name)}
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
          <button disabled={busy || !dirty || !liveConfirmed}>
            <Save aria-hidden="true" />
            Save settings
          </button>
        </div>
      </form>
    </div>
  )
}
