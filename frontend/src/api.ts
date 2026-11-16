import type { BusStopCollection, BusStopDetail, LineCollection, Route, StationCollection, StationDetail } from './types'

async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(path, { signal })
  if (!res.ok) throw new Error(`${path} failed: ${res.status}`)
  return res.json() as Promise<T>
}

export const api = {
  routes: () => get<Route[]>('/api/routes'),
  stations: () => get<StationCollection>('/api/stations'),
  busStops: () => get<BusStopCollection>('/api/bus/stops'),
  lines: () => get<LineCollection>('/api/lines'),
  station: (id: string, signal?: AbortSignal) =>
    get<StationDetail>(`/api/stations/${encodeURIComponent(id)}`, signal),
  busStop: (id: string, signal?: AbortSignal) =>
    get<BusStopDetail>(`/api/bus/stops/${encodeURIComponent(id)}`, signal),
}
