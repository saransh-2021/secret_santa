import { useEffect, useState } from 'react'
import { Sparkles } from 'lucide-react'

export interface Recipient {
  name: string
  email: string
  address: string
  phone: string
  interests: string
  please_avoid: string
}

export function Gift({ recipient }: { recipient: Recipient }) {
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
