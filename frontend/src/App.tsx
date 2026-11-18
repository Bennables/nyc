import { lazy, Suspense, useEffect, useMemo, useState } from 'react'
import { api } from './api'
import { RouteFilter } from './components/RouteFilter'
import { StationPanel } from './components/StationPanel'
import { StationSearch } from './components/StationSearch'
import { TrainPanel } from './components/TrainPanel'
import type { Mode, PlaceDetail, Selection } from './types'
import { useBusLines } from './useBusLines'
import { useBusStops } from './useBusStops'
import { useLiveBuses } from './useLiveBuses'
import { useLiveTrains, type LiveStatus } from './useLiveTrains'
import { useTransitData } from './useTransitData'

const nf = new Intl.NumberFormat('en-US')

// The map and its library are most of the code (about 1 MB of the 1.3 MB), and the sidebar does not
// need them. They load as a separate chunk. The download starts now, in parallel with the data
// request, not once the data arrives, so the map is not delayed by loading it lazily.
const mapChunk = import('./components/TransitMap')
const TransitMap = lazy(() => mapChunk.then((m) => ({ default: m.TransitMap })))

const NO_GROUPS: ReadonlySet<string> = new Set()

/** What the status line says about the buses, when any are being followed. */
function busText(streaming: boolean, status: LiveStatus, count: number): string | null {
  if (!streaming) return null
  if (status === 'live') return count > 0 ? `${nf.format(count)} buses` : 'no buses running'
  return status === 'connecting' ? 'connecting to buses...' : 'buses unavailable'
}

function LiveStatus(props: {
  enabled: boolean
  status: LiveStatus
  count: number
  buses: { streaming: boolean; status: LiveStatus; count: number }
}) {
  const { enabled, status, count } = props
  // Always one line, so the sidebar does not shift when the subway layer is turned on or off.
  const trains = !enabled
    ? 'Live trains paused'
    : status === 'live'
      ? count > 0
        ? `${nf.format(count)} trains live`
        : 'Live, no trains running'
      : status === 'connecting'
        ? 'Connecting to live trains...'
        : 'Live trains unavailable'
  const buses = busText(props.buses.streaming, props.buses.status, props.buses.count)
  return (
    <p className={`muted live-status${enabled && status === 'live' ? ' is-live' : ''}`} role="status">
      {buses ? `${trains} · ${buses}` : trains}
    </p>
  )
}

