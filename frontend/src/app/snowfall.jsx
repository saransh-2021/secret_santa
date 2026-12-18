import { Snowflake } from 'lucide-react'

const flakes = [
  [2, 12, 2],
  [9, 15, 11],
  [16, 10, 4],
  [23, 13, 2.5],
  [29, 14, 11],
  [36, 11, 5],
  [42, 15, 4],
  [48, 12, 10],
  [54, 14, 7],
  [61, 10, 1],
  [68, 13, 10],
  [74, 11, 6],
  [81, 15, 3],
  [88, 12, 11],
  [94, 10, 5],
]

export function Snowfall() {
  return (
    <div className="snow-layer" aria-hidden="true">
      {flakes.map(([left, duration, phase]) => (
        <Snowflake
          key={left}
          className="snowflake"
          style={{
            left: `${left}%`,
            animationDuration: `${duration}s`,
            animationDelay: `-${phase}s`,
          }}
          strokeWidth={1.5}
        />
      ))}
    </div>
  )
}
