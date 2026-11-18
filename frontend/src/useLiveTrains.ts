import { useEffect, useState } from 'react'
import { openStream, type LiveStatus } from './liveStream'
import { TrainStore } from './liveTrains'

export type { LiveStatus }

export interface LiveTrains {
  /** Where the trains are kept. It changes many times a second, so it is not React state. */
  store: TrainStore
  status: LiveStatus
  /** How many trains are on the map, refreshed about once a second. */
  count: number
}

const URL = '/api/live/trains'
const COUNT_REFRESH_MS = 1_000

/**
 * The live subway trains, from the API's server-sent event stream. While `enabled` is false there
 * is no connection and no trains.
 */
export function useLiveTrains(enabled: boolean): LiveTrains {
  const [store] = useState(() => new TrainStore())
  const [status, setStatus] = useState<LiveStatus>('connecting')
  const [count, setCount] = useState(0)

  useEffect(() => {
    if (!enabled) {
      store.clear()
      return
    }
    const close = openStream(URL, store, setStatus)
    const counter = setInterval(() => setCount(store.size), COUNT_REFRESH_MS)
    return () => {
      close()
      clearInterval(counter)
    }
  }, [enabled, store])

  return { store, status, count: enabled ? count : 0 }
}
