// Warm a read when the pointer reaches a link or the keyboard focuses it.
export function prefetchOn(prime) {
  return { onPointerEnter: prime, onFocus: prime }
}
