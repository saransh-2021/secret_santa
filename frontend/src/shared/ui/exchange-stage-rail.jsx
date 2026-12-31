import { exchangeStageState } from '../../app/router'

export function ExchangeStageRail({ stages, variant = 'header', className = '' }) {
  if (!stages?.length) return null
  const variantClass = variant === 'sheet' ? 'exchange-stage-section-sheet' : ''
  return (
    <section
      aria-label="Exchange stages"
      className={`exchange-stage-section ${variantClass} ${className}`.trim().replace(/\s+/g, ' ')}
    >
      <ol className="exchange-stage-rail">
        {stages.map((step, index) => {
          const isCurrent = step.state === exchangeStageState.current
          const beforeConnector = step.state === exchangeStageState.upcoming ? 'dashed' : 'solid'
          const afterConnector =
            index === stages.length - 1
              ? step.state === exchangeStageState.upcoming
                ? 'dashed'
                : 'solid'
              : stages[index + 1]?.state === exchangeStageState.upcoming
                ? 'dashed'
                : 'solid'
          return (
            <li
              key={step.stage}
              className="exchange-stage-item"
              data-stage={step.stage}
              data-state={step.state}
              aria-current={isCurrent ? 'step' : undefined}
            >
              <div className="exchange-stage-track">
                <span
                  aria-hidden="true"
                  className="exchange-stage-line exchange-stage-line-before"
                  data-connector={beforeConnector}
                />
                <span
                  aria-hidden="true"
                  className={`exchange-stage-dot ${
                    isCurrent ? 'exchange-stage-dot-current' : ''
                  }`.trim()}
                />
                <span
                  aria-hidden="true"
                  className="exchange-stage-line exchange-stage-line-after"
                  data-connector={afterConnector}
                />
              </div>
              <span className="exchange-stage-label">{step.label}</span>
            </li>
          )
        })}
      </ol>
    </section>
  )
}
