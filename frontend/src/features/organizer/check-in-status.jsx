export const checkInPurposes = {
  dispatch: 'Dispatch',
  receipt: 'Receipt',
}

export const checkInStates = {
  yes: 'Yes',
  no: 'No',
  unanswered: 'Unanswered',
}

export function stateForAnswer(answer) {
  if (answer === true) return 'yes'
  if (answer === false) return 'no'
  return 'unanswered'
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
