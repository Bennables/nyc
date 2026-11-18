import { useEffect, useState } from 'react'
import { outlook, type TrainStore } from '../liveTrains'
import type { Route } from '../types'
import { Bullet } from './Bullet'

interface Props {
  trainId: string
  store: TrainStore
  stationNames: ReadonlyMap<string, string>
  routes: ReadonlyMap<string, Route>
  onClose: () => void
}

/** "45 s", "1 min 12 s", or just minutes once it is far enough away that seconds do not matter. */
function countdown(seconds: number): string {
  if (seconds < 5) return 'now'
  if (seconds < 60) return `${Math.round(seconds)} s`
  const m = Math.floor(seconds / 60)
  if (m >= 10) return `${m} min`
  return `${m} min ${String(Math.round(seconds % 60) % 60).padStart(2, '0')} s`
}

const clock = (epochS: number) =>
  new Date(epochS * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })

const DIRECTION: Record<string, string> = { N: 'Northbound', S: 'Southbound' }

/** The train the map is following: where it is going and when it gets there. */
export function TrainPanel({ trainId, store, stationNames, routes, onClose }: Props) {
  // The countdown runs once a second. The trains themselves update from the live stream.
  const [, setTick] = useState(0)
  useEffect(() => {
    const timer = setInterval(() => setTick((n) => n + 1), 1000)
    return () => clearInterval(timer)
  }, [])

  const train = store.tracks.get(trainId)
  const route = train ? routes.get(train.route) : undefined
  const name = (id: string) => stationNames.get(id) ?? id
  const view = train ? outlook(train, store.now()) : null

  return (
    <section className="section train-panel" aria-labelledby="train-heading">
      <div className="section-head">
        <h2 id="train-heading" className="station-name train-title">
          {route && <Bullet route={route} size={24} />}
          {route ? `${route.short_name} train` : 'Train'}
        </h2>
        <button type="button" className="icon-button" onClick={onClose} aria-label="Stop following this train">
          ×
        </button>
      </div>

      {!train || !view ? (
        <p className="muted">This train is no longer in the live feed.</p>
      ) : (
        <>
          <h3>{train.dir ? (DIRECTION[train.dir] ?? train.dir) : 'Heading unknown'} · following</h3>
          {view.nextStop ? (
            <div className="train-eta">
              <span className="muted">Next stop</span>
              <strong className="train-stop">{name(view.nextStop)}</strong>
              <span className="train-time">{countdown(view.arriveInS ?? 0)}</span>
              {view.arriveInS !== null && view.arriveInS >= 5 && (
                <span className="muted">arrives about {clock(train.t1)}</span>
              )}
              {view.standingAt && view.leaveInS !== null && (
                <span className="muted">
                  Standing at {name(view.standingAt)}, leaves in {countdown(view.leaveInS)}
                </span>
              )}
            </div>
          ) : (
            <div className="train-eta">
              <span className="muted">End of the line</span>
              <strong className="train-stop">{view.standingAt ? name(view.standingAt) : ''}</strong>
              <span className="muted">No next stop.</span>
            </div>
          )}
        </>
      )}
    </section>
  )
}
