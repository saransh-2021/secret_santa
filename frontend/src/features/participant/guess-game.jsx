import { useState } from 'react'
import { Check, Lightbulb, Send, Sparkles, Users, X } from 'lucide-react'
import { guessGameHintMaxLength, guessGameTurnStatus } from '../../app/router'

function chancesLabel(chances) {
  return `${chances} ${chances === 1 ? 'chance' : 'chances'} left`
}

function hintsLabel(hints) {
  return `${hints} ${hints === 1 ? 'hint' : 'hints'} left`
}

function statusLabel(status) {
  return {
    [guessGameTurnStatus.active]: 'Guessing now',
    [guessGameTurnStatus.solved]: 'Solved',
    [guessGameTurnStatus.missed]: 'No chances left',
    [guessGameTurnStatus.skipped]: 'Skipped',
  }[status]
}

function GuessMark({ correct, label }) {
  const Mark = correct ? Check : X
  return (
    <span
      aria-label={label}
      className={`guess-game-mark ${correct ? 'is-correct' : 'is-incorrect'}`}
    >
      <Mark aria-hidden="true" />
    </span>
  )
}

function GuessHistory({ guesses, title, includeNames = true }) {
  return (
    <div className="guess-game-history">
      <h3>{title}</h3>
      {guesses.length === 0 ? (
        <p className="guess-game-empty">No guesses yet.</p>
      ) : (
        <ul>
          {guesses.map((guess, index) => (
            <li key={`${guess.name}-${index}`}>
              {includeNames && <span>{guess.name}</span>}
              <GuessMark
                correct={guess.correct}
                label={`${guess.correct ? 'Correct' : 'Incorrect'} guess for ${guess.name}`}
              />
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function Hints({ hints, title }) {
  return (
    <div className="guess-game-hints">
      <h3>{title}</h3>
      {hints.length === 0 ? (
        <p className="guess-game-empty">No hints yet.</p>
      ) : (
        <ul>
          {hints.map((hint, index) => (
            <li key={`${hint}-${index}`}>
              <Lightbulb aria-hidden="true" />
              <span>{hint}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}

function PlayerView({ game, participants, selfId, onGuess, busy }) {
  const [selected, setSelected] = useState('')
  const { player } = game
  const guessedNames = new Set(player.guesses.map((guess) => guess.name))
  const choices = participants.filter(
    (participant) =>
      String(participant.giver_id) !== String(selfId) && !guessedNames.has(participant.name),
  )
  const selectedChoice = choices.some((participant) => String(participant.giver_id) === selected)
  const active = player.status === guessGameTurnStatus.active

  async function submitGuess(event) {
    event.preventDefault()
    if (!active || busy || !selectedChoice) return
    const saved = await onGuess(selected)
    if (saved) setSelected('')
  }

  const finished = {
    [guessGameTurnStatus.solved]: 'You found your Santa',
    [guessGameTurnStatus.missed]: 'No chances left',
    [guessGameTurnStatus.skipped]: 'Your turn was skipped',
  }[player.status]

  return (
    <section className="guess-game-panel" aria-labelledby="participant-guess-title">
      <div className="guess-game-heading">
        <div>
          <p className="guess-game-eyebrow">Your turn</p>
          <h2 id="participant-guess-title">{active ? 'Guess your Santa' : finished}</h2>
        </div>
        <span className="guess-game-chances">{chancesLabel(player.chances_left)}</span>
      </div>
      {active && (
        <form aria-busy={busy || undefined} className="guess-game-form" onSubmit={submitGuess}>
          <label>
            Who is your Santa?
            <select
              required
              disabled={busy}
              name="guessed_giver_id"
              value={selectedChoice ? selected : ''}
              onChange={(event) => setSelected(event.target.value)}
            >
              <option disabled value="">
                Choose a name
              </option>
              {choices.map((participant) => (
                <option key={participant.giver_id} value={participant.giver_id}>
                  {participant.name}
                </option>
              ))}
            </select>
          </label>
          <button disabled={busy || !selectedChoice}>
            <Sparkles aria-hidden="true" />
            {busy ? 'Guessing...' : 'Guess'}
          </button>
        </form>
      )}
      <Hints hints={player.hints} title="Hints received" />
      <GuessHistory guesses={player.guesses} title="Past guesses" />
    </section>
  )
}

function SantaView({ santa, onHint, busy }) {
  const [hint, setHint] = useState('')
  const active = santa.status === guessGameTurnStatus.active && santa.hints_left > 0
  const trimmedHint = hint.trim()

  async function submitHint(event) {
    event.preventDefault()
    if (!active || busy || !trimmedHint) return
    const saved = await onHint(trimmedHint)
    if (saved) setHint('')
  }

  return (
    <section className="guess-game-panel" aria-labelledby="participant-santa-title">
      <div className="guess-game-heading">
        <div>
          <p className="guess-game-eyebrow">Secret Santa</p>
          <h2 id="participant-santa-title">You are Santa for {santa.giftee_name}</h2>
        </div>
        <span className="guess-game-chances">{chancesLabel(santa.chances_left)}</span>
      </div>
      <p className="guess-game-note">Do not name yourself in a hint.</p>
      {active && (
        <form aria-busy={busy || undefined} className="guess-game-form" onSubmit={submitHint}>
          <label>
            Send a hint to your giftee
            <textarea
              disabled={busy}
              maxLength={guessGameHintMaxLength}
              name="hint"
              required
              rows={4}
              value={hint}
              onChange={(event) => setHint(event.target.value)}
            />
          </label>
          <div className="guess-game-form-footer">
            <span>{hintsLabel(santa.hints_left)}</span>
            <span>
              {hint.length}/{guessGameHintMaxLength}
            </span>
          </div>
          <button disabled={busy || !trimmedHint}>
            <Send aria-hidden="true" />
            {busy ? 'Sending...' : 'Send hint'}
          </button>
        </form>
      )}
      <Hints hints={santa.hints} title="Hints sent" />
      <GuessHistory guesses={santa.guesses} title="Your giftee's guesses" />
    </section>
  )
}

function Board({ board }) {
  return (
    <section className="guess-game-board" aria-labelledby="guess-game-board-title">
      <div className="guess-game-heading">
        <div>
          <p className="guess-game-eyebrow">Live round</p>
          <h2 id="guess-game-board-title">Guessing board</h2>
        </div>
        <Users aria-hidden="true" />
      </div>
      <ul>
        {board.map((turn) => (
          <li key={turn.name}>
            <div>
              <strong>{turn.name}</strong>
              <span>{statusLabel(turn.status)}</span>
            </div>
            <div className="guess-game-board-progress">
              <span className="guess-game-marks" aria-label={`${turn.name} guess marks`}>
                {turn.marks.map((correct, index) => (
                  <GuessMark
                    key={index}
                    correct={correct}
                    label={`Guess ${index + 1} ${correct ? 'correct' : 'incorrect'} for ${turn.name}`}
                  />
                ))}
              </span>
              <span>{chancesLabel(turn.chances_left)}</span>
            </div>
          </li>
        ))}
      </ul>
    </section>
  )
}

export function GuessGame({ game, participants, selfId, onGuess, onHint, busy, error }) {
  if (!game) return null
  const hasBoard = Array.isArray(game.board) && game.board.length > 0

  return (
    <div className="guess-game" aria-live="polite">
      {error && <p role="alert">{error.message ?? String(error)}</p>}
      {game.shown_santa && (
        <section className="guess-game-reveal" aria-labelledby="guess-game-reveal-title">
          <Sparkles aria-hidden="true" />
          <p className="guess-game-eyebrow">The secret is out</p>
          <h2 id="guess-game-reveal-title">Your Santa was {game.shown_santa}</h2>
        </section>
      )}
      {game.player && (
        <PlayerView
          game={game}
          participants={participants ?? []}
          selfId={selfId}
          onGuess={onGuess}
          busy={busy}
        />
      )}
      {game.santa && <SantaView santa={game.santa} onHint={onHint} busy={busy} />}
      {hasBoard && <Board board={game.board} />}
      {!game.is_open && !game.shown_santa && <h2>The guessing game is closed</h2>}
      {game.is_open && !game.player && !game.santa && !hasBoard && (
        <h2>Waiting for the next players</h2>
      )}
    </div>
  )
}
