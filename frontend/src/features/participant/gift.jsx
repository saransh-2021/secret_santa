import { useEffect, useState } from 'react'
import { Check, Copy, Sparkles } from 'lucide-react'

export function Gift({ recipient, initiallyOpen = false, onOpened }) {
  const [opening, setOpening] = useState(false)
  const [opened, setOpened] = useState(Boolean(initiallyOpen))
  const [copied, setCopied] = useState(false)

  useEffect(() => {
    if (!opening || opened) return
    const timer = setTimeout(() => {
      setOpened(true)
      onOpened?.()
    }, 400)
    return () => clearTimeout(timer)
  }, [opening, opened, onOpened])

  useEffect(() => {
    if (!copied) return
    const timer = setTimeout(() => setCopied(false), 2000)
    return () => clearTimeout(timer)
  }, [copied])

  const preferenceEntries = [
    ['Interests', recipient.interests],
    ['Please avoid', recipient.please_avoid],
  ].filter(([, value]) => value)
  const deliveryEntries = [
    ['Address', recipient.address],
    ['Email', recipient.email],
    ['Phone', recipient.phone],
  ].filter(([, value]) => value)

  async function handleCopyAddress() {
    try {
      await navigator.clipboard?.writeText?.(recipient.address)
      setCopied(true)
    } catch {
      // Clipboard unavailable.
    }
  }

  return opened ? (
    <section className="recipient" aria-live="polite">
      <Sparkles aria-hidden="true" />
      <h2>{recipient.name}</h2>
      <div className="recipient-groups">
        {preferenceEntries.length > 0 && (
          <div className="recipient-group">
            <h3>What they like</h3>
            <dl>
              {preferenceEntries.map(([label, value]) => (
                <div key={label}>
                  <dt>{label}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
          </div>
        )}
        {deliveryEntries.length > 0 && (
          <div className="recipient-group">
            <div className="recipient-group-header">
              <h3>Where to ship</h3>
              {recipient.address && (
                <button type="button" className="copy-address-btn" onClick={handleCopyAddress}>
                  {copied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
                  {copied ? 'Copied' : 'Copy address'}
                </button>
              )}
            </div>
            <dl>
              {deliveryEntries.map(([label, value]) => (
                <div key={label}>
                  <dt>{label}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
          </div>
        )}
      </div>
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