export default function App() {
  const state = useTransitData()
  const [layers, setLayers] = useState<Record<Mode, boolean>>({ subway: true, bus: true })
  const [activeRoutes, setActiveRoutes] = useState<ReadonlySet<string>>(new Set())
  const [openGroups, setOpenGroups] = useState<ReadonlySet<string>>(new Set())
  const [selection, setSelection] = useState<Selection | null>(null)
  // The train the map is locked on to. It excludes a selected place: one ends the other.
  const [followedTrain, setFollowedTrain] = useState<string | null>(null)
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

  // Bus stops and bus lines are fetched when the map or the user asks for them.
  const busStops = useBusStops()
  // Live subway trains come over a stream, which is closed while the subway layer is hidden.
  const live = useLiveTrains(layers.subway)
  // Hidden bus layers load nothing, whatever groups are open.
  const busGroupsOpen = useMemo(() => (layers.bus ? openGroups : new Set<string>()), [layers.bus, openGroups])
  const busLines = useBusLines(activeRoutes, busGroupsOpen, routeById)

  // The bus lines to draw: the picked routes, or, with nothing picked, every route in an open group.
  const shownBusRoutes = useMemo(() => {
    if (activeRoutes.size > 0) return activeRoutes
    const shown = new Set<string>()
    for (const r of routeById.values()) if (r.mode === 'bus' && busGroupsOpen.has(r.group)) shown.add(r.id)
    return shown
  }, [activeRoutes, busGroupsOpen, routeById])

  // Live buses are streamed a route group at a time, for the groups of the routes being shown.
  const busGroupsStreamed = useMemo(() => {
    const groups = new Set<string>()
    if (layers.bus)
      for (const id of shownBusRoutes) {
        const route = routeById.get(id)
        if (route) groups.add(route.group)
      }
    return groups.size > 0 ? groups : NO_GROUPS
  }, [layers.bus, shownBusRoutes, routeById])
  const liveBuses = useLiveBuses(busGroupsStreamed)

  const toggleGroup = (group: string, open: boolean) =>
    setOpenGroups((prev) => {
      if (prev.has(group) === open) return prev
      const next = new Set(prev)
      if (open) next.add(group)
      else next.delete(group)
      return next
    })

  // What the panel shows at once. A bus stop is not in the page's data, so it comes from what
  // selected it (a search result, a click or a nearby list) until its details arrive.
  const selected = useMemo(() => {
    if (!data || !selection) return null
    if (selection.mode === 'subway') {
      const s = data.stations.features.find((f) => f.properties.id === selection.id)?.properties
      return s ? { name: s.name, routeIds: s.route_ids } : null
    }
    const stop = detail ?? selection.preview ?? busStops.byId.get(selection.id)?.properties
    if (!stop) return null
    return { name: stop.name, routeIds: 'route_ids' in stop ? stop.route_ids : [] }
  }, [data, selection, detail, busStops.byId])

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
    setFollowedTrain(null)
  }

  const followTrain = (id: string) => {
    setSelection(null)
    setFollowedTrain(id)
  }

  // Escape ends the lock.
  useEffect(() => {
    if (!followedTrain) return
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setFollowedTrain(null)
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [followedTrain])

  const stationNames = useMemo(
    () => new Map(data?.stations.features.map((f) => [f.properties.id, f.properties.name])),
    [data],
  )

  return (
    <div className="app">
      <aside className="sidebar">
        <header className="brand">
          <h1>NYC Transit</h1>
          {data && (
            <p className="muted">
              {nf.format(data.summary.subway_stations)} subway stations ·{' '}
              {nf.format(data.summary.bus_stops)} bus stops · {data.routes.length} routes
            </p>
          )}
          <LiveStatus
            enabled={layers.subway}
            status={live.status}
            count={live.count}
            buses={{ streaming: busGroupsStreamed.size > 0, status: liveBuses.status, count: liveBuses.count }}
          />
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
            {followedTrain && (
              <TrainPanel
                key={followedTrain}
                trainId={followedTrain}
                store={live.store}
                stationNames={stationNames}
                routes={routeById}
                onClose={() => setFollowedTrain(null)}
              />
            )}
            {selection && selected && (
              <StationPanel
                key={`${selection.mode}-${selection.id}`}
                kind={selection.mode === 'bus' ? 'bus' : 'station'}
                name={selected.name}
                routeIds={selected.routeIds}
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
              loading={busLines.loading}
              failed={busLines.failed}
              openGroups={openGroups}
              onToggleGroup={toggleGroup}
              loadingGroups={busLines.loadingGroups}
            />
          </>
        )}
      </aside>

      {data && (
        <Suspense fallback={<div className="map-loading" aria-hidden />}>
          <TransitMap
            data={data}
            layers={layers}
            activeRoutes={activeRoutes}
            selection={selection}
            detail={detail}
            onSelect={select}
            busStops={busStops.stops}
            busStopById={busStops.byId}
            busLines={busLines.lines}
            shownBusRoutes={shownBusRoutes}
            busLinesPending={busLines.loading.size > 0}
            onViewport={(view) => layers.bus && busStops.request(view)}
            trains={live.store}
            buses={liveBuses.fleet}
            followedTrain={followedTrain}
            onSelectTrain={followTrain}
            onUnfollow={() => setFollowedTrain(null)}
          />
        </Suspense>
      )}
    </div>
  )
}
