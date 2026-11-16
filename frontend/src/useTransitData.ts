import { useEffect, useState } from 'react'
import { api } from './api'
import { mute } from './color'
import type { BusStopCollection, LineCollection, Route, StationCollection } from './types'

export interface TransitData {
  routes: Route[]
  stations: StationCollection
  busStops: BusStopCollection
  lines: LineCollection
}

export type DataState =
  | { status: 'loading' }
  | { status: 'error'; message: string }
  | { status: 'ready'; data: TransitData }

/** Bus colors are toned down so the subway, drawn in the MTA's full colors, stays the focus. */
const BUS_MUTE = 0.35

function muteBus(routes: Route[], lines: LineCollection): { routes: Route[]; lines: LineCollection } {
  const colorOf = new Map<string, string>()
  const muted = routes.map((r) => {
    if (r.mode !== 'bus') return r
    const color = mute(r.color, BUS_MUTE)
    colorOf.set(r.id, color)
    return { ...r, color }
  })
  const features = lines.features.map((f) => {
    const color = colorOf.get(f.properties.route_id)
    return color ? { ...f, properties: { ...f.properties, color } } : f
  })
  return { routes: muted, lines: { ...lines, features } }
}

// One load shared by every caller. React's development mode runs effects twice on purpose, and
// without this the app would download all the transit data twice. A failed load is not kept, so a
// later mount can try again.
let loading: Promise<TransitData> | null = null

function loadTransitData(): Promise<TransitData> {
  loading ??= Promise.all([api.routes(), api.stations(), api.busStops(), api.lines()])
    .then(([routes, stations, busStops, lines]) => {
      const muted = muteBus(routes, lines)
      return { routes: muted.routes, stations, busStops, lines: muted.lines }
    })
    .catch((e: unknown) => {
      loading = null
      throw e
    })
  return loading
}

export function useTransitData(): DataState {
  const [state, setState] = useState<DataState>({ status: 'loading' })

  useEffect(() => {
    let cancelled = false
    loadTransitData()
      .then((data) => {
        if (!cancelled) setState({ status: 'ready', data })
      })
      .catch((e: unknown) => {
        if (!cancelled)
          setState({ status: 'error', message: e instanceof Error ? e.message : String(e) })
      })
    return () => {
      cancelled = true
    }
  }, [])

  return state
}
