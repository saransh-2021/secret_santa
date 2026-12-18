import { useState } from 'react'
import { Eye, EyeOff } from 'lucide-react'

export function SecretInput(props) {
  const [shown, setShown] = useState(false)
  const Icon = shown ? EyeOff : Eye
  return (
    <span className="secret-input">
      <input {...props} type={shown ? 'text' : 'password'} />
      <button
        type="button"
        aria-label={shown ? 'Hide PIN' : 'Show PIN'}
        onClick={() => setShown(!shown)}
      >
        <Icon aria-hidden="true" />
      </button>
    </span>
  )
}
