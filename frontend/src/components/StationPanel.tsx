import { useState } from 'react'
import type { Nearby, PlaceDetail, Route, Selection } from '../types'
import { Bullet } from './Bullet'

interface Props {
  name: string
  routeIds: string[]
  kind: 'station' | 'bus'
  /** Loaded details for this place; null while loading. */
  detail: PlaceDetail | null
  routes: Map<string, Route>
  onSelectPlace: (sel: Selection) => void
  onSelectRoute: (id: string) => void
  onClose: () => void
}

const INITIAL_ROWS = 6
const MAX_BULLETS = 4

const walkLabel = (seconds: number) =>
  seconds < 60 ? '<1 min walk' : `${Math.ceil(seconds / 60)} min walk`

export function StationPanel({ name, routeIds, kind, detail, routes, onSelectPlace, onSelectRoute, onClose }: Props) {
  const [showAllNearby, setShowAllNearby] = useState(false)

  const bullets = (ids: string[], size: number, max = Infinity) => (
    <>
      {ids.slice(0, max).map((id) => {
        const r = routes.get(id)
        return r ? <Bullet key={id} route={r} size={size} /> : null
      })}
      {ids.length > max && <span className="muted">+{ids.length - max}</span>}
    </>
  )

  const transfers = detail && 'transfers' in detail ? detail.transfers : null
  const nearby: Nearby[] = detail?.nearby ?? []
  const visibleNearby = showAllNearby ? nearby : nearby.slice(0, INITIAL_ROWS)

  return (
    <section className="section station-panel" aria-labelledby="station-heading">
      <div className="section-head">
        <h2 id="station-heading" className="station-name">
          {name}
        </h2>
        <button type="button" className="icon-button" onClick={onClose} aria-label="Close details">
          ×
        </button>
      </div>

      {kind === 'bus' ? (
        <>
          <h3>
            Bus stop · {routeIds.length} {routeIds.length === 1 ? 'route' : 'routes'}
          </h3>
          <ul className="transfer-list">
            {routeIds.map((id) => {
              const r = routes.get(id)
              if (!r) return null
              return (
                <li key={id}>
                  <button type="button" onClick={() => onSelectRoute(id)}>
                    <span className="bullet-row transfer-bullets">
                      <Bullet route={r} size={22} />
                    </span>
                    <span className="transfer-main">
                      <span className="result-name">{r.long_name}</span>
                      {r.description && <span className="muted">{r.description}</span>}
                    </span>
                  </button>
                </li>
              )
            })}
          </ul>
        </>
      ) : (
        <>
          <div className="bullet-row">{bullets(routeIds, 26)}</div>
          <h3>Transfers</h3>
          {!transfers && <p className="muted">Loading...</p>}
          {transfers && transfers.length === 0 && (
            <p className="muted">
              No connections to other stations. Transfers between lines here are within the station.
            </p>
          )}
          {transfers && transfers.length > 0 && (
            <ul className="transfer-list">
              {transfers.map((t) => (
                <li key={t.station_id}>
                  <button type="button" onClick={() => onSelectPlace({ mode: 'subway', id: t.station_id })}>
                    <span className="bullet-row transfer-bullets">{bullets(t.route_ids, 22)}</span>
                    <span className="transfer-main">
                      <span className="result-name">{t.station_name}</span>
                      <span className="muted">{walkLabel(t.min_transfer_time)}</span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </>
      )}

      {detail && nearby.length > 0 && (
        <>
          <h3>{kind === 'bus' ? 'Nearby connections' : 'Nearby bus stops'}</h3>
          <ul className="transfer-list">
            {visibleNearby.map((n) => (
              <li key={`${n.mode}-${n.id}`}>
                <button
                  type="button"
                  onClick={() =>
                    onSelectPlace({
                      mode: n.mode,
                      id: n.id,
                      preview: { name: n.name, lat: n.lat, lon: n.lon, route_ids: n.route_ids },
                    })
                  }
                >
                  <span className="bullet-row transfer-bullets">{bullets(n.route_ids, 22, MAX_BULLETS)}</span>
                  <span className="transfer-main">
                    <span className="result-name">{n.name}</span>
                    <span className="muted">
                      {walkLabel(n.min_transfer_time)} · {Math.round(n.distance_m)} m
                    </span>
                  </span>
                </button>
              </li>
            ))}
          </ul>
          {nearby.length > INITIAL_ROWS && (
            <button type="button" className="link-button" onClick={() => setShowAllNearby((v) => !v)}>
              {showAllNearby ? 'Show fewer' : `Show ${nearby.length - INITIAL_ROWS} more`}
            </button>
          )}
        </>
      )}
    </section>
  )
}
