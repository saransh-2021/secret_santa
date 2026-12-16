import { useState } from 'react'
import { Download, Eye, EyeOff } from 'lucide-react'
import { exportsByKind } from '../routes'
export function Board({ data, download }) {
  const [visible, setVisible] = useState(new Set())
  const all = visible.size === data.pairs.length
  return (
    <section className="space-y-6">
      <div className="row">
        <h2 className="mr-auto">Reveal day</h2>
        <button
          disabled={!data.pairs.length}
          onClick={() => setVisible(new Set(all ? [] : data.pairs.keys()))}
        >
          {all ? (
            <>
              <EyeOff />
              Hide all
            </>
          ) : (
            <>
              <Eye />
              Reveal all
            </>
          )}
        </button>
        <button className="secondary" onClick={() => download(exportsByKind.board)}>
          <Download />
          Export pairings
        </button>
      </div>
      {!data.pairs.length ? (
        <p>No active draw.</p>
      ) : (
        <table className="table-fixed">
          <thead>
            <tr>
              <th>Secret Santa</th>
              <th>Recipient</th>
            </tr>
          </thead>
          <tbody>
            {data.pairs.map((pair, index) => (
              <tr key={index}>
                <td>{pair.giver}</td>
                <td>
                  <button
                    className="secondary w-full"
                    aria-label={`${visible.has(index) ? 'Hide' : 'Reveal'} ${pair.giver}`}
                    onClick={() => {
                      const next = new Set(visible)
                      if (next.has(index)) next.delete(index)
                      else next.add(index)
                      setVisible(next)
                    }}
                  >
                    {visible.has(index) ? (
                      <>
                        <EyeOff />
                        {pair.recipient}
                      </>
                    ) : (
                      <>
                        <Eye />
                        Reveal
                      </>
                    )}
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  )
}
