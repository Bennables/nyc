import { useMemo, useState } from 'react'
import type { Mode, Route } from '../types'
import { Bullet } from './Bullet'

interface Props {
  routes: Route[]
  layers: Record<Mode, boolean>
  active: ReadonlySet<string>
  onToggleLayer: (mode: Mode) => void
  onToggle: (id: string) => void
  onClear: () => void
}

const LAYER_LABEL: Record<Mode, string> = { subway: 'Subway', bus: 'Bus' }

export function RouteFilter({ routes, layers, active, onToggleLayer, onToggle, onClear }: Props) {
  // Bus groups start collapsed: there are hundreds of bus routes. A group holding a highlighted
  // route still shows open, so a route chosen from search or a stop panel is never hidden.
  const [opened, setOpened] = useState<ReadonlySet<string>>(new Set())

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
            if (rs[0].mode === 'subway') {
              return (
                <div key={group} className="route-grid">
                  {rs.map(chip)}
                </div>
              )
            }
            const hasActive = rs.some((r) => active.has(r.id))
            return (
              <details
                key={group}
                className="route-group"
                open={opened.has(group) || hasActive}
                onToggle={(e) => {
                  const isOpen = e.currentTarget.open
                  setOpened((prev) => {
                    if (prev.has(group) === isOpen) return prev
                    const next = new Set(prev)
                    if (isOpen) next.add(group)
                    else next.delete(group)
                    return next
                  })
                }}
              >
                <summary>
                  {group} <span className="muted">{rs.length}</span>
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
          </div>
        )}
      </section>
    </>
  )
}
