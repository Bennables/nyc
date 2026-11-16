import type { Route, StationDetail } from '../types'
import { Bullet } from './Bullet'

interface Props {
  name: string
  routeIds: string[]
  /** Present for subway stations once loaded; bus stops have no transfer data. */
  detail?: StationDetail | null
  kind: 'station' | 'bus'
  routes: Map<string, Route>
  onSelectStation: (id: string) => void
  onSelectRoute: (id: string) => void
  onClose: () => void
}

const walkLabel = (seconds: number) =>
  seconds < 60 ? '<1 min walk' : `${Math.ceil(seconds / 60)} min walk`

export function StationPanel({ name, routeIds, detail, kind, routes, onSelectStation, onSelectRoute, onClose }: Props) {
  const bullets = (ids: string[], size: number) =>
    ids.map((id) => {
      const r = routes.get(id)
      return r ? <Bullet key={id} route={r} size={size} /> : null
    })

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
          <h3>Bus stop · {routeIds.length} {routeIds.length === 1 ? 'route' : 'routes'}</h3>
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
          {!detail && <p className="muted">Loading...</p>}
          {detail && detail.transfers.length === 0 && (
            <p className="muted">
              No connections to other stations. Transfers between lines here are within the station.
            </p>
          )}
          {detail && detail.transfers.length > 0 && (
            <ul className="transfer-list">
              {detail.transfers.map((t) => (
                <li key={t.station_id}>
                  <button type="button" onClick={() => onSelectStation(t.station_id)}>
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
    </section>
  )
}
