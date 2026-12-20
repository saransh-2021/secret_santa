import { useEffect, useRef } from 'react'

const UPDATED_CLASS = 'organizer-cell-updated'

export function useUpdateHighlight(signature) {
  const elementRef = useRef(null)
  const previousSignature = useRef(signature)

  useEffect(() => {
    if (Object.is(previousSignature.current, signature)) return
    previousSignature.current = signature
    const element = elementRef.current
    if (!element) return
    element.classList.remove(UPDATED_CLASS)
    void element.offsetWidth
    element.classList.add(UPDATED_CLASS)
  }, [signature])

  return elementRef
}
