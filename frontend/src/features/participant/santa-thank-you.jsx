import { useEffect, useRef, useState } from 'react'
import { Heart } from 'lucide-react'
import { useApi } from '../../app/providers'
import { actions, thankYouImagePath } from '../../app/router'
import { ApiError } from '../../shared/api/client'
import { StatusPill } from '../../shared/ui/status-pill'

function cloneCredentials(credentials) {
  return new URLSearchParams(credentials)
}

export function SantaThankYou({ available, opened = true, credentials }) {
  const api = useApi()
  const createdUrlsRef = useRef(new Set())
  const [thankYou, setThankYou] = useState(null)
  const [error, setError] = useState(null)

  useEffect(() => {
    if (!available || !opened || !credentials) return

    const controller = new AbortController()
    const createdUrls = new Set()
    const trackedUrls = createdUrlsRef.current
    setThankYou(null)
    setError(null)

    async function loadThankYou() {
      try {
        const view = await api.submit(actions.thankYouView, cloneCredentials(credentials))
        if (controller.signal.aborted) return

        const imageIds = view.image_ids ?? []
        const blobs = await Promise.all(
          imageIds.map((id) =>
            api.blob(thankYouImagePath(id), cloneCredentials(credentials), {
              signal: controller.signal,
            }),
          ),
        )
        if (controller.signal.aborted) return

        const photos = blobs.map((blob) => {
          const url = URL.createObjectURL(blob)
          createdUrls.add(url)
          trackedUrls.add(url)
          return url
        })
        setThankYou({
          recipientName: view.recipient_name,
          message: view.message,
          photos,
        })
      } catch (err) {
        if (controller.signal.aborted) return
        setError(
          err instanceof ApiError
            ? err.message
            : 'The thank-you is temporarily unavailable. Please try again.',
        )
      }
    }

    loadThankYou()
    return () => {
      controller.abort()
      for (const url of createdUrls) {
        URL.revokeObjectURL(url)
        trackedUrls.delete(url)
      }
    }
  }, [api, available, credentials, opened])

  if (!available || !opened || !credentials) return null

  return (
    <section className="santa-thank-you" aria-label="Thank-you from your giftee">
      <div className="santa-thank-you-header">
        <Heart aria-hidden="true" />
        <h3>
          {thankYou ? `Thank-you from ${thankYou.recipientName}` : 'Thank-you from your match'}
        </h3>
        <StatusPill tone="good">Gift loved</StatusPill>
      </div>
      {error ? (
        <p role="alert">{error}</p>
      ) : !thankYou ? (
        <p role="status" className="text-sm text-(--muted)">
          Loading thank-you...
        </p>
      ) : (
        <>
          {thankYou.message ? (
            <blockquote className="santa-thank-you-note">{thankYou.message}</blockquote>
          ) : (
            <p className="text-sm text-(--muted)">
              {thankYou.recipientName} confirmed receiving your gift and sent their thanks!
            </p>
          )}
          {thankYou.photos.length > 0 && (
            <div className="santa-thank-you-photos">
              {thankYou.photos.map((src, index) => (
                <figure key={src}>
                  <img
                    src={src}
                    alt={`Thank-you photo ${index + 1} from ${thankYou.recipientName}`}
                  />
                </figure>
              ))}
            </div>
          )}
        </>
      )}
    </section>
  )
}
