import type { MoverRecord, SnapshotMessage, TrainStore, UpdateMessage } from './liveTrains'

export type LiveStatus = 'connecting' | 'live' | 'offline'

/** After the API refuses or drops the stream for good, how long before asking again. */
const RETRY_MS = 5_000
/** Trains from a connection that has been down this long are taken off the map. */
const STALE_MS = 30_000

/**
 * Keeps `store` up to date from one server-sent event stream, and reports the connection's state.
 * The browser reconnects by itself when the connection drops, but not after an HTTP error (the
 * API is down, or has no Redis), so those are retried here. Returns what stops it.
 */
export function openStream<R extends MoverRecord>(
  url: string,
  store: TrainStore<R>,
  onStatus: (status: LiveStatus) => void,
): () => void {
  let source: EventSource | null = null
  let retry: ReturnType<typeof setTimeout> | undefined
  let stale: ReturnType<typeof setTimeout> | undefined
  let stopped = false

  const parse = <T>(e: MessageEvent<string>): T | null => {
    try {
      return JSON.parse(e.data) as T
    } catch (err) {
      console.error('Bad live message', err)
      return null
    }
  }

  const connect = () => {
    onStatus('connecting')
    const es = new EventSource(url)
    source = es
    es.onopen = () => {
      clearTimeout(stale)
      stale = undefined
      onStatus('live')
    }
    es.addEventListener('snapshot', (e) => {
      const msg = parse<SnapshotMessage<R>>(e)
      if (msg) store.applySnapshot(msg)
    })
    es.addEventListener('update', (e) => {
      const msg = parse<UpdateMessage<R>>(e)
      if (msg) store.applyUpdate(msg)
    })
    es.onerror = () => {
      if (stopped) return
      stale ??= setTimeout(() => store.clear(), STALE_MS)
      if (es.readyState === EventSource.CLOSED) {
        onStatus('offline')
        retry = setTimeout(connect, RETRY_MS)
      } else {
        onStatus('connecting') // the browser is already reconnecting
      }
    }
  }

  connect()
  return () => {
    stopped = true
    source?.close()
    clearTimeout(retry)
    clearTimeout(stale)
  }
}
