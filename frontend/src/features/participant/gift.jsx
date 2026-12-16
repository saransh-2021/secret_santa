import { useEffect, useState } from 'react'
import { Sparkles } from 'lucide-react'
export function Gift({ recipient }) {
  const [opening, setOpening] = useState(false)
  const [opened, setOpened] = useState(false)
  useEffect(() => {
    if (!opening) return
    const timer = setTimeout(() => setOpened(true), 400)
    return () => clearTimeout(timer)
  }, [opening])
  return opened ? (
    <section className="recipient" aria-live="polite">
      <Sparkles aria-hidden="true" />
      <h2>{recipient.name}</h2>
      <dl>
        {Object.entries({
          Interests: recipient.interests,
          'Please avoid': recipient.please_avoid,
          Address: recipient.address,
          Email: recipient.email,
          Phone: recipient.phone,
        })
          .filter(([, value]) => value)
          .map(([label, value]) => (
            <div key={label}>
              <dt>{label}</dt>
              <dd>{value}</dd>
            </div>
          ))}
      </dl>
    </section>
  ) : (
    <button
      type="button"
      className={opening ? 'unwrap opening' : 'unwrap'}
      onClick={() => setOpening(true)}
    >
      <span className="parcel" aria-hidden="true">
        <span />
      </span>
      Unwrap your gift
    </button>
  )
}
