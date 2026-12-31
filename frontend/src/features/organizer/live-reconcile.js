function isObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function itemIdentity(value, index) {
  if (!isObject(value) && !Array.isArray(value)) return `${typeof value}:${String(value)}`
  if (Array.isArray(value)) {
    const [row] = value
    if (isObject(row) && row.giver_id) return row.giver_id
  }
  if (isObject(value)) {
    if (value.giver_id && value.kind) return `${value.kind}:${value.giver_id}`
    if (value.giver_id) return value.giver_id
    if (value.player_giver_id) return value.player_giver_id
    if (value.giver) return value.giver
    if (value.kind) return value.kind
  }
  return `index:${index}`
}

function reconcileValue(previous, incoming) {
  if (Object.is(previous, incoming)) return previous
  if (Array.isArray(previous) && Array.isArray(incoming)) {
    const previousByIdentity = new Map()
    previous.forEach((item, index) => previousByIdentity.set(itemIdentity(item, index), item))
    const reconciled = incoming.map((item, index) =>
      reconcileValue(previousByIdentity.get(itemIdentity(item, index)), item),
    )
    const same =
      previous.length === reconciled.length &&
      reconciled.every((item, index) => item === previous[index])
    return same ? previous : reconciled
  }
  if (isObject(previous) && isObject(incoming)) {
    const previousKeys = Object.keys(previous)
    const incomingKeys = Object.keys(incoming)
    const keysMatch =
      previousKeys.length === incomingKeys.length &&
      incomingKeys.every((key) => Object.hasOwn(previous, key))
    let same = keysMatch
    const result = {}
    incomingKeys.forEach((key) => {
      const value = reconcileValue(previous[key], incoming[key])
      result[key] = value
      if (value !== previous[key]) same = false
    })
    return same ? previous : result
  }
  return incoming
}

export function reconcileOverview(previous, incoming) {
  if (!previous || previous.draw_id !== incoming.draw_id) return incoming
  const cachedEmails = new Map(previous.entries.map((entry) => [entry.giver_id, entry.giver_email]))
  const mergedIncoming = {
    ...incoming,
    entries: incoming.entries.map((entry) => {
      const giverEmail = entry.giver_email ?? cachedEmails.get(entry.giver_id) ?? null
      return giverEmail === entry.giver_email ? entry : { ...entry, giver_email: giverEmail }
    }),
    submissions: { ...previous.submissions, ...incoming.submissions },
  }
  return reconcileValue(previous, mergedIncoming)
}

export function reconcileBoard(previous, incoming) {
  if (!previous) return incoming
  return reconcileValue(previous, incoming)
}

export function reconcileEditor(previous, incoming) {
  if (!previous) return incoming
  return reconcileValue(previous, incoming)
}

export function reconcileGuessGame(previous, incoming) {
  if (!previous || previous.draw_id !== incoming.draw_id) return incoming
  return reconcileValue(previous, {
    ...incoming,
    submissions: { ...previous.submissions, ...incoming.submissions },
  })
}
