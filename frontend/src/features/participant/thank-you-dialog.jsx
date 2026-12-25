import { useEffect, useRef, useState } from 'react'
import { ImagePlus, Send, Trash2, X } from 'lucide-react'

const MAX_PHOTOS = 2
const MAX_PHOTOS_BYTES = 10 * 1024 * 1024
const ACCEPTED_PHOTO_TYPES = new Set([
  'image/jpeg',
  'image/png',
  'image/webp',
  'image/heic',
  'image/heif',
  'image/avif',
])
const ACCEPTED_PHOTO_SUFFIX = /\.(jpe?g|png|webp|heic|heif|avif)$/i

export function validateThankYouPhotos(selected) {
  if (selected.length > MAX_PHOTOS) return 'Choose at most 2 photos.'
  if (selected.reduce((total, file) => total + file.size, 0) > MAX_PHOTOS_BYTES) {
    return 'Photos must be 10 MB total or less.'
  }
  if (
    selected.some(
      (file) => !ACCEPTED_PHOTO_TYPES.has(file.type) && !ACCEPTED_PHOTO_SUFFIX.test(file.name),
    )
  ) {
    return 'Choose JPEG, PNG, WebP, HEIC, HEIF, or AVIF photos.'
  }
  return ''
}

export function revokePreviewUrl(url) {
  if (url && typeof URL.revokeObjectURL === 'function') URL.revokeObjectURL(url)
}

export function revokePreviewUrls(previews) {
  previews.forEach(({ url }) => revokePreviewUrl(url))
}

function previewUrl(file) {
  if (typeof URL.createObjectURL !== 'function') return ''
  try {
    return URL.createObjectURL(file)
  } catch {
    return ''
  }
}

export function ThankYouDialog({ busy, error, onCancel, onSubmit }) {
  const [message, setMessage] = useState('')
  const [photos, setPhotos] = useState([])
  const [validationError, setValidationError] = useState('')
  const dialog = useRef(null)
  const photosRef = useRef(photos)
  photosRef.current = photos

  useEffect(() => {
    const element = dialog.current
    if (!element) return
    if (!element.open) {
      if (typeof element.showModal === 'function') element.showModal()
      else element.setAttribute('open', '')
    }
    function cancel(event) {
      event.preventDefault()
      if (!busy) onCancel()
    }
    element.addEventListener('cancel', cancel)
    return () => element.removeEventListener('cancel', cancel)
  }, [busy, onCancel])

  useEffect(
    () => () => {
      revokePreviewUrls(photosRef.current)
    },
    [],
  )

  function choosePhotos(event) {
    const selected = Array.from(event.currentTarget.files ?? [])
    const validationError = validateThankYouPhotos(selected)
    if (validationError) {
      setValidationError(validationError)
      return
    }
    revokePreviewUrls(photos)
    setValidationError('')
    setPhotos(selected.map((file) => ({ file, url: previewUrl(file) })))
  }

  function removePhoto(index) {
    const removed = photos[index]
    revokePreviewUrl(removed?.url)
    setPhotos((current) => current.filter((_, photoIndex) => photoIndex !== index))
  }

  return (
    <dialog
      ref={dialog}
      aria-modal="true"
      aria-labelledby="thank-you-dialog-title"
      className="app-dialog thank-you-dialog"
    >
      <form
        onSubmit={(event) => {
          event.preventDefault()
          if (!validationError) onSubmit({ message, files: photos.map(({ file }) => file) })
        }}
      >
        <div className="app-dialog-heading">
          <h3 id="thank-you-dialog-title">Thank your Secret Santa</h3>
          <button
            type="button"
            className="icon-button"
            aria-label="Close thank-you dialog"
            title="Close thank-you dialog"
            disabled={busy}
            onClick={onCancel}
          >
            <X />
          </button>
        </div>
        <p className="text-sm">
          After submitting, this thank-you note and these images cannot be edited.
        </p>
        <p className="text-sm">We'll let your Secret Santa know that you loved the gift.</p>
        <label>
          Thank-you note (optional)
          <textarea
            value={message}
            maxLength={16384}
            rows={4}
            onChange={(event) => setMessage(event.target.value)}
            placeholder="A short note for your Secret Santa"
          />
        </label>
        <label className="photo-picker">
          <ImagePlus />
          Add photos
          <input
            type="file"
            accept=".jpg,.jpeg,.png,.webp,.heic,.heif,.avif,image/jpeg,image/png,image/webp,image/heic,image/heif,image/avif"
            multiple
            onChange={choosePhotos}
          />
        </label>
        <small>
          Up to 2 photos, 10 MB total. Phone photo formats are processed to JPEG for email
          compatibility.
        </small>
        {photos.length > 0 && (
          <div className="photo-previews">
            {photos.map(({ file, url }, index) => (
              <figure key={`${file.name}:${file.lastModified}`}>
                <img src={url || undefined} alt={`Selected photo ${index + 1}: ${file.name}`} />
                <button
                  type="button"
                  className="icon-button"
                  aria-label={`Remove photo ${index + 1}`}
                  title={`Remove photo ${index + 1}`}
                  onClick={() => removePhoto(index)}
                >
                  <Trash2 />
                </button>
              </figure>
            ))}
          </div>
        )}
        {(validationError || error) && <p role="alert">{validationError || error.message}</p>}
        <div className="flex justify-end gap-2">
          <button type="button" className="secondary-button" disabled={busy} onClick={onCancel}>
            Cancel
          </button>
          <button type="submit" disabled={busy || Boolean(validationError)}>
            <Send />
            {busy ? 'Submitting...' : 'Submit thank-you'}
          </button>
        </div>
      </form>
    </dialog>
  )
}
