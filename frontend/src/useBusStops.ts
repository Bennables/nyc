import { useCallback, useMemo, useRef, useState } from 'react'
import { api } from './api'
import type { BusStopCollection, BusStopProps } from './types'
import type { Feature, Point } from 'geojson'

/** Stops are loaded in fixed cells of 1/20 of a degree, the same grid the API uses. */
export const CELLS_PER_DEGREE = 20
/** Bus stops are not drawn, and so not loaded, below this zoom. */
export const STOPS_MIN_ZOOM = 13

const MAX_CELLS_PER_VIEW = 25

export interface Viewport {
  west: number
  south: number
  east: number
  north: number
  zoom: number
}

type StopFeature = Feature<Point, BusStopProps>

/** The cells touched by a viewport, grown a little so panning finds stops already loaded. */
export function cellsCovering(v: Viewport): [number, number][] {
  const padX = (v.east - v.west) * 0.2
  const padY = (v.north - v.south) * 0.2
  const x0 = Math.floor((v.west - padX) * CELLS_PER_DEGREE)
  const x1 = Math.floor((v.east + padX) * CELLS_PER_DEGREE)
  const y0 = Math.floor((v.south - padY) * CELLS_PER_DEGREE)
  const y1 = Math.floor((v.north + padY) * CELLS_PER_DEGREE)
  const cells: [number, number][] = []
  for (let x = x0; x <= x1; x++) for (let y = y0; y <= y1; y++) cells.push([x, y])
  return cells
}

/** Bus stops loaded so far. A cell is fetched the first time the map shows it, then kept. */
export function useBusStops() {
  const [cells, setCells] = useState<ReadonlyMap<string, StopFeature[]>>(new Map())
  const requested = useRef(new Set<string>())

  const request = useCallback((view: Viewport) => {
    if (view.zoom < STOPS_MIN_ZOOM) return
    const wanted = cellsCovering(view)
    if (wanted.length > MAX_CELLS_PER_VIEW) return
    for (const [x, y] of wanted) {
      const key = `${x}:${y}`
      if (requested.current.has(key)) continue
      requested.current.add(key)
      api
        .busStopCell(x, y)
        .then((fc) => setCells((prev) => new Map(prev).set(key, fc.features)))
        .catch((e: unknown) => {
          requested.current.delete(key) // try again the next time the map shows this area
          console.error(e)
        })
    }
  }, [])

  const stops = useMemo<BusStopCollection>(
    () => ({ type: 'FeatureCollection', features: [...cells.values()].flat() }),
    [cells],
  )
  const byId = useMemo(() => new Map(stops.features.map((f) => [f.properties.id, f])), [stops])

  return { stops, byId, request }
}
