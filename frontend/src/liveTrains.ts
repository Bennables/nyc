import type { Feature, FeatureCollection, Point } from 'geojson'
import type { Route } from './types.ts'

/** Anything that moves along a path between two times: a train or a bus. */
export interface MoverRecord {
  id: string
  route: string
  /** The track, as [lon, lat] points. */
  path: [number, number][]
  /** Epoch seconds: it is at the start of `path` until t0, and at its end from t1. */
  t0: number
  t1: number
}

/** One train as the API sends it (see backend/app/trains.py). */
export interface TrainRecord extends MoverRecord {
  /** "N" or "S", the direction the feed gives the trip, when it gives one. */
  dir: string | null
  /** The station ids at either end of `path`. They are the same when the train is not between two. */
  from: string
  to: string
}

/** A mover with its path measured, so it can be placed on it quickly, many times a second. */
export type Track<R extends MoverRecord = TrainRecord> = R & {
  /** Distance from the start of the path to each of its points, in metres. */
  cumulative: number[]
  /** The direction of each stretch of the path, in degrees clockwise from north. One fewer than the points. */
  bearings: number[]
  /**
   * Set when this track replaced an older one for the same train. The train is drawn from where
   * the old track had it and eases onto this one (see `displayAt`), so a corrected prediction
   * moves the train smoothly instead of making it jump.
   */
  glide?: Glide
}

export interface Glide {
  /** Where the train was being drawn when the new track arrived. */
  from: [number, number]
  /** The server's time then, in epoch seconds. */
  startedAt: number
}

/** How long a train takes to ease from where it was drawn onto its new track, in seconds. */
export const GLIDE_S = 5

/** How often the trains and buses are written to the map, in milliseconds. */
export const REDRAW_MS = 1000
/** The same while a train is followed: the camera moves with it, so it must be redrawn as often. */
export const FOLLOW_REDRAW_MS = 100

export function redrawIntervalMs(following: boolean): number {
  return following ? FOLLOW_REDRAW_MS : REDRAW_MS
}

/** The streams call what they carry `trains`, buses included. */
export interface SnapshotMessage<R extends MoverRecord = TrainRecord> {
  rev: number
  now: number
  trains: R[]
}

export interface UpdateMessage<R extends MoverRecord = TrainRecord> {
  rev: number
  now: number
  set: R[]
  remove: string[]
}

const M_PER_DEG_LAT = 110_574
const M_PER_DEG_LON_AT_EQUATOR = 111_320

export function track<R extends MoverRecord>(record: R): Track<R> {
  // A repeated point has no direction and no length, so it is dropped.
  const path = record.path.filter((p, i) => i === 0 || p[0] !== record.path[i - 1][0] || p[1] !== record.path[i - 1][1])
  const lat0 = path.reduce((sum, p) => sum + p[1], 0) / Math.max(path.length, 1)
  const kx = M_PER_DEG_LON_AT_EQUATOR * Math.cos((lat0 * Math.PI) / 180)
  const cumulative = [0]
  const bearings: number[] = []
  for (let i = 1; i < path.length; i++) {
    const dx = (path[i][0] - path[i - 1][0]) * kx
    const dy = (path[i][1] - path[i - 1][1]) * M_PER_DEG_LAT
    cumulative.push(cumulative[i - 1] + Math.hypot(dx, dy))
    bearings.push(((Math.atan2(dx, dy) * 180) / Math.PI + 360) % 360)
  }
  return { ...record, path, cumulative, bearings }
}

export interface Placement {
  position: [number, number]
  /** The way the train is heading, in degrees clockwise from north, or null when it has nowhere to go. */
  bearing: number | null
}

/**
 * Where a train is at `now` (epoch seconds), and which way it is heading: on its path, in
 * proportion to the time elapsed. Before it leaves it already faces the way it will go, and once
 * it has arrived it keeps facing the way it came.
 */
export function placeAt(t: Track<MoverRecord>, now: number): Placement {
  const { path, cumulative, bearings } = t
  const total = cumulative[cumulative.length - 1]
  if (path.length === 1) return { position: path[0], bearing: null }
  if (now <= t.t0) return { position: path[0], bearing: bearings[0] }
  if (now >= t.t1) return { position: path[path.length - 1], bearing: bearings[bearings.length - 1] }
  const along = ((now - t.t0) / (t.t1 - t.t0)) * total
  let i = 1
  while (i < cumulative.length - 1 && cumulative[i] < along) i++
  const f = (along - cumulative[i - 1]) / (cumulative[i] - cumulative[i - 1])
  const [x0, y0] = path[i - 1]
  const [x1, y1] = path[i]
  return { position: [x0 + (x1 - x0) * f, y0 + (y1 - y0) * f], bearing: bearings[i - 1] }
}

