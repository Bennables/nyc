import { useEffect, useState } from 'react'
import { api } from './api'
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

export function useTransitData(): DataState {
  const [state, setState] = useState<DataState>({ status: 'loading' })

  useEffect(() => {
    let cancelled = false
    Promise.all([api.routes(), api.stations(), api.busStops(), api.lines()])
      .then(([routes, stations, busStops, lines]) => {
        if (!cancelled) setState({ status: 'ready', data: { routes, stations, busStops, lines } })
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
