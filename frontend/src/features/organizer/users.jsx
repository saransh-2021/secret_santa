import { useEffect, useRef, useState } from 'react'
import { Download, Share2, X } from 'lucide-react'
import { SecretInput } from '../../shared/ui/secret-input'
import { renderOnboardingPassPng } from './onboarding-pass'
import { actions } from './routes'

function OrganizerSecretInput(props) {
  const containerRef = useRef(null)
  useEffect(() => {
    const container = containerRef.current
    if (!container) return undefined
    const updateLabel = () => {
      const button = container.querySelector('button')
      const current = button?.getAttribute('aria-label')
      if (!button || !current) return
      const next = `${current.startsWith('Hide') ? 'Hide' : 'Show'} secret`
      if (current !== next) button.setAttribute('aria-label', next)
    }
    updateLabel()
    const observer = new MutationObserver(updateLabel)
    observer.observe(container, {
      attributes: true,
      attributeFilter: ['aria-label'],
      subtree: true,
    })
    return () => observer.disconnect()
  }, [])
  return (
    <span ref={containerRef}>
      <SecretInput {...props} />
    </span>
  )
}

function OnboardingPass({ onboarding, eventTitle }) {
  const [dismissed, setDismissed] = useState(false)
  const [pass, setPass] = useState(null)
  const [shareError, setShareError] = useState('')
  useEffect(() => {
    let current = true
    renderOnboardingPassPng(onboarding, eventTitle).then(
      (rendered) => {
        if (current) setPass(rendered)
      },
      () => {
        if (current) setShareError('The PNG onboarding pass could not be rendered.')
      },
    )
    return () => {
      current = false
    }
  }, [eventTitle, onboarding])
  const downloadPass = () => {
    if (!pass) return
    const link = document.createElement('a')
    link.href = pass.dataUrl
    link.download = pass.filename
    link.click()
  }
  const sharePass = async () => {
    if (!pass) return
    if (!pass.blob || typeof navigator.share !== 'function') {
      downloadPass()
      return
    }
    const file = new File([pass.blob], pass.filename, { type: 'image/png' })
    if (navigator.canShare && !navigator.canShare({ files: [file] })) {
      downloadPass()
      return
    }
    try {
      await navigator.share({ files: [file], title: 'One-Time Onboarding Pass' })
      setShareError('')
    } catch (error) {
      if (error?.name !== 'AbortError') {
        setShareError('The PNG onboarding pass could not be shared.')
      }
    }
  }
  if (dismissed) return null
  return (
    <section className="organizer-card space-y-4" aria-label="One-Time Onboarding Pass">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h2>One-Time Onboarding Pass</h2>
          <p className="text-sm text-(--organizer-muted)">
            {onboarding.role_label} access credentials for {onboarding.username}.
          </p>
        </div>
        <button
          aria-label="Dismiss onboarding pass"
          className="secondary min-h-9 px-2.5"
          type="button"
          onClick={() => setDismissed(true)}
        >
          <X />
        </button>
      </div>
      {shareError && <p role="alert">{shareError}</p>}
      {pass && (
        <>
          <img
            alt={`Onboarding pass for ${onboarding.username}`}
            className="mx-auto block h-auto w-full max-w-3xl rounded-lg border border-rule"
            src={pass.dataUrl}
          />
          <div className="flex flex-wrap gap-2">
            <a
              className="button inline-flex items-center gap-2"
              href={pass.dataUrl}
              download={pass.filename}
            >
              <Download />
              Download / Share Pass (.png)
            </a>
            <button className="secondary" type="button" onClick={sharePass}>
              <Share2 />
              Share Pass (.png)
            </button>
          </div>
        </>
      )}
    </section>
  )
}

function actionForm(user, userAction, extra = {}, environment) {
  const form = new FormData()
  form.set('user_action', userAction)
  form.set('user_id', user.user_id)
  form.set('expected_updated_at', user.updated_at)
  Object.entries(extra).forEach(([name, value]) => form.set(name, value))
  if (environment === 'live') form.set('confirm_environment', 'live')
  return form
}