/**
 * Where a train should be drawn at `now`: where `placeAt` puts it, except for the first GLIDE_S
 * seconds after a new track replaced an old one. Then it is drawn part way from where the old track
 * had it. The share of the way grows smoothly from nothing to all of it, and the target keeps
 * moving along the train's track meanwhile, so the train never has to catch up afterwards.
 */
export function displayAt(t: Track<MoverRecord>, now: number): Placement {
  const target = placeAt(t, now)
  if (!t.glide) return target
  const progress = Math.min(Math.max((now - t.glide.startedAt) / GLIDE_S, 0), 1)
  if (progress >= 1) return target
  const k = progress * progress * (3 - 2 * progress) // smoothstep: starts and ends gently
  const [x0, y0] = t.glide.from
  const [x1, y1] = target.position
  return { position: [x0 + (x1 - x0) * k, y0 + (y1 - y0) * k], bearing: target.bearing }
}

/** Where a train is at `now` (epoch seconds). */
export function positionAt(t: Track<MoverRecord>, now: number): [number, number] {
  return placeAt(t, now).position
}

/**
 * Every live train (or bus), kept up to date from the API's messages. `delayS` is how far behind
 * real time it runs: the buses are shown a little in the past, so that there is always a stretch
 * between two reports to play (see BUS_DELAY_S).
 */
export class TrainStore<R extends MoverRecord = TrainRecord> {
  readonly tracks = new Map<string, Track<R>>()
  /** Server clock minus this browser's clock, in seconds, so trains do not depend on its clock. */
  private skew = 0
  private synced = false

  private readonly delayS: number

  constructor(delayS = 0) {
    this.delayS = delayS
  }

  get size(): number {
    return this.tracks.size
  }

  /** The server's time now, in epoch seconds, less the delay. */
  now(): number {
    return Date.now() / 1000 + this.skew - this.delayS
  }

  private syncClock(serverNow: number) {
    const skew = serverNow - Date.now() / 1000
    // A smoothed value, so the network delay of one message does not nudge every train.
    this.skew = this.synced ? this.skew * 0.8 + skew * 0.2 : skew
    this.synced = true
  }

  /** The track for a record, easing from where the train it replaces is being drawn, if there is one. */
  private replacing(record: R, previous: Track<R> | undefined): Track<R> {
    const next = track(record)
    if (previous) next.glide = { from: displayAt(previous, this.now()).position, startedAt: this.now() }
    return next
  }

  applySnapshot(msg: SnapshotMessage<R>) {
    this.syncClock(msg.now)
    // A snapshot after a dropped connection must not make every train jump either.
    const previous = new Map(this.tracks)
    this.tracks.clear()
    for (const r of msg.trains) this.tracks.set(r.id, this.replacing(r, previous.get(r.id)))
  }

  applyUpdate(msg: UpdateMessage<R>) {
    this.syncClock(msg.now)
    for (const r of msg.set) this.tracks.set(r.id, this.replacing(r, this.tracks.get(r.id)))
    for (const id of msg.remove) this.tracks.delete(id)
  }

  clear() {
    this.tracks.clear()
  }
}

export interface TrainProps {
  id: string
  route_id: string
  color: string
  text_color: string
  label: string
  /** Absent when the train has no direction to show. */
  bearing?: number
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
    const { position, bearing } = displayAt(t, now)
    features.push({
      type: 'Feature',
      properties: {
        id: t.id,
        route_id: t.route,
        color: route.color,
        text_color: route.text_color,
        label: route.short_name.length > 2 ? route.short_name[0] : route.short_name,
        ...(bearing === null ? {} : { bearing }),
      },
      geometry: { type: 'Point', coordinates: position },
    })
  }
  return { type: 'FeatureCollection', features }
}

export interface Outlook {
  /** The station the train is heading for, or null when it is standing at the end of its line. */
  nextStop: string | null
  /** Seconds until it gets there, never below zero, when there is a next stop. */
  arriveInS: number | null
  /** The station it is standing at: before it leaves, or for good at the end of its line. */
  standingAt: string | null
  /** Seconds until it leaves that station, when it is waiting to. */
  leaveInS: number | null
}

/**
 * What a rider wants to know about a train at `now`: the next stop and when it gets there.
 * A record whose arrival is no later than its departure is a train at the end of its line.
 */
export function outlook(t: Track, now: number): Outlook {
  if (t.t1 <= t.t0) return { nextStop: null, arriveInS: null, standingAt: t.to, leaveInS: null }
  const waiting = t.from !== t.to && now < t.t0
  return {
    nextStop: t.to,
    arriveInS: Math.max(0, t.t1 - now),
    standingAt: waiting ? t.from : null,
    leaveInS: waiting ? t.t0 - now : null,
  }
}
