import type { ExpressionSpecification, GeoJSONSource, Map as MaplibreMap } from 'maplibre-gl'
import 'maplibre-gl/dist/maplibre-gl.css'
import '../maplibre-worker'
import type { Feature, FeatureCollection, LineString, Point } from 'geojson'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { MapLayerMouseEvent, MapRef } from 'react-map-gl/maplibre'
import MapGL, { Layer, NavigationControl, Popup, Source } from 'react-map-gl/maplibre'
import { useBasemapStyle } from '../basemap'
import { busFeatures, type BusFleet } from '../liveBuses'
import { displayAt, trainFeatures, type TrainProps, type TrainStore } from '../liveTrains'
import { ARROW_PREFIX, drawArrowsOnDemand } from '../trainArrow'
import { MAP_COLORS, useSystemTheme } from '../theme'
import type {
  BusStopCollection,
  BusStopProps,
  LineCollection,
  Mode,
  PlaceDetail,
  Selection,
  StationProps,
} from '../types'
import { STOPS_MIN_ZOOM, type Viewport } from '../useBusStops'
import type { TransitData } from '../useTransitData'
import { Bullet } from './Bullet'

const NYC_CENTER = { longitude: -73.96, latitude: 40.72, zoom: 10.4 }
const MAX_BOUNDS: [number, number, number, number] = [-74.6, 40.3, -73.4, 41.1]
const FONT = ['Montserrat Medium', 'Open Sans Regular', 'Noto Sans Regular']
const ROUND = { 'line-cap': 'round', 'line-join': 'round' } as const
// How far in to zoom when the map locks on to a train, if it is not in that far already.
const FOLLOW_ZOOM = 15
// Trains are redrawn this often. Slow enough to cost little, fast enough to look continuous.
const TRAIN_FRAME_MS = 100
const NO_TRAINS: FeatureCollection<Point> = { type: 'FeatureCollection', features: [] }
/** Room left for the sidebar, so a followed place is in the middle of what can be seen. */
const mapPadding = () => {
  const wide = window.innerWidth > 720
  return { left: wide ? 360 : 0, top: wide ? 0 : window.innerHeight * 0.4, bottom: 0, right: 0 }
}
const show = (visible: boolean) => (visible ? 'visible' : 'none') as 'visible' | 'none'

interface Props {
  data: TransitData
  layers: Record<Mode, boolean>
  activeRoutes: ReadonlySet<string>
  selection: Selection | null
  /** Loaded details for the selected place, used to draw its transfer and nearby links. */
  detail: PlaceDetail | null
  onSelect: (sel: Selection | null) => void
  /** Bus stops loaded so far (they load by area as the map is moved), and a lookup by id. */
  busStops: BusStopCollection
  busStopById: ReadonlyMap<string, BusStopCollection['features'][number]>
  /** Lines of the bus routes picked so far, and whether a picked route's line is still loading. */
  busLines: LineCollection
  /** Bus routes whose lines are drawn. */
  shownBusRoutes: ReadonlySet<string>
  busLinesPending: boolean
  /** Called when the map settles, so the app can load the bus stops it now shows. */
  onViewport: (view: Viewport) => void
  /** The live subway trains. The map moves them along their tracks as time passes. */
  trains: TrainStore
  /** The live buses of the route groups being shown. The map draws those on `shownBusRoutes`. */
  buses: BusFleet
  /** The train the camera is locked on to, if any. */
  followedTrain: string | null
  onSelectTrain: (id: string) => void
  /** Called when the person moves the map by hand, which ends the lock. */
  onUnfollow: () => void
}

interface Hover {
  mode: Mode
  id: string
  name: string
  routeIds: string[]
  lng: number
  lat: number
}

const matchesActive = (ids: string[]): ExpressionSpecification => ['in', ['get', 'route_id'], ['literal', ids]]

