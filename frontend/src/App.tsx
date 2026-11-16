import { useEffect, useMemo, useState } from 'react'
import { api } from './api'
import { RouteFilter } from './components/RouteFilter'
import { StationPanel } from './components/StationPanel'
import { StationSearch } from './components/StationSearch'
import { TransitMap } from './components/TransitMap'
import type { Mode, PlaceDetail, Selection } from './types'
import { useTransitData } from './useTransitData'

const nf = new Intl.NumberFormat('en-US')

export default function App() {
  const state = useTransitData()
  const [layers, setLayers] = useState<Record<Mode, boolean>>({ subway: true, bus: true })
  const [activeRoutes, setActiveRoutes] = useState<ReadonlySet<string>>(new Set())
  const [selection, setSelection] = useState<Selection | null>(null)
  const [loaded, setLoaded] = useState<PlaceDetail | null>(null)

  const selMode = selection?.mode
  const selId = selection?.id
  const detail = loaded && loaded.mode === selMode && loaded.id === selId ? loaded : null

  useEffect(() => {
    if (!selMode || !selId) return
    const ctrl = new AbortController()
    const request =
      selMode === 'subway' ? api.station(selId, ctrl.signal) : api.busStop(selId, ctrl.signal)
    request
      .then((d) => setLoaded({ ...d, mode: selMode }))
      .catch((e: unknown) => {
        if (!(e instanceof DOMException && e.name === 'AbortError')) console.error(e)
      })
    return () => ctrl.abort()
  }, [selMode, selId])

  const data = state.status === 'ready' ? state.data : null
  const routeById = useMemo(() => new Map(data?.routes.map((r) => [r.id, r])), [data])

  const selected = useMemo(() => {
    if (!data || !selection) return null
    const features = selection.mode === 'subway' ? data.stations.features : data.busStops.features
    return features.find((f) => f.properties.id === selection.id)?.properties ?? null
  }, [data, selection])

  const showLayer = (mode: Mode) => setLayers((prev) => (prev[mode] ? prev : { ...prev, [mode]: true }))

  const toggleLayer = (mode: Mode) => {
    const turningOff = layers[mode]
    setLayers((prev) => ({ ...prev, [mode]: !prev[mode] }))
    if (!turningOff) return
    // Hidden layers can't keep highlighted routes or a selection.
    setActiveRoutes((prev) => new Set([...prev].filter((id) => routeById.get(id)?.mode !== mode)))
    setSelection((prev) => (prev?.mode === mode ? null : prev))
  }

  const toggleRoute = (id: string) => {
    const route = routeById.get(id)
    if (route) showLayer(route.mode)
    setActiveRoutes((prev) => {
      const next = new Set(prev)
      if (!next.delete(id)) next.add(id)
      return next
    })
  }

  // Jump to one route (from search or a stop's route list) rather than toggling it.
  const focusRoute = (id: string) => {
    const route = routeById.get(id)
    if (route) showLayer(route.mode)
    setActiveRoutes(new Set([id]))
  }

  const select = (sel: Selection | null) => {
    if (sel) showLayer(sel.mode)
    setSelection(sel)
  }

  return (
    <div className="app">
      <aside className="sidebar">
        <header className="brand">
          <h1>NYC Transit</h1>
          {data && (
            <p className="muted">
              {nf.format(data.stations.features.length)} subway stations ·{' '}
              {nf.format(data.busStops.features.length)} bus stops · {data.routes.length} routes
            </p>
          )}
        </header>

        {state.status === 'loading' && <p className="muted status">Loading transit data...</p>}
        {state.status === 'error' && (
          <p className="status error" role="alert">
            Could not load transit data. Is the API running?
            <br />
            <span className="muted">{state.message}</span>
          </p>
        )}

        {data && (
          <>
            <StationSearch data={data} routes={routeById} onSelectPlace={select} onSelectRoute={focusRoute} />
            {selection && selected && (
              <StationPanel
                key={`${selection.mode}-${selection.id}`}
                kind={selection.mode === 'bus' ? 'bus' : 'station'}
                name={selected.name}
                routeIds={selected.route_ids}
                detail={detail}
                routes={routeById}
                onSelectPlace={select}
                onSelectRoute={focusRoute}
                onClose={() => setSelection(null)}
              />
            )}
            <RouteFilter
              routes={data.routes}
              layers={layers}
              active={activeRoutes}
              onToggleLayer={toggleLayer}
              onToggle={toggleRoute}
              onClear={() => setActiveRoutes(new Set())}
            />
          </>
        )}
      </aside>

      {data && (
        <TransitMap
          data={data}
          layers={layers}
          activeRoutes={activeRoutes}
          selection={selection}
          detail={detail}
          onSelect={select}
        />
      )}
    </div>
  )
}
