export const checkInPurpose = {
  dispatch: 'dispatch',
  receipt: 'receipt',
}

export const checkInState = {
  yes: 'yes',
  no: 'no',
  unanswered: 'unanswered',
}

export const checkInReturnPage = {
  activity: 'activity',
  actions: 'actions',
}

export const checkInPurposeOptions = {
  [checkInPurpose.dispatch]: { label: 'Dispatch', field: 'dispatched', column: 'Dispatched' },
  [checkInPurpose.receipt]: { label: 'Receipt', field: 'received', column: 'Received' },
}

export const checkInStates = {
  [checkInState.yes]: 'Yes',
  [checkInState.no]: 'No',
  [checkInState.unanswered]: 'Unanswered',
}

export function stateForAnswer(answer) {
  if (answer === true) return checkInState.yes
  if (answer === false) return checkInState.no
  return checkInState.unanswered
}

export function CheckInStateSelect({ label, ariaLabel, ...props }) {
  const select = (
    <select aria-label={ariaLabel} {...props}>
      {Object.entries(checkInStates).map(([value, title]) => (
        <option key={value} value={value}>
          {title}
        </option>
      ))}
    </select>
  )
  if (!label) return select
  return (
    <label>
      {label}
      {select}
    </label>
  )
}