export function TransitMap({
  data,
  layers,
  activeRoutes,
  selection,
  detail,
  onSelect,
  busStops,
  busStopById,
  busLines,
  shownBusRoutes,
  busLinesPending,
  onViewport,
  trains,
  buses,
  followedTrain,
  onSelectTrain,
  onUnfollow,
}: Props) {
  const mapRef = useRef<MapRef>(null)
  const theme = useSystemTheme()
  const basemap = useBasemapStyle(theme)
  const colors = MAP_COLORS[theme]
  const [hover, setHover] = useState<Hover | null>(null)
  const [overTrain, setOverTrain] = useState(false)
  const lastReport = useRef(0)
  const hadFilter = useRef(false)

  const routeById = useMemo(() => new Map(data.routes.map((r) => [r.id, r])), [data.routes])
  const stationById = useMemo(() => new Map(data.stations.features.map((f) => [f.properties.id, f])), [data.stations])
  const active = useMemo(() => [...activeRoutes], [activeRoutes])
  const filtering = active.length > 0

  // Fit the viewport to whatever routes are highlighted, or back to the whole city.
  useEffect(() => {
    const map = mapRef.current
    if (!map) return
    if (!filtering) {
      if (hadFilter.current)
        map.flyTo({ center: [NYC_CENTER.longitude, NYC_CENTER.latitude], zoom: NYC_CENTER.zoom, duration: 900 })
      hadFilter.current = false
      return
    }
    hadFilter.current = true
    if (busLinesPending) return // fit once, when every picked route's line has arrived
    let [w, s, e, n] = [Infinity, Infinity, -Infinity, -Infinity]
    for (const f of [...data.lines.features, ...busLines.features]) {
      if (!activeRoutes.has(f.properties.route_id)) continue
      for (const [lon, lat] of f.geometry.coordinates) {
        w = Math.min(w, lon)
        e = Math.max(e, lon)
        s = Math.min(s, lat)
        n = Math.max(n, lat)
      }
    }
    if (w === Infinity) return
    const wide = window.innerWidth > 720
    map.fitBounds(
      [[w, s], [e, n]],
      {
        padding: { top: wide ? 60 : window.innerHeight * 0.45, bottom: 60, left: wide ? 420 : 40, right: 60 },
        duration: 900,
        maxZoom: 13,
      },
    )
  }, [activeRoutes, filtering, data.lines, busLines, busLinesPending])

  // Lock on to a train: fly to it, then the loop below keeps it centred until the lock ends.
  const followedRef = useRef(followedTrain)
  const flyingRef = useRef(false)
  useEffect(() => {
    followedRef.current = followedTrain
    const map = mapRef.current?.getMap()
    const train = followedTrain ? trains.tracks.get(followedTrain) : undefined
    if (!map || !train) {
      flyingRef.current = false
      return
    }
    flyingRef.current = true
    map.once('moveend', () => (flyingRef.current = false))
    map.flyTo({
      center: displayAt(train, trains.now()).position,
      zoom: Math.max(map.getZoom(), FOLLOW_ZOOM),
      duration: 900,
      padding: mapPadding(),
    })
  }, [followedTrain, trains])

  // The tick below runs outside React, so it reads the routes being shown from here.
  const shownBusRef = useRef(shownBusRoutes)
  useEffect(() => {
    shownBusRef.current = shownBusRoutes
  }, [shownBusRoutes])

  // Move the trains. They change every frame, so they are written straight to the map's source
  // instead of going through React. Before the map exists, and while a new style is loading, there
  // is no source yet and the frame is skipped.
  useEffect(() => {
    let frame = 0
    let last = 0
    const tick = (time: number) => {
      frame = requestAnimationFrame(tick)
      if (time - last < TRAIN_FRAME_MS) return
      last = time
      const map = mapRef.current?.getMap()
      const source = map?.getSource('trains') as GeoJSONSource | undefined
      const now = trains.now()
      source?.setData(trainFeatures(trains, now, routeById))
      const busSource = map?.getSource('buses') as GeoJSONSource | undefined
      busSource?.setData(busFeatures(buses, shownBusRef.current, routeById))
      // Keep the followed train in the middle of the visible map. This waits while the camera is
      // flying to the train or the person is zooming, which a jump would cut short.
      const followed = followedRef.current && trains.tracks.get(followedRef.current)
      if (map && followed && !flyingRef.current && !map.isZooming()) {
        map.jumpTo({ center: displayAt(followed, now).position, padding: mapPadding() })
      }
    }
    frame = requestAnimationFrame(tick)
    return () => cancelAnimationFrame(frame)
  }, [trains, buses, routeById])

  // Fly to the selected station or stop.
  useEffect(() => {
    if (!selection) return
    const map = mapRef.current
    const center: [number, number] | null =
      selection.mode === 'subway'
        ? ((stationById.get(selection.id)?.geometry.coordinates as [number, number]) ?? null)
        : selection.preview
          ? [selection.preview.lon, selection.preview.lat]
          : null
    if (!center || !map) return
    const wide = window.innerWidth > 720
    map.flyTo({
      center,
      zoom: Math.max(map.getZoom(), selection.mode === 'subway' ? 13.5 : 15),
      duration: 800,
      padding: { left: wide ? 360 : 0, top: wide ? 0 : window.innerHeight * 0.4, bottom: 0, right: 0 },
    })
  }, [selection, stationById])

  // Dashed lines from the selected place to its official transfers and to nearby stops.
  const links = useMemo<FeatureCollection<LineString, { kind: 'transfer' | 'nearby' }>>(() => {
    const features: Feature<LineString, { kind: 'transfer' | 'nearby' }>[] = []
    if (detail) {
      const from: [number, number] = [detail.lon, detail.lat]
      const add = (kind: 'transfer' | 'nearby', to: [number, number]) =>
        features.push({
          type: 'Feature',
          properties: { kind },
          geometry: { type: 'LineString', coordinates: [from, to] },
        })
      if ('transfers' in detail) {
        for (const t of detail.transfers) {
          const to = stationById.get(t.station_id)
          if (to) add('transfer', to.geometry.coordinates as [number, number])
        }
      }
      for (const n of detail.nearby) add('nearby', [n.lon, n.lat])
    }
    return { type: 'FeatureCollection', features }
  }, [detail, stationById])

  const placeOpacity: ExpressionSpecification | number = filtering
    ? ['case', ['any', ...active.map((r): ExpressionSpecification => ['in', r, ['get', 'route_ids']])], 1, 0.2]
    : 1

  // Subway lines: the highlighted routes (all of them when nothing is picked), and, while
  // filtering, everything else dimmed. Bus lines are drawn only for the routes in `shownBusRoutes`.
  const subwayLines: ExpressionSpecification = filtering ? matchesActive(active) : ['has', 'route_id']
  const dimmedSubwayLines: ExpressionSpecification = ['!', matchesActive(active)]
  const pickedBusLines: ExpressionSpecification = matchesActive([...shownBusRoutes])

  const interactiveLayerIds = [layers.subway && 'train-hit', layers.subway && 'stations', layers.bus && 'bus-stops'].filter(
    (id): id is string => !!id,
  )

  // Trains close together have overlapping click areas and the map reports the one drawn last,
  // so of those under the pointer the one whose centre is nearest to it is chosen.
  const nearestTrain = (e: MapLayerMouseEvent): string => {
    const map = e.target
    let best = { id: '', distance: Infinity }
    for (const f of e.features ?? []) {
      if (f.layer.id !== 'train-hit') continue
      const [lng, lat] = (f.geometry as Point).coordinates
      const p = map.project([lng, lat])
      const distance = Math.hypot(p.x - e.point.x, p.y - e.point.y)
      if (distance < best.distance) best = { id: (f.properties as TrainProps).id, distance }
    }
    return best.id
  }

  const handleClick = (e: MapLayerMouseEvent) => {
    const f = e.features?.[0]
    if (!f) return onSelect(null)
    if (f.layer.id === 'train-hit') return onSelectTrain(nearestTrain(e))
    const mode: Mode = f.layer.id === 'bus-stops' ? 'bus' : 'subway'
    const props = f.properties as StationProps | BusStopProps
    if (mode === 'subway') return onSelect({ mode, id: props.id })
    const [lon, lat] = (f.geometry as Point).coordinates
    const routeIds = busStopById.get(props.id)?.properties.route_ids ?? []
    onSelect({ mode, id: props.id, preview: { name: props.name, lat, lon, route_ids: routeIds } })
  }

  const handleMove = (e: MapLayerMouseEvent) => {
    const f = e.features?.[0]
    setOverTrain(f?.layer.id === 'train-hit')
    if (!f || f.layer.id === 'train-hit') return
    const mode: Mode = f.layer.id === 'bus-stops' ? 'bus' : 'subway'
    const props = f.properties as StationProps | BusStopProps
    const source = (mode === 'subway' ? stationById : busStopById).get(props.id)
    if (!source) return
    const [lng, lat] = (f.geometry as Point).coordinates
    setHover((h) =>
      h?.id === props.id && h.mode === mode
        ? h
        : { mode, id: props.id, name: props.name, routeIds: source.properties.route_ids, lng, lat },
    )
  }

  const hoverIsSelected = hover && selection?.mode === hover.mode && selection.id === hover.id

  // Tell the app where the map is, so it can load the bus stops in view. The latest callback is
  // kept in a ref so the map's own events never hold a stale one.
  const onViewportRef = useRef(onViewport)
  useEffect(() => {
    onViewportRef.current = onViewport
  })
  const reportViewport = (map: MaplibreMap) => {
    const b = map.getBounds()
    onViewportRef.current({
      west: b.getWest(),
      south: b.getSouth(),
      east: b.getEast(),
      north: b.getNorth(),
      zoom: map.getZoom(),
    })
  }
  // Turning the bus layer on while zoomed in must load what is already on screen.
  useEffect(() => {
    const map = mapRef.current?.getMap()
    if (layers.bus && map) reportViewport(map)
  }, [layers.bus])

  // Wait for the simplified basemap so the map never flashes the full-detail one first.
  if (!basemap) return <div className="map-loading" aria-hidden />

  return (
    <MapGL
      ref={mapRef}
      initialViewState={NYC_CENTER}
      maxBounds={MAX_BOUNDS}
      minZoom={9}
      mapStyle={basemap}
      interactiveLayerIds={interactiveLayerIds}
      onClick={handleClick}
      onMouseMove={handleMove}
      onMouseLeave={() => {
        setHover(null)
        setOverTrain(false)
      }}
      onDragStart={onUnfollow}
      onLoad={(e) => {
        drawArrowsOnDemand(e.target)
        reportViewport(e.target)
      }}
      onMoveEnd={(e) => {
        // The camera moves ten times a second while following. The bus stops need loading only
        // now and then.
        const at = performance.now()
        if (followedRef.current && at - lastReport.current < 1000) return
        lastReport.current = at
        reportViewport(e.target)
      }}
      cursor={hover || overTrain ? 'pointer' : ''}
      attributionControl={{ compact: true }}
      style={{ position: 'absolute', inset: 0 }}
    >
      <NavigationControl position="top-right" showCompass={false} />

      {/* Every layer stays mounted and is shown or hidden with `visibility`. Mounting and
          unmounting layers would re-append them to the top of MapLibre's stack and scramble the
          drawing order. Bus lines come first so the subway always sits on top of them. Both line
          sources must stay declared in this order. */}
      <Source id="bus-lines" type="geojson" data={busLines}>
        <Layer
          id="bus-lines-casing"
          type="line"
          layout={{ ...ROUND, visibility: show(layers.bus) }}
          filter={pickedBusLines}
          paint={{
            'line-color': colors.busCasing,
            'line-width': ['interpolate', ['linear'], ['zoom'], 9, 2.2, 12, 3.6, 15, 6.5],
          }}
        />
        <Layer
          id="bus-lines"
          type="line"
          layout={{ ...ROUND, visibility: show(layers.bus) }}
          filter={pickedBusLines}
          paint={{
            'line-color': ['get', 'color'],
            'line-width': ['interpolate', ['linear'], ['zoom'], 9, 1.2, 12, 2.2, 15, 4],
          }}
        />
      </Source>

      <Source id="lines" type="geojson" data={data.lines}>
        <Layer
          id="lines-dim"
          type="line"
          layout={{ ...ROUND, visibility: show(layers.subway && filtering) }}
          filter={dimmedSubwayLines}
          paint={{
            'line-color': ['get', 'color'],
            'line-opacity': 0.18,
            'line-width': ['interpolate', ['linear'], ['zoom'], 9, 1, 12, 2.5, 15, 5],
          }}
        />
        <Layer
          id="lines-casing"
          type="line"
          layout={{ ...ROUND, visibility: show(layers.subway) }}
          filter={subwayLines}
          paint={{
            'line-color': colors.casing,
            'line-opacity': 1,
            'line-width': ['interpolate', ['linear'], ['zoom'], 9, 4.5, 12, 8, 15, 13],
          }}
        />
        <Layer
          id="lines-colored"
          type="line"
          layout={{ ...ROUND, visibility: show(layers.subway) }}
          filter={subwayLines}
          paint={{
            'line-color': ['get', 'color'],
            'line-width': ['interpolate', ['linear'], ['zoom'], 9, 2.5, 12, 5, 15, 9],
          }}
        />
      </Source>

      <Source id="bus-stops" type="geojson" data={busStops}>
        <Layer
              id="bus-stops"
              type="circle"
              layout={{ visibility: show(layers.bus) }}
                            minzoom={STOPS_MIN_ZOOM}
              paint={{
                'circle-radius': ['interpolate', ['linear'], ['zoom'], 13, 2, 15, 3.5, 17, 6],
                'circle-color': colors.busStopFill,
                'circle-stroke-color': colors.busStopStroke,
                'circle-stroke-width': 1,
                'circle-opacity': placeOpacity,
                'circle-stroke-opacity': placeOpacity,
              }}
            />
            <Layer
              id="bus-stop-selected"
              type="circle"
              layout={{ visibility: show(layers.bus) }}
                            filter={['==', ['get', 'id'], selection?.mode === 'bus' ? selection.id : '']}
              paint={{
                'circle-radius': ['interpolate', ['linear'], ['zoom'], 9, 8, 15, 14],
                'circle-color': colors.selected,
                'circle-opacity': 0.25,
                'circle-stroke-color': colors.selected,
                'circle-stroke-width': 2,
              }}
            />
      </Source>

      <Source id="links" type="geojson" data={links}>
        <Layer
          id="transfer-links"
          type="line"
          filter={['==', ['get', 'kind'], 'transfer']}
          paint={{ 'line-color': colors.transfer, 'line-width': 2, 'line-dasharray': [1.5, 1.5] }}
        />
        <Layer
          id="nearby-links"
          type="line"
          filter={['==', ['get', 'kind'], 'nearby']}
          paint={{
            'line-color': colors.selected,
            'line-width': 2,
            'line-dasharray': [0.5, 1.5],
            'line-opacity': 0.85,
          }}
        />
      </Source>

      <Source id="stations" type="geojson" data={data.stations} promoteId="id">
        <Layer
              id="stations"
              type="circle"
              layout={{ visibility: show(layers.subway) }}
                            paint={{
                'circle-radius': [
                  'interpolate', ['linear'], ['zoom'],
                  9, ['case', ['get', 'has_transfers'], 2, 1.5],
                  12, ['case', ['get', 'has_transfers'], 4, 3],
                  15, ['case', ['get', 'has_transfers'], 8, 6],
                ],
                'circle-color': colors.stationFill,
                'circle-stroke-color': colors.stationStroke,
                'circle-stroke-width': ['interpolate', ['linear'], ['zoom'], 9, 0.75, 13, 1.5, 15, 2.5],
                'circle-opacity': placeOpacity,
                'circle-stroke-opacity': placeOpacity,
              }}
            />
            <Layer
              id="station-selected"
              type="circle"
              layout={{ visibility: show(layers.subway) }}
                            filter={['==', ['get', 'id'], selection?.mode === 'subway' ? selection.id : '']}
              paint={{
                'circle-radius': ['interpolate', ['linear'], ['zoom'], 9, 7, 15, 16],
                'circle-color': colors.selected,
                'circle-opacity': 0.25,
                'circle-stroke-color': colors.selected,
                'circle-stroke-width': 2,
              }}
            />
            <Layer
              id="station-labels"
              type="symbol"
              minzoom={13}
              layout={{
                visibility: show(layers.subway),
                'text-field': ['get', 'name'],
                'text-font': FONT,
                'text-size': ['interpolate', ['linear'], ['zoom'], 13, 11, 16, 14],
                'text-anchor': 'top',
                'text-offset': [0, 0.9],
                'text-optional': true,
              }}
              paint={{
                'text-color': colors.label,
                'text-halo-color': colors.labelHalo,
                'text-halo-width': 1.5,
                'text-opacity': placeOpacity,
              }}
            />
      </Source>

      {/* Live buses, below the trains. Only the routes being shown are in the source, and the
          features are replaced about ten times a second, like the trains. A bus has no click
          target: the stops and lines already answer what a rider asks. */}
      <Source id="buses" type="geojson" data={NO_TRAINS}>
        <Layer
          id="bus-arrows"
          type="symbol"
          minzoom={12}
          layout={{
            visibility: show(layers.bus),
            'icon-image': ['concat', ARROW_PREFIX, ['get', 'text_color'], '|', ['get', 'color']],
            'icon-rotate': ['get', 'bearing'],
            'icon-rotation-alignment': 'map',
            'icon-pitch-alignment': 'map',
            // The arrow starts 12 px (times its size) from the middle, so it clears a marker whose
            // radius is a little less than that: size = (radius + 1) / 12.
            'icon-size': ['interpolate', ['linear'], ['zoom'], 12, 0.46, 14, 0.6, 16, 0.85, 18, 1.2],
            'icon-allow-overlap': true,
            'icon-ignore-placement': true,
          }}
          filter={['has', 'bearing']}
        />
        <Layer
          id="buses"
          type="circle"
          layout={{ visibility: show(layers.bus) }}
          paint={{
            'circle-radius': ['interpolate', ['linear'], ['zoom'], 9, 2.5, 12, 4.5, 14, 6, 16, 9, 18, 13],
            'circle-color': ['get', 'color'],
            'circle-stroke-color': colors.casing,
            'circle-stroke-width': ['interpolate', ['linear'], ['zoom'], 9, 0.75, 13, 1.25, 16, 2],
          }}
        />
        <Layer
          id="bus-labels"
          type="symbol"
          minzoom={15.5}
          layout={{
            visibility: show(layers.bus),
            'text-field': ['get', 'label'],
            'text-font': FONT,
            'text-size': ['interpolate', ['linear'], ['zoom'], 15.5, 7, 16, 8, 18, 12],
            'text-allow-overlap': true,
            'text-ignore-placement': true,
          }}
          paint={{ 'text-color': ['get', 'text_color'] }}
        />
      </Source>

      {/* Trains are drawn above the stations. A route's trains follow the route filter, like its
          lines do. The features are replaced about ten times a second (see above). */}
      <Source id="trains" type="geojson" data={NO_TRAINS}>
        <Layer
          id="train-selected"
          type="circle"
          layout={{ visibility: show(layers.subway) }}
          filter={['==', ['get', 'id'], followedTrain ?? '']}
          paint={{
            'circle-radius': ['interpolate', ['linear'], ['zoom'], 9, 8, 15, 18],
            'circle-color': colors.selected,
            'circle-opacity': 0.25,
            'circle-stroke-color': colors.selected,
            'circle-stroke-width': 2,
          }}
        />
        {/* The arrow sits just outside the marker, which is drawn over it, and is turned to the
            train's heading. Its size follows the marker's radius. A train with no direction has
            no arrow. */}
        <Layer
          id="train-arrows"
          type="symbol"
          minzoom={11}
          layout={{
            visibility: show(layers.subway),
            'icon-image': ['concat', ARROW_PREFIX, ['get', 'text_color'], '|', ['get', 'color']],
            'icon-rotate': ['get', 'bearing'],
            'icon-rotation-alignment': 'map',
            'icon-pitch-alignment': 'map',
            'icon-size': ['interpolate', ['linear'], ['zoom'], 11, 0.38, 12, 0.46, 15, 0.8, 17, 1.05],
            'icon-allow-overlap': true,
            'icon-ignore-placement': true,
          }}
          filter={['all', subwayLines, ['has', 'bearing']]}
        />
        <Layer
          id="trains"
          type="circle"
          layout={{ visibility: show(layers.subway) }}
          filter={subwayLines}
          paint={{
            'circle-radius': ['interpolate', ['linear'], ['zoom'], 9, 2.5, 12, 4.5, 15, 8, 17, 11],
            'circle-color': ['get', 'color'],
            'circle-stroke-color': colors.casing,
            'circle-stroke-width': ['interpolate', ['linear'], ['zoom'], 9, 0.75, 13, 1.25, 16, 2],
          }}
        />
        <Layer
          id="train-labels"
          type="symbol"
          minzoom={14}
          layout={{
            visibility: show(layers.subway),
            'text-field': ['get', 'label'],
            'text-font': FONT,
            'text-size': ['interpolate', ['linear'], ['zoom'], 14, 9, 17, 12],
            'text-allow-overlap': true,
            'text-ignore-placement': true,
          }}
          filter={subwayLines}
          paint={{ 'text-color': ['get', 'text_color'] }}
        />
        {/* Invisible and bigger than the marker, so a moving train is easy to click. */}
        <Layer
          id="train-hit"
          type="circle"
          layout={{ visibility: show(layers.subway) }}
          filter={subwayLines}
          paint={{
            'circle-radius': ['interpolate', ['linear'], ['zoom'], 9, 7, 12, 9, 15, 12, 17, 15],
            'circle-color': '#000000',
            'circle-opacity': 0,
          }}
        />
      </Source>

      {hover && !hoverIsSelected && (
        <Popup
          longitude={hover.lng}
          latitude={hover.lat}
          closeButton={false}
          closeOnClick={false}
          anchor="bottom"
          offset={12}
          className="station-popup"
        >
          <div className="popup-name">{hover.name}</div>
          <div className="popup-routes">
            {hover.routeIds.map((id) => {
              const r = routeById.get(id)
              return r ? <Bullet key={id} route={r} size={18} /> : null
            })}
          </div>
        </Popup>
      )}
    </MapGL>
  )
}
