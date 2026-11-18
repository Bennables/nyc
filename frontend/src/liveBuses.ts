import type { Feature, FeatureCollection, Point } from 'geojson'
import { displayAt, TrainStore, type MoverRecord } from './liveTrains.ts'
import type { Route } from './types.ts'

/** One bus as the API sends it (see backend/app/buses.py). */
export interface BusRecord extends MoverRecord {
  /** The heading the bus last reported, in degrees clockwise from north. */
  bearing: number | null
  /** When the bus last reported, epoch seconds. */
  ts: number
}

/**
 * Buses are drawn this many seconds behind real time. A bus's record is the stretch between its
 * last two reports, and the newest report is already 20 to 40 seconds old when it arrives, with
 * the next due 30 seconds later. A minute behind is long enough that the bus is always somewhere
 * on a stretch that was really driven, which is why it moves smoothly and never runs ahead of
 * where it has been. Guessing ahead was measured to be less accurate than standing still.
 */
export const BUS_DELAY_S = 60

/** The live buses of every group being shown: one store for each group's stream. */
export class BusFleet {
  private readonly stores = new Map<string, TrainStore<BusRecord>>()

  /** The store for a group, made when first asked for. */
  store(group: string): TrainStore<BusRecord> {
    let s = this.stores.get(group)
    if (!s) this.stores.set(group, (s = new TrainStore<BusRecord>(BUS_DELAY_S)))
    return s
  }

  drop(group: string) {
    this.stores.get(group)?.clear()
    this.stores.delete(group)
  }

  get size(): number {
    let n = 0
    for (const s of this.stores.values()) n += s.size
    return n
  }

  all(): IterableIterator<TrainStore<BusRecord>> {
    return this.stores.values()
  }
}

export interface BusProps {
  id: string
  route_id: string
  color: string
  text_color: string
  label: string
  /** Absent when the bus has no heading to show. */
  bearing?: number
}

/** The buses on `shown` routes as map points. Buses on routes the app does not know are left out. */
export function busFeatures(
  fleet: BusFleet,
  shown: ReadonlySet<string>,
  routes: ReadonlyMap<string, Route>,
): FeatureCollection<Point, BusProps> {
  const features: Feature<Point, BusProps>[] = []
  for (const store of fleet.all()) {
    const now = store.now()
    for (const t of store.tracks.values()) {
      const route = routes.get(t.route)
      if (!route || !shown.has(t.route)) continue
      const { position, bearing } = displayAt(t, now)
      const heading = bearing ?? t.bearing
      features.push({
        type: 'Feature',
        properties: {
          id: t.id,
          route_id: t.route,
          color: route.color,
          text_color: route.text_color,
          label: route.short_name,
          ...(heading === null ? {} : { bearing: heading }),
        },
        geometry: { type: 'Point', coordinates: position },
      })
    }
  }
  return { type: 'FeatureCollection', features }
}
