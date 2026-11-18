import type {
  BusStopCells,
  BusStopDetail,
  LineCollection,
  Route,
  StationCollection,
  StationDetail,
  StopHit,
  Summary,
} from './types'

async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  // 'no-cache' makes the browser revalidate instead of trusting an old stored response.
  const res = await fetch(path, { signal, cache: 'no-cache' })
  if (!res.ok) throw new Error(`${path} failed: ${res.status}`)
  return res.json() as Promise<T>
}

export const api = {
  // Loaded when the page opens.
  routes: () => get<Route[]>('/api/routes'),
  stations: () => get<StationCollection>('/api/stations'),
  subwayLines: () => get<LineCollection>('/api/subway/lines'),
  summary: () => get<Summary>('/api/summary'),

  // Loaded on request: bus data is large, so it is fetched only when the user needs it.
  busRouteLine: (routeId: string, signal?: AbortSignal) =>
    get<LineCollection>(`/api/bus/routes/${encodeURIComponent(routeId)}/line`, signal),
  busGroupLines: (group: string, signal?: AbortSignal) =>
    get<LineCollection>(`/api/bus/groups/${encodeURIComponent(group)}/lines`, signal),
  /** Several grid cells in one request, keyed by "x:y". Every cell asked for is in the answer. */
  busStopCells: (cells: readonly (readonly [number, number])[], signal?: AbortSignal) =>
    get<BusStopCells>(
      `/api/bus/stops/cells?cells=${cells.map(([x, y]) => `${x}:${y}`).join(',')}`,
      signal,
    ),
  searchStops: (query: string, signal?: AbortSignal) =>
    get<StopHit[]>(`/api/search/stops?q=${encodeURIComponent(query)}&limit=6`, signal),

  station: (id: string, signal?: AbortSignal) =>
    get<StationDetail>(`/api/stations/${encodeURIComponent(id)}`, signal),
  busStop: (id: string, signal?: AbortSignal) =>
    get<BusStopDetail>(`/api/bus/stops/${encodeURIComponent(id)}`, signal),
}
