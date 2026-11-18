import type { Feature, FeatureCollection, Point } from 'geojson'
import type { Route } from './types.ts'

/** One train as the API sends it (see backend/app/trains.py). */
export interface TrainRecord {
  id: string
  route: string
  /** The track from station `from` to station `to`, as [lon, lat] points. */
  path: [number, number][]
  /** Epoch seconds: the train is at the start of `path` until t0, and at its end from t1. */
  t0: number
  t1: number
}

/** A train with its path measured, so it can be placed on it quickly, many times a second. */
export interface Track extends TrainRecord {
  /** Distance from the start of the path to each of its points, in metres. */
  cumulative: number[]
}

export interface SnapshotMessage {
  rev: number
  now: number
  trains: TrainRecord[]
}

export interface UpdateMessage {
  rev: number
  now: number
  set: TrainRecord[]
  remove: string[]
}

const M_PER_DEG_LAT = 110_574
const M_PER_DEG_LON_AT_EQUATOR = 111_320

export function track(record: TrainRecord): Track {
  const lat0 = record.path.reduce((sum, p) => sum + p[1], 0) / Math.max(record.path.length, 1)
  const kx = M_PER_DEG_LON_AT_EQUATOR * Math.cos((lat0 * Math.PI) / 180)
  const cumulative = [0]
  for (let i = 1; i < record.path.length; i++) {
    const dx = (record.path[i][0] - record.path[i - 1][0]) * kx
    const dy = (record.path[i][1] - record.path[i - 1][1]) * M_PER_DEG_LAT
    cumulative.push(cumulative[i - 1] + Math.hypot(dx, dy))
  }
  return { ...record, cumulative }
}

/** Where a train is at `now` (epoch seconds): on its path, in proportion to the time elapsed. */
export function positionAt(t: Track, now: number): [number, number] {
  const { path, cumulative } = t
  const total = cumulative[cumulative.length - 1]
  if (path.length === 1 || total === 0 || now <= t.t0) return path[0]
  if (now >= t.t1) return path[path.length - 1]
  const along = ((now - t.t0) / (t.t1 - t.t0)) * total
  let i = 1
  while (i < cumulative.length - 1 && cumulative[i] < along) i++
  const span = cumulative[i] - cumulative[i - 1]
  const f = span === 0 ? 0 : (along - cumulative[i - 1]) / span
  const [x0, y0] = path[i - 1]
  const [x1, y1] = path[i]
  return [x0 + (x1 - x0) * f, y0 + (y1 - y0) * f]
}

/** Every live train, kept up to date from the API's messages. */
export class TrainStore {
  readonly tracks = new Map<string, Track>()
  /** Server clock minus this browser's clock, in seconds, so trains do not depend on its clock. */
  private skew = 0
  private synced = false

  get size(): number {
    return this.tracks.size
  }

  /** The server's time now, in epoch seconds. */
  now(): number {
    return Date.now() / 1000 + this.skew
  }

  private syncClock(serverNow: number) {
    const skew = serverNow - Date.now() / 1000
    // A smoothed value, so the network delay of one message does not nudge every train.
    this.skew = this.synced ? this.skew * 0.8 + skew * 0.2 : skew
    this.synced = true
  }

  applySnapshot(msg: SnapshotMessage) {
    this.syncClock(msg.now)
    this.tracks.clear()
    for (const r of msg.trains) this.tracks.set(r.id, track(r))
  }

  applyUpdate(msg: UpdateMessage) {
    this.syncClock(msg.now)
    for (const r of msg.set) this.tracks.set(r.id, track(r))
    for (const id of msg.remove) this.tracks.delete(id)
  }

  clear() {
    this.tracks.clear()
  }
}

export interface TrainProps {
  route_id: string
  color: string
  text_color: string
  label: string
}

/** The trains as map points at `now`. Trains on routes the app does not know are left out. */
export function trainFeatures(
  store: TrainStore,
  now: number,
  routes: ReadonlyMap<string, Route>,
): FeatureCollection<Point, TrainProps> {
  const features: Feature<Point, TrainProps>[] = []
  for (const t of store.tracks.values()) {
    const route = routes.get(t.route)
    if (!route) continue
    features.push({
      type: 'Feature',
      properties: {
        route_id: t.route,
        color: route.color,
        text_color: route.text_color,
        label: route.short_name.length > 2 ? route.short_name[0] : route.short_name,
      },
      geometry: { type: 'Point', coordinates: positionAt(t, now) },
    })
  }
  return { type: 'FeatureCollection', features }
}
