import type { ExpressionSpecification } from 'maplibre-gl'
import 'maplibre-gl/dist/maplibre-gl.css'
import '../maplibre-worker'
import type { Feature, FeatureCollection, LineString, Point } from 'geojson'
import { useEffect, useMemo, useRef, useState } from 'react'
import type { MapLayerMouseEvent, MapRef } from 'react-map-gl/maplibre'
import MapGL, { Layer, NavigationControl, Popup, Source } from 'react-map-gl/maplibre'
import { useBasemapStyle } from '../basemap'
import { MAP_COLORS, useSystemTheme } from '../theme'
import type { BusStopProps, Mode, PlaceDetail, Selection, StationProps } from '../types'
import type { TransitData } from '../useTransitData'
import { Bullet } from './Bullet'

const NYC_CENTER = { longitude: -73.96, latitude: 40.72, zoom: 10.4 }
const MAX_BOUNDS: [number, number, number, number] = [-74.6, 40.3, -73.4, 41.1]
const FONT = ['Montserrat Medium', 'Open Sans Regular', 'Noto Sans Regular']
const ALL_LINES: ExpressionSpecification = ['has', 'route_id']
const ROUND = { 'line-cap': 'round', 'line-join': 'round' } as const
const show = (visible: boolean) => (visible ? 'visible' : 'none') as 'visible' | 'none'

interface Props {
  data: TransitData
  layers: Record<Mode, boolean>
  activeRoutes: ReadonlySet<string>
  selection: Selection | null
  /** Loaded details for the selected place, used to draw its transfer and nearby links. */
  detail: PlaceDetail | null
  onSelect: (sel: Selection | null) => void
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
const modeIs = (mode: Mode): ExpressionSpecification => ['==', ['get', 'mode'], mode]

export function TransitMap({ data, layers, activeRoutes, selection, detail, onSelect }: Props) {
  const mapRef = useRef<MapRef>(null)
  const theme = useSystemTheme()
  const basemap = useBasemapStyle(theme)
  const colors = MAP_COLORS[theme]
  const [hover, setHover] = useState<Hover | null>(null)
  const hadFilter = useRef(false)

  const routeById = useMemo(() => new Map(data.routes.map((r) => [r.id, r])), [data.routes])
  const stationById = useMemo(() => new Map(data.stations.features.map((f) => [f.properties.id, f])), [data.stations])
  const busStopById = useMemo(() => new Map(data.busStops.features.map((f) => [f.properties.id, f])), [data.busStops])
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
    let [w, s, e, n] = [Infinity, Infinity, -Infinity, -Infinity]
    for (const f of data.lines.features) {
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
  }, [activeRoutes, filtering, data.lines])

  // Fly to the selected station or stop.
  useEffect(() => {
    if (!selection) return
    const f = (selection.mode === 'subway' ? stationById : busStopById).get(selection.id)
    const map = mapRef.current
    if (!f || !map) return
    const wide = window.innerWidth > 720
    map.flyTo({
      center: f.geometry.coordinates as [number, number],
      zoom: Math.max(map.getZoom(), selection.mode === 'subway' ? 13.5 : 15),
      duration: 800,
      padding: { left: wide ? 360 : 0, top: wide ? 0 : window.innerHeight * 0.4, bottom: 0, right: 0 },
    })
  }, [selection, stationById, busStopById])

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
      for (const n of detail.nearby) {
        const to = (n.mode === 'subway' ? stationById : busStopById).get(n.id)
        if (to) add('nearby', to.geometry.coordinates as [number, number])
      }
    }
    return { type: 'FeatureCollection', features }
  }, [detail, stationById, busStopById])

  const placeOpacity: ExpressionSpecification | number = filtering
    ? ['case', ['any', ...active.map((r): ExpressionSpecification => ['in', r, ['get', 'route_ids']])], 1, 0.2]
    : 1

  // Filters for one mode's lines: the highlighted routes, and (when filtering) everything else, dimmed.
  const activeLines = (mode: Mode): ExpressionSpecification =>
    filtering ? ['all', modeIs(mode), matchesActive(active)] : ['all', modeIs(mode), ALL_LINES]
  const dimLines = (mode: Mode): ExpressionSpecification => ['all', modeIs(mode), ['!', matchesActive(active)]]

  const interactiveLayerIds = [layers.subway && 'stations', layers.bus && 'bus-stops'].filter(
    (id): id is string => !!id,
  )

  const handleClick = (e: MapLayerMouseEvent) => {
    const f = e.features?.[0]
    if (!f) return onSelect(null)
    const mode: Mode = f.layer.id === 'bus-stops' ? 'bus' : 'subway'
    onSelect({ mode, id: (f.properties as StationProps | BusStopProps).id })
  }

  const handleMove = (e: MapLayerMouseEvent) => {
    const f = e.features?.[0]
    if (!f) return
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
      onMouseLeave={() => setHover(null)}
      cursor={hover ? 'pointer' : ''}
      attributionControl={{ compact: true }}
      style={{ position: 'absolute', inset: 0 }}
    >
      <NavigationControl position="top-right" showCompass={false} />

      {/* Every layer stays mounted and is shown or hidden with `visibility`. Mounting and
          unmounting layers would re-append them to the top of MapLibre's stack and scramble the
          drawing order. Bus lines come first so the subway always sits on top of them. */}
      <Source id="lines" type="geojson" data={data.lines}>
        <Layer
          id="bus-lines-dim"
          type="line"
          layout={{ ...ROUND, visibility: show(layers.bus && filtering) }}
          filter={dimLines('bus')}
          paint={{
            'line-color': ['get', 'color'],
            'line-opacity': 0.12,
            'line-width': ['interpolate', ['linear'], ['zoom'], 9, 0.5, 12, 1, 15, 2.5],
          }}
        />
        <Layer
          id="bus-lines-casing"
          type="line"
          layout={{ ...ROUND, visibility: show(layers.bus) }}
          filter={activeLines('bus')}
          paint={{
            'line-color': colors.busCasing,
            'line-opacity': filtering ? 1 : 0.85,
            'line-width': ['interpolate', ['linear'], ['zoom'], 9, 1.6, 12, 2.8, 15, 5.5],
          }}
        />
        <Layer
          id="bus-lines"
          type="line"
          layout={{ ...ROUND, visibility: show(layers.bus) }}
          filter={activeLines('bus')}
          paint={{
            'line-color': ['get', 'color'],
            'line-opacity': filtering ? 1 : 0.8,
            'line-width': ['interpolate', ['linear'], ['zoom'], 9, 0.6, 12, 1.4, 15, 3],
          }}
        />
        <Layer
          id="lines-dim"
          type="line"
          layout={{ ...ROUND, visibility: show(layers.subway && filtering) }}
          filter={dimLines('subway')}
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
          filter={activeLines('subway')}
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
          filter={activeLines('subway')}
          paint={{
            'line-color': ['get', 'color'],
            'line-width': ['interpolate', ['linear'], ['zoom'], 9, 2.5, 12, 5, 15, 9],
          }}
        />
      </Source>

      <Source id="bus-stops" type="geojson" data={data.busStops}>
        <Layer
              id="bus-stops"
              type="circle"
              layout={{ visibility: show(layers.bus) }}
                            minzoom={12.5}
              paint={{
                'circle-radius': ['interpolate', ['linear'], ['zoom'], 12.5, 1.75, 15, 3.5, 17, 6],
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
