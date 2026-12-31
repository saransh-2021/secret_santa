import { useEffect, useState } from 'react'
import { Check, Copy, Sparkles } from 'lucide-react'

export function Gift({ recipient, initiallyOpen = false, onOpened }) {
  const [opening, setOpening] = useState(false)
  const [opened, setOpened] = useState(Boolean(initiallyOpen))
  const [copiedField, setCopiedField] = useState(null)

  useEffect(() => {
    if (!opening || opened) return
    const timer = setTimeout(() => {
      setOpened(true)
      onOpened?.()
    }, 400)
    return () => clearTimeout(timer)
  }, [opening, opened, onOpened])

  useEffect(() => {
    if (copiedField === null) return
    const timer = setTimeout(() => setCopiedField(null), 2000)
    return () => clearTimeout(timer)
  }, [copiedField])

  const preferenceEntries = [
    ['Interests', recipient.interests],
    ['Please avoid', recipient.please_avoid],
  ].filter(([, value]) => value)
  const deliveryEntries = [
    ['Address', recipient.address],
    ['Email', recipient.email],
    ['Phone', recipient.phone],
  ].filter(([, value]) => value)

  async function handleCopyField(label, value) {
    try {
      await navigator.clipboard?.writeText?.(value)
      setCopiedField(label)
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
            <h3>Where to ship</h3>
            <dl>
              {deliveryEntries.map(([label, value]) => {
                const isCopied = copiedField === label
                const lower = label.toLowerCase()
                return (
                  <div key={label} className="recipient-copy-row">
                    <div className="min-w-0">
                      <dt>{label}</dt>
                      <dd>{value}</dd>
                    </div>
                    <button
                      type="button"
                      className={`recipient-copy-btn ${isCopied ? 'is-copied' : ''}`.trim()}
                      aria-label={isCopied ? `Copied ${lower}` : `Copy ${lower}`}
                      title={isCopied ? 'Copied' : `Copy ${lower}`}
                      onClick={() => void handleCopyField(label, value)}
                    >
                      {isCopied ? <Check aria-hidden="true" /> : <Copy aria-hidden="true" />}
                    </button>
                  </div>
                )
              })}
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