function AccountRow({ user, roleOptions, viewer, environment, submit, busy }) {
  const [selectedRole, setSelectedRole] = useState(user.role)
  const isSelf = user.user_id === viewer?.user_id
  if (user.is_bootstrap) {
    return (
      <tr>
        <td>{user.username}</td>
        <td>{user.role_label}</td>
        <td>{user.mfa_required ? 'Authenticator + PIN' : 'PIN only'}</td>
        <td>{user.enabled ? 'Active' : 'Disabled'}</td>
        <td>
          <span className="status-pill">Read-only</span>
        </td>
      </tr>
    )
  }
  const submitAction = (name, extra) =>
    submit(actions.users, actionForm(user, name, extra, environment))
  return (
    <tr>
      <td>{user.username}</td>
      <td>
        <div className="space-y-2">
          <select
            aria-label={`Role for ${user.username}`}
            value={selectedRole}
            onChange={(event) => setSelectedRole(event.target.value)}
          >
            {roleOptions.map((option) => (
              <option key={option.role} value={option.role}>
                {option.label}
              </option>
            ))}
          </select>
          <button
            className="secondary"
            type="button"
            disabled={busy || isSelf}
            onClick={() => submitAction('set_role', { role: selectedRole })}
          >
            Update role
          </button>
        </div>
      </td>
      <td>{user.mfa_required ? 'Authenticator + PIN' : 'PIN only'}</td>
      <td>{user.enabled ? 'Active' : 'Disabled'}</td>
      <td>
        <div className="flex flex-wrap gap-2">
          <button
            className="secondary"
            type="button"
            disabled={busy || (user.enabled && isSelf)}
            onClick={() => submitAction(user.enabled ? 'disable' : 'enable')}
          >
            {user.enabled ? 'Disable' : 'Enable'}
          </button>
          <button
            className="secondary"
            type="button"
            disabled={busy}
            onClick={() => submitAction('reset_pin')}
          >
            Reset PIN
          </button>
          {user.mfa_required && (
            <button
              className="secondary"
              type="button"
              disabled={busy}
              onClick={() => submitAction('rotate_mfa')}
            >
              Rotate authenticator
            </button>
          )}
          <button
            className="danger secondary"
            type="button"
            disabled={busy || isSelf}
            onClick={() => submitAction('delete')}
          >
            Remove
          </button>
        </div>
      </td>
    </tr>
  )
}

function CreateOrganizer({ data, submit, busy }) {
  const roleOptions = data.role_options ?? []
  const [selectedRole, setSelectedRole] = useState(roleOptions[0]?.role ?? '')
  const selected = roleOptions.find((option) => option.role === selectedRole)
  return (
    <section className="organizer-card">
      <form
        aria-label="Create organizer user"
        className="content-start"
        onSubmit={(event) => {
          event.preventDefault()
          submit(actions.users, new FormData(event.currentTarget))
        }}
      >
        <h2>Create organizer</h2>
        <input type="hidden" name="user_action" value="create" />
        <label>
          Username
          <input required name="username" maxLength={32} autoCapitalize="none" spellCheck={false} />
        </label>
        <label>
          Role
          <select
            name="role"
            value={selectedRole}
            onChange={(event) => setSelectedRole(event.target.value)}
          >
            {roleOptions.map((option) => (
              <option key={option.role} value={option.role}>
                {option.label}
              </option>
            ))}
          </select>
        </label>
        {selected?.summary && (
          <p className="text-sm text-(--organizer-muted)">{selected.summary}</p>
        )}
        <label htmlFor="create-organizer-pin">PIN</label>
        <OrganizerSecretInput
          id="create-organizer-pin"
          name="pin"
          maxLength={128}
          placeholder="Optional (leave blank to auto-generate)"
        />
        {data.environment === 'live' && (
          <label>
            Type LIVE to confirm
            <input required name="confirm_environment" />
          </label>
        )}
        <button type="submit" disabled={busy}>
          Create organizer
        </button>
      </form>
    </section>
  )
}

export function Users({ data, submit, busy }) {
  const roleOptions = data.role_options ?? []
  return (
    <div className="space-y-6">
      {data.onboarding && (
        <OnboardingPass
          key={`${data.onboarding.user_id}:${data.onboarding.username}`}
          onboarding={data.onboarding}
          eventTitle={data.event?.event_title}
        />
      )}
      <CreateOrganizer data={data} submit={submit} busy={busy} />
      <section className="organizer-card space-y-4">
        <h2>Organizer accounts</h2>
        <div className="organizer-table-wrap">
          <table>
            <thead>
              <tr>
                <th>Username</th>
                <th>Role</th>
                <th>Sign-in factor</th>
                <th>Status</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              {(data.users ?? []).map((user) => (
                <AccountRow
                  key={user.user_id}
                  user={user}
                  roleOptions={roleOptions}
                  viewer={data.viewer}
                  environment={data.environment}
                  submit={submit}
                  busy={busy}
                />
              ))}
            </tbody>
          </table>
        </div>
      </section>
    </div>
  )
}
