import { useEffect, useState } from 'react'
import { api } from './api'
import { BUS_MUTE, mute } from './color'
import type { LineCollection, Route, StationCollection, Summary } from './types'

/** What the page needs to open. Bus stops and bus lines are not here: they load on request. */
export interface TransitData {
  routes: Route[]
  stations: StationCollection
  /** Subway lines only. */
  lines: LineCollection
  summary: Summary
}

export type DataState =
  | { status: 'loading' }
  | { status: 'error'; message: string }
  | { status: 'ready'; data: TransitData }

/** The route chips use the toned-down bus colors too. */
function muteBusRoutes(routes: Route[]): Route[] {
  return routes.map((r) => (r.mode === 'bus' ? { ...r, color: mute(r.color, BUS_MUTE) } : r))
}

// One load shared by every caller. React's development mode runs effects twice on purpose, and
// without this the app would download all the transit data twice. A failed load is not kept, so a
// later mount can try again.
let loading: Promise<TransitData> | null = null

function loadTransitData(): Promise<TransitData> {
  loading ??= Promise.all([api.routes(), api.stations(), api.subwayLines(), api.summary()])
    .then(([routes, stations, lines, summary]) => ({
      routes: muteBusRoutes(routes),
      stations,
      lines,
      summary,
    }))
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
