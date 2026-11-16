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

export function useTransitData(): DataState {
  const [state, setState] = useState<DataState>({ status: 'loading' })

  useEffect(() => {
    let cancelled = false
    Promise.all([api.routes(), api.stations(), api.busStops(), api.lines()])
      .then(([routes, stations, busStops, lines]) => {
        if (cancelled) return
        const muted = muteBus(routes, lines)
        setState({ status: 'ready', data: { routes: muted.routes, stations, busStops, lines: muted.lines } })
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
