import { useEffect, useState } from 'react'
import { TrainStore, type SnapshotMessage, type UpdateMessage } from './liveTrains'

export type LiveStatus = 'connecting' | 'live' | 'offline'

export interface LiveTrains {
  /** Where the trains are kept. It changes many times a second, so it is not React state. */
  store: TrainStore
  status: LiveStatus
  /** How many trains are on the map, refreshed about once a second. */
  count: number
}

const URL = '/api/live/trains'
/** After the API refuses or drops the stream for good, how long before asking again. */
const RETRY_MS = 5_000
/** Trains from a connection that has been down this long are taken off the map. */
const STALE_MS = 30_000
const COUNT_REFRESH_MS = 1_000

/**
 * The live subway trains, from the API's server-sent event stream. While `enabled` is false there
 * is no connection and no trains. The browser reconnects by itself when the connection drops, but
 * not after an HTTP error (the API is down, or has no Redis), so those are retried here.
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
    let source: EventSource | null = null
    let retry: ReturnType<typeof setTimeout> | undefined
    let stale: ReturnType<typeof setTimeout> | undefined
    let stopped = false

    const parse = <T>(e: MessageEvent<string>): T | null => {
      try {
        return JSON.parse(e.data) as T
      } catch (err) {
        console.error('Bad live train message', err)
        return null
      }
    }

    const connect = () => {
      setStatus('connecting')
      const es = new EventSource(URL)
      source = es
      es.onopen = () => {
        clearTimeout(stale)
        stale = undefined
        setStatus('live')
      }
      es.addEventListener('snapshot', (e) => {
        const msg = parse<SnapshotMessage>(e)
        if (msg) store.applySnapshot(msg)
      })
      es.addEventListener('update', (e) => {
        const msg = parse<UpdateMessage>(e)
        if (msg) store.applyUpdate(msg)
      })
      es.onerror = () => {
        if (stopped) return
        stale ??= setTimeout(() => store.clear(), STALE_MS)
        if (es.readyState === EventSource.CLOSED) {
          setStatus('offline')
          retry = setTimeout(connect, RETRY_MS)
        } else {
          setStatus('connecting') // the browser is already reconnecting
        }
      }
    }

    connect()
    const counter = setInterval(() => setCount(store.size), COUNT_REFRESH_MS)
    return () => {
      stopped = true
      source?.close()
      clearTimeout(retry)
      clearTimeout(stale)
      clearInterval(counter)
    }
  }, [enabled, store])

  return { store, status, count: enabled ? count : 0 }
}
