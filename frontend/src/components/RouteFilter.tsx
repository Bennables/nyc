import { useMemo } from 'react'
import type { Mode, Route } from '../types'
import { Bullet } from './Bullet'

interface Props {
  routes: Route[]
  layers: Record<Mode, boolean>
  active: ReadonlySet<string>
  onToggleLayer: (mode: Mode) => void
  onToggle: (id: string) => void
  onClear: () => void
  /** Picked bus routes whose line is still being fetched, or could not be. */
  loading: ReadonlySet<string>
  failed: ReadonlySet<string>
  /** Groups the user has opened. Opening a bus group loads and draws all of its lines. */
  openGroups: ReadonlySet<string>
  onToggleGroup: (group: string, open: boolean) => void
  /** Bus groups whose lines are being fetched. */
  loadingGroups: ReadonlySet<string>
}

const LAYER_LABEL: Record<Mode, string> = { subway: 'Subway', bus: 'Bus' }

export function RouteFilter({
  routes,
  layers,
  active,
  onToggleLayer,
  onToggle,
  onClear,
  loading,
  failed,
  openGroups,
  onToggleGroup,
  loadingGroups,
}: Props) {
  // Every group, subway included, starts collapsed to keep the sidebar short. A group holding a
  // highlighted route still shows open, so a route chosen from search or a stop panel is never hidden.

  // Routes arrive ordered (subway first, then bus by borough); keep groups in that order.
  const groups = useMemo(() => {
    const map = new Map<string, Route[]>()
    for (const r of routes) map.set(r.group, [...(map.get(r.group) ?? []), r])
    return [...map.entries()]
  }, [routes])

  const [onlyId] = active.size === 1 ? active : []
  const single = routes.find((r) => r.id === onlyId)

  const chip = (r: Route) => {
    const on = active.has(r.id)
    return (
      <button
        key={r.id}
        type="button"
        className={`route-chip${on ? ' is-on' : ''}${active.size > 0 && !on ? ' is-off' : ''}`}
        aria-pressed={on}
        aria-label={`${r.short_name} - ${r.long_name}`}
        title={`${r.short_name} - ${r.long_name}`}
        onClick={() => onToggle(r.id)}
      >
        <Bullet route={r} size={r.mode === 'bus' ? 24 : 30} />
      </button>
    )
  }

  return (
    <>
      <section className="section" aria-labelledby="layers-heading">
        <h2 id="layers-heading">Layers</h2>
        <div className="layer-toggles">
          {(['subway', 'bus'] as const).map((mode) => (
            <button
              key={mode}
              type="button"
              className={`layer-toggle${layers[mode] ? ' is-on' : ''}`}
              aria-pressed={layers[mode]}
              onClick={() => onToggleLayer(mode)}
            >
              <span className="layer-dot" aria-hidden />
              {LAYER_LABEL[mode]}
            </button>
          ))}
        </div>
      </section>

      <section className="section" aria-labelledby="routes-heading">
        <div className="section-head">
          <h2 id="routes-heading">Routes</h2>
          {active.size > 0 && (
            <button type="button" className="link-button" onClick={onClear}>
              Show all
            </button>
          )}
        </div>

        {groups
          .filter(([, rs]) => layers[rs[0].mode])
          .map(([group, rs]) => {
            const hasActive = rs.some((r) => active.has(r.id))
            return (
              <details
                key={group}
                className="route-group"
                open={openGroups.has(group) || hasActive}
                onToggle={(e) => onToggleGroup(group, e.currentTarget.open)}
              >
                <summary>
                  {group} <span className="muted">{rs.length}</span>
                  {loadingGroups.has(group) && <span className="muted"> · loading lines...</span>}
                </summary>
                <div className="route-grid">{rs.map(chip)}</div>
              </details>
            )
          })}

        {single && (
          <div className="route-card">
            <div className="route-card-title">
              <Bullet route={single} size={20} /> {single.long_name}
            </div>
            {single.description && <p>{single.description}</p>}
            {loading.has(single.id) && <p className="muted">Loading the route's line...</p>}
            {failed.has(single.id) && <p className="error">Could not load this route's line. Pick it again to retry.</p>}
          </div>
        )}
      </section>
    </>
  )
}
